"""Documents, versions and chunks.

A new version is prepared beside the active one and switched in by a single transaction, so
readers see the old version or the new one, never a mixture.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.documents import (
    Chunk,
    NewVersion,
    RegisteredVersion,
    StoredChunk,
    chunk_id,
)
from rag_engine.engine.core.errors import ConflictError, InvalidInputError, NotFoundError

# The no-op update locks the row, which serialises concurrent registrations of one document.
_UPSERT_DOCUMENT = """
INSERT INTO documents (collection_id, source, external_id)
VALUES ($1, $2, $3)
ON CONFLICT (collection_id, source, external_id) DO UPDATE SET updated_at = now()
RETURNING id, deleted_at
"""

_UPSERT_VERSION = """
INSERT INTO document_versions
    (document_id, content_hash, parser_version, chunker_version, title, object_key)
VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (document_id, content_hash, parser_version, chunker_version)
    DO UPDATE SET title = EXCLUDED.title
RETURNING id, status
"""

_SET_LATEST = """
UPDATE documents SET latest_version_id = $2, latest_observed_at = $3
WHERE id = $1 AND (latest_observed_at IS NULL OR latest_observed_at <= $3)
"""

# Start from the requested chunks and follow primary keys. Joining on the active version directly
# let stale statistics after a bulk load choose a plan that was a hundred times slower.
_ACTIVE_CHUNKS = """
WITH wanted AS MATERIALIZED (
    SELECT id, version_id, ordinal, content, section, page_start, page_end
    FROM chunks WHERE id = ANY($1::text[])
)
SELECT w.id, d.id AS document_id, w.version_id, w.ordinal, w.content, w.section,
       w.page_start, w.page_end
FROM wanted w
JOIN document_versions v ON v.id = w.version_id
JOIN documents d ON d.id = v.document_id AND d.active_version_id = v.id
WHERE d.deleted_at IS NULL AND d.collection_id = ANY($2::uuid[])
"""


class DocumentStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def ensure_collection(self, name: str) -> UUID:
        async with self._database.transaction() as connection:
            collection_id: UUID = await connection.fetchval(
                "INSERT INTO collections (name) VALUES ($1) "
                "ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id",
                name,
            )
        return collection_id

    async def collection_ids(self) -> list[UUID]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch("SELECT id FROM collections ORDER BY created_at")
        return [row["id"] for row in rows]

    async def register_version(self, version: NewVersion) -> RegisteredVersion:
        """Record a version. It becomes the latest unless a later reading is already recorded.

        Safe to repeat.
        """
        if version.observed_at.tzinfo is None:
            raise InvalidInputError("observed_at needs a time zone")
        async with self._database.transaction() as connection:
            document = await connection.fetchrow(
                _UPSERT_DOCUMENT, version.collection_id, version.source, version.external_id
            )
            if document["deleted_at"] is not None:
                raise ConflictError("the document was deleted")
            row = await connection.fetchrow(
                _UPSERT_VERSION,
                document["id"],
                version.content_hash,
                version.parser_version,
                version.chunker_version,
                version.title,
                version.object_key,
            )
            await connection.execute(_SET_LATEST, document["id"], row["id"], version.observed_at)
        return RegisteredVersion(document["id"], row["id"], row["status"] == "ready")

    async def save_chunks(self, version_id: UUID, chunks: Sequence[Chunk]) -> None:
        """Replace the chunks of an unfinished version and mark it ready, all or nothing.

        A ready version never changes, so repeating a finished call does nothing.
        """
        if not chunks:
            raise InvalidInputError("a version must have at least one chunk")
        async with self._database.transaction() as connection:
            status = await self._lock_version(connection, version_id)
            if status == "ready":
                return
            await connection.execute("DELETE FROM chunks WHERE version_id = $1", version_id)
            await connection.executemany(
                "INSERT INTO chunks (id, version_id, ordinal, content, section, page_start, page_end) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                [
                    (
                        chunk_id(version_id, c.ordinal),
                        version_id,
                        c.ordinal,
                        c.content,
                        c.section,
                        c.page_start,
                        c.page_end,
                    )
                    for c in chunks
                ],
            )
            await connection.execute(
                "UPDATE document_versions SET status = 'ready', failure = NULL WHERE id = $1", version_id
            )

    async def mark_failed(self, version_id: UUID, reason: str) -> None:
        """The previously active version stays in use."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE document_versions SET status = 'failed', failure = $2 "
                "WHERE id = $1 AND status <> 'ready'",
                version_id,
                reason[:1000],
            )

    async def activate(self, document_id: UUID, version_id: UUID) -> bool:
        """Make a ready version visible. False if a newer one has been registered meanwhile."""
        async with self._database.transaction() as connection:
            document = await connection.fetchrow(
                "SELECT latest_version_id, deleted_at FROM documents WHERE id = $1 FOR UPDATE",
                document_id,
            )
            if document is None or document["deleted_at"] is not None:
                raise NotFoundError("document not found")
            if document["latest_version_id"] != version_id:
                return False
            if await self._lock_version(connection, version_id) != "ready":
                raise ConflictError("the version is not ready")
            await connection.execute(
                "UPDATE documents SET active_version_id = $2, updated_at = now() WHERE id = $1",
                document_id,
                version_id,
            )
        return True

    async def delete(self, document_id: UUID) -> None:
        """Hide the document at once. Its rows remain until the index and files are purged."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE documents SET deleted_at = now(), updated_at = now() "
                "WHERE id = $1 AND deleted_at IS NULL",
                document_id,
            )

    async def referenced_object_keys(self, collection_id: UUID) -> set[str]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT v.object_key FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1 AND d.deleted_at IS NULL AND v.object_key IS NOT NULL",
                collection_id,
            )
        return {row["object_key"] for row in rows}

    @asynccontextmanager
    async def collection_lock(self, collection_id: UUID, *, exclusive: bool) -> AsyncIterator[None]:
        """An advisory lock held by an open transaction, so it is released if the process dies.

        It occupies one of the connections reserved for locks while held.
        """
        function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
        async with self._database.lock_transaction() as connection:
            await connection.execute(
                f"SELECT {function}(hashtextextended($1, 0))",  # one of two constants
                str(collection_id),
            )
            yield

    async def active_chunks(self, ids: Sequence[str], collection_ids: Sequence[UUID]) -> list[StoredChunk]:
        """The requested chunks that are current and in an allowed collection, in the order asked.

        Search results are checked here before use, so a stale index cannot leak removed content.
        """
        async with self._database.transaction() as connection:
            rows = await connection.fetch(_ACTIVE_CHUNKS, list(ids), list(collection_ids))
        found = {
            row["id"]: StoredChunk(
                row["id"],
                row["document_id"],
                row["version_id"],
                Chunk(row["ordinal"], row["content"], row["section"], row["page_start"], row["page_end"]),
            )
            for row in rows
        }
        return [found[i] for i in ids if i in found]

    @staticmethod
    async def _lock_version(connection: Any, version_id: UUID) -> str:
        status: str | None = await connection.fetchval(
            "SELECT status FROM document_versions WHERE id = $1 FOR UPDATE", version_id
        )
        if status is None:
            raise NotFoundError("version not found")
        return status
