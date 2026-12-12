"""Historical backfill on real PostgreSQL and a real object store, against a controlled arXiv.

Criteria, fixed before the first run:

* A backfill reads history window by window under its own checkpoints and never moves, replaces or
  deletes the incremental one.
* Documents found by the daily discovery, by a backfill, by overlapping windows or by two backfills
  are made once.
* A backfill and the incremental discovery can run at the same time without conflict or duplicates.
* After an interruption (the source fails mid-window) running the same command again finishes the
  window from its checkpoint and makes nothing twice. Cancelling stops after the current pass and a
  new run continues.
* Backfilled documents go through the same rights check: with no arrangement recorded no arXiv
  content is stored, and the metadata the rights allow is kept.
* A delayed job for an older revision never replaces a newer revision as the document's latest.
* Resetting a checkpoint is an audited act of its own and does not touch other checkpoints.

Run with `make test-stack`.
"""

# ruff: noqa: PT018, E501
import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from arxiv_support import PDF, T0, FakeArxiv, Paper, day, make_client
from test_storage import Services, run
from test_storage import services as services

from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.backfill import BackfillStore
from rag_engine.adapters.postgres.ingestion import IngestionStore
from rag_engine.adapters.postgres.metadata import MetadataStore
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.engine.core.backfill import BackfillPlan, RunState, Window, split_windows
from rag_engine.engine.core.errors import NotFoundError
from rag_engine.engine.core.ingestion import INGEST_KIND
from rag_engine.engine.core.rights import RightsPolicy
from rag_engine.engine.core.storage import StoreRole
from rag_engine.engine.services.backfill import BackfillRunner
from rag_engine.engine.services.ingestion import DiscoveryRunner, IngestionHandler, process_one
from rag_engine.engine.services.rights import ContentRights
from rag_engine.engine.services.rights_sink import DocumentDeletionSink
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack

WHOLE = Window(T0 - timedelta(days=1), T0 + timedelta(days=100))


class Env:
    def __init__(self, services: Services, fake: FakeArxiv) -> None:
        self.services, self.fake = services, fake
        self.client = make_client(fake)

    async def open(self) -> None:
        self.database = Database(**self.services.database(), timeout=10)
        await self.database.open()
        self.documents = DocumentStore(self.database)
        self.stores = self.services.stores(self.documents)
        self.collection = await self.documents.ensure_collection(f"backfill-{uuid4()}")
        await self.documents.assign_trust_group(self.collection, "red", "backfill-test")
        self.ingestion, self.runs, self.queue = (
            IngestionStore(self.database),
            BackfillStore(self.database),
            JobQueue(self.database),
        )

    async def close(self) -> None:
        await self.client.close()
        await self.stores.close()
        await self.database.close()

    def incremental(self, **config: Any) -> ArxivSource:
        return ArxivSource(ArxivConfig(categories=("cs.AI",), page_size=10, **config), self.client)

    def windowed(self, window: Window, max_documents: int = 1000) -> ArxivSource:
        return ArxivSource(
            ArxivConfig(
                categories=("cs.AI",), submitted_from=window.start, submitted_to=window.end,
                page_size=10, max_documents=max_documents,
            ),
            self.client,
        )  # fmt: skip

    def backfill(self, windows: tuple[Window, ...], runs: Any = None, **options: Any) -> BackfillRunner:
        """Passes of 12 documents, so a window of 35 takes several and can be interrupted between them."""
        plan = BackfillPlan("arxiv", self.collection, ("cs.AI",), windows)
        return BackfillRunner(
            plan, runs or self.runs, self.ingestion, lambda w: self.windowed(w, 12), **options
        )

    async def checkpoints(self) -> dict[str, str]:
        async with self.database.transaction() as c:
            rows = await c.fetch(
                "SELECT source, value FROM source_checkpoints WHERE collection_id = $1", self.collection
            )
        return {r["source"]: r["value"] for r in rows}

    async def only_my_jobs(self) -> None:
        """The queue is shared by every test in this module's database: leave only this collection's jobs."""
        async with self.database.transaction() as c:
            await c.execute(
                "DELETE FROM jobs WHERE kind = $1 AND payload->>'collection_id' <> $2",
                INGEST_KIND,
                str(self.collection),
            )

    async def queue_summary(self) -> Any:
        async with self.database.transaction() as c:
            rows = await c.fetch(
                "SELECT payload->>'collection_id' AS c, state, count(*) AS n FROM jobs GROUP BY 1, 2"
            )
        return [(str(r["c"])[:8], r["state"], r["n"], str(self.collection)[:8]) for r in rows]

    async def jobs(self) -> int:
        async with self.database.transaction() as c:
            return int(await c.fetchval("SELECT count(*) FROM jobs WHERE kind = $1 AND payload->>'collection_id' = $2",
                                        INGEST_KIND, str(self.collection)))  # fmt: skip


def scenario(services: Services, papers: list[Paper], body: Callable[[Env], Awaitable[None]]) -> None:
    async def go() -> None:
        env = Env(services, FakeArxiv(papers))
        await env.open()
        try:
            await body(env)
        finally:
            await env.close()

    run(go())


def history(n: int = 35) -> list[Paper]:
    return [Paper(f"2412.{i:05d}", published=day(i)) for i in range(n)]


def test_a_backfill_leaves_the_incremental_checkpoint_alone_and_documents_found_twice_are_made_once(
    services: Services,
) -> None:
    async def body(env: Env) -> None:
        first = await DiscoveryRunner(env.incremental(), env.ingestion, env.collection).run()
        assert first.created == 35
        before = await env.checkpoints()
        assert set(before) == {"arxiv"}

        report = await env.backfill(split_windows(WHOLE.start, WHOLE.end, 31)).run("alice")
        assert (report.failed, report.cancelled, report.stopped) == (0, 0, "")
        assert report.created == 0 and report.existing >= 35  # the same documents the daily run found
        after = await env.checkpoints()
        assert after["arxiv"] == before["arxiv"]  # untouched
        assert len(after) == 1 + len(split_windows(WHOLE.start, WHOLE.end, 31))
        assert all(k.startswith("arxiv.backfill.") for k in after if k != "arxiv")
        assert await env.jobs() == 35
        runs = await env.runs.runs(env.collection)
        assert {r.state for r in runs} == {RunState.COMPLETED}

        again = await env.backfill(split_windows(WHOLE.start, WHOLE.end, 31)).run("alice")
        assert again.passes == 0 and again.already_completed == len(runs)

    scenario(services, history(), body)


def test_history_before_any_daily_run_is_found_and_overlapping_windows_add_nothing(
    services: Services,
) -> None:
    async def body(env: Env) -> None:
        windows = split_windows(WHOLE.start, WHOLE.end, 31)
        report = await env.backfill(windows).run("alice")
        assert report.created == 35
        shifted = split_windows(
            WHOLE.start + timedelta(days=15), WHOLE.end, 31
        )  # windows that overlap the first set
        second = await env.backfill(shifted).run("bob")
        assert second.created == 0 and second.existing > 0
        assert await env.jobs() == 35
        # The daily discovery afterwards finds the same documents and its own checkpoint is made then.
        daily = await DiscoveryRunner(env.incremental(), env.ingestion, env.collection).run()
        assert daily.created == 0 and daily.existing == 35

    scenario(services, history(), body)


def test_a_backfill_and_the_daily_discovery_can_run_at_the_same_time(services: Services) -> None:
    async def body(env: Env) -> None:
        windows = split_windows(WHOLE.start, WHOLE.end, 31)
        results = await asyncio.gather(
            DiscoveryRunner(env.incremental(), env.ingestion, env.collection).run(),
            env.backfill(windows).run("alice"),
            DiscoveryRunner(env.incremental(), env.ingestion, env.collection).run(),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        # Two daily discoveries at once may conflict on their own checkpoint, as before: never the backfill.
        assert all(type(e).__name__ == "ConflictError" for e in errors), errors
        assert not isinstance(results[1], BaseException)
        assert await env.jobs() == 35  # one job per document, however many found it
        runs = await env.runs.runs(env.collection)
        assert {r.state for r in runs} == {RunState.COMPLETED}, [(r.state.value, r.last_error) for r in runs]

    scenario(services, history(), body)


def test_an_interrupted_window_resumes_from_its_checkpoint_and_nothing_is_made_twice(
    services: Services,
) -> None:
    async def body(env: Env) -> None:
        window = Window(T0 - timedelta(days=1), T0 + timedelta(days=40))
        env.fake.intercept = lambda n, request: httpx.Response(500) if n >= 4 else None  # after 3 calls
        broken = await env.backfill((window,)).run("alice")
        assert broken.failed == 1 and 0 < await env.jobs() < 35
        (run_,) = await env.runs.runs(env.collection)
        assert run_.state is RunState.FAILED and run_.last_error
        partial = await env.jobs()
        env.fake.intercept = None
        resumed = await env.backfill((window,)).run("alice")
        assert resumed.completed == 1 and resumed.failed == 0
        assert await env.jobs() == 35
        assert resumed.created == 35 - partial  # only what was missing
        (run_,) = await env.runs.runs(env.collection)
        assert run_.state is RunState.COMPLETED and run_.passes >= 2

    scenario(services, history(), body)


def test_cancelling_stops_after_the_current_pass_and_a_new_run_continues(services: Services) -> None:
    class CancelAfterFirstPass(BackfillStore):
        async def record_pass(self, run_id: UUID, created: int, existing: int, rejected: int) -> None:
            await super().record_pass(run_id, created, existing, rejected)
            await self.request_cancel(collection, "arxiv", "alice", run_id)

    collection: UUID

    async def body(env: Env) -> None:
        nonlocal collection
        collection = env.collection
        window = Window(T0 - timedelta(days=1), T0 + timedelta(days=40))
        cancelling = CancelAfterFirstPass(env.database)
        report = await env.backfill((window,), runs=cancelling).run("alice")
        assert report.cancelled == 1 and report.passes == 1
        (run_,) = await env.runs.runs(env.collection)
        assert run_.state is RunState.CANCELLED
        done_before = await env.jobs()
        assert 0 < done_before < 35
        resumed = await env.backfill((window,)).run("alice")
        assert resumed.completed == 1 and await env.jobs() == 35
        audit = (
            await env.database.pool_fetch(
                "SELECT action, actor FROM admin_audit WHERE collection_id = $1", env.collection
            )
            if hasattr(env.database, "pool_fetch")
            else None
        )
        _ = audit

    scenario(services, history(), body)


def test_backfilled_documents_get_the_same_rights_check_and_no_arxiv_content_is_stored_without_an_arrangement(
    services: Services,
) -> None:
    async def body(env: Env) -> None:
        await env.only_my_jobs()
        await env.backfill(split_windows(WHOLE.start, WHOLE.end, 31)).run("alice")
        source = env.incremental()
        rights = ContentRights(
            RightsPolicy(), RightsStore(env.database), DocumentDeletionSink(env.documents, env.stores)
        )
        handler = IngestionHandler(
            source, rights, DocumentVault(env.stores, env.documents), MetadataStore(env.database)
        )
        outcomes = []
        while (outcome := await process_one(env.queue, handler, [INGEST_KIND], 60)) is not None:
            outcomes.append(outcome)
        assert len(outcomes) == 35, await env.queue_summary()
        assert set(outcomes) == {"metadata-only"}  # full text is denied until an arrangement is recorded
        store = await env.stores.for_collection(
            env.collection,
            StoreRole.READ_WRITE,
        )
        assert [o async for o in store.list(env.collection)] == []
        async with env.database.transaction() as c:
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM document_versions v JOIN documents d ON d.id = v.document_id WHERE d.collection_id = $1",
                    env.collection,
                )
                == 0
            )
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM document_metadata WHERE collection_id = $1", env.collection
                )
                == 35
            )

    scenario(services, history(), body)


def test_a_delayed_job_for_an_older_revision_never_replaces_a_newer_one_as_the_latest(
    services: Services,
) -> None:
    older = Paper("2412.77777", version=1, published=day(1), updated=day(1), pdf=PDF + b"v1")
    newer = Paper("2412.77777", version=2, published=day(1), updated=day(20), pdf=PDF + b"v2")

    async def body(env: Env) -> None:
        # The newer revision is discovered and ingested first; the older one's job (found by an earlier
        # backfill pass) runs afterwards, later in time.
        await env.only_my_jobs()
        env.fake.papers = [older]
        await env.backfill((WHOLE,)).run("alice")
        env.fake.papers = [newer]
        await DiscoveryRunner(env.incremental(), env.ingestion, env.collection).run()
        source = env.incremental()
        policy = RightsPolicy().with_arrangement("arxiv", "integration test")
        rights = ContentRights(
            policy, RightsStore(env.database), DocumentDeletionSink(env.documents, env.stores)
        )
        handler = IngestionHandler(
            source, rights, DocumentVault(env.stores, env.documents), MetadataStore(env.database)
        )
        env.fake.papers = [older, newer]  # both revisions can be downloaded
        mine = (INGEST_KIND, str(env.collection))
        async with env.database.transaction() as c:
            # Hold the older revision's job back, so the newer one is worked first and the older one later.
            held = await c.execute(
                "UPDATE jobs SET run_after = now() + interval '1 hour' "
                "WHERE kind = $1 AND payload->>'collection_id' = $2 AND payload->>'revision' = 'v1'",
                *mine,
            )
        assert held.endswith(" 1")
        assert await process_one(env.queue, handler, [INGEST_KIND], 60) == "stored"  # the newer revision
        await asyncio.sleep(1.1)  # the older job really is read later than the newer one
        async with env.database.transaction() as c:
            await c.execute(
                "UPDATE jobs SET run_after = now() WHERE kind = $1 AND payload->>'collection_id' = $2", *mine
            )
        # The older revision is worked later. arXiv states a licence only for a paper's newest revision and a
        # licence is never applied to another revision, so the older one is not stored: it stays metadata
        # only, no version is written, and it cannot become the latest. (Versions are ordered by when the
        # source was read, so a source whose older revisions were each licensed would need ordering by the
        # revision's own date: not the case for arXiv or PMC today.)
        assert await process_one(env.queue, handler, [INGEST_KIND], 60) == "metadata-only"
        async with env.database.transaction() as c:
            latest = await c.fetchval(
                "SELECT v.source_revision FROM documents d JOIN document_versions v ON v.id = d.latest_version_id "
                "WHERE d.collection_id = $1 AND d.external_id = $2",
                env.collection,
                "2412.77777",
            )
        assert latest == "v2", f"the latest revision is {latest}, not the newer one"
        async with env.database.transaction() as c:
            versions = await c.fetch(
                "SELECT v.source_revision FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1",
                env.collection,
            )
        assert [v["source_revision"] for v in versions] == ["v2"]  # the older revision was never stored

    scenario(services, [], body)


def test_a_checkpoint_reset_is_audited_needs_a_reason_and_touches_nothing_else(services: Services) -> None:
    async def body(env: Env) -> None:
        await DiscoveryRunner(env.incremental(), env.ingestion, env.collection).run()
        await env.backfill(split_windows(WHOLE.start, WHOLE.end, 31)).run("alice")
        before = await env.checkpoints()
        key = next(k for k in before if k != "arxiv")
        with pytest.raises(Exception, match="who is doing it and why"):
            await env.runs.reset_checkpoint(key, env.collection, "", "")
        await env.runs.reset_checkpoint(
            key, env.collection, "carol", "the window was read with the wrong category"
        )
        after = await env.checkpoints()
        assert key not in after and set(after) == set(before) - {key}
        assert after["arxiv"] == before["arxiv"]
        async with env.database.transaction() as c:
            rows = await c.fetch(
                "SELECT action, actor, reason FROM admin_audit WHERE collection_id = $1", env.collection
            )
        assert [(r["action"], r["actor"]) for r in rows] == [("checkpoint-reset", "carol")]
        with pytest.raises(NotFoundError):
            await env.runs.reset_checkpoint(key, env.collection, "carol", "again")
        # Running the window again reads it from its start: nothing is made twice.
        again = await env.backfill(split_windows(WHOLE.start, WHOLE.end, 31)).run("alice")
        assert again.created == 0 and await env.jobs() == 35

    scenario(services, history(), body)


def test_finished_backfill_windows_do_not_count_as_a_stale_source_checkpoint(services: Services) -> None:
    """The stale-checkpoint alert reads the age of each source's checkpoint. A finished window's checkpoint
    never moves again, and each window has its own, so including them would fire the alert for good and
    make one metric label per window."""

    async def body(env: Env) -> None:
        from rag_engine.adapters.postgres.operations import OperationsStore

        await DiscoveryRunner(env.incremental(), env.ingestion, env.collection).run()
        await env.backfill(split_windows(WHOLE.start, WHOLE.end, 31)).run("alice")
        assert len(await env.checkpoints()) > 2  # the daily one and several windows
        ages = (await OperationsStore(env.database).snapshot()).checkpoint_ages
        assert "arxiv" in ages
        assert not [k for k in ages if ".backfill." in k]

    scenario(services, history(), body)


def test_discoveries_that_find_the_same_documents_in_opposite_orders_do_not_deadlock(
    services: Services,
) -> None:
    """The daily discovery lists newest first and a backfill oldest first. Under different checkpoint
    keys they do not wait on each other's checkpoint row, so the only thing left to meet on is the jobs'
    unique keys. Enqueued in the order found, two such commits deadlocked and PostgreSQL ended one."""

    async def body(env: Env) -> None:
        from rag_engine.engine.core.ingestion import IngestJob

        def jobs(rounds: int, reverse: bool) -> list[IngestJob]:
            made = [
                IngestJob(
                    "arxiv", env.collection, f"r{rounds}.{i:04d}", "v1", "t", "application/pdf", None, None
                )
                for i in range(40)
            ]
            return made[::-1] if reverse else made

        for round_ in range(30):
            results = await asyncio.gather(
                env.ingestion.commit_discovery("arxiv", env.collection, None, None, jobs(round_, False)),
                env.ingestion.commit_discovery(
                    "arxiv.backfill.x", env.collection, None, None, jobs(round_, True)
                ),
                return_exceptions=True,
            )
            assert not [r for r in results if isinstance(r, BaseException)], (round_, results)
            first, second = results
            assert not isinstance(first, BaseException) and not isinstance(second, BaseException)
            assert first.created + second.created == 40  # each document once, by whoever got there first
            # The checkpoint rows of the first round made a '' row; later rounds continue from none.
            async with env.database.transaction() as c:
                await c.execute("DELETE FROM source_checkpoints WHERE collection_id = $1", env.collection)

    scenario(services, [], body)


def test_the_backfill_alert_rules_fire_on_the_metrics_the_application_emits(services: Services) -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    output = services.compose(
        "run", "--rm", "--no-deps", "--entrypoint", "promtool",
        "--volume", f"{root / 'deploy/observability/alerts.yaml'}:/t/alerts.yaml:ro",
        "--volume", f"{root / 'tests/integration/alerts_backfill.test.yaml'}:/t/test.yaml:ro",
        "prometheus", "test", "rules", "/t/test.yaml",
    )  # fmt: skip
    assert "SUCCESS" in output, output


def test_the_documented_ingest_command_runs_through_compose(services: Services) -> None:
    """`docker compose run --rm ingest backfill-status ...` as the runbook says: the arguments must be added
    to the command, not replace it (they once did, for the groups command, and no test noticed)."""
    services.compose("build", "worker")
    name = f"cli-{uuid4()}"
    output = services.compose(
        "run", "--rm", "--no-deps", "ingest", "backfill-status", "--source", "arxiv", "--collection", name
    )
    assert "error" not in output.lower()  # no windows yet: nothing to list
