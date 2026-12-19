"""What should be in the search index, and what a search may return, read from PostgreSQL."""

import hashlib
from collections.abc import Sequence
from uuid import UUID

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.chunking import FLAG_OCR_NUMBERS
from rag_engine.engine.core.indexing import AccessScope, IndexedChunk
from rag_engine.engine.core.retrieval import Passage

# A chunk is indexable when it is in the active version of a live document, that version is ready, the
# document's rights decision allows embedding and indexing, none of the actions that take it out of the
# index or the embeddings is still pending, and it has a vector from the model the index was built for.
_INDEXABLE = """
FROM chunks c
JOIN document_versions v ON v.id = c.version_id
JOIN documents d ON d.id = v.document_id AND d.active_version_id = v.id
JOIN chunk_embeddings e ON e.chunk_id = c.id AND e.model = $2
JOIN document_rights r ON r.source = d.source AND r.external_id = d.external_id
     AND r.revision = COALESCE(v.source_revision, '')
WHERE d.collection_id = $1 AND d.deleted_at IS NULL AND v.status = 'ready'
  AND r.decision->'permissions'->'index'->>'allowed' = 'true'
  AND r.decision->'permissions'->'embed'->>'allowed' = 'true'
  AND NOT (r.pending_actions && ARRAY['remove-from-index', 'delete-embeddings', 'delete-extracted-text',
                                      'delete-stored-content'])
"""


_SCOPED = _INDEXABLE.replace("d.collection_id = $1", "d.collection_id = ANY($1::uuid[])")


class PostgresIndexSource:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def collections_to_index(self) -> list[UUID]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch("SELECT id FROM collections ORDER BY id")
        return [row["id"] for row in rows]

    async def indexable_chunk_ids(self, collection_id: UUID, model: str) -> set[str]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch("SELECT c.id " + _INDEXABLE, collection_id, model)
        return {row["id"] for row in rows}

    async def chunks_to_index(
        self, collection_id: UUID, model: str, chunk_ids: Sequence[str]
    ) -> list[IndexedChunk]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT c.id, c.ordinal, c.content, c.section, c.page_start, c.page_end, c.flags, "
                "c.version_id, v.document_id, v.title, v.chunker_version, d.source, d.external_id, e.vector, "
                "r.decision->'permissions'->'quote'->>'allowed' = 'true' AS quote_allowed, "
                "r.decision->'metadata'->>'allowed' = 'true' AS metadata_allowed, "
                "r.decision->>'retracted' = 'true' AS retracted "
                + _INDEXABLE
                + " AND c.id = ANY($3::text[])",
                collection_id,
                model,
                list(chunk_ids),
            )
        found = []
        for row in rows:
            section = tuple(part for part in row["section"].split(" > ") if part)
            flags = tuple(row["flags"]) + (("retracted",) if row["retracted"] else ())
            found.append(
                IndexedChunk(
                    chunk_id=row["id"],
                    collection_id=collection_id,
                    document_id=row["document_id"],
                    version_id=row["version_id"],
                    source=row["source"],
                    external_id=row["external_id"],
                    ordinal=row["ordinal"],
                    text=row["content"],
                    section_path=section,
                    page_start=row["page_start"],
                    page_end=row["page_end"],
                    content_sha256=hashlib.sha256(row["content"].encode()).hexdigest(),
                    chunker_version=row["chunker_version"],
                    embedding_model=model,
                    vector=tuple(row["vector"]),
                    quote_allowed=bool(row["quote_allowed"]),
                    title=row["title"] if row["metadata_allowed"] else "",
                    flags=flags,
                )
            )
        return found


class PostgresPassageStore:
    """Reads search candidates again, under the rules that put chunks in the index. What PostgreSQL no longer
    allows (a withdrawn version, a deleted document, narrowed rights, another model's vector) is simply not
    returned, so a lagging index cannot leak it."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def passages(self, scope: AccessScope, model: str, chunk_ids: Sequence[str]) -> list[Passage]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT c.id, d.collection_id, v.document_id, c.version_id, d.source, d.external_id, "
                "v.title, c.content, c.section, c.page_start, c.page_end, c.flags, "
                "r.decision->'permissions'->'quote'->>'allowed' = 'true' AS quote_allowed, "
                "r.decision->'metadata'->>'allowed' = 'true' AS metadata_allowed, "
                "r.decision->>'retracted' = 'true' AS retracted, "
                "r.decision->>'licence_uri' AS licence, r.decision->>'attribution' AS attribution "
                + _SCOPED
                + " AND c.id = ANY($3::text[])"
                + " AND (cardinality($4::uuid[]) = 0 OR v.document_id = ANY($4::uuid[]))",
                list(scope.collection_ids),
                model,
                list(chunk_ids),
                list(scope.document_ids),
            )
        found = []
        for row in rows:
            flags = tuple(row["flags"]) + (("retracted",) if row["retracted"] else ())
            found.append(
                Passage(
                    chunk_id=row["id"],
                    collection_id=row["collection_id"],
                    document_id=row["document_id"],
                    version_id=row["version_id"],
                    source=row["source"],
                    external_id=row["external_id"],
                    title=row["title"] if row["metadata_allowed"] else "",
                    text=row["content"],
                    section_path=tuple(part for part in row["section"].split(" > ") if part),
                    page_start=row["page_start"],
                    page_end=row["page_end"],
                    quote_allowed=bool(row["quote_allowed"]),
                    numbers_unverified=FLAG_OCR_NUMBERS in flags,
                    flags=flags,
                    licence=row["licence"],
                    attribution=row["attribution"],
                )
            )
        return found
