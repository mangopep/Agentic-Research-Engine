"""What the processing stage reads and writes. It turns a stored version into chunks and vectors."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

PROCESS_KIND = "process"  # the job kind; its idempotency key is `process:<version id>`


class Outcome(StrEnum):
    STORED = "stored"  # chunks and vectors saved, the version is ready
    ALREADY = "already-processed"  # the version was ready before this job ran
    QUARANTINED = "quarantined"  # the document could not be trusted; the version is failed, with reasons
    REJECTED = "embedding-rejected"  # the model refused a chunk; the version is failed, nothing half saved
    GONE = "gone"  # the version or its document was deleted, or its rights withdrawn, after the job was made


@dataclass(frozen=True)
class VersionToProcess:
    version_id: UUID
    document_id: UUID
    collection_id: UUID
    object_key: str | None
    status: str  # pending, failed, ready or withdrawn
    deleted: bool


@dataclass(frozen=True)
class ProcessedChunk:
    ordinal: int
    content: str  # the text as extracted, for showing and citing
    section: str
    page_start: int | None
    page_end: int | None
    vector: tuple[float, ...]
    flags: tuple[str, ...] = ()  # the chunker's flags, such as ocr-numbers-unverified


@dataclass(frozen=True)
class StaleVersion:
    """The active version of a document, processed by older code than is running now."""

    collection_id: UUID
    source: str
    external_id: str
    content_hash: str
    title: str
    object_key: str
    source_revision: str | None
    size_bytes: int
    parser_version: str  # what processed it
    chunker_version: str


class ProcessingRecords(Protocol):
    """What the stage needs from the record of documents."""

    async def version_to_process(self, version_id: UUID) -> VersionToProcess | None: ...

    async def fail_version(self, version_id: UUID, reason: str) -> None:
        """Mark an unfinished version failed, with a reason an operator can read. Never a ready one."""
        ...

    async def save_processed(
        self,
        version_id: UUID,
        chunks: Sequence[ProcessedChunk],
        *,
        model: str,
        parser_version: str,
        chunker_version: str,
    ) -> tuple[UUID, bool]:
        """In one transaction: record the versions of the code that made the chunks, save the chunks and
        their vectors, and mark the version ready. Returns the version that is ready, which is another row
        if the same content had already been processed, and whether this call made it so."""
        ...

    async def activate(self, document_id: UUID, version_id: UUID) -> bool:
        """Make a ready version the one searches see. False if a newer version has been stored since."""
        ...

    async def pending_versions(self, collection_id: UUID, limit: int) -> list[UUID]:
        """Versions of live documents in this collection that have content stored and no chunks yet."""
        ...
