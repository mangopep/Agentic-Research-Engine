"""The background worker process.

No job type exists yet. The worker keeps its dependencies checked, reports its health through
a heartbeat file, and stops cleanly on SIGTERM or SIGINT.
"""

import asyncio
import logging
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from rag_engine.adapters.postgres import DocumentStore
from rag_engine.adapters.postgres.backfill import BackfillStore
from rag_engine.adapters.postgres.backup_runs import BackupRuns
from rag_engine.adapters.postgres.operations import OperationsStore
from rag_engine.apps import runtime, telemetry
from rag_engine.apps.storage import GroupStores, ObservedStore
from rag_engine.engine.core.errors import DependencyUnavailableError

log = logging.getLogger("rag_engine.worker")

HEARTBEAT = Path(tempfile.gettempdir()) / "rag-engine-worker.heartbeat"
INTERVAL_SECONDS = 5.0


def is_healthy(heartbeat: Path, max_age_seconds: float) -> bool:
    try:
        return time.time() - heartbeat.stat().st_mtime <= max_age_seconds
    except OSError:
        return False


def beat(heartbeat: Path, healthy: bool) -> None:
    """One tiny local file operation, quick enough to run on the event loop."""
    if healthy:
        heartbeat.touch()
    else:
        heartbeat.unlink(missing_ok=True)


async def run(
    dependencies: Sequence[runtime.Dependency],
    stop: asyncio.Event,
    heartbeat: Path = HEARTBEAT,
    interval: float = INTERVAL_SECONDS,
    instruments: telemetry.Telemetry | None = None,
    report: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Beat while every dependency answers, until asked to stop."""
    for dependency in dependencies:
        await dependency.open()
    instruments = instruments or telemetry.Telemetry()
    log.info("started", extra={"version": runtime.VERSION})
    healthy: bool | None = None
    try:
        while not stop.is_set():
            # The reports read the database and report on their own, so they come first and go on while a
            # dependency is down or hanging: a backup that failed because the object store was stopped must
            # be reported then, not after a slow check has timed out.
            if report:
                await _try(report)
            # Every dependency is checked, so each one's up/down figure is current even when an earlier one
            # is down.
            unavailable: list[DependencyUnavailableError] = []
            for dependency in dependencies:
                try:
                    await instruments.check(dependency)
                except DependencyUnavailableError as error:
                    unavailable.append(error)
            if unavailable:
                if healthy is not False:  # log changes, not every attempt
                    log.warning("waiting for a dependency", extra={"reason": unavailable[0].detail})
                healthy = False
            else:
                if healthy is not True:
                    log.info("ready")
                healthy = True
            beat(heartbeat, healthy)
            try:
                async with asyncio.timeout(interval):
                    await stop.wait()
            except TimeoutError:
                pass
    finally:
        beat(heartbeat, False)
        for dependency in reversed(dependencies):
            await dependency.close()
        await instruments.close()
        log.info("shutdown complete")


_failing: dict[Callable[[], Awaitable[None]], str] = {}


async def _try(report: Callable[[], Awaitable[None]]) -> None:
    try:
        await report()
    except Exception as error:  # reporting is best effort and must not stop the worker
        reason = type(error).__name__
        if _failing.get(report) != reason:  # log a change, not every attempt
            log.warning("could not report", extra={"reason": reason})
        _failing[report] = reason
    else:
        _failing.pop(report, None)


def reconciliation_report(
    documents: DocumentStore, instruments: telemetry.Telemetry
) -> Callable[[], Awaitable[None]]:
    async def report() -> None:
        if (run := await documents.latest_reconciliation()) and run.finished_at:
            instruments.reconciliation(run, (datetime.now(UTC) - run.finished_at).total_seconds())

    return report


def operations_report(
    operations: OperationsStore, instruments: telemetry.Telemetry
) -> Callable[[], Awaitable[None]]:
    async def report() -> None:
        instruments.operations(await operations.snapshot())

    return report


BACKFILL_STALLED_HOURS = 6  # a window marked running that nothing has touched for this long


def backfill_report(store: BackfillStore, instruments: telemetry.Telemetry) -> Callable[[], Awaitable[None]]:
    async def report() -> None:
        instruments.backfill_runs(await store.state_counts(), await store.stalled(BACKFILL_STALLED_HOURS))

    return report


def backup_report(runs: BackupRuns, instruments: telemetry.Telemetry) -> Callable[[], Awaitable[None]]:
    async def report() -> None:
        instruments.backups(await runs.snapshot())

    return report


def together(*reports: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    """Run each report even if an earlier one fails."""

    async def report() -> None:
        for one in reports:
            await _try(one)

    return report


def quota_report(documents: DocumentStore, instruments: telemetry.Telemetry) -> Callable[[], Awaitable[None]]:
    async def report() -> None:
        instruments.storage_quota(await documents.quota_usages())

    return report


async def _serve(
    dependencies: Sequence[runtime.Dependency],
    instruments: telemetry.Telemetry,
    report: Callable[[], Awaitable[None]] | None = None,
) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stop.set)
    await run(dependencies, stop, instruments=instruments, report=report)


def main(argv: Sequence[str] | None = None) -> None:
    parser = runtime.argument_parser("Run the background worker.")
    parser.add_argument("--healthcheck", action="store_true", help="exit 0 if a running worker is healthy")
    arguments = parser.parse_args(argv)
    if arguments.healthcheck:
        sys.exit(0 if is_healthy(HEARTBEAT, 3 * INTERVAL_SECONDS) else 1)
    settings = runtime.start(arguments)
    instruments = telemetry.configure(settings.otlp_endpoint, "rag-worker")
    database = runtime.database_from(settings)
    dependencies: list[runtime.Dependency] = [database]
    documents = DocumentStore(database)
    reports = [
        operations_report(OperationsStore(database), instruments),
        backfill_report(BackfillStore(database), instruments),
        backup_report(BackupRuns(database), instruments),
        quota_report(documents, instruments),  # from the database alone, so it needs no object store
    ]
    if stores := GroupStores.from_settings(
        settings,
        documents,
        on_retry=instruments.storage_retried,
        wrap=lambda store: ObservedStore(store, instruments),
        on_capacity=instruments.storage_capacity,
    ):
        dependencies.append(stores)
        reports.append(reconciliation_report(documents, instruments))
    asyncio.run(_serve(dependencies, instruments, together(*reports)))


if __name__ == "__main__":
    main()
