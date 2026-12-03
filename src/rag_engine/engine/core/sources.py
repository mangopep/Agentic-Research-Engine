"""Where documents come from. Each source implements this; ingestion knows nothing more.

A source lists references cheaply, then reads one document at a time. Content is untrusted.
"""

import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class DocumentRef:
    external_id: str  # stable within its source
    title: str
    media_type: str


@dataclass(frozen=True)
class FetchedDocument:
    ref: DocumentRef
    content: bytes
    # Taken before reading, so a change made during the read is seen as newer next time.
    observed_at: datetime

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


class DocumentSource(Protocol):
    name: str

    def discover(self) -> AsyncIterator[DocumentRef]:
        """List the documents that can be fetched now, in a stable order."""
        ...

    async def fetch(self, external_id: str) -> FetchedDocument:
        """Read one document, or raise NotFoundError, InvalidInputError or PayloadTooLargeError."""
        ...
