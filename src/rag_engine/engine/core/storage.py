"""Where raw document bytes are kept.

Objects are named by collection and by the SHA-256 of their content. So a name never changes
meaning, storing the same bytes twice is harmless, and a new version of a document is simply a
new object. No caller chooses a name, so no name can escape its collection.
"""

import re
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.errors import InvalidInputError

_SHA256 = re.compile(r"[0-9a-f]{64}")
# Used in object key prefixes, key file names and store identities, so keep it plain.
_TRUST_GROUP = re.compile(r"[a-z][a-z0-9-]{0,30}")


def check_trust_group(name: str) -> str:
    if not _TRUST_GROUP.fullmatch(name):
        raise InvalidInputError(
            "a trust group name is a lower-case letter, then up to 30 letters, digits or hyphens"
        )
    return name


@dataclass(frozen=True)
class ObjectRef:
    collection_id: UUID
    sha256: str

    def __post_init__(self) -> None:
        if not _SHA256.fullmatch(self.sha256):
            raise InvalidInputError("not a SHA-256 digest")

    @property
    def key(self) -> str:
        return f"{self.collection_id}/{self.sha256}"


@dataclass(frozen=True)
class StoredObject:
    ref: ObjectRef
    size: int
    modified_at: datetime


class ObjectStore(Protocol):
    async def put(self, collection_id: UUID, content: AsyncIterable[bytes]) -> StoredObject:
        """Store the content whole or not at all. Safe to repeat."""
        ...

    def get(self, ref: ObjectRef) -> AsyncIterator[bytes]:
        """Stream the content. Raises IntegrityError at the end if it does not match its name,
        so a caller must not act on the data until the stream has finished."""
        ...

    async def stat(self, ref: ObjectRef) -> StoredObject | None: ...

    async def delete(self, ref: ObjectRef) -> None:
        """Remove the object. Removing a missing object succeeds."""
        ...

    def list(self, collection_id: UUID) -> AsyncIterator[StoredObject]: ...

    async def discard_partial_uploads(self, collection_id: UUID, before: datetime) -> int:
        """Free space held by uploads started before the given time and never finished."""
        ...


# Raises if the lock is no longer held, for example because its database connection was lost.
StillHeld = Callable[[], Awaitable[None]]


class DocumentRegistry(Protocol):
    """What storage consistency needs from the record of documents."""

    async def register_version(self, version: NewVersion) -> RegisteredVersion: ...

    async def referenced_object_keys(
        self, collection_id: UUID, deleted_since: datetime | None = None
    ) -> set[str]:
        """Keys of every version of every live document, and of documents deleted after
        `deleted_since`."""
        ...

    def collection_lock(
        self, collection_id: UUID, *, exclusive: bool
    ) -> AbstractAsyncContextManager[StillHeld]:
        """Held shared while storing and registering, exclusively while removing objects.

        A shared holder waits. An exclusive request never waits, so that it cannot queue ahead
        of new saves: it raises ConflictError if the collection is in use."""
        ...
