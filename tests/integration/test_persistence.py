"""Migrations, documents and the job queue against a real PostgreSQL.

Uses its own Compose project and port and keeps the data in memory. Run with `make test-stack`.
"""

import asyncio
import os
import subprocess
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.jobs import LeaseLostError
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.engine.core.documents import Chunk, NewVersion, chunk_id
from rag_engine.engine.core.errors import (
    ConflictError,
    DependencyUnavailableError,
    InvalidInputError,
    NotFoundError,
    StorageNotConfiguredError,
)
from rag_engine.engine.core.jobs import JobState

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PORT = 25432
COMPOSE = (
    "docker",
    "compose",
    "--project-name=rag-engine-db-test",
    "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml",
)


@pytest.fixture(scope="module")
def connection(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    secrets = tmp_path_factory.mktemp("database") / "secrets"
    create(secrets)
    environment = os.environ | {
        "COMPOSE_SECRETS_DIR": str(secrets),
        "RAG_POSTGRES_PUBLISHED_PORT": str(PORT),
    }

    def compose(*arguments: str) -> None:
        subprocess.run(
            [*COMPOSE, *arguments], cwd=ROOT, env=environment, check=True, capture_output=True, timeout=600
        )

    options: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": PORT,
        "database": "rag",
        "user": "rag",
        "password": (secrets / "rag_database_password").read_text(),
    }
    try:
        compose("up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres")
        # Two at once: one waits for the other.
        asyncio.run(_both(migrate(**options), migrate(**options)))
        yield options
    finally:
        compose("down", "--timeout=20")


async def _both(*work: Awaitable[Any]) -> list[Any]:
    return list(await asyncio.gather(*work))


Scenario = Callable[[DocumentStore, JobQueue, Database], Awaitable[None]]


def run(options: dict[str, Any], scenario: Scenario) -> None:
    async def main() -> None:
        database = Database(**options, timeout=10)
        await database.open()
        try:
            await scenario(DocumentStore(database), JobQueue(database), database)
        finally:
            await database.close()

    asyncio.run(main())


def version(collection: UUID, name: str, digit: str) -> NewVersion:
    """Each call is a new reading of the source, later than the ones before."""
    return NewVersion(collection, "test", name, digit * 64, "parser-1", "chunker-1", datetime.now(UTC))


def test_a_new_version_replaces_the_old_one_atomically(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        first = await documents.register_version(version(collection, "paper", "a"))
        await documents.save_chunks(first.version_id, [Chunk(0, "old text", page_start=1, page_end=1)])
        assert await documents.activate(first.document_id, first.version_id)
        old = chunk_id(first.version_id, 0)

        second = await documents.register_version(version(collection, "paper", "b"))
        await documents.save_chunks(second.version_id, [Chunk(0, "new text")])
        new = chunk_id(second.version_id, 0)
        visible = await documents.active_chunks([old, new], [collection])
        assert [c.id for c in visible] == [old]  # prepared, not yet visible

        assert await documents.activate(second.document_id, second.version_id)
        visible = await documents.active_chunks([old, new], [collection])
        assert [c.chunk.content for c in visible] == ["new text"]
        assert await documents.active_chunks([new], [uuid4()]) == []  # another collection

        await documents.delete(second.document_id)
        assert await documents.active_chunks([new], [collection]) == []
        with pytest.raises(ConflictError):
            await documents.register_version(version(collection, "paper", "c"))

    run(connection, scenario)


def test_repeats_change_nothing_and_late_work_cannot_win(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        same = version(collection, "paper", "a")
        results = await _both(*(documents.register_version(same) for _ in range(8)))
        assert len({(r.document_id, r.version_id) for r in results}) == 1

        slow = results[0]
        fast = await documents.register_version(version(collection, "paper", "b"))
        for registered in (slow, fast):
            chunks = [Chunk(0, "text"), Chunk(1, "more")]
            await documents.save_chunks(registered.version_id, chunks)
            await documents.save_chunks(registered.version_id, chunks)
        assert await documents.activate(fast.document_id, fast.version_id)
        assert not await documents.activate(slow.document_id, slow.version_id)

    run(connection, scenario)


def test_a_failed_write_leaves_nothing_behind(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        registered = await documents.register_version(version(collection, "paper", "a"))
        with pytest.raises(InvalidInputError):
            await documents.save_chunks(registered.version_id, [])
        with pytest.raises(Exception, match="unique"):
            await documents.save_chunks(registered.version_id, [Chunk(0, "one"), Chunk(0, "two")])
        async with database.transaction() as open_connection:
            count = await open_connection.fetchval(
                "SELECT count(*) FROM chunks WHERE version_id = $1", registered.version_id
            )
        assert count == 0
        with pytest.raises(ConflictError):
            await documents.activate(registered.document_id, registered.version_id)

    run(connection, scenario)


def test_each_job_is_claimed_by_one_worker(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        kind = f"k-{uuid4()}"
        for number in range(20):
            await jobs.enqueue(kind, f"{kind}:{number}", {"number": number})
        claimed = await _both(*(jobs.claim([kind], 60) for _ in range(30)))
        numbers = [job.payload["number"] for job in claimed if job]
        assert sorted(numbers) == list(range(20))

    run(connection, scenario)


def test_a_worker_takes_only_the_jobs_that_match_its_source_and_collection(
    connection: dict[str, Any],
) -> None:
    """Two sources share one job kind. Without a match the PMC worker took arXiv jobs and rejected
    them for good (found in live acceptance: 1,622 jobs dead in a minute)."""

    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        kind = f"k-{uuid4()}"
        await jobs.enqueue(kind, f"{kind}:a", {"source": "arxiv", "collection_id": "c1", "n": 1})
        await jobs.enqueue(kind, f"{kind}:p", {"source": "pmc", "collection_id": "c1", "n": 2})
        await jobs.enqueue(kind, f"{kind}:q", {"source": "pmc", "collection_id": "c2", "n": 3})
        mine = {"source": "pmc", "collection_id": "c1"}
        first = await jobs.claim([kind], 60, mine)
        assert first is not None
        assert first.payload["n"] == 2
        assert await jobs.claim([kind], 60, mine) is None  # the other two are not this worker's
        everything = await _both(*(jobs.claim([kind], 60) for _ in range(2)))
        assert sorted(job.payload["n"] for job in everything if job) == [1, 3]

    run(connection, scenario)


def test_dead_jobs_can_be_requeued_with_an_audit_record_and_one_more_attempt(
    connection: dict[str, Any],
) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        kind = f"k-{uuid4()}"
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        mine = {"source": "pmc", "collection_id": str(collection)}
        await jobs.enqueue(kind, f"{kind}:1", mine | {"n": 1}, max_attempts=1)
        await jobs.enqueue(kind, f"{kind}:2", mine | {"n": 2}, max_attempts=1)
        await jobs.enqueue(
            kind, f"{kind}:3", {"source": "arxiv", "collection_id": str(collection)}, max_attempts=1
        )
        for _ in range(3):
            job = await jobs.claim([kind], 60)
            assert job is not None
            error = (
                "invalid-input: wrong" if job.payload["source"] == "arxiv" else "dependency-unavailable: down"
            )
            assert await jobs.fail(job, error, retryable=job.payload["source"] == "pmc") is JobState.DEAD
        with pytest.raises(InvalidInputError):
            await jobs.requeue_dead([kind], mine, error_prefix="", actor="", reason="x")
        moved = await jobs.requeue_dead(
            [kind], mine, error_prefix="dependency-unavailable", actor="tester", reason="store was down"
        )
        assert moved == 2  # the arXiv job is another source's, and stays dead
        again = await jobs.claim([kind], 60, mine)
        assert again is not None
        assert again.attempts == 2  # one more than it had used
        await jobs.succeed(again)
        assert await jobs.requeue_dead([kind], mine, error_prefix="", actor="tester", reason="again") == 0
        async with database.transaction() as open_connection:
            audit = await open_connection.fetchrow(
                "SELECT actor, reason, subject FROM admin_audit WHERE action = 'jobs-requeued' "
                "AND collection_id = $1 ORDER BY id LIMIT 1",
                collection,
            )
        assert audit is not None
        assert (audit["actor"], audit["reason"]) == ("tester", "store was down")

    run(connection, scenario)


def test_an_older_revision_read_later_never_replaces_a_newer_one(connection: dict[str, Any]) -> None:
    """Found in live acceptance: PMC v1 of four articles was stored after their v2, and became the
    latest, because the latest was decided by when the source was read."""

    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"c-{uuid4()}")

        def revision(digit: str, number: str | None) -> NewVersion:
            return replace(version(collection, "paper", digit), source_revision=number)

        async def latest_revision() -> str | None:
            async with database.transaction() as connection:
                value: str | None = await connection.fetchval(
                    "SELECT v.source_revision FROM documents d JOIN document_versions v "
                    "ON v.id = d.latest_version_id WHERE d.collection_id = $1",
                    collection,
                )
            return value

        await documents.register_version(revision("b", "v2"))
        await documents.register_version(revision("a", "v1"))  # read later, but older
        assert await latest_revision() == "v2"
        await documents.register_version(revision("c", "v10"))  # numbers, not text: v10 is after v2
        assert await latest_revision() == "v10"
        await documents.register_version(revision("d", "v9"))
        assert await latest_revision() == "v10"
        await documents.register_version(revision("e", None))  # nothing to compare: the later reading wins
        assert await latest_revision() is None

        # Repair: v1 was read last and holds `latest`; v2, read earlier, is registered again and wins.
        other = await documents.ensure_collection(f"c-{uuid4()}")
        late = replace(version(other, "paper", "1"), source_revision="v1")
        early = replace(version(other, "paper", "2"), source_revision="v2")
        early = replace(early, observed_at=late.observed_at.replace(year=late.observed_at.year - 1))
        await documents.register_version(late)
        await documents.register_version(early)
        async with database.transaction() as connection:
            repaired = await connection.fetchval(
                "SELECT v.source_revision FROM documents d JOIN document_versions v "
                "ON v.id = d.latest_version_id WHERE d.collection_id = $1",
                other,
            )
        assert repaired == "v2"

    run(connection, scenario)


def test_idempotency_keys(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        key = f"key-{uuid4()}"
        results = await _both(*(jobs.enqueue("ingest", key, {"id": 1}) for _ in range(8)))
        assert len({job_id for job_id, _ in results}) == 1
        assert sum(created for _, created in results) == 1
        with pytest.raises(ConflictError):
            await jobs.enqueue("ingest", key, {"id": 2})

    run(connection, scenario)


def test_an_expired_lease_moves_on_and_the_old_owner_is_refused(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        kind = f"k-{uuid4()}"
        await jobs.enqueue(kind, kind, {}, max_attempts=2)
        crashed = await jobs.claim([kind], 0.2)
        assert crashed is not None
        assert await jobs.claim([kind], 60) is None
        await asyncio.sleep(0.4)
        successor = await jobs.claim([kind], 0.2)
        assert successor is not None
        assert successor.attempts == 2
        with pytest.raises(LeaseLostError):
            await jobs.succeed(crashed)
        await asyncio.sleep(0.4)
        assert await jobs.claim([kind], 60) is None  # no attempts left
        with pytest.raises(LeaseLostError):
            await jobs.renew(successor, 60)
        async with database.transaction() as open_connection:
            state = await open_connection.fetchval("SELECT state FROM jobs WHERE id = $1", successor.id)
        assert state == JobState.DEAD

    run(connection, scenario)


def test_failures_retry_after_a_delay_then_stop(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        kind = f"k-{uuid4()}"
        await jobs.enqueue(kind, kind, {}, max_attempts=3)
        job = await jobs.claim([kind], 60)
        assert job is not None
        assert await jobs.fail(job, "timeout", retryable=True, delay_seconds=0.3) == JobState.QUEUED
        assert await jobs.claim([kind], 60) is None
        await asyncio.sleep(0.5)
        job = await jobs.claim([kind], 60)
        assert job is not None
        assert await jobs.fail(job, "malformed", retryable=False) == JobState.DEAD

    run(connection, scenario)


def test_the_schema_can_be_removed_and_applied_again(connection: dict[str, Any]) -> None:
    asyncio.run(migrate(**connection, revision="base"))
    asyncio.run(migrate(**connection))


def test_pool_exhaustion_fails_in_bounded_time_and_recovers(connection: dict[str, Any]) -> None:
    async def main() -> None:
        database = Database(**connection, timeout=1)
        await database.open()
        release = asyncio.Event()

        async def hold() -> None:
            async with database.transaction():
                await release.wait()

        holders = [asyncio.create_task(hold()) for _ in range(5)]  # the whole pool
        await asyncio.sleep(0.5)
        try:
            with pytest.raises(DependencyUnavailableError):
                async with database.transaction():
                    pass
        finally:
            release.set()
            await asyncio.gather(*holders)
        await database.check()
        await database.close()

    asyncio.run(main())


@pytest.mark.parametrize("interrupt", ["cancel", "terminate"])
def test_an_interrupted_transaction_writes_nothing(connection: dict[str, Any], interrupt: str) -> None:
    """A cancelled request, and a server connection that is killed under it."""

    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        name = f"interrupted-{uuid4()}"
        inserted: asyncio.Future[int] = asyncio.get_running_loop().create_future()

        async def write() -> None:
            async with database.transaction() as open_connection:
                await open_connection.execute("INSERT INTO collections (name) VALUES ($1)", name)
                inserted.set_result(await open_connection.fetchval("SELECT pg_backend_pid()"))
                await open_connection.execute("SELECT pg_sleep(5)")

        task = asyncio.create_task(write())
        backend = await inserted
        await asyncio.sleep(0.2)
        if interrupt == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            async with database.transaction() as other:
                await other.execute("SELECT pg_terminate_backend($1)", backend)
            with pytest.raises(DependencyUnavailableError):
                await task
        async with database.transaction() as other:
            assert await other.fetchval("SELECT count(*) FROM collections WHERE name = $1", name) == 0

    run(connection, scenario)


def test_a_failed_migration_leaves_no_partial_schema(connection: dict[str, Any]) -> None:
    async def tables(database: Database) -> set[str]:
        async with database.transaction() as open_connection:
            rows = await open_connection.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        return {row["tablename"] for row in rows}

    async def main() -> None:
        await migrate(**connection, revision="base")
        database = Database(**connection, timeout=10)
        await database.open()
        try:
            async with database.transaction() as open_connection:
                await open_connection.execute("CREATE TABLE jobs (blocker int)")  # the last table fails
            with pytest.raises(Exception, match="already exists"):
                await migrate(**connection)
            assert not {"collections", "documents", "chunks"} & await tables(database)
            async with database.transaction() as open_connection:
                await open_connection.execute("DROP TABLE jobs")
            await migrate(**connection)
            assert {"collections", "documents", "document_versions", "chunks", "jobs"} <= await tables(
                database
            )
        finally:
            await database.close()

    asyncio.run(main())


def test_a_delayed_retry_for_old_content_does_not_replace_new_content(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        old = version(collection, "paper", "a")
        new = version(collection, "paper", "b")
        for reading in (old, new):
            registered = await documents.register_version(reading)
            await documents.save_chunks(registered.version_id, [Chunk(0, reading.content_hash)])
            assert await documents.activate(registered.document_id, registered.version_id)
        retried = await documents.register_version(old)  # the first job runs again, late
        assert not await documents.activate(retried.document_id, retried.version_id)

    run(connection, scenario)


def test_a_collection_has_no_storage_access_until_assigned_a_trust_group(
    connection: dict[str, Any],
) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"groups-{uuid4()}")
        with pytest.raises(StorageNotConfiguredError):
            await documents.trust_group(collection)
        with pytest.raises(NotFoundError):
            await documents.trust_group(uuid4())
        with pytest.raises(InvalidInputError):
            await documents.assign_trust_group(collection, "../other", "tester")

        # Two operators at once: one wins, the other is told.
        outcomes = await asyncio.gather(
            documents.assign_trust_group(collection, "red", "tester"),
            documents.assign_trust_group(collection, "blue", "tester"),
            return_exceptions=True,
        )
        assert sorted(type(o).__name__ for o in outcomes) == ["ConflictError", "NoneType"]
        group = await documents.trust_group(collection)
        await documents.assign_trust_group(collection, group, "tester")

        async with database.transaction() as open_connection:
            rows = await open_connection.fetch(
                "SELECT trust_group, actor FROM storage_audit WHERE collection_id = $1", collection
            )
        assert [(row["trust_group"], row["actor"]) for row in rows] == [(group, "tester")]

    run(connection, scenario)
