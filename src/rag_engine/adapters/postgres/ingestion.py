"""Discovery results in PostgreSQL: jobs and the checkpoint, committed together."""

from collections.abc import Sequence
from uuid import UUID

from rag_engine.adapters.postgres.database import Database
from rag_engine.adapters.postgres.jobs import JobQueue
from rag_engine.engine.core.errors import ConflictError
from rag_engine.engine.core.ingestion import DEFAULT_ATTEMPTS, INGEST_KIND, Committed, IngestJob
from rag_engine.engine.core.sources import Checkpoint


class IngestionStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def checkpoint(self, source: str, collection_id: UUID) -> Checkpoint | None:
        async with self._database.transaction() as connection:
            value = await connection.fetchval(
                "SELECT value FROM source_checkpoints WHERE source = $1 AND collection_id = $2",
                source,
                collection_id,
            )
        return Checkpoint(source, value) if value else None  # '' marks a row made to be locked

    async def commit_discovery(
        self,
        source: str,
        collection_id: UUID,
        previous: Checkpoint | None,
        new: Checkpoint | None,
        jobs: Sequence[IngestJob],
    ) -> Committed:
        async with self._database.transaction() as connection:
            # Lock the row (making it first if need be) so that concurrent discoveries line up.
            await connection.execute(
                "INSERT INTO source_checkpoints (source, collection_id, value, generation) "
                "SELECT $1, $2, '', 0 WHERE $3::boolean "
                "ON CONFLICT (source, collection_id) DO NOTHING",
                source,
                collection_id,
                previous is None,  # a first discovery makes the row it will lock
            )
            row = await connection.fetchrow(
                "SELECT value FROM source_checkpoints WHERE source = $1 AND collection_id = $2 FOR UPDATE",
                source,
                collection_id,
            )
            stored = None if row is None or row["value"] == "" else row["value"]
            if stored != (previous.value if previous else None):
                raise ConflictError("another discovery moved the checkpoint first")
            created = 0
            # Always in the same order, whatever order the source listed them. Two discoveries that
            # found the same documents (the daily one lists newest first, a backfill oldest first) would
            # otherwise wait on each other's unique keys, one holding A and wanting B, the other the
            # reverse, and PostgreSQL would end one of them as a deadlock.
            for job in sorted(jobs, key=lambda j: j.idempotency_key):
                _, was_created = await JobQueue.enqueue_in(
                    connection, INGEST_KIND, job.idempotency_key, job.to_payload(), DEFAULT_ATTEMPTS
                )
                created += was_created
            advanced = new is not None and (previous is None or new.value != previous.value)
            if new is not None:
                await connection.execute(
                    "INSERT INTO source_checkpoints (source, collection_id, value, generation) "
                    "VALUES ($1, $2, $3, 1) ON CONFLICT (source, collection_id) DO UPDATE "
                    "SET value = EXCLUDED.value, generation = source_checkpoints.generation + 1, "
                    "updated_at = now()",
                    source,
                    collection_id,
                    new.value,
                )
        return Committed(created, len(jobs) - created, advanced)
