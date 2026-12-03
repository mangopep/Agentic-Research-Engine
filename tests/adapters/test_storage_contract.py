"""Names, error mapping and the consistency service, without a server."""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from rag_engine.adapters.s3_store import _translated
from rag_engine.engine.core import errors
from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.storage import ObjectRef, StoredObject
from rag_engine.engine.services.vault import DocumentVault

COLLECTION = uuid4()
NOW = datetime(2026, 1, 10, tzinfo=UTC)


@pytest.mark.parametrize("digest", ["", "A" * 64, "a" * 63, "a" * 65, "../" + "a" * 61, "g" * 64])
def test_a_name_is_only_ever_a_digest(digest: str) -> None:
    with pytest.raises(errors.InvalidInputError):
        ObjectRef(COLLECTION, digest)


def test_the_key_starts_with_the_collection() -> None:
    assert ObjectRef(COLLECTION, "a" * 64).key == f"{COLLECTION}/{'a' * 64}"


def rejected(code: str, status: int) -> ClientError:
    response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}
    return ClientError(response, "PutObject")


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject"), errors.NotFoundError),
        (ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject"), errors.PermissionDeniedError),
        (ClientError({"Error": {"Code": "SlowDown"}}, "GetObject"), errors.DependencyUnavailableError),
        (rejected("InternalError", 500), errors.DependencyUnavailableError),
        (rejected("InvalidArgument", 400), errors.DependencyFailedError),
        (rejected("RequestTimeTooSkewed", 400), errors.DependencyUnavailableError),
        (EndpointConnectionError(endpoint_url="http://secret-host"), errors.DependencyUnavailableError),
        (TimeoutError(), errors.DependencyUnavailableError),
    ],
)
def test_library_errors_become_engine_errors(raised: Exception, expected: type[errors.EngineError]) -> None:
    with pytest.raises(expected) as caught, _translated():
        raise raised
    assert "secret-host" not in caught.value.detail


class Records:
    """A registry and store in memory, enough to observe ordering and locking."""

    def __init__(self) -> None:
        self.objects: dict[str, datetime] = {}
        self.referenced: set[str] = set()
        self.events: list[str] = []
        self.fail_registration = False

    async def put(self, collection_id: UUID, content: AsyncIterable[bytes]) -> StoredObject:
        data = b"".join([piece async for piece in content])
        ref = ObjectRef(collection_id, f"{len(data):064x}")
        self.objects[ref.key] = NOW
        self.events.append("put")
        return StoredObject(ref, len(data), NOW)

    async def register_version(self, version: NewVersion) -> RegisteredVersion:
        if self.fail_registration:
            raise errors.DependencyUnavailableError("database is unavailable")
        assert version.object_key
        self.referenced.add(version.object_key)
        self.events.append("register")
        return RegisteredVersion(uuid4(), uuid4(), False)

    async def referenced_object_keys(self, collection_id: UUID) -> set[str]:
        return set(self.referenced)

    @asynccontextmanager
    async def collection_lock(self, collection_id: UUID, *, exclusive: bool) -> AsyncIterator[None]:
        self.events.append("lock exclusive" if exclusive else "lock shared")
        yield
        self.events.append("unlock")

    async def list(self, collection_id: UUID) -> AsyncIterator[StoredObject]:
        for key, modified in list(self.objects.items()):
            yield StoredObject(ObjectRef(collection_id, key.split("/")[1]), 1, modified)

    async def delete(self, ref: ObjectRef) -> None:
        del self.objects[ref.key]

    async def discard_partial_uploads(self, collection_id: UUID, before: datetime) -> int:
        self.events.append(f"discard before {before.date()}")
        return 0

    def get(self, ref: ObjectRef) -> AsyncIterator[bytes]:
        raise NotImplementedError

    async def stat(self, ref: ObjectRef) -> StoredObject | None:
        raise NotImplementedError


async def body(data: bytes) -> AsyncIterator[bytes]:
    yield data


def describe(ref: ObjectRef) -> NewVersion:
    return NewVersion(ref.collection_id, "test", "a", ref.sha256, "p", "c", NOW, object_key=ref.key)


def test_content_is_stored_before_it_is_recorded_under_a_shared_lock() -> None:
    records = Records()
    asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"x"), describe))
    assert records.events == ["lock shared", "put", "register", "unlock"]


def test_reconciling_removes_only_old_unused_objects_and_reports_missing_ones() -> None:
    records = Records()
    old, recent, used = (f"{COLLECTION}/{n:064x}" for n in (1, 2, 3))
    lost = f"{COLLECTION}/{4:064x}"
    records.objects = {old: NOW - timedelta(days=2), recent: NOW, used: NOW - timedelta(days=9)}
    records.referenced = {used, lost}
    vault = DocumentVault(records, records, now=lambda: NOW)
    result = asyncio.run(vault.reconcile(COLLECTION))
    assert (result.removed, result.missing) == ((old,), (lost,))
    assert set(records.objects) == {recent, used}
    assert records.events[:2] == ["lock exclusive", "discard before 2026-01-09"]


def test_a_failed_record_leaves_an_unused_object_that_is_later_removed() -> None:
    records = Records()
    records.fail_registration = True
    vault = DocumentVault(records, records, now=lambda: NOW + timedelta(days=2))
    with pytest.raises(errors.DependencyUnavailableError):
        asyncio.run(vault.save(COLLECTION, body(b"x"), describe))
    assert len(records.objects) == 1
    assert len(asyncio.run(vault.reconcile(COLLECTION)).removed) == 1
    assert records.objects == {}
