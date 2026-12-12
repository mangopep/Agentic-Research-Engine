"""Where raw document bytes are kept.

Objects are named by collection and by the SHA-256 of their content. So a name never changes
meaning, storing the same bytes twice is harmless, and a new version of a document is simply a
new object. No caller chooses a name, so no name can escape its collection.
"""

import re
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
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


class StoreRole(StrEnum):
    """What a store credential may do inside its group. Each role has its own key."""

    READ_WRITE = "rw"  # the application: save and read
    MAINTENANCE = "maint"  # reconciliation and reassignment: list, read, delete
    READ_ONLY = "ro"  # backup export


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


@dataclass(frozen=True)
class StorageUsage:
    """What a collection stores against the quota an operator gave it.

    `used_bytes` counts each distinct stored object once, for live documents. Content of a deleted
    document is not counted, and neither is an object that was written but never recorded; both are
    removed by reconciliation. `max_bytes` is None when the collection has no limit."""

    used_bytes: int
    max_bytes: int | None

    @property
    def remaining(self) -> int | None:
        return None if self.max_bytes is None else max(0, self.max_bytes - self.used_bytes)

    @property
    def ratio(self) -> float | None:
        return None if self.max_bytes is None else self.used_bytes / self.max_bytes


@dataclass(frozen=True)
class Capacity:
    """How many volumes an object store has made and may make.

    The store grows in batches of volumes, so a count at the limit means no volume can be added.
    Writes can still succeed until the free space in the volumes it has runs out.
    """

    volumes: int
    max_volumes: int

    @property
    def ratio(self) -> float:
        """Share of the volume limit in use (0 when the limit is unknown)."""
        return self.volumes / self.max_volumes if self.max_volumes else 0.0

    @property
    def at_limit(self) -> bool:
        return self.max_volumes > 0 and self.volumes >= self.max_volumes


class ObjectStore(Protocol):
    async def put(
        self,
        collection_id: UUID,
        content: AsyncIterable[bytes],
        on_digest: Callable[[ObjectRef], Awaitable[None]] | None = None,
    ) -> StoredObject:
        """Store the content whole or not at all. Safe to repeat.

        `on_digest` is awaited once the content has been read and its name is known, before
        anything is written. A caller uses it to take a lock on that name that it keeps until the
        object is recorded; if it raises, nothing is written."""
        ...

    def get(self, ref: ObjectRef) -> AsyncIterator[bytes]:
        """Stream the content. Raises IntegrityError at the end if it does not match its name,
        so a caller must not act on the data until the stream has finished."""
        ...

    async def stat(self, ref: ObjectRef) -> StoredObject | None: ...

    async def check(self) -> None:
        """Raise DependencyUnavailableError unless these credentials work."""
        ...

    async def close(self) -> None: ...

    async def delete(self, ref: ObjectRef) -> None:
        """Remove the object. Removing a missing object succeeds."""
        ...

    async def delete_many(self, refs: Sequence[ObjectRef]) -> None:
        """Remove the objects in as few calls as the store allows. Missing ones are not an error."""
        ...

    def list(self, collection_id: UUID) -> AsyncIterator[StoredObject]: ...

    async def discard_partial_uploads(self, collection_id: UUID, before: datetime) -> int:
        """Free space held by uploads started before the given time and never finished."""
        ...


class StoreResolver(Protocol):
    """Hands out the store for a trust group, with the credential of one role.

    There is no default group and no fallback credential: a missing group or key raises
    StorageNotConfiguredError, which is a configuration problem and is not retried."""

    async def for_group(self, group: str, role: StoreRole) -> ObjectStore: ...

    async def for_collection(self, collection_id: UUID, role: StoreRole) -> ObjectStore:
        """The store of the collection's assigned group. Raises StorageNotConfiguredError if
        the collection has none."""
        ...


# Raises if the lock is no longer held, for example because its database connection was lost.
StillHeld = Callable[[], Awaitable[None]]


class CollectionLock(Protocol):
    """A held collection lock. Called, it checks that the lock is still held. It also holds locks
    on single objects for as long as it is held, which is what lets saves and deletions of
    different content proceed together."""

    async def __call__(self) -> None: ...

    async def lock_object(self, key: str) -> None:
        """Wait, for a bounded time, for the lock on one object. Raises ConflictError if it is not
        free in time: another save of the same content, or a deletion of it, holds it."""
        ...

    async def try_lock_objects(self, keys: Sequence[str]) -> set[str]:
        """Take the lock of each object that is free, without waiting, and return those taken."""
        ...


class DocumentRegistry(Protocol):
    """What storage consistency needs from the record of documents."""

    async def register_version(self, version: NewVersion) -> RegisteredVersion: ...

    async def referenced_object_keys(
        self, collection_id: UUID, deleted_since: datetime | None = None
    ) -> set[str]:
        """Keys of every version of every live document, and of documents deleted after
        `deleted_since`."""
        ...

    async def referenced_among(
        self, collection_id: UUID, keys: Sequence[str], deleted_since: datetime | None = None
    ) -> set[str]:
        """Those of `keys` that a live document, or one deleted after `deleted_since`, refers to."""
        ...

    async def trust_group(self, collection_id: UUID) -> str:
        """The collection's group. Raises StorageNotConfiguredError if it has none."""
        ...

    async def storage_usage(self, collection_id: UUID) -> StorageUsage: ...

    async def object_in_use(self, collection_id: UUID, object_key: str) -> bool:
        """Whether any version that is not withdrawn still refers to the object."""
        ...

    async def record_sizes(self, collection_id: UUID, sizes: Mapping[str, int]) -> None:
        """Fill in the size of stored objects whose versions were recorded without one."""
        ...

    async def pending_cleanup_group(self, collection_id: UUID) -> str | None:
        """The group a reassigned collection left, while objects may remain there."""
        ...

    async def switch_trust_group(self, collection_id: UUID, group: str, actor: str) -> None:
        """Move the collection to another group and remember the old one for cleanup."""
        ...

    async def finish_cleanup(self, collection_id: UUID, actor: str) -> None: ...

    def reconcile_priority(self, collection_id: UUID) -> AbstractAsyncContextManager[None]:
        """While held, new saves of the collection wait (a bounded time) so that in-flight ones can
        finish and an exclusive lock can be taken. Raises ConflictError if another holder exists."""
        ...

    def collection_lock(
        self, collection_id: UUID, *, exclusive: bool
    ) -> AbstractAsyncContextManager[CollectionLock]:
        """Held shared while storing and registering or removing unused objects (each under the lock
        of that object), exclusively while moving a collection.

        A shared holder waits. An exclusive request never waits, so that it cannot queue ahead
        of new saves: it raises ConflictError if the collection is in use."""
        ...
