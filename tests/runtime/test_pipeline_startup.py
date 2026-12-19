"""The pipeline waits for a model server or search index that is not there yet; it does not crash-loop."""

import asyncio
from pathlib import Path

from rag_engine.apps.pipeline import is_fresh, until_available
from rag_engine.engine.core.errors import DependencyUnavailableError


def test_it_keeps_trying_until_the_dependency_answers_and_reports_unhealthy_meanwhile(tmp_path: Path) -> None:
    heartbeat = tmp_path / "beat"
    heartbeat.touch()
    calls: list[int] = []

    async def open_() -> str:
        calls.append(1)
        if len(calls) < 3:
            raise DependencyUnavailableError("the embedding server did not answer")
        return "ready"

    async def run() -> str | None:
        return await until_available(open_, asyncio.Event(), heartbeat, wait=0.01)

    assert asyncio.run(run()) == "ready"
    assert len(calls) == 3
    assert not is_fresh(heartbeat, 60)  # unhealthy while it waited: the heartbeat was removed


def test_a_request_to_stop_ends_the_wait_without_an_error(tmp_path: Path) -> None:
    async def never() -> str:
        raise DependencyUnavailableError("down")

    async def run() -> str | None:
        stop = asyncio.Event()
        task = asyncio.create_task(until_available(never, stop, tmp_path / "beat", wait=30))
        await asyncio.sleep(0.05)
        stop.set()
        return await asyncio.wait_for(task, 2)

    assert asyncio.run(run()) is None
