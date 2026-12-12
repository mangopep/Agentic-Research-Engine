"""The atomic discovery commit against a real PostgreSQL: jobs and checkpoint move together.

Its own Compose project and port, with the data in memory. Run with `make test-stack`.
"""

import asyncio
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.ingestion import IngestionStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.engine.core.errors import ConflictError
from rag_engine.engine.core.ingestion import INGEST_KIND, IngestJob
from rag_engine.engine.core.sources import Checkpoint

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PORT = 25438
COMPOSE = (
    "docker",
    "compose",
    "--project-name=rag-engine-ingestion-test",
    "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml",
)


@pytest.fixture(scope="module")
def options(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    secrets = tmp_path_factory.mktemp("ingestion") / "secrets"
    create(secrets)
    environment = os.environ | {"COMPOSE_SECRETS_DIR": str(secrets), "RAG_POSTGRES_PUBLISHED_PORT": str(PORT)}

    def compose(*arguments: str) -> None:
        subprocess.run(
            [*COMPOSE, *arguments], cwd=ROOT, env=environment, check=True, capture_output=True, timeout=600
        )

    values: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": PORT,
        "database": "rag",
        "user": "rag",
        "password": (secrets / "rag_database_password").read_text(),
    }
    try:
        compose("up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres")
        asyncio.run(migrate(**values))
        yield values
    finally:
        compose("down", "--timeout=20")


def job(collection: UUID, number: int, revision: str = "v1") -> IngestJob:
    return IngestJob(
        "arxiv", collection, f"2412.{number:05d}", revision, "T", "application/pdf", None, None, {"n": number}
    )


def checkpoint(value: str) -> Checkpoint:
    return Checkpoint("arxiv", value)


def with_services(options: dict[str, Any], work):  # type: ignore[no-untyped-def]
    async def go() -> Any:
        database = Database(**options, timeout=10)
        await database.open()
        try:
            collection = await DocumentStore(database).ensure_collection(f"c-{uuid4()}")
            return await work(IngestionStore(database), database, collection)
        finally:
            await database.close()

    return asyncio.run(go())


async def job_count(database: Database, collection: UUID) -> int:
    async with database.transaction() as connection:
        return int(
            await connection.fetchval(
                "SELECT count(*) FROM jobs WHERE kind = $1 AND payload->>'collection_id' = $2",
                INGEST_KIND,
                str(collection),
            )
        )


def test_a_first_commit_creates_the_jobs_and_the_checkpoint_together(options: dict[str, Any]) -> None:
    async def work(store: IngestionStore, database: Database, collection: UUID) -> None:
        assert await store.checkpoint("arxiv", collection) is None
        done = await store.commit_discovery(
            "arxiv", collection, None, checkpoint("one"), [job(collection, n) for n in range(5)]
        )
        assert (done.created, done.existing, done.advanced) == (5, 0, True)
        assert await store.checkpoint("arxiv", collection) == checkpoint("one")
        assert await job_count(database, collection) == 5

    with_services(options, work)


def test_repeating_a_commit_after_a_crash_creates_nothing_new(options: dict[str, Any]) -> None:
    async def work(store: IngestionStore, database: Database, collection: UUID) -> None:
        jobs = [job(collection, n) for n in range(4)]
        await store.commit_discovery("arxiv", collection, None, checkpoint("one"), jobs)
        # The process died before it learned the commit succeeded, and discovers again from the
        # checkpoint it stored; the overlap repeats two of the revisions.
        again = await store.commit_discovery(
            "arxiv", collection, checkpoint("one"), checkpoint("two"), [*jobs[2:], job(collection, 9)]
        )
        assert (again.created, again.existing, again.advanced) == (1, 2, True)
        assert await job_count(database, collection) == 5

    with_services(options, work)


def test_a_stale_checkpoint_is_refused_and_nothing_is_written(options: dict[str, Any]) -> None:
    async def work(store: IngestionStore, database: Database, collection: UUID) -> None:
        await store.commit_discovery("arxiv", collection, None, checkpoint("one"), [job(collection, 1)])
        with pytest.raises(ConflictError):
            await store.commit_discovery("arxiv", collection, None, checkpoint("x"), [job(collection, 2)])
        with pytest.raises(ConflictError):
            await store.commit_discovery(
                "arxiv", collection, checkpoint("wrong"), checkpoint("x"), [job(collection, 3)]
            )
        assert await store.checkpoint("arxiv", collection) == checkpoint("one")
        assert await job_count(database, collection) == 1

    with_services(options, work)


def test_two_discoveries_from_the_same_checkpoint_cannot_both_win(options: dict[str, Any]) -> None:
    async def work(store: IngestionStore, database: Database, collection: UUID) -> None:
        shared = [job(collection, n) for n in range(6)]
        results = await asyncio.gather(
            *(
                store.commit_discovery("arxiv", collection, None, checkpoint(f"run-{i}"), shared)
                for i in range(6)
            ),
            return_exceptions=True,
        )
        winners = [r for r in results if not isinstance(r, BaseException)]
        assert len(winners) == 1
        assert all(isinstance(r, ConflictError) for r in results if isinstance(r, BaseException))
        assert await job_count(database, collection) == 6  # one set of jobs, whoever won
        assert (await store.checkpoint("arxiv", collection)).value.startswith("run-")  # type: ignore[union-attr]

    with_services(options, work)


def test_a_failure_part_way_rolls_back_the_jobs_and_leaves_the_checkpoint(options: dict[str, Any]) -> None:
    async def work(store: IngestionStore, database: Database, collection: UUID) -> None:
        await store.commit_discovery("arxiv", collection, None, checkpoint("one"), [job(collection, 1)])
        clash = IngestJob(
            "arxiv", collection, "2412.00001", "v1", "A DIFFERENT TITLE", "application/pdf", None, None, {}
        )
        with pytest.raises(ConflictError):  # the same key with a different payload is refused
            await store.commit_discovery(
                "arxiv", collection, checkpoint("one"), checkpoint("two"), [job(collection, 7), clash]
            )
        assert await store.checkpoint("arxiv", collection) == checkpoint("one")
        assert await job_count(database, collection) == 1  # job 7 was rolled back with the rest

    with_services(options, work)


def test_the_jobs_are_claimable_with_their_payload_intact(options: dict[str, Any]) -> None:
    async def work(store: IngestionStore, database: Database, collection: UUID) -> None:
        sent = job(collection, 1)
        await store.commit_discovery("arxiv", collection, None, checkpoint("one"), [sent])
        claimed = await JobQueue(database).claim([INGEST_KIND], 60)
        while claimed is not None and claimed.payload.get("collection_id") != str(collection):
            claimed = await JobQueue(database).claim([INGEST_KIND], 60)
        assert claimed is not None
        assert IngestJob.from_payload(claimed.payload) == sent

    with_services(options, work)


# --- failures of scheduled tasks and the operational snapshot ---------------------------------------


def test_a_failure_reported_twice_is_one_failure_and_a_new_try_is_another(options: dict[str, Any]) -> None:
    from rag_engine.adapters.postgres.operations import OperationsStore

    async def go() -> None:
        database = Database(**options, timeout=10)
        await database.open()
        try:
            store, dag = OperationsStore(database), f"d-{uuid4()}"
            assert await store.record_failure(dag, "work", "run-1", 1, "failed", "c.1") is True
            assert await store.record_failure(dag, "work", "run-1", 1, "failed", "c.1") is False  # a repeat
            assert await store.record_failure(dag, "work", "run-1", 2, "failed", "c.1") is True  # a retry
            assert (await store.snapshot()).open_failures >= 2
            assert await store.resolve_failures(dag, "work") == 2  # a later success ends both
            assert await store.resolve_failures(dag, "work") == 0  # and repeating it changes nothing
        finally:
            await database.close()

    asyncio.run(go())


def test_the_snapshot_counts_queue_state_and_how_old_the_oldest_due_job_is(options: dict[str, Any]) -> None:
    from rag_engine.adapters.postgres.operations import OperationsStore

    async def work(store: IngestionStore, database: Database, collection: UUID) -> None:
        await store.commit_discovery(
            "arxiv", collection, None, checkpoint("one"), [job(collection, n) for n in range(3)]
        )
        async with database.transaction() as connection:
            await connection.execute(
                "UPDATE jobs SET run_after = now() - interval '2 hours' WHERE payload->>'collection_id' = $1",
                str(collection),
            )
        snapshot = await OperationsStore(database).snapshot()
        assert snapshot.jobs["queued"] >= 3
        assert snapshot.oldest_queued_seconds >= 7000  # about two hours
        assert 0 <= snapshot.checkpoint_ages["arxiv"] < 60

    with_services(options, work)
