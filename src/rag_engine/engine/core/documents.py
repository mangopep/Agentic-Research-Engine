"""Documents, their versions and their chunks."""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class NewVersion:
    """What identifies one version of a document: its bytes and the code that processed them."""

    collection_id: UUID
    source: str
    external_id: str
    content_hash: str  # SHA-256 of the raw bytes, lower-case hex
    parser_version: str
    chunker_version: str
    # When the source was read, with a time zone. Keep it with the job, so a retry sends the
    # same value and cannot pass for newer content.
    observed_at: datetime
    title: str = ""
    object_key: str | None = None
    source_revision: str | None = None  # the source's own label (v2), which the hash does not tell
    size_bytes: int = 0  # of the stored object; 0 when not known


@dataclass(frozen=True)
class RegisteredVersion:
    document_id: UUID
    version_id: UUID
    ready: bool  # already processed, so there is nothing left to do but activate it


@dataclass(frozen=True)
class ReconciliationRun:
    """Totals of one pass over every collection."""

    removed: int = 0
    missing: int = 0
    discarded: int = 0
    skipped: int = 0  # collections in use at the time
    failed: int = 0  # collections that could not be checked
    finished_at: datetime | None = None  # set when recorded


@dataclass(frozen=True)
class Chunk:
    ordinal: int
    content: str
    section: str = ""
    page_start: int | None = None
    page_end: int | None = None


@dataclass(frozen=True)
class StoredChunk:
    """A chunk that can be cited: it belongs to the active version of a live document."""

    id: str
    document_id: UUID
    version_id: UUID
    chunk: Chunk


def chunk_id(version_id: UUID, ordinal: int) -> str:
    """Stable, so that writing the same chunk twice changes nothing."""
    return hashlib.sha256(f"{version_id}:{ordinal}".encode()).hexdigest()[:32]
