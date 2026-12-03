"""Reporting must never stop the worker."""

import asyncio
from pathlib import Path

from rag_engine.apps import worker


def test_a_failing_report_leaves_the_worker_running_and_healthy(tmp_path: Path) -> None:
    calls: list[None] = []
    heartbeat = tmp_path / "heartbeat"

    async def broken() -> None:
        calls.append(None)
        raise LookupError("relation does not exist")

    async def scenario() -> None:
        stop = asyncio.Event()
        running = asyncio.create_task(worker.run([], stop, heartbeat, interval=0.01, report=broken))
        await asyncio.sleep(0.1)
        assert not running.done()
        assert heartbeat.exists()
        stop.set()
        await running

    asyncio.run(scenario())
    assert len(calls) > 1
