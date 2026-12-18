"""Reporting must never stop the worker."""

import asyncio
from pathlib import Path

from rag_engine.apps import worker
from rag_engine.engine.core.errors import DependencyUnavailableError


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


class Down:
    """A dependency that does not answer."""

    def __init__(self, name: str) -> None:
        self.name, self.checks = name, 0

    async def open(self) -> None: ...

    async def close(self) -> None: ...

    async def check(self) -> None:
        self.checks += 1
        raise DependencyUnavailableError(f"{self.name} is down")


class Up(Down):
    async def check(self) -> None:
        self.checks += 1


def test_reports_from_the_database_keep_going_while_the_object_store_is_down(tmp_path: Path) -> None:
    """A backup that failed because the store was down must still be reported while it is down."""
    reported: list[None] = []
    heartbeat = tmp_path / "heartbeat"

    async def report() -> None:
        reported.append(None)

    async def scenario() -> None:
        stop = asyncio.Event()
        dependencies = [Up("database"), Down("objectstore")]
        running = asyncio.create_task(worker.run(dependencies, stop, heartbeat, interval=0.01, report=report))
        await asyncio.sleep(0.1)
        stop.set()
        await running

    asyncio.run(scenario())
    assert len(reported) > 1
    assert not heartbeat.exists()  # the worker still says it is not healthy


def test_every_dependency_is_checked_even_when_an_earlier_one_is_down(tmp_path: Path) -> None:
    first, second = Down("database"), Up("objectstore")

    async def scenario() -> None:
        stop = asyncio.Event()
        running = asyncio.create_task(worker.run([first, second], stop, tmp_path / "h", interval=0.01))
        await asyncio.sleep(0.1)
        stop.set()
        await running

    asyncio.run(scenario())
    assert first.checks > 1
    assert second.checks > 1  # its up/down figure is kept current, not left at the last value


class Hanging(Down):
    async def check(self) -> None:
        await asyncio.sleep(3600)


def test_reports_are_not_held_back_by_a_dependency_check_that_hangs(tmp_path: Path) -> None:
    """A paused object store makes its check slow; what the database says about backups must still get out."""
    reported: list[None] = []

    async def report() -> None:
        reported.append(None)

    async def scenario() -> None:
        stop = asyncio.Event()
        running = asyncio.create_task(
            worker.run([Hanging("objectstore")], stop, tmp_path / "h", interval=0.01, report=report)
        )
        await asyncio.sleep(0.2)
        assert reported, "the report waited for the hanging check"
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    asyncio.run(scenario())
