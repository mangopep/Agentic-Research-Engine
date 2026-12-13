"""Backfill planning and the runner's rules, with in-memory stores. Real PostgreSQL is in
tests/integration/test_backfill.py."""

# ruff: noqa: PT018
import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from uuid import UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from rag_engine.engine.core.backfill import (
    BackfillPlan,
    BackfillRun,
    RunState,
    Window,
    checkpoint_key,
    split_windows,
    window_key,
)
from rag_engine.engine.core.errors import (
    ConflictError,
    DependencyUnavailableError,
    InvalidInputError,
    RateLimitedError,
)
from rag_engine.engine.core.ingestion import Committed, IngestJob
from rag_engine.engine.core.sources import Checkpoint, Discovery, DiscoveryReport, DocumentRef
from rag_engine.engine.services.backfill import BackfillRunner

START = datetime(2020, 1, 1, tzinfo=UTC)
COLLECTION = uuid4()


# --- windows -----------------------------------------------------------------------------------


def test_a_range_is_cut_into_consecutive_windows_that_cover_it_exactly() -> None:
    windows = split_windows(START, START + timedelta(days=100), 31)
    assert [(w.end - w.start).days for w in windows] == [31, 31, 31, 7]
    assert windows[0].start == START and windows[-1].end == START + timedelta(days=100)
    assert all(a.end == b.start for a, b in pairwise(windows))


@given(st.integers(1, 3000), st.integers(1, 92))
def test_windows_never_overlap_never_leave_a_gap_and_never_exceed_the_size(total: int, days: int) -> None:
    if (total + days - 1) // days > 400:
        with pytest.raises(InvalidInputError):
            split_windows(START, START + timedelta(days=total), days)
        return
    windows = split_windows(START, START + timedelta(days=total), days)
    assert windows[0].start == START and windows[-1].end == START + timedelta(days=total)
    assert all(a.end == b.start for a, b in pairwise(windows))
    assert all(0 < (w.end - w.start).days <= days for w in windows)


@pytest.mark.parametrize(
    ("start", "end", "days"),
    [(START, START, 31), (START + timedelta(days=1), START, 31), (START, START + timedelta(days=5), 0),
     (START, START + timedelta(days=5), 93), (START, START + timedelta(days=40000), 31)],
)  # fmt: skip
def test_empty_reversed_or_oversized_ranges_are_refused(start: datetime, end: datetime, days: int) -> None:
    with pytest.raises(InvalidInputError):
        split_windows(start, end, days)


def test_a_window_needs_time_zones_and_a_plan_needs_valid_categories() -> None:
    with pytest.raises(InvalidInputError):
        Window(datetime(2020, 1, 1), datetime(2020, 2, 1))
    window = Window(START, START + timedelta(days=1))
    for categories in ((), ("cs AI",), ("DROP;",)):
        with pytest.raises(InvalidInputError):
            BackfillPlan("arxiv", COLLECTION, categories, (window,))
    with pytest.raises(InvalidInputError):
        BackfillPlan("arxiv", COLLECTION, ("cs.AI",), ())


def test_a_window_key_is_stable_and_ignores_category_order_but_not_the_window_or_source() -> None:
    w = Window(START, START + timedelta(days=31))
    assert window_key("arxiv", ("cs.AI", "cs.LG"), w) == window_key("arxiv", ("cs.LG", "cs.AI"), w)
    assert window_key("arxiv", ("cs.AI",), w) != window_key("arxiv", ("cs.LG",), w)
    assert window_key("arxiv", ("cs.AI",), w) != window_key(
        "arxiv", ("cs.AI",), Window(START, w.end + timedelta(days=1))
    )
    assert window_key("arxiv", ("cs.AI",), w) != window_key("pmc", ("cs.AI",), w)


def test_a_backfill_never_uses_the_incremental_checkpoint_key() -> None:
    w = Window(START, START + timedelta(days=31))
    key = checkpoint_key("arxiv", window_key("arxiv", ("cs.AI",), w))
    assert key != "arxiv" and key.startswith("arxiv.backfill.")


# --- the runner --------------------------------------------------------------------------------


class Runs:
    """Records of runs in memory, with the behaviour the real store promises."""

    def __init__(self) -> None:
        self.rows: dict[str, BackfillRun] = {}
        self.events: list[str] = []
        self.depth = 0
        self.cancel_after_passes: int | None = None
        self.passes = 0

    async def start(self, source, collection_id, key, categories, window, actor):  # type: ignore[no-untyped-def]
        existing = self.rows.get(key)
        if existing and existing.state is RunState.COMPLETED:
            return existing
        run = BackfillRun(
            existing.id if existing else uuid4(), source, collection_id, key, categories, window,
            RunState.RUNNING, False, existing.passes if existing else 0, 0, 0, 0, "", actor, START,
        )  # fmt: skip
        self.rows[key] = run
        return run

    def by_id(self, run_id: UUID) -> str:
        return next(k for k, r in self.rows.items() if r.id == run_id)

    async def record_pass(self, run_id: UUID, created: int, existing: int, rejected: int) -> None:
        self.passes += 1
        self.events.append(f"pass {created}/{existing}/{rejected}")

    async def finish(self, run_id: UUID, state: RunState, error: str = "") -> None:
        key = self.by_id(run_id)
        from dataclasses import replace

        self.rows[key] = replace(self.rows[key], state=state, last_error=error)
        self.events.append(f"finish {state.value} {error}".strip())

    async def cancel_requested(self, run_id: UUID) -> bool:
        return self.cancel_after_passes is not None and self.passes >= self.cancel_after_passes

    async def queue_depth(self) -> int:
        return self.depth


class Store:
    """Checkpoints and jobs in memory with the real commit's compare-and-set."""

    def __init__(self) -> None:
        self.checkpoints: dict[tuple[str, UUID], Checkpoint] = {}
        self.jobs: set[str] = set()
        self.commits: list[tuple[str, int, int]] = []
        self.conflict_next = False

    async def checkpoint(self, source: str, collection_id: UUID) -> Checkpoint | None:
        return self.checkpoints.get((source, collection_id))

    async def commit_discovery(self, source, collection_id, previous, new, jobs):  # type: ignore[no-untyped-def]
        if self.conflict_next:
            self.conflict_next = False
            raise ConflictError("another discovery moved the checkpoint first")
        if self.checkpoints.get((source, collection_id)) != previous:
            raise ConflictError("another discovery moved the checkpoint first")
        created = 0
        for job in jobs:
            if job.idempotency_key not in self.jobs:
                self.jobs.add(job.idempotency_key)
                created += 1
        advanced = new is not None and (previous is None or new.value != previous.value)
        if new is not None:
            self.checkpoints[(source, collection_id)] = new
        self.commits.append((source, created, len(jobs) - created))
        return Committed(created, len(jobs) - created, advanced)


def ref(n: int) -> DocumentRef:
    return DocumentRef(
        external_id=f"2001.{n:05d}", revision="v1", title=f"t{n}", media_type="application/pdf"
    )


class FakeSource:
    """A source with a backfill window: `total` documents, `per_pass` per run, resumable by cursor."""

    name = "arxiv"

    def __init__(
        self,
        total: int,
        per_pass: int,
        fail_at_pass: int | None = None,
        offset: int = 0,
        failure: Exception | None = None,
    ) -> None:
        self.total, self.per_pass, self.fail_at_pass, self.offset = total, per_pass, fail_at_pass, offset
        self.failure = failure
        self.runs = 0
        self.seen_checkpoints: list[Checkpoint | None] = []

    def discover_since(self, checkpoint: Checkpoint | None) -> Discovery:
        self.seen_checkpoints.append(checkpoint)
        done = int(checkpoint.value) if checkpoint else 0
        self.runs += 1
        if self.fail_at_pass is not None and self.runs == self.fail_at_pass:
            raise self.failure or DependencyUnavailableError("arXiv is not answering")
        batch = range(done, min(done + self.per_pass, self.total))
        truncated = done + self.per_pass < self.total

        async def items() -> AsyncIterator[DocumentRef]:
            for n in batch:
                yield ref(n + self.offset)

        def finish() -> tuple[Checkpoint | None, DiscoveryReport]:
            return Checkpoint(self.name, str(batch.stop)), DiscoveryReport(len(batch), 0, (), truncated)

        return Discovery(items(), finish)


def runner(
    store: Store, runs: Runs, source_for: Callable[..., Any], windows: int = 1, **options: Any
) -> BackfillRunner:
    plan = BackfillPlan(
        "arxiv", COLLECTION, ("cs.AI",), split_windows(START, START + timedelta(days=31 * windows), 31)
    )
    return BackfillRunner(plan, runs, store, source_for, **options)


def go(coro: Any) -> Any:
    return asyncio.run(coro)


def test_a_window_is_read_in_passes_until_it_ends_and_each_pass_moves_only_its_own_checkpoint() -> None:
    store, runs = Store(), Runs()
    store.checkpoints[("arxiv", COLLECTION)] = Checkpoint("arxiv", "999")  # the incremental one
    report = go(runner(store, runs, lambda w: FakeSource(25, 10)).run("alice"))
    assert (report.completed, report.passes, report.created, report.stopped) == (1, 3, 25, "")
    assert store.checkpoints[("arxiv", COLLECTION)] == Checkpoint("arxiv", "999")  # untouched
    assert len(store.checkpoints) == 2
    (key,) = (k for k in store.checkpoints if k[0] != "arxiv")
    assert key[0].startswith("arxiv.backfill.")
    assert runs.events[-1] == "finish completed"


def test_the_source_sees_its_own_checkpoint_name_and_the_incremental_value_is_never_given_to_it() -> None:
    store, runs = Store(), Runs()
    store.checkpoints[("arxiv", COLLECTION)] = Checkpoint("arxiv", "999")
    source = FakeSource(25, 10)
    go(runner(store, runs, lambda w: source).run("alice"))
    assert [c.value if c else None for c in source.seen_checkpoints] == [None, "10", "20"]
    assert all(c is None or c.source == "arxiv" for c in source.seen_checkpoints)


def test_running_the_same_plan_again_creates_nothing_and_skips_finished_windows() -> None:
    store, runs = Store(), Runs()
    go(runner(store, runs, lambda w: FakeSource(25, 10)).run("alice"))
    again = go(runner(store, runs, lambda w: FakeSource(25, 10)).run("alice"))
    assert (again.already_completed, again.passes, again.created) == (1, 0, 0)


def test_overlapping_windows_make_each_document_once() -> None:
    store, runs = Store(), Runs()
    plan_a = BackfillPlan("arxiv", COLLECTION, ("cs.AI",), (Window(START, START + timedelta(days=31)),))
    plan_b = BackfillPlan(
        "arxiv", COLLECTION, ("cs.AI",), (Window(START + timedelta(days=10), START + timedelta(days=41)),)
    )
    first = go(BackfillRunner(plan_a, runs, store, lambda w: FakeSource(20, 50)).run("a"))
    second = go(BackfillRunner(plan_b, runs, store, lambda w: FakeSource(20, 50)).run("b"))
    assert first.created == 20 and second.created == 0 and second.existing == 20  # the same 20 documents
    assert len(store.jobs) == 20 and len(runs.rows) == 2  # two windows, one set of jobs


def test_a_failed_pass_marks_only_its_window_and_a_second_run_resumes_from_its_checkpoint() -> None:
    store, runs = Store(), Runs()
    broken = FakeSource(30, 10, fail_at_pass=3)
    report = go(runner(store, runs, lambda w: broken).run("alice"))
    assert report.failed == 1 and report.passes == 2 and report.completed == 0
    assert report.failures[0].endswith("dependency-unavailable")
    (key,) = (k for k in store.checkpoints)
    assert store.checkpoints[key].value == "20"  # the two good passes stay
    resumed = go(runner(store, runs, lambda w: FakeSource(30, 10)).run("alice"))
    assert resumed.completed == 1 and resumed.created == 10  # only what was missing
    assert len(store.jobs) == 30


def test_cancelling_stops_after_the_current_pass_and_a_restart_continues() -> None:
    store, runs = Store(), Runs()
    runs.cancel_after_passes = 1
    report = go(runner(store, runs, lambda w: FakeSource(30, 10)).run("alice"))
    assert report.cancelled == 1 and report.passes == 1 and "finish cancelled" in runs.events
    runs.cancel_after_passes = None
    resumed = go(runner(store, runs, lambda w: FakeSource(30, 10)).run("alice"))
    assert resumed.completed == 1 and len(store.jobs) == 30


def test_a_backfill_waits_while_ingestion_has_too_many_jobs_waiting() -> None:
    store, runs = Store(), Runs()
    runs.depth = 5000
    report = go(runner(store, runs, lambda w: FakeSource(30, 10), max_queued=2000).run("alice"))
    assert report.stopped == "queue" and report.passes == 0 and not store.jobs
    runs.depth = 100
    assert go(runner(store, runs, lambda w: FakeSource(30, 10), max_queued=2000).run("alice")).completed == 1


def test_the_pass_and_time_budgets_stop_the_command_and_leave_the_run_resumable() -> None:
    store, runs = Store(), Runs()
    report = go(runner(store, runs, lambda w: FakeSource(100, 10), max_passes=3).run("alice"))
    assert report.stopped == "budget" and report.passes == 3
    clock = iter([0.0, 0.0, 500.0, 500.0, 500.0])
    timed = go(
        runner(store, runs, lambda w: FakeSource(100, 10), seconds=100, monotonic=lambda: next(clock)).run(
            "alice"
        )
    )
    assert timed.stopped == "budget"
    assert next(iter(runs.rows.values())).state is RunState.RUNNING  # not failed, not completed


def test_another_process_reading_the_same_window_is_left_alone_not_failed() -> None:
    store, runs = Store(), Runs()
    store.conflict_next = True
    report = go(runner(store, runs, lambda w: FakeSource(10, 10)).run("alice"))
    assert report.busy == 1 and report.failed == 0 and report.passes == 0


def test_a_full_pass_that_moves_nothing_fails_the_window_instead_of_repeating_forever() -> None:
    store, runs = Store(), Runs()

    class Stuck(FakeSource):
        def discover_since(self, checkpoint: Checkpoint | None) -> Discovery:
            def finish() -> tuple[Checkpoint | None, DiscoveryReport]:
                return checkpoint, DiscoveryReport(0, 0, (), True)

            async def items() -> AsyncIterator[DocumentRef]:
                return
                yield

            return Discovery(items(), finish)

    report = go(runner(store, runs, lambda w: Stuck(10, 5)).run("alice"))
    assert report.failed == 1 and report.failures[0].endswith("no-progress")


def test_each_window_of_a_plan_is_its_own_run_with_its_own_checkpoint() -> None:
    store, runs = Store(), Runs()
    report = go(runner(store, runs, lambda w: FakeSource(5, 10), windows=3).run("alice"))
    assert report.completed == 3 and len(runs.rows) == 3
    assert len({k[0] for k in store.checkpoints}) == 3
    # The same documents appear in every window of this fake, so only the first window created them.
    assert report.created == 5 and report.existing == 10


def test_the_metrics_callback_gets_the_counts_of_each_pass() -> None:
    store, runs = Store(), Runs()
    seen: list[tuple[int, int, int]] = []
    go(
        runner(store, runs, lambda w: FakeSource(25, 10), on_pass=lambda c, e, r: seen.append((c, e, r))).run(
            "alice"
        )
    )
    assert seen == [(10, 0, 0), (10, 0, 0), (5, 0, 0)]


_ = IngestJob  # imported for readers who look for the job type used by the real store


# --- the command line --------------------------------------------------------------------------


def test_the_command_reads_dates_as_utc_and_categories_from_a_list() -> None:
    from rag_engine.apps import ingest

    a = ingest.parse(
        ["backfill", "--source", "arxiv", "--from", "2020-01-01", "--to", "2020-03-01T12:00:00+02:00",
         "--arxiv-categories", "cs.AI,cs.LG", "--arxiv-category", "stat.ML", "--actor", "x"]
    )  # fmt: skip
    assert a.date_from == datetime(2020, 1, 1, tzinfo=UTC)
    assert a.date_to == datetime(2020, 3, 1, 10, 0, tzinfo=UTC)
    assert a.arxiv_category == ["stat.ML", "cs.AI", "cs.LG"]


@pytest.mark.parametrize(
    "arguments",
    [
        ["backfill", "--source", "arxiv", "--arxiv-categories", "cs.AI", "--from", "nonsense"],
        ["backfill", "--source", "arxiv", "--from", "2020-01-01", "--to", "2020-02-01"],  # no category
    ],
)
def test_a_bad_date_or_a_missing_category_is_a_usage_error_not_a_crash(arguments: list[str]) -> None:
    from rag_engine.apps import ingest

    with pytest.raises(SystemExit) as stopped:
        ingest.parse(arguments)
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    "value", ["cs.AI; rm -rf /", "cs.AI,$(id)", "cs.AI'", "a b", "cs.AI\nx", "", "CS.AI"]
)
def test_what_could_reach_a_shell_line_is_refused_by_the_dag_parameters_and_the_plan(value: str) -> None:
    import re

    pattern = r"^[a-z-]+(\.[A-Za-z-]+)?(,[a-z-]+(\.[A-Za-z-]+)?)*$"  # the same pattern the DAG declares
    assert re.search(pattern, value) is None
    with pytest.raises(InvalidInputError):
        BackfillPlan("arxiv", COLLECTION, (value,), (Window(START, START + timedelta(days=1)),))


def test_every_source_the_ingest_command_builds_can_be_closed_by_it() -> None:
    """The command closes its source with `aclose` when it ends. Neither source had it, so the command did its
    work and then failed on exit, and every scheduled arXiv or PubMed Central task would have been retried."""
    import argparse

    from rag_engine.apps import ingest
    from rag_engine.apps.telemetry import Telemetry

    for name in ("arxiv", "pmc"):
        arguments = ingest.parse(["discover", "--source", name, "--arxiv-category", "cs.AI"])
        assert isinstance(arguments, argparse.Namespace)
        source = ingest.build_source(arguments, Telemetry())
        asyncio.run(source.aclose())


def three_windows(store: Store, runs: Runs, source_for: Callable[..., Any], **options: Any) -> Any:
    return go(runner(store, runs, source_for, windows=3, **options).run("alice"))


def test_cancelling_stops_the_whole_command_and_the_other_windows_are_not_started() -> None:
    store, runs = Store(), Runs()
    runs.cancel_after_passes = 1
    report = three_windows(store, runs, lambda w: FakeSource(30, 10))
    assert report.stopped == "cancelled" and report.cancelled == 1
    assert len(runs.rows) == 1  # windows two and three never got a run
    runs.cancel_after_passes = None
    assert three_windows(store, runs, lambda w: FakeSource(30, 10)).completed == 3  # a restart continues


def test_a_cancel_that_arrives_during_a_windows_last_pass_still_stops_the_command() -> None:
    store, runs = Store(), Runs()
    runs.cancel_after_passes = 1  # seen only after the first window's only pass
    report = three_windows(store, runs, lambda w: FakeSource(10, 10))
    assert report.stopped == "cancelled" and report.completed == 1 and len(runs.rows) == 1


@pytest.mark.parametrize(
    ("failure", "stopped"),
    [
        (RateLimitedError("slow down", 60), "rate-limited"),
        (DependencyUnavailableError("arXiv is down"), "unavailable"),
    ],
)
def test_a_source_that_refuses_or_is_down_stops_the_command_instead_of_failing_every_window(
    failure: Exception, stopped: str
) -> None:
    store, runs = Store(), Runs()
    calls: list[int] = []

    def source_for(window: Any) -> FakeSource:
        calls.append(1)
        return FakeSource(10, 10, fail_at_pass=1, failure=failure)

    report = three_windows(store, runs, source_for)
    assert report.stopped == stopped and report.failed == 1
    assert len(calls) == 1  # the source was asked once, not once per window
    assert report.unfinished  # so the command exits 3 and a later run resumes
    assert runs.rows[next(iter(runs.rows))].state is RunState.FAILED
