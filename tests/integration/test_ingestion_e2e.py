"""Ingestion end to end on real services, with rights enforced.

Real PostgreSQL (documents, durable jobs, checkpoints, rights) and real SeaweedFS (content stored
under the collection's trust group, with scoped credentials). The only stand-in is the PMC bucket,
a controlled in-memory copy shaped like the real one, so the documents and their licences are known.
`scripts/live_ingest.py` runs the same pipeline against the real PMC dataset.

Run with `make test-stack`. It shares the storage tests' services and fixtures.
"""

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from pmc_support import JATS, Article, FakeS3, later
from test_storage import BUCKET, FlakyStores, Services, run
from test_storage import services as services

from rag_engine.adapters.pmc.source import PmcConfig, PmcSource
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.ingestion import IngestionStore
from rag_engine.adapters.postgres.metadata import MetadataStore
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.documents import Chunk
from rag_engine.engine.core.ingestion import INGEST_KIND
from rag_engine.engine.core.rights import Action, RightsPolicy, Use
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.ingestion import DiscoveryRunner, IngestionHandler, process_one
from rag_engine.engine.services.rights import ContentRights
from rag_engine.engine.services.rights_sink import DocumentDeletionSink
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack


class Pipeline:
    """Everything a worker needs, wired as the application wires it."""

    def __init__(
        self, services_: Services, s3: FakeS3, *, flaky: bool = False, max_age: timedelta | None = None
    ) -> None:
        self.services = services_
        self.s3 = s3
        self.database = Database(**services_.database(), timeout=10)
        self.documents = DocumentStore(self.database)
        self.stores: Any = (FlakyStores if flaky else GroupStores)(services_.settings(), self.documents)
        self.source = PmcSource(PmcConfig(page_size=4, overlap=timedelta(0)), client=s3)
        self.registry = RightsStore(self.database)
        self.sink = DocumentDeletionSink(self.documents, self.stores)
        self.rights = ContentRights(
            RightsPolicy(), self.registry, self.sink, max_age=max_age or timedelta(days=1)
        )
        self.handler = IngestionHandler(
            self.source, self.rights, DocumentVault(self.stores, self.documents), MetadataStore(self.database)
        )
        self.queue = JobQueue(self.database)
        self.ingestion = IngestionStore(self.database)
        self.admin = services_.admin()
        self.collection: UUID = uuid4()

    async def start(self) -> None:
        await self.database.open()
        self.collection = await self.documents.ensure_collection(f"e2e-{uuid4()}")
        await self.documents.assign_trust_group(self.collection, "red", "e2e")

    async def stop(self) -> None:
        await self.stores.close()
        await self.source.close()
        await self.admin.close()
        await self.database.close()

    async def discover(self) -> Any:
        return await DiscoveryRunner(self.source, self.ingestion, self.collection).run()

    async def drain(self) -> list[str]:
        """Process every due job of this collection."""
        outcomes: list[str] = []
        while (outcome := await process_one(self.queue, self.handler, [INGEST_KIND], 60)) is not None:
            outcomes.append(outcome)
        return outcomes

    async def rows(self, sql: str, *args: Any) -> list[Any]:
        async with self.database.transaction() as connection:
            return list(await connection.fetch(sql, *args))

    async def versions(self) -> dict[str, Any]:
        found = await self.rows(
            "SELECT d.external_id, v.source_revision, v.object_key, v.status, v.content_hash "
            "FROM document_versions v JOIN documents d ON d.id = v.document_id WHERE d.collection_id = $1",
            self.collection,
        )
        return {f"{r['external_id']}.{r['source_revision']}": r for r in found}

    async def stored(self, key: str) -> bytes | None:
        store = await self.stores.for_collection(self.collection, StoreRole.READ_ONLY)
        ref = ObjectRef(self.collection, key.rsplit("/", 1)[1])
        try:
            return b"".join([piece async for piece in store.get(ref)])
        except Exception:
            return None


@asynccontextmanager
async def pipeline(services_: Services, s3: FakeS3, **options: Any) -> AsyncIterator[Pipeline]:
    p = Pipeline(services_, s3, **options)
    await p.start()
    try:
        yield p
    finally:
        await p.stop()


_BASES = iter(range(2_000_000, 9_000_000, 100))


def fresh() -> int:
    """Rights are kept per document across collections, so each test uses article numbers of its own."""
    return next(_BASES)


def corpus(b: int) -> FakeS3:
    return FakeS3(
        [
            Article(b + 1, license_code="CC BY", modified=later(1), xml=JATS + b"<!-- one -->"),
            Article(b + 2, license_code="CC0", modified=later(2), xml=JATS + b"<!-- two -->"),
            Article(b + 3, license_code="CC BY-ND", modified=later(3)),  # may be kept, not mined
            Article(b + 4, license_code=None, modified=later(4)),  # no licence stated
            Article(b + 5, retracted=True, modified=later(5)),  # retracted
            Article(b + 6, license_code="TDM", manuscript=True, modified=later(6)),  # mining only
            Article(b + 7, 1, license_code="CC BY-NC", modified=later(7), xml=JATS + b"<!-- nc -->"),
        ]
    )


def go(services_: Services, s3: FakeS3, scenario: Callable[[Pipeline], Any], **options: Any) -> None:
    async def main() -> None:
        async with pipeline(services_, s3, **options) as p:
            await scenario(p)

    run(main())


def test_authorised_documents_are_stored_and_the_rest_keep_only_what_is_permitted(services: Services) -> None:
    async def scenario(p: Pipeline) -> None:
        outcome = await p.discover()
        assert outcome.created == 7
        assert sorted(await p.drain()) == ["metadata-only"] * 4 + ["stored"] * 3

        versions = await p.versions()
        assert sorted(versions) == [
            f"PMC{b + 1}.v1",
            f"PMC{b + 2}.v1",
            f"PMC{b + 7}.v1",
        ]  # only what the rights allow
        for number, suffix in ((b + 1, b"<!-- one -->"), (b + 2, b"<!-- two -->"), (b + 7, b"<!-- nc -->")):
            row = versions[f"PMC{number}.v1"]
            body = await p.stored(row["object_key"])
            assert body == JATS + suffix  # the bytes are in SeaweedFS, under the group's prefix
            assert row["content_hash"] == hashlib.sha256(body).hexdigest()
            assert row["status"] == "pending"  # stored, not yet parsed: not "ready"

        listing = await asyncio.to_thread(
            p.admin._client.list_objects_v2,
            Bucket=BUCKET,
            Prefix=f"red/{p.collection}/",
        )
        assert listing["KeyCount"] == 3  # nothing else was written, in any group

        metadata = {r["external_id"]: r for r in await p.rows(
            "SELECT * FROM document_metadata WHERE collection_id = $1", p.collection
        )}  # fmt: skip
        # Metadata is kept for every document the rights allow, stored or not, so a withdrawal can remove it.
        assert sorted(metadata) == [f"PMC{b + n}" for n in range(1, 8)]
        assert all(r["notice"] and "PubMed Central" in r["notice"] for r in metadata.values())
        assert all(
            r["source_url"].startswith("https://pmc.ncbi.nlm.nih.gov/articles/") for r in metadata.values()
        )

        decisions = {
            r["external_id"]: r["status"]
            for r in await p.rows("SELECT external_id, status FROM document_rights WHERE source = 'pmc'")
            if r["external_id"] in {f"PMC{n}" for n in range(b + 1, b + 8)}
        }
        assert decisions[f"PMC{b + 4}"] == "missing"
        assert decisions[f"PMC{b + 5}"] == "known"  # retracted is not withdrawn: its rights are intact
        retracted = await p.registry.get("pmc", f"PMC{b + 5}", "v1")
        assert retracted is not None
        assert retracted.retracted
        assert retracted.warnings
        jobs = await p.rows(
            "SELECT state, count(*) AS n FROM jobs WHERE payload->>'collection_id' = $1 GROUP BY state",
            str(p.collection),
        )
        assert {r["state"]: r["n"] for r in jobs} == {"succeeded": 7}

    b = fresh()
    go(services, corpus(b), scenario)


def test_running_it_again_changes_nothing(services: Services) -> None:
    async def scenario(p: Pipeline) -> None:
        await p.discover()
        await p.drain()
        before = await p.versions()
        again = await p.discover()
        assert again.created == 0  # the overlap re-reads some, and every one already has its job
        assert await p.drain() == []
        assert await p.versions() == before

    b = fresh()
    go(services, corpus(b), scenario)


def test_a_licence_that_narrows_removes_what_is_no_longer_allowed_and_a_withdrawal_removes_everything(
    services: Services,
) -> None:
    b = fresh()
    s3 = corpus(b)

    async def scenario(p: Pipeline) -> None:
        await p.discover()
        await p.drain()
        versions = await p.versions()
        version_id = (
            await p.rows(
                "SELECT v.id FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1 AND d.external_id = $2",
                p.collection,
                f"PMC{b + 1}",
            )
        )[0]["id"]
        document_id = (
            await p.rows(
                "SELECT id FROM documents WHERE collection_id = $1 AND external_id = $2",
                p.collection,
                f"PMC{b + 1}",
            )
        )[0]["id"]
        await p.documents.save_chunks(version_id, [Chunk(0, "chunk text")])  # as if parsed
        assert await p.documents.activate(document_id, version_id)

        # PMC1001 becomes CC BY-NC-ND (keep, do not mine); PMC1002 is removed from the bucket.
        s3.articles[0].license_code = "CC BY-NC-ND"
        removed = s3.articles.pop(1)  # PMC does not announce a removal: the version just goes
        result = await p.rights.revalidate(p.source, older_than=timedelta(0), limit=10_000)
        assert (result.checked, result.failed) >= (2, 0)
        assert result.narrowed >= 1
        assert result.withdrawn >= 1

        assert (
            await p.rows("SELECT 1 FROM chunks WHERE version_id = $1", version_id) == []
        )  # mined text is gone
        assert (await p.rows("SELECT active_version_id FROM documents WHERE id = $1", document_id))[0][
            0
        ] is None
        after = await p.versions()
        assert after[f"PMC{b + 1}.v1"]["status"] == "pending"
        assert await p.stored(after[f"PMC{b + 1}.v1"]["object_key"]) is not None  # ND still allows keeping it
        assert after[f"PMC{b + 2}.v1"]["status"] == "withdrawn"
        assert after[f"PMC{b + 2}.v1"]["object_key"] is None
        assert (
            await p.stored(versions[f"PMC{b + 2}.v1"]["object_key"]) is None
        )  # the object is gone from SeaweedFS
        assert [
            x for x in await p.registry.pending(10_000) if x.external_id.startswith(f"PMC{b // 100}")
        ] == []  # applied and cleared
        later_vault = DocumentVault(p.stores, p.documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        assert (await later_vault.reconcile(p.collection)).missing == ()  # nothing recorded is missing

        # The same bytes stored again after the rights return are a new, unprocessed version.
        s3.articles.insert(1, removed)
        refreshed = await p.rights.revalidate(p.source, older_than=timedelta(0), limit=10_000)
        assert refreshed.failed == 0
        await p.discover()
        await p.drain()
        assert (await p.versions())[f"PMC{b + 2}.v1"]["status"] in {"pending", "withdrawn"}

    go(services, s3, scenario)


def test_a_failure_removing_content_leaves_the_work_pending_and_it_finishes_after_a_restart(
    services: Services,
) -> None:
    b = fresh()
    s3 = corpus(b)

    async def scenario(p: Pipeline) -> None:
        await p.discover()
        await p.drain()
        s3.articles.pop(1)
        p.stores.arm = ("red", StoreRole.MAINTENANCE, "delete", 0)  # the object store fails the deletion
        result = await p.rights.revalidate(p.source, older_than=timedelta(0), limit=10_000)
        assert result.failed >= 1  # counted, not hidden, and not fatal to the others
        waiting = [x for x in await p.registry.pending(10_000) if x.external_id == f"PMC{b + 2}"]
        assert waiting
        assert Action.DELETE_STORED_CONTENT in waiting[0].actions
        record = (await p.versions())[f"PMC{b + 2}.v1"]
        assert record["status"] == "withdrawn"  # hidden at once, whatever happens to the deletion
        assert record["object_key"] is not None  # but the object is remembered until it is really deleted
        assert await p.stored(record["object_key"]) is not None  # the failed deletion left it in storage

        p.stores.arm = None
        assert await p.rights.finish_pending() >= 1  # a new process finishes what was recorded
        assert [x for x in await p.registry.pending(10_000) if x.external_id == f"PMC{b + 2}"] == []
        after = (await p.versions())[f"PMC{b + 2}.v1"]
        assert after["object_key"] is None  # released only now
        assert await p.stored(record["object_key"]) is None  # and the content is really gone from SeaweedFS
        later_vault = DocumentVault(p.stores, p.documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        reconciled = await later_vault.reconcile(p.collection)
        assert reconciled.missing == ()

    go(services, s3, scenario, flaky=True)


def test_a_worker_that_dies_holding_a_job_loses_nothing_and_stores_nothing_twice(services: Services) -> None:
    async def scenario(p: Pipeline) -> None:
        await p.discover()
        claimed = await p.queue.claim([INGEST_KIND], 1)  # a worker takes a job and dies
        assert claimed is not None
        await asyncio.sleep(2)  # its lease expires
        outcomes = await p.drain()
        assert len(outcomes) == 7  # including the one the dead worker held
        assert len(await p.versions()) == 3
        assert len(await p.rows("SELECT 1 FROM documents WHERE collection_id = $1", p.collection)) == 3

    b = fresh()
    go(services, corpus(b), scenario)


def test_several_workers_at_once_process_every_job_exactly_once(services: Services) -> None:
    async def scenario(p: Pipeline) -> None:
        await p.discover()

        async def worker() -> list[str]:
            return await p.drain()

        results = await asyncio.gather(*(worker() for _ in range(4)))
        assert sum(len(r) for r in results) == 7
        assert sorted(o for r in results for o in r) == ["metadata-only"] * 4 + ["stored"] * 3
        assert len(await p.versions()) == 3

    b = fresh()
    go(services, corpus(b), scenario)


def test_storage_is_unavailable_means_the_job_is_retried_not_lost_and_not_recorded(
    services: Services,
) -> None:
    async def scenario(p: Pipeline) -> None:
        await p.discover()
        p.stores.arm = ("red", StoreRole.READ_WRITE, "put", 0)
        first = await p.drain()
        assert any(o.startswith("failed:dependency-unavailable") for o in first)
        assert len(await p.versions()) == 0  # nothing was recorded without its content
        p.stores.arm = None
        deadline = time.monotonic() + 120
        while len(await p.versions()) < 3 and time.monotonic() < deadline:
            await p.rows("UPDATE jobs SET run_after = now() WHERE state = 'queued'")  # skip the backoff
            await p.drain()
        assert len(await p.versions()) == 3

    b = fresh()
    go(services, corpus(b), scenario, flaky=True)


def test_a_retraction_keeps_the_stored_work_for_historical_access_but_removes_it_from_retrieval(
    services: Services,
) -> None:
    b = fresh()
    s3 = corpus(b)

    async def scenario(p: Pipeline) -> None:
        await p.discover()
        await p.drain()
        before = await p.versions()
        version_id = (
            await p.rows(
                "SELECT v.id FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1 AND d.external_id = $2",
                p.collection,
                f"PMC{b + 1}",
            )
        )[0]["id"]
        document_id = (
            await p.rows(
                "SELECT id FROM documents WHERE collection_id = $1 AND external_id = $2",
                p.collection,
                f"PMC{b + 1}",
            )
        )[0]["id"]
        await p.documents.save_chunks(version_id, [Chunk(0, "chunk text")])
        assert await p.documents.activate(document_id, version_id)

        s3.articles[0].retracted = True  # the publisher retracts it; the licence is unchanged
        await p.rights.revalidate(p.source, older_than=timedelta(0), limit=10_000)

        decision = await p.registry.get("pmc", f"PMC{b + 1}", "v1")
        assert decision is not None
        assert decision.retracted
        assert decision.status.value == "known"  # a retraction is not a withdrawal
        assert decision.warnings
        assert not decision.allows(Use.INDEX)
        assert decision.allows(Use.STORE)
        history = await p.registry.history("pmc", f"PMC{b + 1}", "v1")
        assert history[-1][0] == "retracted"
        after = await p.versions()
        assert after[f"PMC{b + 1}.v1"]["status"] != "withdrawn"
        assert await p.stored(before[f"PMC{b + 1}.v1"]["object_key"]) is not None  # kept: nothing was deleted
        assert (
            await p.rows("SELECT 1 FROM chunks WHERE version_id = $1", version_id) != []
        )  # and so is its text
        assert [x for x in await p.registry.pending(10_000) if x.external_id == f"PMC{b + 1}"] == []

    go(services, s3, scenario)
