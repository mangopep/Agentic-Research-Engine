"""The unit of ingestion work, and the stores it relies on.

A discovery turns each reference into one job whose key names the exact revision, so finding the
same revision again, in this run or a later one, creates nothing new. The payload holds only what
describes the revision and never anything that changes from run to run, so a repeated discovery
cannot disagree with the job it already made.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.sources import Checkpoint, DocumentRef

INGEST_KIND = "ingest.document"
DEFAULT_ATTEMPTS = 5
# Facts about a run, not about the document: kept out of the payload so it stays the same.
VOLATILE_METADATA = frozenset({"discovered_at"})
_NAME = re.compile(r"[a-z][a-z0-9-]{0,30}")


@dataclass(frozen=True)
class IngestJob:
    source: str
    collection_id: UUID
    external_id: str
    revision: str | None
    title: str
    media_type: str
    updated_at: datetime | None
    source_url: str | None
    metadata: Mapping[str, object] = field(default_factory=dict, hash=False, compare=False)

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.source) or not self.external_id:
            raise InvalidInputError("an ingestion job names its source and document")

    @classmethod
    def from_ref(cls, source: str, collection_id: UUID, ref: DocumentRef) -> "IngestJob":
        return cls(
            source=source,
            collection_id=collection_id,
            external_id=ref.external_id,
            revision=ref.revision,
            title=ref.title,
            media_type=ref.media_type,
            updated_at=ref.updated_at,
            source_url=ref.source_url,
            metadata={k: v for k, v in ref.metadata.items() if k not in VOLATILE_METADATA},
        )

    @property
    def idempotency_key(self) -> str:
        return f"ingest:{self.source}:{self.collection_id}:{self.external_id}:{self.revision or '-'}"

    def to_payload(self) -> dict[str, object]:
        return {
            "source": self.source,
            "collection_id": str(self.collection_id),
            "external_id": self.external_id,
            "revision": self.revision,
            "title": self.title,
            "media_type": self.media_type,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "source_url": self.source_url,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> "IngestJob":
        """Raises InvalidInputError for a payload that is not exactly what `to_payload` writes."""
        try:
            updated = payload["updated_at"]
            revision, url = payload["revision"], payload["source_url"]
            metadata = payload["metadata"]
            if not isinstance(metadata, Mapping):
                raise InvalidInputError("the job payload is damaged")
            return cls(
                source=str(payload["source"]),
                collection_id=UUID(str(payload["collection_id"])),
                external_id=str(payload["external_id"]),
                revision=None if revision is None else str(revision),
                title=str(payload["title"]),
                media_type=str(payload["media_type"]),
                updated_at=None if updated is None else datetime.fromisoformat(str(updated)),
                source_url=None if url is None else str(url),
                metadata=dict(metadata),
            )
        except (KeyError, ValueError, TypeError) as error:
            raise InvalidInputError("the job payload is damaged") from error

    def ref(self) -> DocumentRef:
        return DocumentRef(
            self.external_id,
            self.title,
            self.media_type,
            self.revision,
            self.updated_at,
            self.source_url,
            self.metadata,
        )


@dataclass(frozen=True)
class Committed:
    created: int  # jobs that did not exist
    existing: int  # jobs already there for the same revision
    advanced: bool  # the checkpoint moved


class IngestionStore(Protocol):
    async def checkpoint(self, source: str, collection_id: UUID) -> Checkpoint | None: ...

    async def commit_discovery(
        self,
        source: str,
        collection_id: UUID,
        previous: Checkpoint | None,
        new: Checkpoint | None,
        jobs: Sequence[IngestJob],
    ) -> Committed:
        """In one transaction: create the jobs that do not exist and move the checkpoint from
        `previous` to `new`. Raises ConflictError, changing nothing, if the stored checkpoint is no
        longer `previous` because another discovery moved it."""
        ...
