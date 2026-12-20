"""A page that closes mid-answer must stop the model call and give back its place in the queue."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from rag_engine.apps.research_api import stream

stream_of: Any = stream  # the stream is given small stand-ins for the request and for Research


class Request:
    async def is_disconnected(self) -> bool:
        return False


class Research:
    """Only what the stream uses: a bounded set of model slots and an observer."""

    def __init__(self) -> None:
        self.slots = asyncio.Semaphore(1)
        self.in_slot = 0
        self.observer = type("Observer", (), {"first_claim": staticmethod(lambda seconds: None)})()

    @asynccontextmanager
    async def model_slot(self) -> AsyncIterator[None]:
        async with self.slots:
            self.in_slot += 1
            try:
                yield
            finally:
                self.in_slot -= 1


def test_closing_the_stream_cancels_the_model_call_and_frees_the_slot() -> None:
    async def scenario() -> tuple[bool, int, bool]:
        research = Research()
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def produce(scope: Any, question: str, *, trace_id: str, progress: Any) -> Any:
            started.set()
            try:
                await asyncio.sleep(3600)  # the model is thinking
            except asyncio.CancelledError:
                cancelled.set()
                raise

        generator = stream_of(Request(), research, produce, None, "q", "trace-1")
        first = await anext(generator)  # the start event
        assert b"start" in first
        await asyncio.wait_for(started.wait(), timeout=5)
        assert research.in_slot == 1  # the answer holds its place while it runs
        await generator.aclose()  # the page went away
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        return cancelled.is_set(), research.in_slot, research.slots.locked()

    was_cancelled, still_in_slot, still_locked = asyncio.run(scenario())
    assert was_cancelled
    assert still_in_slot == 0
    assert not still_locked  # the next question can start at once


def test_an_answer_that_fails_ends_the_stream_with_an_error_event_and_frees_the_slot() -> None:
    async def scenario() -> tuple[list[bytes], int]:
        research = Research()

        async def produce(scope: Any, question: str, *, trace_id: str, progress: Any) -> Any:
            raise RuntimeError("the model server fell over")

        events = [chunk async for chunk in stream_of(Request(), research, produce, None, "q", "t")]
        return events, research.in_slot

    events, in_slot = asyncio.run(scenario())
    assert any(b"event: error" in e for e in events)
    assert in_slot == 0
