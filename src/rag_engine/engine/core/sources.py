"""Where documents come from. Each source implements this; ingestion knows nothing more.

A source lists references cheaply, then reads one document at a time. Content is untrusted.

Sources differ, so the contract is split by capability and a source implements only what it can
do meaningfully: every source is a `DocumentSource`; one that can say what changed since a
checkpoint is also an `IncrementalSource`; one that can stream large content is also a
`StreamingSource`. Callers test for the capability with `isinstance`.
"""

import hashlib
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

from rag_engine.engine.core.errors import ConflictError, InvalidInputError

MAX_CHECKPOINT_CHARS = 2048


@dataclass(frozen=True)
class DocumentRef:
    external_id: str  # stable within its source, and the same for every revision
    title: str
    media_type: str
    # Which revision of the document this reference names, in the source's own terms. None when
    # the source has no revisions; it is never an empty string.
    revision: str | None = None
    # When the source says this revision was made, with a time zone.
    updated_at: datetime | None = None
    source_url: str | None = None  # where a person can read it, for citations
    # What the source said, kept as it was (JSON-compatible values). A missing key means the
    # source did not say; an empty value means it said "empty".
    metadata: Mapping[str, object] = field(default_factory=dict, hash=False, compare=False)

    def __post_init__(self) -> None:
        if self.updated_at is not None and self.updated_at.tzinfo is None:
            raise InvalidInputError("updated_at needs a time zone")
        if self.revision == "":
            raise InvalidInputError("a revision is a label or None, not an empty string")


@dataclass(frozen=True)
class FetchedDocument:
    ref: DocumentRef
    content: bytes
    # Taken before reading, so a change made during the read is seen as newer next time.
    observed_at: datetime

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True)
class Checkpoint:
    """Where the next discovery of one source continues. Opaque to everyone but the source.

    Store it with the work it covers, and only after that work is recorded or handed off."""

    source: str
    value: str

    def __post_init__(self) -> None:
        if not self.source or not self.value or len(self.value) > MAX_CHECKPOINT_CHARS:
            raise InvalidInputError("a checkpoint names its source and holds a short value")


@dataclass(frozen=True)
class DiscoveryReport:
    """What a finished discovery saw. Nothing here is hidden: every record is counted."""

    yielded: int = 0
    duplicates: int = 0  # the same revision seen twice in one run
    rejected: tuple[str, ...] = ()  # records the source returned that could not be used, with why
    truncated: bool = False  # the run limit was reached before the source was exhausted


class Discovery:
    """The references of one run, then the checkpoint to store once they are all recorded.

    Iterate it to the end exactly once. Asking for the checkpoint earlier raises ConflictError,
    so an interrupted run cannot advance anything. If the run was `truncated`, the checkpoint is
    the one the run started from, because documents beyond the limit were not seen."""

    def __init__(
        self,
        items: AsyncIterator[DocumentRef],
        finish: Callable[[], tuple[Checkpoint | None, DiscoveryReport]],
    ) -> None:
        self._items = items
        self._finish = finish
        self._done: tuple[Checkpoint | None, DiscoveryReport] | None = None
        self._started = False

    def __aiter__(self) -> AsyncIterator[DocumentRef]:
        if self._started:
            raise ConflictError("a discovery can be read only once")
        self._started = True
        return self._run()

    async def _run(self) -> AsyncIterator[DocumentRef]:
        async for ref in self._items:
            yield ref
        self._done = self._finish()

    @property
    def finished(self) -> bool:
        return self._done is not None

    @property
    def checkpoint(self) -> Checkpoint | None:
        return self._result()[0]

    @property
    def report(self) -> DiscoveryReport:
        return self._result()[1]

    def _result(self) -> tuple[Checkpoint | None, DiscoveryReport]:
        if self._done is None:
            raise ConflictError("the discovery has not finished, so it has no checkpoint")
        return self._done


@runtime_checkable
class DocumentSource(Protocol):
    name: str

    def discover(self) -> AsyncIterator[DocumentRef]:
        """List the documents that can be fetched now, in a stable order."""
        ...

    async def fetch(self, external_id: str) -> FetchedDocument:
        """Read one document, or raise NotFoundError, InvalidInputError or PayloadTooLargeError."""
        ...


@runtime_checkable
class IncrementalSource(Protocol):
    name: str

    def discover_since(self, checkpoint: Checkpoint | None) -> Discovery:
        """Documents new or changed since the checkpoint, or the first run's share if None.

        Revisions may repeat across runs; recording a revision twice must change nothing. Raises a
        retryable error when the source is unavailable, never an empty result in its place."""
        ...


class DocumentDownload(Protocol):
    """One document's content as a stream. Treat the bytes as untrusted.

    `ObjectStore.get` has the same rule: the stream raises IntegrityError at its end if what
    arrived is not what was announced, so act on the data only after the stream has finished."""

    observed_at: datetime
    media_type: str

    def __aiter__(self) -> AsyncIterator[bytes]: ...

    @property
    def sha256(self) -> str:
        """Of everything received. Valid once the stream has finished."""
        ...

    @property
    def size(self) -> int: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class StreamingSource(Protocol):
    name: str

    async def open(self, external_id: str, revision: str | None = None) -> DocumentDownload:
        """Start reading one revision, or the newest if none is named. Errors surface here when the
        source can already tell; otherwise at the end of the stream."""
        ...
