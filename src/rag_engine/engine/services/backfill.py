"""Reads a source's past, window by window, using the discovery that normal ingestion uses.

Nothing here knows how a source finds documents or how a document is ingested. Each pass is one
`DiscoveryRunner` run under the window's own checkpoint key, so a pass commits its jobs and moves
only that window's checkpoint, in one transaction. What this adds:

* progress per window, kept apart from the incremental checkpoint, and resumable: running the same
  plan again continues each window from its checkpoint and skips the finished ones;
* a hold when ingestion has too many jobs waiting, so a backfill cannot delay the incremental ones;
* cancellation between passes, which stops the whole command, not just one window;
* a failed pass marks only its own window, but a source that is rate-limiting or not answering stops the
  command, so the other windows do not hit it again and fail the same way;
* one window at a time per process, passes bounded by count and by time.

Rights, downloads and storage are not here: the jobs a backfill makes are the ordinary ones.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from rag_engine.engine.core.backfill import (
    BackfillPlan,
    BackfillRuns,
    RunState,
    Window,
    checkpoint_key,
    window_key,
)
from rag_engine.engine.core.errors import (
    ConflictError,
    DependencyUnavailableError,
    EngineError,
    RateLimitedError,
)
from rag_engine.engine.core.ingestion import IngestionStore
from rag_engine.engine.core.sources import IncrementalSource
from rag_engine.engine.services.ingestion import DiscoveryRunner

log = logging.getLogger("rag_engine.backfill")


@dataclass
class BackfillReport:
    completed: int = 0
    already_completed: int = 0
    cancelled: int = 0
    failed: int = 0
    busy: int = 0  # another process is reading the same window
    passes: int = 0
    created: int = 0
    existing: int = 0
    rejected: int = 0
    stopped: str = (
        ""  # "", "budget", "queue", "cancelled", "rate-limited" or "unavailable": why it ended early
    )
    failures: list[str] = field(default_factory=list)

    @property
    def unfinished(self) -> bool:
        return bool(self.stopped)


class BackfillRunner:
    def __init__(
        self,
        plan: BackfillPlan,
        runs: BackfillRuns,
        ingestion: IngestionStore,
        source_for: Callable[[Window], IncrementalSource],
        *,
        max_queued: int = 2000,
        max_passes: int = 50,
        seconds: float = 3000,
        monotonic: Callable[[], float] = time.monotonic,
        on_pass: Callable[[int, int, int], None] | None = None,
    ) -> None:
        self._plan, self._runs, self._ingestion, self._source_for = plan, runs, ingestion, source_for
        self._max_queued, self._max_passes = max_queued, max_passes
        self._monotonic = monotonic
        self._deadline = monotonic() + seconds
        self._on_pass = on_pass  # for metrics: (created, existing, rejected) of each committed pass

    async def run(self, actor: str) -> BackfillReport:
        plan, report = self._plan, BackfillReport()
        for window in plan.windows:
            key = window_key(plan.source, plan.categories, window)
            run = await self._runs.start(plan.source, plan.collection_id, key, plan.categories, window, actor)
            if run.state is RunState.COMPLETED:
                report.already_completed += 1
                continue
            if not await self._window(run.id, window, key, report):
                return report
            if await self._runs.cancel_requested(run.id):
                # Asked to stop during that window's last pass: it is done, the rest are not started.
                report.stopped = "cancelled"
                log.info(
                    "backfill cancelled after a window", extra={"source": plan.source, "window_key": key}
                )
                return report
        return report

    async def _window(self, run_id: UUID, window: Window, key: str, report: BackfillReport) -> bool:
        """Read one window to its end. False ends the whole command: a budget or the queue said stop."""
        plan = self._plan
        extra = {"source": plan.source, "window_key": key, "run_id": str(run_id)}
        while True:
            if report.passes >= self._max_passes or self._monotonic() >= self._deadline:
                report.stopped = "budget"
                log.info("backfill stopped at its budget", extra=extra)
                return False
            if await self._runs.cancel_requested(run_id):
                await self._runs.finish(run_id, RunState.CANCELLED)
                report.cancelled += 1
                report.stopped = "cancelled"  # the whole command, not only this window
                log.info("backfill window cancelled", extra=extra)
                return False
            if await self._runs.queue_depth() >= self._max_queued:
                report.stopped = "queue"
                log.info("backfill is waiting for ingestion to catch up", extra=extra)
                return False
            runner = DiscoveryRunner(
                self._source_for(window),
                self._ingestion,
                plan.collection_id,
                checkpoint_key=checkpoint_key(plan.source, key),
            )
            try:
                outcome = await runner.run()
            except ConflictError:
                report.busy += 1  # another process moved this window's checkpoint first: leave it to them
                log.info("backfill window is being read by another run", extra=extra)
                return True
            except EngineError as error:
                code = error.code[:64]
                await self._runs.finish(run_id, RunState.FAILED, code)
                report.failed += 1
                report.failures.append(f"{key}: {code}")
                log.warning("backfill window failed", extra=extra | {"error": code})
                if isinstance(error, RateLimitedError | DependencyUnavailableError):
                    # The source, or the database, is not taking requests: going on would only repeat
                    # the failure on every window. A later run resumes from this window's checkpoint.
                    report.stopped = "rate-limited" if isinstance(error, RateLimitedError) else "unavailable"
                    return False
                return True
            rejected = len(outcome.report.rejected)
            await self._runs.record_pass(run_id, outcome.created, outcome.existing, rejected)
            report.passes += 1
            report.created += outcome.created
            report.existing += outcome.existing
            report.rejected += rejected
            if self._on_pass is not None:
                self._on_pass(outcome.created, outcome.existing, rejected)
            log.info(
                "backfill pass committed",
                extra=extra
                | {
                    "jobs_created": outcome.created,
                    "jobs_existing": outcome.existing,
                    "truncated": outcome.report.truncated,
                },
            )
            if not outcome.report.truncated:
                await self._runs.finish(run_id, RunState.COMPLETED)
                report.completed += 1
                return True
            if not outcome.advanced:
                # A full pass that moved nothing would repeat forever: stop this window and say so.
                await self._runs.finish(run_id, RunState.FAILED, "no-progress")
                report.failed += 1
                report.failures.append(f"{key}: no-progress")
                return True
