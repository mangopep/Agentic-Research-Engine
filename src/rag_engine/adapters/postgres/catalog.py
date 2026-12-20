"""What the interface lists: collections, their documents and their state, and feedback on answers."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.chunking import FLAG_OCR_NUMBERS

MAX_PAGE = 200


@dataclass(frozen=True)
class CollectionInfo:
    id: UUID
    name: str
    documents: int  # live documents
    searchable: int  # with an active, ready version
    chunks: int


@dataclass(frozen=True)
class AnswerTrace:
    """Who an answer was made for and the collections it drew on."""

    principal: str
    collection_ids: frozenset[UUID]


@dataclass(frozen=True)
class DocumentInfo:
    id: UUID
    source: str
    external_id: str
    title: str
    state: str  # searchable, processing, failed, deleted
    failure: str
    chunks: int
    numbers_unverified_chunks: int
    created_at: datetime
    updated_at: datetime


class Catalog:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def collections(self) -> list[CollectionInfo]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                """
                SELECT c.id, c.name,
                       count(d.id) FILTER (WHERE d.deleted_at IS NULL) AS documents,
                       count(d.id) FILTER (
                           WHERE d.deleted_at IS NULL AND d.active_version_id IS NOT NULL) AS searchable,
                       COALESCE(sum((SELECT count(*) FROM chunks k WHERE k.version_id = d.active_version_id))
                                FILTER (WHERE d.deleted_at IS NULL), 0) AS chunks
                FROM collections c LEFT JOIN documents d ON d.collection_id = c.id
                GROUP BY c.id, c.name ORDER BY c.name
                """
            )
        return [
            CollectionInfo(r["id"], r["name"], r["documents"], r["searchable"], int(r["chunks"]))
            for r in rows
        ]

    async def collection_by_name(self, name: str) -> UUID | None:
        async with self._database.transaction() as connection:
            found: UUID | None = await connection.fetchval("SELECT id FROM collections WHERE name = $1", name)
        return found

    async def existing_documents(
        self, document_ids: Sequence[UUID], collection_ids: Sequence[UUID]
    ) -> set[UUID]:
        """Which of these documents exist, are not deleted, and are in one of these collections."""
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT id FROM documents WHERE id = ANY($1::uuid[]) AND collection_id = ANY($2::uuid[]) "
                "AND deleted_at IS NULL",
                list(document_ids),
                list(collection_ids),
            )
        return {r["id"] for r in rows}

    async def documents(
        self, collection_id: UUID, limit: int = 50, after: str | None = None
    ) -> list[DocumentInfo]:
        """Live documents, newest first. `after` is the last `created_at|id` of the previous page."""
        limit = max(1, min(limit, MAX_PAGE))
        cursor_time, cursor_id = _cursor(after)
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                """
                SELECT d.id, d.source, d.external_id, d.created_at, d.updated_at, d.deleted_at,
                       d.active_version_id, lv.title AS latest_title, lv.status AS latest_status,
                       lv.failure AS latest_failure, av.title AS active_title,
                       (SELECT count(*) FROM chunks k WHERE k.version_id = d.active_version_id) AS chunks,
                       (SELECT count(*) FROM chunks k WHERE k.version_id = d.active_version_id
                          AND $2 = ANY(k.flags)) AS unverified
                FROM documents d
                LEFT JOIN document_versions lv ON lv.id = d.latest_version_id
                LEFT JOIN document_versions av ON av.id = d.active_version_id
                WHERE d.collection_id = $1 AND d.deleted_at IS NULL
                  AND ($3::timestamptz IS NULL OR (d.created_at, d.id) < ($3, $4::uuid))
                ORDER BY d.created_at DESC, d.id DESC LIMIT $5
                """,
                collection_id, FLAG_OCR_NUMBERS, cursor_time, cursor_id, limit,
            )  # fmt: skip
        return [_document(r) for r in rows]

    async def document(self, document_id: UUID) -> DocumentInfo | None:
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                """
                SELECT d.id, d.source, d.external_id, d.created_at, d.updated_at, d.deleted_at,
                       d.active_version_id, lv.title AS latest_title, lv.status AS latest_status,
                       lv.failure AS latest_failure, av.title AS active_title,
                       (SELECT count(*) FROM chunks k WHERE k.version_id = d.active_version_id) AS chunks,
                       (SELECT count(*) FROM chunks k WHERE k.version_id = d.active_version_id
                          AND $2 = ANY(k.flags)) AS unverified
                FROM documents d
                LEFT JOIN document_versions lv ON lv.id = d.latest_version_id
                LEFT JOIN document_versions av ON av.id = d.active_version_id
                WHERE d.id = $1
                """,
                document_id, FLAG_OCR_NUMBERS,
            )  # fmt: skip
        return _document(row) if row else None

    async def record_trace(
        self, trace_id: str, principal: str, collection_ids: Sequence[UUID], kind: str
    ) -> None:
        """Remember who an answer was made for and which collections it used. The first record of a trace id
        stands: a later one with the same id changes nothing."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "INSERT INTO answer_traces (trace_id, principal, collection_ids, kind) "
                "VALUES ($1, $2, $3, $4) ON CONFLICT (trace_id) DO NOTHING",
                trace_id[:100], principal[:60], list(collection_ids), kind,
            )  # fmt: skip

    async def trace_of(self, trace_id: str) -> AnswerTrace | None:
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT principal, collection_ids FROM answer_traces WHERE trace_id = $1", trace_id[:100]
            )
        return AnswerTrace(row["principal"], frozenset(row["collection_ids"])) if row else None

    async def add_feedback(self, trace_id: str, principal: str, rating: str, note: str) -> UUID:
        """One rating per person per answer: a second one replaces the first."""
        async with self._database.transaction() as connection:
            feedback_id: UUID = await connection.fetchval(
                "INSERT INTO answer_feedback (trace_id, principal, rating, note) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (trace_id, principal) WHERE principal <> 'unattributed' "
                "DO UPDATE SET rating = EXCLUDED.rating, note = EXCLUDED.note, created_at = now() "
                "RETURNING id",
                trace_id[:100], principal[:60], rating, note[:2000],
            )  # fmt: skip
        return feedback_id

    async def recent_feedback(self, limit: int) -> list[dict[str, Any]]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT trace_id, principal, rating, note, created_at FROM answer_feedback "
                "ORDER BY created_at DESC LIMIT $1",
                limit,
            )
        return [dict(r) for r in rows]

    async def feedback_for(self, trace_id: str) -> list[dict[str, Any]]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT rating, note, created_at FROM answer_feedback "
                "WHERE trace_id = $1 ORDER BY created_at",
                trace_id,
            )
        return [dict(r) for r in rows]


def _document(r: Any) -> DocumentInfo:
    if r["deleted_at"] is not None:
        state = "deleted"
    elif r["active_version_id"] is not None and r["latest_status"] in {"ready", None}:
        state = "searchable"
    elif r["latest_status"] == "failed":
        state = "failed"
    elif r["active_version_id"] is not None:
        state = "searchable"  # an older version answers while a newer one is made
    else:
        state = "processing"
    title = r["active_title"] or r["latest_title"] or r["external_id"]
    return DocumentInfo(
        r["id"], r["source"], r["external_id"], title, state,
        (r["latest_failure"] or "") if state == "failed" else "", int(r["chunks"]), int(r["unverified"]),
        r["created_at"], r["updated_at"],
    )  # fmt: skip


def _cursor(after: str | None) -> tuple[datetime | None, UUID | None]:
    if not after:
        return None, None
    stamp, _, ident = after.partition("|")
    return datetime.fromisoformat(stamp), UUID(ident)


def cursor_for(document: DocumentInfo) -> str:
    return f"{document.created_at.isoformat()}|{document.id}"
