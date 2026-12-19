"""What the search index holds, and the rules every implementation of it must keep.

The index is derived data (ADR 0003): PostgreSQL and the stored files are the truth, and the index can
always be rebuilt. It exists to find chunks fast. Rules that follow from that:

* **Isolation is not optional.** Every document in the index carries its collection, and every search
  must say which collections the caller may see (`AccessScope`). A search without a scope is refused,
  not treated as "everything". The search side of this port arrives with retrieval; the scope type is
  here so that nothing can be written that bypasses it.
* **Writing is idempotent.** A chunk's identifier is its index identifier, so writing the same chunk
  again changes nothing, and a retry after a partial failure is safe.
* **A partial failure is reported, not hidden.** `IndexResult` lists every chunk that was not
  written and whether trying again can help.
* **Vectors say which model made them.** A chunk is written only with a vector of the index's
  dimension, and records the embedding model's identity, so vectors from two models never share an
  index.
* **Unverified numbers travel with the chunk.** A chunk read by OCR that holds digits carries
  `numbers_unverified` from extraction, through the chunk table and the index, to every search result.
  Generation must not base a numerical claim on it.
* **Rights travel with the chunk.** A chunk records whether it may be quoted, so generation can
  filter on it. A chunk whose rights do not allow indexing is never written.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from rag_engine.engine.core.chunking import FLAG_OCR_NUMBERS
from rag_engine.engine.core.errors import InvalidInputError

SCHEMA_VERSION = 1  # of the index mapping. A change that needs a new mapping increments it.


@dataclass(frozen=True)
class IndexedChunk:
    chunk_id: str  # also the index document ID
    collection_id: UUID
    document_id: UUID
    version_id: UUID
    source: str
    external_id: str
    ordinal: int
    text: str  # original content, what is quoted
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    content_sha256: str
    chunker_version: str
    embedding_model: str  # EmbeddingModel.identity
    vector: tuple[float, ...]
    quote_allowed: bool  # the rights decision allows quoting this text in an answer
    title: str = ""  # the document's title, searched with the text; empty if the rights do not allow metadata
    flags: tuple[str, ...] = field(default=())

    @property
    def numbers_unverified(self) -> bool:
        return FLAG_OCR_NUMBERS in self.flags

    def __post_init__(self) -> None:
        if not self.chunk_id or not self.text.strip():
            raise InvalidInputError("an indexed chunk needs an identifier and text")
        if not self.vector:
            raise InvalidInputError("an indexed chunk needs a vector")


@dataclass(frozen=True)
class AccessScope:
    """The collections a caller may search, and optionally only some documents of them.

    No collections means nothing may be read, and a search with it is refused. No documents means every
    document of the collections."""

    collection_ids: frozenset[UUID]
    document_ids: frozenset[UUID] = frozenset()

    def __post_init__(self) -> None:
        if not self.collection_ids:
            raise InvalidInputError("a search needs at least one collection it may read")


@dataclass(frozen=True)
class WriteFailure:
    chunk_id: str
    reason: str
    retryable: bool  # false for a document the index will never accept (a mapping error)


@dataclass(frozen=True)
class IndexResult:
    written: int
    failures: tuple[WriteFailure, ...] = ()

    @property
    def retryable(self) -> tuple[str, ...]:
        return tuple(f.chunk_id for f in self.failures if f.retryable)


@dataclass(frozen=True)
class IndexInfo:
    physical_name: str  # the index the alias points at
    schema_version: int
    embedding_model: str
    dimension: int
    documents: int


class SearchIndex(Protocol):
    async def ensure(self) -> IndexInfo:
        """Creates the index and its alias if missing; verifies schema version, model and dimension if
        present. Raises DependencyFailedError if the existing index does not match."""
        ...

    async def upsert(self, chunks: Sequence[IndexedChunk]) -> IndexResult:
        """Writes in bounded batches. Never raises for a chunk that fails; returns it in the result."""
        ...

    async def delete_version(self, collection_id: UUID, version_id: UUID) -> int:
        """Removes every chunk of one document version. Returns how many were removed."""
        ...

    async def delete_document(self, collection_id: UUID, document_id: UUID) -> int: ...

    async def delete_collection(self, collection_id: UUID) -> int: ...

    async def refresh(self) -> None:
        """Makes what was written searchable now."""
        ...

    async def chunk_ids(self, collection_id: UUID) -> list[str]:
        """Every chunk ID the index holds for the collection, for reconciliation."""
        ...

    async def delete_chunks(self, collection_id: UUID, chunk_ids: Sequence[str]) -> int: ...


class IndexSource(Protocol):
    """What the index is derived from: PostgreSQL. Only chunks of live documents whose active version is
    ready, whose rights allow indexing, and which have a vector from the index's model are indexable."""

    async def collections_to_index(self) -> list[UUID]: ...

    async def indexable_chunk_ids(self, collection_id: UUID, model: str) -> set[str]: ...

    async def chunks_to_index(
        self, collection_id: UUID, model: str, chunk_ids: Sequence[str]
    ) -> list[IndexedChunk]: ...


@dataclass(frozen=True)
class SyncReport:
    collection_id: UUID
    wanted: int  # chunks that should be in the index
    added: int
    removed: int
    failed: tuple[WriteFailure, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.failed
