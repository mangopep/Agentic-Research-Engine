"""Names, error mapping and the consistency service, without a server."""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from rag_engine.adapters.s3_store import _translated
from rag_engine.engine.core import errors
from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.storage import ObjectRef, StillHeld, StoredObject, StoreRole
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
    """A registry and store in memory, enough to observe ordering and locking.

    It is also the resolver: every collection is in one group."""

    def __init__(self) -> None:
        self.objects: dict[str, datetime] = {}
        self.referenced: set[str] = set()
        self.events: list[str] = []
        self.fail_registration = False
        self.deleted: dict[str, datetime] = {}
        self.lock_lost = False
        self.priority_busy = False
        self.busy_attempts = 0  # how many exclusive attempts find the collection in use

    async def for_collection(self, collection_id: UUID, role: StoreRole) -> "Records":
        self.events.append(f"resolve {role.value}")
        return self

    async def for_group(self, group: str, role: StoreRole) -> "Records":
        return self

    async def referenced_among(
        self, collection_id: UUID, keys: Sequence[str], deleted_since: datetime | None = None
    ) -> set[str]:
        return set(keys) & await self.referenced_object_keys(collection_id, deleted_since)

    async def trust_group(self, collection_id: UUID) -> str:
        return "red"

    async def pending_cleanup_group(self, collection_id: UUID) -> str | None:
        return None

    async def switch_trust_group(self, collection_id: UUID, group: str, actor: str) -> None: ...

    async def finish_cleanup(self, collection_id: UUID, actor: str) -> None: ...

    async def check(self) -> None: ...

    async def close(self) -> None: ...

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

    async def referenced_object_keys(
        self, collection_id: UUID, deleted_since: datetime | None = None
    ) -> set[str]:
        retained = {k for k, at in self.deleted.items() if deleted_since and at > deleted_since}
        return set(self.referenced) | retained

    @asynccontextmanager
    async def reconcile_priority(self, collection_id: UUID) -> AsyncIterator[None]:
        if self.priority_busy:
            raise errors.ConflictError("the collection is already being reconciled")
        self.events.append("priority")
        try:
            yield
        finally:
            self.events.append("priority released")

    @asynccontextmanager
    async def collection_lock(self, collection_id: UUID, *, exclusive: bool) -> AsyncIterator[StillHeld]:
        if exclusive and self.busy_attempts > 0:
            self.busy_attempts -= 1
            self.events.append("busy")
            raise errors.ConflictError("the collection is in use")
        self.events.append("lock exclusive" if exclusive else "lock shared")

        async def still_held() -> None:
            if self.lock_lost:
                raise errors.DependencyUnavailableError("the storage lock was lost")

        yield still_held
        self.events.append("unlock")

    async def list(self, collection_id: UUID) -> AsyncIterator[StoredObject]:
        for key, modified in list(self.objects.items()):
            yield StoredObject(ObjectRef(collection_id, key.split("/")[1]), 1, modified)

    async def delete(self, ref: ObjectRef) -> None:
        del self.objects[ref.key]

    async def delete_many(self, refs: Sequence[ObjectRef]) -> None:
        for ref in refs:
            self.objects.pop(ref.key, None)

    async def discard_partial_uploads(self, collection_id: UUID, before: datetime) -> int:
        self.events.append(f"discard before {before.date()}")
        return 0

    def get(self, ref: ObjectRef) -> AsyncIterator[bytes]:
        raise NotImplementedError

    async def stat(self, ref: ObjectRef) -> StoredObject | None:
        modified = self.objects.get(ref.key)
        return StoredObject(ref, 1, modified) if modified else None


async def body(data: bytes) -> AsyncIterator[bytes]:
    yield data


def describe(ref: ObjectRef) -> NewVersion:
    return NewVersion(ref.collection_id, "test", "a", ref.sha256, "p", "c", NOW, object_key=ref.key)


def test_content_is_stored_before_it_is_recorded_under_a_shared_lock() -> None:
    records = Records()
    asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"x"), describe))
    assert records.events == ["lock shared", "resolve rw", "put", "register", "unlock"]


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
    assert records.events[:3] == ["resolve maint", "discard before 2026-01-09", "lock exclusive"]


def test_a_failed_record_leaves_an_unused_object_that_is_later_removed() -> None:
    records = Records()
    records.fail_registration = True
    vault = DocumentVault(records, records, now=lambda: NOW + timedelta(days=2))
    with pytest.raises(errors.DependencyUnavailableError):
        asyncio.run(vault.save(COLLECTION, body(b"x"), describe))
    assert len(records.objects) == 1
    assert len(asyncio.run(vault.reconcile(COLLECTION)).removed) == 1
    assert records.objects == {}


def test_a_deleted_document_keeps_its_content_for_the_grace_period_after_deletion() -> None:
    records = Records()
    recent, old = (f"{COLLECTION}/{n:064x}" for n in (1, 2))
    records.objects = {recent: NOW - timedelta(days=30), old: NOW - timedelta(days=30)}
    records.deleted = {recent: NOW - timedelta(seconds=1), old: NOW - timedelta(days=2)}
    result = asyncio.run(DocumentVault(records, records, now=lambda: NOW).reconcile(COLLECTION))
    assert (result.removed, result.missing) == ((old,), ())


def test_nothing_more_is_removed_once_the_lock_is_lost() -> None:
    records = Records()
    records.objects = {f"{COLLECTION}/{1:064x}": NOW - timedelta(days=9)}
    records.lock_lost = True
    with pytest.raises(errors.DependencyUnavailableError):
        asyncio.run(DocumentVault(records, records, now=lambda: NOW).reconcile(COLLECTION))
    assert len(records.objects) == 1


@pytest.mark.parametrize(
    "change", [{"object_key": None}, {"object_key": "other"}, {"collection_id": uuid4()}]
)
def test_a_record_that_does_not_refer_to_the_object_is_refused(change: dict[str, Any]) -> None:
    records = Records()

    def wrong(ref: ObjectRef) -> NewVersion:
        return replace(describe(ref), **change)

    with pytest.raises(errors.InvalidInputError):
        asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"x"), wrong))
    assert "register" not in records.events


# --- reconciliation that cannot be starved ------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def priority_vault(records: Records, clock: Clock, old_object: bool = True) -> DocumentVault:
    if old_object:  # something old enough to judge, so that the collection has to be locked
        records.objects[f"{COLLECTION}/{'1' * 64}"] = NOW - timedelta(days=3)
    return DocumentVault(records, records, now=lambda: NOW, monotonic=clock.monotonic, sleep=clock.sleep)


def test_without_a_wait_a_busy_collection_is_skipped_at_once_as_before() -> None:
    records, clock = Records(), Clock()
    records.busy_attempts = 1
    with pytest.raises(errors.ConflictError):
        asyncio.run(priority_vault(records, clock).reconcile(COLLECTION))
    assert "priority" not in records.events
    assert clock.slept == []


def test_with_a_wait_the_collection_is_asked_for_and_taken_once_the_saves_in_flight_finish() -> None:
    records, clock = Records(), Clock()
    records.busy_attempts = 3
    result = asyncio.run(priority_vault(records, clock).reconcile(COLLECTION, wait=timedelta(seconds=5)))
    assert result.removed == (f"{COLLECTION}/{'1' * 64}",)  # the old unused object, once the lock was taken
    assert records.events[0] == "resolve maint"  # listed and swept first, outside any lock or request
    assert records.events[1].startswith("discard")
    assert records.events[2] == "priority"
    assert records.events.count("busy") == 3
    assert records.events[-1] == "priority released"  # the request is always released
    assert len(clock.slept) == 3  # it retried, with a pause between attempts


def test_the_wait_is_bounded_and_the_request_is_released_when_it_runs_out() -> None:
    records, clock = Records(), Clock()
    records.busy_attempts = 10_000
    with pytest.raises(errors.ConflictError):
        asyncio.run(priority_vault(records, clock).reconcile(COLLECTION, wait=timedelta(seconds=1)))
    assert records.events[-1] == "priority released"
    assert clock.now >= 1.0  # it waited the whole time and no longer
    assert clock.now < 1.2


def test_a_second_reconciliation_of_the_same_collection_gives_way() -> None:
    records, clock = Records(), Clock()
    records.priority_busy = True
    with pytest.raises(errors.ConflictError, match="already being reconciled"):
        asyncio.run(priority_vault(records, clock).reconcile(COLLECTION, wait=timedelta(seconds=5)))
    assert records.events[0] == "resolve maint"
    assert len(records.events) == 2  # it only looked: no lock was taken and nothing was deleted


def test_a_collection_with_nothing_old_enough_to_delete_is_never_locked_or_asked_for() -> None:
    records, clock = Records(), Clock()
    records.busy_attempts = 10_000  # it would be skipped if it needed the lock
    result = asyncio.run(
        priority_vault(records, clock, old_object=False).reconcile(COLLECTION, wait=timedelta(seconds=5))
    )
    assert result.removed == ()
    assert "priority" not in records.events
    assert "lock exclusive" not in records.events
