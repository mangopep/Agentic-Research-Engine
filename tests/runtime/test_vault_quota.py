"""A refused save reports the refusal, even when removing the refused object fails.

The refusal is the answer the caller needs: it is not retried, because waiting does not help. If a failed
cleanup replaced it with a retryable error, a job would retry a save that can never succeed. The object
that could not be removed is unused, so reconciliation removes it after its grace period.
"""

import asyncio
import hashlib
from collections.abc import AsyncIterable, AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest

from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.errors import DependencyUnavailableError, StorageQuotaError
from rag_engine.engine.core.storage import ObjectRef, StorageUsage, StoredObject
from rag_engine.engine.services.vault import DocumentVault

COLLECTION = uuid4()
DATA = b"x" * 100


class Held:
    async def lock_object(self, key: str) -> None:
        return None


class Store:
    def __init__(self, delete_fails: bool) -> None:
        self.delete_fails = delete_fails
        self.deleted: list[ObjectRef] = []
        self.written: list[ObjectRef] = []

    async def put(
        self, collection_id: UUID, content: AsyncIterable[bytes], fence: Callable[[ObjectRef], Any]
    ) -> StoredObject:
        body = b"".join([piece async for piece in content])
        ref = ObjectRef(collection_id, hashlib.sha256(body).hexdigest())
        await fence(ref)
        self.written.append(ref)
        return StoredObject(ref, len(body), datetime.now(UTC))

    async def delete(self, ref: ObjectRef) -> None:
        if self.delete_fails:
            raise DependencyUnavailableError("the object store did not answer")
        self.deleted.append(ref)


class Stores:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def for_collection(self, collection_id: UUID, role: object) -> Store:
        return self.store


class Registry:
    def __init__(self, in_use: bool = False) -> None:
        self.in_use = in_use

    @asynccontextmanager
    async def collection_lock(self, collection_id: UUID, exclusive: bool = True) -> AsyncIterator[Held]:
        yield Held()

    async def storage_usage(self, collection_id: UUID) -> StorageUsage:
        return StorageUsage(used_bytes=10, max_bytes=1000)  # room at the check, refused at the record

    async def register_version(self, version: NewVersion) -> RegisteredVersion:
        raise StorageQuotaError("the content does not fit in the collection's storage quota")

    async def object_in_use(self, collection_id: UUID, key: str) -> bool:
        return self.in_use


async def pieces() -> AsyncIterator[bytes]:
    yield DATA


def describe(ref: ObjectRef) -> NewVersion:
    return NewVersion(COLLECTION, "test", "doc", ref.sha256, "p", "c", datetime.now(UTC), object_key=ref.key)


def vault(store: Store, refused: list[int], in_use: bool = False) -> DocumentVault:
    return DocumentVault(Stores(store), Registry(in_use), quota_refused=lambda: refused.append(1))  # type: ignore[arg-type]


def test_a_refused_save_removes_the_object_it_wrote() -> None:
    store, refused = Store(delete_fails=False), list[int]()
    with pytest.raises(StorageQuotaError):
        asyncio.run(vault(store, refused).save(COLLECTION, pieces(), describe))
    assert store.deleted == store.written
    assert refused == [1]


def test_a_failing_cleanup_does_not_replace_the_refusal() -> None:
    store, refused = Store(delete_fails=True), list[int]()
    with pytest.raises(StorageQuotaError):  # not DependencyUnavailableError, which a job would retry
        asyncio.run(vault(store, refused).save(COLLECTION, pieces(), describe))
    assert store.written
    assert not store.deleted  # left for reconciliation, which removes unused objects after the grace period
    assert refused == [1]


def test_an_object_another_version_uses_is_not_removed() -> None:
    store, refused = Store(delete_fails=False), list[int]()
    with pytest.raises(StorageQuotaError):
        asyncio.run(vault(store, refused, in_use=True).save(COLLECTION, pieces(), describe))
    assert not store.deleted
