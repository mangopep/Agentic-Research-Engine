"""Telemetry around storage, cancellation inside the adapter, and the worker's dependency check."""

import asyncio
import threading
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any, cast
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError

from rag_engine.adapters.s3_store import S3ObjectStore, _in_thread
from rag_engine.apps.storage import ObservedStore
from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core import errors
from rag_engine.engine.core.storage import ObjectRef

REF = ObjectRef(uuid4(), "a" * 64)


class Recorded(Telemetry):
    def __init__(self) -> None:
        super().__init__()
        self.finished: list[tuple[str, str, float]] = []
        self.bytes: list[tuple[str, int]] = []

    def storage_finished(self, operation: str, outcome: str, seconds: float) -> None:
        self.finished.append((operation, outcome, seconds))

    def stored_bytes(self, direction: str, size: int) -> None:
        self.bytes.append((direction, size))


class Pieces:
    name = "storage"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.closed = False

    async def get(self, ref: ObjectRef) -> AsyncGenerator[bytes, None]:
        try:
            yield b"abc"
            if self.fail:
                raise errors.IntegrityError("damaged")
            yield b"de"
        finally:
            self.closed = True


def observed(source: Pieces, recorded: Recorded) -> ObservedStore:
    return ObservedStore(cast(S3ObjectStore, source), recorded)


@pytest.mark.parametrize(("fail", "outcome", "size"), [(False, "ok", 5), (True, "integrity-error", 3)])
def test_a_download_records_its_outcome_and_bytes_without_the_consumers_time(
    fail: bool, outcome: str, size: int
) -> None:
    recorded = Recorded()

    async def consume() -> None:
        async for _ in observed(Pieces(fail), recorded).get(REF):
            await asyncio.sleep(0.2)

    if fail:
        with pytest.raises(errors.IntegrityError):
            asyncio.run(consume())
    else:
        asyncio.run(consume())
    [(operation, result, seconds)] = recorded.finished
    assert (operation, result) == ("get", outcome)
    assert seconds < 0.1
    assert recorded.bytes == [("out", size)]


def test_stopping_early_closes_the_source_at_once_and_is_not_a_cancellation() -> None:
    recorded, source = Recorded(), Pieces()

    async def first_only() -> None:
        async with aclosing(observed(source, recorded).get(REF)) as pieces:
            async for _ in pieces:
                break
        assert source.closed

    asyncio.run(first_only())
    assert [(o, r) for o, r, _ in recorded.finished] == [("get", "stopped")]
    assert recorded.bytes == [("out", 3)]


def test_a_cancelled_operation_is_recorded_as_cancelled() -> None:
    recorded = Recorded()

    class Slow(Pieces):
        async def stat(self, ref: ObjectRef) -> None:
            await asyncio.sleep(60)

    async def cancel() -> None:
        async with asyncio.timeout(0.05):
            await observed(Slow(), recorded).stat(REF)

    with pytest.raises(TimeoutError):
        asyncio.run(cancel())
    assert [(o, r) for o, r, _ in recorded.finished] == [("stat", "cancelled")]


def test_cancelling_twice_still_waits_for_the_thread() -> None:
    release, finished = threading.Event(), threading.Event()
    abandoned: list[str] = []

    def blocking() -> str:
        release.wait(5)
        finished.set()
        return "result"

    async def scenario() -> None:
        task = asyncio.create_task(_in_thread(blocking, _abandon=abandoned.append))
        for _ in range(2):
            await asyncio.sleep(0.05)
            task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()

    asyncio.run(scenario())
    assert abandoned == ["result"]  # a response nobody will read is closed


@pytest.mark.parametrize("code", ["403", "404", "400"])
def test_a_refused_health_check_is_an_unavailable_dependency(code: str) -> None:
    store = S3ObjectStore(endpoint="http://127.0.0.1:1", bucket="b-1", access_key="a", secret_key="s" * 16)

    def refuse(**_: Any) -> None:
        raise ClientError({"Error": {"Code": code}}, "HeadBucket")

    store._client.head_bucket = refuse
    with pytest.raises(errors.DependencyUnavailableError):
        asyncio.run(store.check())
