"""Documents, versions and chunks.

A new version is prepared beside the active one and switched in by a single transaction, so
readers see the old version or the new one, never a mixture.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.documents import (
    Chunk,
    NewVersion,
    ReconciliationRun,
    RegisteredVersion,
    StoredChunk,
    chunk_id,
)
from rag_engine.engine.core.errors import (
    ConflictError,
    DependencyUnavailableError,
    InvalidInputError,
    NotFoundError,
    StorageNotConfiguredError,
    StorageQuotaError,
)
from rag_engine.engine.core.processing import ProcessedChunk, StaleVersion, VersionToProcess
from rag_engine.engine.core.storage import CollectionLock, StorageUsage, check_trust_group

# The no-op update locks the row, which serialises concurrent registrations of one document.
_UPSERT_DOCUMENT = """
INSERT INTO documents (collection_id, source, external_id)
VALUES ($1, $2, $3)
ON CONFLICT (collection_id, source, external_id) DO UPDATE SET updated_at = now()
RETURNING id, deleted_at
"""

_UPSERT_VERSION = """
INSERT INTO document_versions
    (document_id, content_hash, parser_version, chunker_version, title, object_key, source_revision,
     size_bytes)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
ON CONFLICT (document_id, content_hash, parser_version, chunker_version)
    DO UPDATE SET title = EXCLUDED.title,
        object_key = COALESCE(document_versions.object_key, EXCLUDED.object_key),
        source_revision = COALESCE(EXCLUDED.source_revision, document_versions.source_revision),
        size_bytes = GREATEST(document_versions.size_bytes, EXCLUDED.size_bytes),
        -- Stored again after its rights were withdrawn: it is a new, unprocessed version.
        status = CASE WHEN document_versions.status = 'withdrawn'
                      THEN 'pending' ELSE document_versions.status END
RETURNING id, status
"""

_USAGE = """
SELECT c.max_bytes,
       COALESCE((SELECT sum(size_bytes) FROM (
            SELECT DISTINCT ON (v.object_key) v.size_bytes
            FROM document_versions v JOIN documents d ON d.id = v.document_id
            WHERE d.collection_id = c.id AND d.deleted_at IS NULL
              AND v.object_key IS NOT NULL AND v.status <> 'withdrawn'
            ORDER BY v.object_key, v.size_bytes DESC) objects), 0) AS used
FROM collections c WHERE c.id = $1
"""

_SET_LATEST = """
UPDATE documents SET latest_version_id = $2, latest_observed_at = $3
WHERE id = $1 AND (latest_observed_at IS NULL OR latest_observed_at <= $3)
"""

_FORCE_LATEST = "UPDATE documents SET latest_version_id = $2, latest_observed_at = $3 WHERE id = $1"

# A source's own revision label, such as v2. Numbers are compared as numbers, so v10 is after v9.
_REVISION = re.compile(r"^v(\d+)$")


def revision_number(label: str | None) -> int | None:
    """The number in a label like `v2`, or None for a label that cannot be ordered."""
    match = _REVISION.match(label or "")
    return int(match.group(1)) if match else None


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


PRIORITY_POLL_SECONDS = 0.02
OBJECT_LOCK_WAIT = (
    "30s"  # a save of the same content, or a delete of it, is brief; this only bounds a stuck one
)


def _object_lock_name(collection_id: UUID, key: str) -> str:
    return f"object:{collection_id}:{key}"  # includes the collection: another collection never conflicts


class _Held:
    """The lock a transaction's connection holds, and the object locks taken on that connection."""

    def __init__(self, connection: Any, collection_id: UUID) -> None:
        self._connection = connection
        self._collection_id = collection_id

    async def __call__(self) -> None:
        # The lock lives exactly as long as this transaction's connection.
        try:
            await self._connection.fetchval("SELECT 1")
        except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
            raise DependencyUnavailableError("the storage lock was lost") from error

    async def lock_object(self, key: str) -> None:
        name = _object_lock_name(self._collection_id, key)
        try:
            await self._connection.execute(f"SET LOCAL lock_timeout = '{OBJECT_LOCK_WAIT}'")
            await self._connection.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", name)
            await self._connection.execute("SET LOCAL lock_timeout = 0")
        except asyncpg.LockNotAvailableError as error:
            raise ConflictError("the object is being saved or removed by another operation") from error
        except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
            raise DependencyUnavailableError("the object lock could not be taken") from error

    async def try_lock_objects(self, keys: Sequence[str]) -> set[str]:
        taken: set[str] = set()
        try:
            for key in keys:
                name = _object_lock_name(self._collection_id, key)
                if await self._connection.fetchval(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))", name
                ):
                    taken.add(key)
        except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
            raise DependencyUnavailableError("the object locks could not be taken") from error
        return taken


@dataclass(frozen=True)
class StoredVersion:
    collection_id: UUID
    document_id: UUID
    version_id: UUID
    object_key: str | None
    status: str


class DocumentStore:
    def __init__(self, database: Database, *, max_pause_seconds: float = 5.0) -> None:
        self._database = database
        # How long a save waits for a reconciliation that asked for the collection. It then goes
        # ahead whatever happens, so a reconciliation can delay saves but never stop them.
        self._max_pause = max_pause_seconds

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

    async def trust_group(self, collection_id: UUID) -> str:
        """The group whose storage the collection uses. There is no default."""
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT trust_group FROM collections WHERE id = $1", collection_id
            )
        if row is None:
            raise NotFoundError("collection not found")
        if row["trust_group"] is None:
            raise StorageNotConfiguredError("the collection has no trust group; an operator must assign one")
        group: str = row["trust_group"]
        return group

    async def assign_trust_group(self, collection_id: UUID, group: str, actor: str) -> None:
        """Give an unassigned collection its group, and record who did. Safe to repeat.

        Moving a collection to another group also means moving its objects, so it is refused here.
        """
        check_trust_group(group)
        if not actor.strip():
            raise InvalidInputError("say who is making the assignment")
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT trust_group FROM collections WHERE id = $1 FOR UPDATE", collection_id
            )
            if row is None:
                raise NotFoundError("collection not found")
            if row["trust_group"] == group:
                return
            if row["trust_group"] is not None:
                raise ConflictError("the collection already belongs to another trust group")
            await connection.execute(
                "UPDATE collections SET trust_group = $2 WHERE id = $1", collection_id, group
            )
            await connection.execute(
                "INSERT INTO storage_audit (action, collection_id, trust_group, actor) "
                "VALUES ('assign', $1, $2, $3)",
                collection_id,
                group,
                actor,
            )

    async def pending_cleanup_group(self, collection_id: UUID) -> str | None:
        async with self._database.transaction() as connection:
            group: str | None = await connection.fetchval(
                "SELECT previous_trust_group FROM collections WHERE id = $1", collection_id
            )
        return group

    async def switch_trust_group(self, collection_id: UUID, group: str, actor: str) -> None:
        """Move a collection whose objects have already been copied to `group`.

        The group it leaves is kept until its copy has been removed. Safe to repeat."""
        check_trust_group(group)
        if not actor.strip():
            raise InvalidInputError("say who is making the reassignment")
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT trust_group, previous_trust_group FROM collections WHERE id = $1 FOR UPDATE",
                collection_id,
            )
            if row is None:
                raise NotFoundError("collection not found")
            if row["trust_group"] == group:
                return
            if row["trust_group"] is None:
                raise StorageNotConfiguredError("assign a trust group before reassigning")
            if row["previous_trust_group"] is not None:
                raise ConflictError("the previous reassignment has not been cleaned up")
            await connection.execute(
                "UPDATE collections SET trust_group = $2, previous_trust_group = $3 WHERE id = $1",
                collection_id,
                group,
                row["trust_group"],
            )
            await connection.execute(
                "INSERT INTO storage_audit (action, collection_id, trust_group, previous_trust_group, actor) "
                "VALUES ('reassign', $1, $2, $3, $4)",
                collection_id,
                group,
                row["trust_group"],
                actor,
            )

    async def finish_cleanup(self, collection_id: UUID, actor: str) -> None:
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "UPDATE collections SET previous_trust_group = NULL WHERE id = $1 "
                "AND previous_trust_group IS NOT NULL RETURNING trust_group",
                collection_id,
            )
            if row:
                await connection.execute(
                    "INSERT INTO storage_audit (action, collection_id, trust_group, actor) "
                    "VALUES ('cleanup', $1, $2, $3)",
                    collection_id,
                    row["trust_group"],
                    actor,
                )

    async def record_group_event(self, action: str, group: str, actor: str) -> None:
        """Audit a change to a group's keys, which are files and so cannot be audited by the database."""
        check_trust_group(group)
        if action not in {"create", "rotate", "revoke"} or not actor.strip():
            raise InvalidInputError("a group event needs a known action and an actor")
        async with self._database.transaction() as connection:
            await connection.execute(
                "INSERT INTO storage_audit (action, trust_group, actor) VALUES ($1, $2, $3)",
                f"group-{action}",
                group,
                actor,
            )

    async def register_version(self, version: NewVersion) -> RegisteredVersion:
        """Record a version. It becomes the latest unless a later reading is already recorded.

        Safe to repeat.
        """
        if version.observed_at.tzinfo is None:
            raise InvalidInputError("observed_at needs a time zone")
        async with self._database.transaction() as connection:
            await self._enforce_quota(connection, version)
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
                version.source_revision,
                version.size_bytes,
            )
            # An older revision read later must not replace a newer one as the latest. Revisions are
            # compared only when both can be ordered; otherwise the later reading wins, as before.
            current = await connection.fetchval(
                "SELECT v.source_revision FROM documents d "
                "JOIN document_versions v ON v.id = d.latest_version_id WHERE d.id = $1",
                document["id"],
            )
            new_number, current_number = revision_number(version.source_revision), revision_number(current)
            if new_number is None or current_number is None or new_number == current_number:
                await connection.execute(_SET_LATEST, document["id"], row["id"], version.observed_at)
            elif new_number > current_number:
                # A higher revision wins whenever it is read, which also repairs a document that an
                # older revision, read later, had taken over. A lower one changes nothing.
                await connection.execute(_FORCE_LATEST, document["id"], row["id"], version.observed_at)
        return RegisteredVersion(document["id"], row["id"], row["status"] == "ready")

    async def _enforce_quota(self, connection: Any, version: NewVersion) -> None:
        """Refuse a version that would take the collection past its quota. The collection's row is
        locked first, so two saves cannot both pass the check and together exceed the limit. A
        collection without a quota takes no lock and does no counting."""
        if version.object_key is None:
            return
        limit = await connection.fetchval(
            "SELECT max_bytes FROM collections WHERE id = $1", version.collection_id
        )
        if limit is None:
            return
        await connection.execute("SELECT 1 FROM collections WHERE id = $1 FOR UPDATE", version.collection_id)
        limit = await connection.fetchval(
            "SELECT max_bytes FROM collections WHERE id = $1", version.collection_id
        )
        if limit is None:
            return
        row = await connection.fetchrow(_USAGE, version.collection_id)
        already = await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM document_versions v JOIN documents d ON d.id = v.document_id "
            "WHERE d.collection_id = $1 AND d.deleted_at IS NULL AND v.object_key = $2 "
            "AND v.status <> 'withdrawn')",
            version.collection_id,
            version.object_key,
        )
        if not already and int(row["used"]) + version.size_bytes > limit:
            raise StorageQuotaError("the content does not fit in the collection's storage quota")

    async def save_chunks(self, version_id: UUID, chunks: Sequence[Chunk]) -> None:
        """Replace the chunks of an unfinished version and mark it ready, all or nothing.

        A ready version never changes, so repeating a finished call does nothing.
        """
        if not chunks:
            raise InvalidInputError("a version must have at least one chunk")
        async with self._database.transaction() as connection:
            status = await self._lock_version(connection, version_id)
            if status == "withdrawn":
                raise ConflictError("the version was withdrawn and must be stored again first")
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

    # --- the processing stage ----------------------------------------------------------------

    async def version_to_process(self, version_id: UUID) -> VersionToProcess | None:
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT v.id, v.document_id, d.collection_id, v.object_key, v.status, "
                "d.deleted_at IS NOT NULL AS deleted "
                "FROM document_versions v JOIN documents d ON d.id = v.document_id WHERE v.id = $1",
                version_id,
            )
        if row is None:
            return None
        return VersionToProcess(
            row["id"],
            row["document_id"],
            row["collection_id"],
            row["object_key"],
            row["status"],
            row["deleted"],
        )

    async def fail_version(self, version_id: UUID, reason: str) -> None:
        await self.mark_failed(version_id, reason)

    async def pending_versions(self, collection_id: UUID, limit: int) -> list[UUID]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT v.id FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1 AND d.deleted_at IS NULL AND v.status = 'pending' "
                "AND v.object_key IS NOT NULL "
                # One that already has a job is waiting for it, or was put back with its job reset.
                "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.kind = 'process' "
                "AND j.idempotency_key = 'process:' || v.id::text) "
                "ORDER BY v.created_at, v.id LIMIT $2",
                collection_id,
                limit,
            )
        return [row["id"] for row in rows]

    async def stale_versions(
        self, collection_id: UUID, parsers: Sequence[str], chunker_version: str, limit: int
    ) -> list[StaleVersion]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT d.source, d.external_id, v.content_hash, v.title, v.object_key, v.source_revision, "
                "v.size_bytes, v.parser_version, v.chunker_version "
                "FROM documents d JOIN document_versions v ON v.id = d.active_version_id "
                "WHERE d.collection_id = $1 AND d.deleted_at IS NULL AND v.status = 'ready' "
                "AND d.latest_version_id = v.id AND v.object_key IS NOT NULL "
                "AND NOT (v.parser_version = ANY($2::text[]) AND v.chunker_version = $3) "
                "AND NOT EXISTS (SELECT 1 FROM document_versions o WHERE o.document_id = d.id "
                "AND o.content_hash = v.content_hash AND o.parser_version = ANY($2::text[]) "
                "AND o.chunker_version = $3) "
                "ORDER BY d.id LIMIT $4",
                collection_id,
                list(parsers),
                chunker_version,
                limit,
            )
        return [
            StaleVersion(
                collection_id,
                row["source"],
                row["external_id"],
                row["content_hash"],
                row["title"],
                row["object_key"],
                row["source_revision"],
                row["size_bytes"],
                row["parser_version"],
                row["chunker_version"],
            )
            for row in rows
        ]

    async def save_processed(
        self,
        version_id: UUID,
        chunks: Sequence[ProcessedChunk],
        *,
        model: str,
        parser_version: str,
        chunker_version: str,
    ) -> tuple[UUID, bool]:
        """Record the code that made the chunks, save chunks and vectors, and mark the version ready, in one
        transaction. If another row of the same document already holds this content under these versions
        (the same bytes were stored again after being processed), the work goes into that row and this one is
        removed, so a document never has two copies of the same chunks. Returns the ready version and whether
        this call made it ready."""
        if not chunks:
            raise InvalidInputError("a version must have at least one chunk")
        dimensions = {len(c.vector) for c in chunks}
        if len(dimensions) != 1 or 0 in dimensions:
            raise InvalidInputError("every vector of a version must have the same, non-zero length")
        (dimension,) = dimensions
        async with self._database.transaction() as connection:
            status = await self._lock_version(connection, version_id)
            if status == "withdrawn":
                raise ConflictError("the version was withdrawn and must be stored again first")
            if status == "ready":
                return version_id, False
            target = version_id
            try:
                async with (
                    connection.transaction()
                ):  # a savepoint: the conflict below must not end the outer one
                    await connection.execute(
                        "UPDATE document_versions SET parser_version = $2, chunker_version = $3 "
                        "WHERE id = $1",
                        version_id,
                        parser_version,
                        chunker_version,
                    )
            except asyncpg.UniqueViolationError:
                existing = await connection.fetchrow(
                    "SELECT o.id, o.status FROM document_versions v JOIN document_versions o "
                    "ON o.document_id = v.document_id AND o.content_hash = v.content_hash "
                    "AND o.parser_version = $2 AND o.chunker_version = $3 WHERE v.id = $1",
                    version_id,
                    parser_version,
                    chunker_version,
                )
                if existing is None:
                    raise
                target = existing["id"]
                await connection.execute(
                    "UPDATE documents SET latest_version_id = $2 WHERE latest_version_id = $1",
                    version_id,
                    target,
                )
                await connection.execute(
                    "UPDATE documents SET active_version_id = $2 WHERE active_version_id = $1",
                    version_id,
                    target,
                )
                await connection.execute("DELETE FROM document_versions WHERE id = $1", version_id)
                if existing["status"] == "ready":
                    return target, False
                await self._lock_version(connection, target)
            await connection.execute("DELETE FROM chunks WHERE version_id = $1", target)
            await connection.executemany(
                "INSERT INTO chunks (id, version_id, ordinal, content, section, page_start, page_end, flags) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                [
                    (
                        chunk_id(target, c.ordinal),
                        target,
                        c.ordinal,
                        c.content,
                        c.section,
                        c.page_start,
                        c.page_end,
                        list(c.flags),
                    )
                    for c in chunks
                ],
            )
            await connection.executemany(
                "INSERT INTO chunk_embeddings (chunk_id, model, dimension, vector) VALUES ($1, $2, $3, $4)",
                [(chunk_id(target, c.ordinal), model, dimension, list(c.vector)) for c in chunks],
            )
            await connection.execute(
                "UPDATE document_versions SET status = 'ready', failure = NULL WHERE id = $1", target
            )
        return target, True

    async def requeue_failed_versions(
        self, collection_id: UUID, *, failure_prefix: str, actor: str, reason: str
    ) -> int:
        """Put failed versions of a collection back to pending and let their finished jobs run again, for an
        operator who has fixed what failed them. Recorded in the admin audit. Only versions that still have
        their content, in a live document. Returns how many."""
        if not actor.strip() or not reason.strip():
            raise InvalidInputError("a requeue needs who is doing it and why")
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "UPDATE document_versions v SET status = 'pending', failure = NULL FROM documents d "
                "WHERE d.id = v.document_id AND d.collection_id = $1 AND d.deleted_at IS NULL "
                "AND v.status = 'failed' AND v.object_key IS NOT NULL "
                "AND starts_with(coalesce(v.failure, ''), $2) RETURNING v.id",
                collection_id,
                failure_prefix,
            )
            keys = [f"process:{row['id']}" for row in rows]
            if keys:
                await connection.execute(
                    "UPDATE jobs SET state = 'queued', attempts = 0, run_after = now(), lease_token = NULL, "
                    "lease_expires_at = NULL, last_error = NULL, updated_at = now() "
                    "WHERE kind = 'process' AND idempotency_key = ANY($1::text[]) "
                    "AND state IN ('succeeded', 'dead')",
                    keys,
                )
            await connection.execute(
                "INSERT INTO admin_audit (action, source, collection_id, subject, actor, reason) "
                "VALUES ('versions-requeued', 'processing', $1, $2, $3, $4)",
                collection_id,
                f"{len(rows)} versions, failure starting {failure_prefix!r}"[:200],
                actor,
                reason[:200],
            )
        return len(rows)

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
        """Make a ready version visible. False if a newer one has been registered meanwhile.

        A newer version that failed cannot be shown, so it does not block the newest ready one while nothing
        is active yet: a failed version must neither hide good content nor replace what is shown.
        """
        async with self._database.transaction() as connection:
            document = await connection.fetchrow(
                "SELECT latest_version_id, active_version_id, deleted_at "
                "FROM documents WHERE id = $1 FOR UPDATE",
                document_id,
            )
            if document is None or document["deleted_at"] is not None:
                raise NotFoundError("document not found")
            if document["latest_version_id"] != version_id:
                newest_failed = (
                    await connection.fetchval(
                        "SELECT status FROM document_versions WHERE id = $1", document["latest_version_id"]
                    )
                    == "failed"
                )
                if not newest_failed or document["active_version_id"] is not None:
                    return False
            if await self._lock_version(connection, version_id) != "ready":
                raise ConflictError("the version is not ready")
            await connection.execute(
                "UPDATE documents SET active_version_id = $2, updated_at = now() WHERE id = $1",
                document_id,
                version_id,
            )
        return True

    async def unactivated_versions(self, collection_id: UUID, limit: int = 1000) -> list[tuple[UUID, UUID]]:
        """(document, version) of the newest ready version of each live document that has none active. Covers
        a crash between saving and activating, and a newest version that failed."""
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT DISTINCT ON (d.id) d.id AS document_id, v.id AS version_id "
                "FROM documents d JOIN document_versions v ON v.document_id = d.id "
                "WHERE d.collection_id = $1 AND d.deleted_at IS NULL AND d.active_version_id IS NULL "
                "AND v.status = 'ready' ORDER BY d.id, v.created_at DESC LIMIT $2",
                collection_id,
                limit,
            )
        return [(row["document_id"], row["version_id"]) for row in rows]

    async def delete(self, document_id: UUID) -> None:
        """Hide the document at once. Its rows remain until the index and files are purged."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE documents SET deleted_at = now(), updated_at = now() "
                "WHERE id = $1 AND deleted_at IS NULL",
                document_id,
            )

    async def referenced_object_keys(
        self, collection_id: UUID, deleted_since: datetime | None = None
    ) -> set[str]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT v.object_key FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1 AND v.object_key IS NOT NULL "
                "AND (d.deleted_at IS NULL OR d.deleted_at > $2)",
                collection_id,
                deleted_since,
            )
        return {row["object_key"] for row in rows}

    async def referenced_among(
        self, collection_id: UUID, keys: Sequence[str], deleted_since: datetime | None = None
    ) -> set[str]:
        if not keys:
            return set()
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT DISTINCT v.object_key FROM document_versions v "
                "JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1 AND v.object_key = ANY($3::text[]) "
                "AND (d.deleted_at IS NULL OR d.deleted_at > $2)",
                collection_id,
                deleted_since,
                list(keys),
            )
        return {row["object_key"] for row in rows}

    @asynccontextmanager
    async def collection_lock(self, collection_id: UUID, *, exclusive: bool) -> AsyncIterator[CollectionLock]:
        """An advisory lock held by an open transaction, so it is released if the process dies.

        It occupies one of the connections reserved for locks while held. Locks on single objects
        are taken on the same connection and end with it.
        """
        if not exclusive:
            await self._wait_for_priority(collection_id)
        async with self._database.lock_transaction(maintenance=exclusive) as connection:
            # This runs in the body of lock_transaction, which passes the work's errors through
            # unchanged, so a failure of the database here must be translated here.
            try:
                if exclusive:
                    if not await connection.fetchval(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))", str(collection_id)
                    ):
                        raise ConflictError("the collection is in use")
                else:
                    await connection.execute(
                        "SELECT pg_advisory_xact_lock_shared(hashtextextended($1, 0))", str(collection_id)
                    )
            except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
                raise DependencyUnavailableError("the storage lock could not be taken") from error
            yield _Held(connection, collection_id)

    async def _wait_for_priority(self, collection_id: UUID) -> None:
        """Pause, for at most `max_pause_seconds`, while a reconciliation has asked for the collection.

        The request is an advisory lock held by the reconciliation, so it vanishes with it: a
        reconciliation that dies leaves nothing behind to wait for."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._max_pause
        while True:
            try:
                async with self._database.transaction() as connection:
                    free = await connection.fetchval(
                        "SELECT pg_try_advisory_xact_lock_shared(hashtextextended($1, 0))",
                        f"reconcile:{collection_id}",
                    )
            except DependencyUnavailableError:
                return  # the lock below reports the database's state; do not fail twice
            if free or loop.time() >= deadline:
                return
            await asyncio.sleep(PRIORITY_POLL_SECONDS)

    @asynccontextmanager
    async def reconcile_priority(self, collection_id: UUID) -> AsyncIterator[None]:
        """Ask for the collection: new saves wait (a bounded time) until this block ends.

        Raises ConflictError if another reconciliation of the collection has already asked."""
        async with self._database.lock_transaction(maintenance=True) as connection:
            try:
                # Wait briefly: saves hold this key in shared mode for the moment of their probe, and a
                # plain try would fail whenever one is in flight. A holder that stays is another
                # reconciliation, and gets a clear refusal after the timeout.
                await connection.execute("SET LOCAL lock_timeout = '1500ms'")
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"reconcile:{collection_id}"
                )
                await connection.execute("SET LOCAL lock_timeout = 0")
            except asyncpg.LockNotAvailableError as error:
                raise ConflictError("the collection is already being reconciled") from error
            except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
                raise DependencyUnavailableError("the reconciliation request could not be made") from error
            yield

    async def record_reconciliation(self, run: ReconciliationRun) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                "INSERT INTO reconciliation_runs (removed, missing, discarded, skipped, failed) "
                "VALUES ($1, $2, $3, $4, $5)",
                run.removed,
                run.missing,
                run.discarded,
                run.skipped,
                run.failed,
            )

    async def latest_reconciliation(self) -> ReconciliationRun | None:
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT removed, missing, discarded, skipped, failed, finished_at "
                "FROM reconciliation_runs ORDER BY id DESC LIMIT 1"
            )
        return ReconciliationRun(**dict(row)) if row else None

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

    # --- enforcing rights -------------------------------------------------------------------

    async def versions_of(self, source: str, external_id: str, revision: str | None) -> list[StoredVersion]:
        """Every stored version of one source revision, in every collection that holds it."""
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT d.collection_id, d.id AS document_id, v.id AS version_id, v.object_key, v.status "
                "FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.source = $1 AND d.external_id = $2 AND v.source_revision IS NOT DISTINCT FROM $3",
                source,
                external_id,
                revision,
            )
        return [StoredVersion(**dict(r)) for r in rows]

    async def drop_extracted(self, version_id: UUID) -> None:
        """Remove the chunks of a version and hide it. The stored content stays. Safe to repeat."""
        async with self._database.transaction() as connection:
            await self._lock_version(connection, version_id)
            await connection.execute("DELETE FROM chunks WHERE version_id = $1", version_id)
            await connection.execute(
                "UPDATE documents SET active_version_id = NULL, updated_at = now() "
                "WHERE active_version_id = $1",
                version_id,
            )
            await connection.execute(
                "UPDATE document_versions SET status = 'pending' WHERE id = $1 AND status = 'ready'",
                version_id,
            )

    async def drop_embeddings(self, version_id: UUID) -> None:
        """Delete the vectors of a version, for a right that no longer allows embedding. The chunks stay, so
        processing again can make the vectors again if the right returns."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "DELETE FROM chunk_embeddings "
                "WHERE chunk_id IN (SELECT id FROM chunks WHERE version_id = $1)",
                version_id,
            )

    async def withdraw_version(self, version_id: UUID) -> str | None:
        """Hide the version and remove its chunks. The version keeps its object key until the object
        has been deleted and `release_object` is called, so a failed or interrupted deletion is
        retried and never forgotten. Returns the key still held, or None once it was released."""
        async with self._database.transaction() as connection:
            await self._lock_version(connection, version_id)
            key: str | None = await connection.fetchval(
                "SELECT object_key FROM document_versions WHERE id = $1", version_id
            )
            await connection.execute("DELETE FROM chunks WHERE version_id = $1", version_id)
            await connection.execute(
                "UPDATE documents SET active_version_id = NULL, updated_at = now() "
                "WHERE active_version_id = $1",
                version_id,
            )
            await connection.execute(
                "UPDATE document_versions SET status = 'withdrawn', failure = NULL WHERE id = $1",
                version_id,
            )
        return key

    async def release_object(self, version_id: UUID) -> None:
        """Let a withdrawn version go of its object, after the object was deleted. Safe to repeat."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE document_versions SET object_key = NULL WHERE id = $1 AND status = 'withdrawn'",
                version_id,
            )

    async def storage_usage(self, collection_id: UUID) -> StorageUsage:
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(_USAGE, collection_id)
        if row is None:
            raise NotFoundError("no such collection")
        return StorageUsage(int(row["used"]), row["max_bytes"])

    async def quota_usages(self) -> list[StorageUsage]:
        """The usage of every collection that has a quota. Operators set few, so one query each."""
        async with self._database.transaction() as connection:
            ids = [
                r["id"]
                for r in await connection.fetch("SELECT id FROM collections WHERE max_bytes IS NOT NULL")
            ]
            rows = [await connection.fetchrow(_USAGE, collection_id) for collection_id in ids]
        return [StorageUsage(int(r["used"]), r["max_bytes"]) for r in rows if r is not None]

    async def set_quota(self, collection_id: UUID, max_bytes: int | None, actor: str) -> None:
        """Give the collection a byte limit, or remove it with None, and record who did it. Lowering
        the limit below current use removes nothing: it only refuses further saves."""
        if max_bytes is not None and max_bytes < 1:
            raise InvalidInputError("a quota is at least one byte; use None for no limit")
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "UPDATE collections SET max_bytes = $2 WHERE id = $1 "
                "RETURNING COALESCE(trust_group, '') AS grp",
                collection_id,
                max_bytes,
            )
            if row is None:
                raise NotFoundError("no such collection")
            await connection.execute(
                "INSERT INTO storage_audit (action, collection_id, trust_group, actor) "
                "VALUES ($1, $2, $3, $4)",
                f"quota={'none' if max_bytes is None else max_bytes}",
                collection_id,
                row["grp"],
                actor,
            )

    async def record_sizes(self, collection_id: UUID, sizes: Mapping[str, int]) -> None:
        if not sizes:
            return
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE document_versions v SET size_bytes = s.size FROM documents d, "
                "unnest($2::text[], $3::bigint[]) AS s(key, size) "
                "WHERE d.id = v.document_id AND d.collection_id = $1 "
                "AND v.object_key = s.key AND v.size_bytes = 0",
                collection_id,
                list(sizes),
                list(sizes.values()),
            )

    async def object_in_use(self, collection_id: UUID, object_key: str) -> bool:
        """Whether any version that is not withdrawn in the collection still refers to the object."""
        async with self._database.transaction() as connection:
            found = await connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM document_versions v JOIN documents d ON d.id = v.document_id "
                "WHERE d.collection_id = $1 AND v.object_key = $2 AND v.status <> 'withdrawn')",
                collection_id,
                object_key,
            )
        return bool(found)

    async def clear_descriptive_metadata(self, source: str, external_id: str, revision: str | None) -> None:
        """Remove descriptive fields no longer permitted, retaining the source notice and credit."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE document_metadata SET title = NULL, metadata = NULL, kept_at = now() "
                "WHERE source = $1 AND external_id = $2 AND revision = $3",
                source,
                external_id,
                revision or "",
            )

    async def clear_source_link(self, source: str, external_id: str, revision: str | None) -> None:
        """Remove source links for a revision when its terms no longer permit keeping them."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE document_metadata SET source_url = NULL, kept_at = now() "
                "WHERE source = $1 AND external_id = $2 AND revision = $3",
                source,
                external_id,
                revision or "",
            )

    @staticmethod
    async def _lock_version(connection: Any, version_id: UUID) -> str:
        status: str | None = await connection.fetchval(
            "SELECT status FROM document_versions WHERE id = $1 FOR UPDATE", version_id
        )
        if status is None:
            raise NotFoundError("version not found")
        return status
