"""Names, error mapping and the consistency service, without a server."""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping, Sequence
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
from rag_engine.engine.core.storage import ObjectRef, StorageUsage, StoredObject, StoreRole
from rag_engine.engine.services.vault import DELETE_BATCH, LIST_PAGE, DocumentVault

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


class FakeLock:
    """What the registry's lock offers: a check that it is held, and object locks."""

    def __init__(self, records: "Records") -> None:
        self._records = records

    async def __call__(self) -> None:
        if self._records.lock_lost:
            raise errors.DependencyUnavailableError("the storage lock was lost")

    async def lock_object(self, key: str) -> None:
        self._records.events.append("lock object")
        if key in self._records.object_busy:
            raise errors.ConflictError("the object is being saved or removed by another operation")

    async def try_lock_objects(self, keys: Sequence[str]) -> set[str]:
        self._records.events.append("try object locks")
        if self._records.when_objects_are_locked:
            self._records.when_objects_are_locked()
        return {key for key in keys if key not in self._records.object_busy}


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
        self.object_busy: set[str] = set()  # objects whose lock another operation holds
        self.cleanup_group: str | None = None  # a group a reassigned collection left
        self.fail_delete = False
        self.quota: int | None = None  # the collection's byte limit
        self.sizes: dict[str, int] = {}  # recorded size of each referenced object
        self.recorded_sizes: dict[str, int] = {}  # what record_sizes was given
        self.when_objects_are_locked: Callable[[], None] | None = None  # something that happens meanwhile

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

    async def storage_usage(self, collection_id: UUID) -> StorageUsage:
        return StorageUsage(sum(self.sizes.values()), self.quota)

    async def object_in_use(self, collection_id: UUID, object_key: str) -> bool:
        return object_key in self.referenced

    async def record_sizes(self, collection_id: UUID, sizes: Mapping[str, int]) -> None:
        self.recorded_sizes.update(sizes)

    async def pending_cleanup_group(self, collection_id: UUID) -> str | None:
        return self.cleanup_group

    async def switch_trust_group(self, collection_id: UUID, group: str, actor: str) -> None: ...

    async def finish_cleanup(self, collection_id: UUID, actor: str) -> None:
        self.events.append("cleanup finished")
        self.cleanup_group = None

    async def check(self) -> None: ...

    async def close(self) -> None: ...

    async def put(
        self,
        collection_id: UUID,
        content: AsyncIterable[bytes],
        on_digest: Callable[[ObjectRef], Awaitable[None]] | None = None,
    ) -> StoredObject:
        data = b"".join([piece async for piece in content])
        ref = ObjectRef(collection_id, f"{len(data):064x}")
        if on_digest is not None:
            await on_digest(ref)
        self.objects[ref.key] = NOW
        self.events.append("put")
        return StoredObject(ref, len(data), NOW)

    async def register_version(self, version: NewVersion) -> RegisteredVersion:
        if self.fail_registration:
            raise errors.DependencyUnavailableError("database is unavailable")
        assert version.object_key
        if (
            self.quota is not None
            and version.object_key not in self.referenced
            and sum(self.sizes.values()) + version.size_bytes > self.quota
        ):
            raise errors.StorageQuotaError("does not fit")
        self.referenced.add(version.object_key)
        self.sizes[version.object_key] = version.size_bytes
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
    async def collection_lock(self, collection_id: UUID, *, exclusive: bool) -> AsyncIterator[FakeLock]:
        if exclusive and self.busy_attempts > 0:
            self.busy_attempts -= 1
            self.events.append("busy")
            raise errors.ConflictError("the collection is in use")
        self.events.append("lock exclusive" if exclusive else "lock shared")

        yield FakeLock(self)
        self.events.append("unlock")

    async def list(self, collection_id: UUID) -> AsyncIterator[StoredObject]:
        for key, modified in list(self.objects.items()):
            yield StoredObject(ObjectRef(collection_id, key.split("/")[1]), 1, modified)

    async def delete(self, ref: ObjectRef) -> None:
        del self.objects[ref.key]

    async def delete_many(self, refs: Sequence[ObjectRef]) -> None:
        if self.fail_delete:
            raise errors.DependencyUnavailableError("the object store is unavailable")
        self.events.append("delete")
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
    # The object's own lock is taken once its name is known, before anything is written, and is
    # held (inside the shared lock) until the record exists.
    assert records.events == ["lock shared", "resolve rw", "lock object", "put", "register", "unlock"]


def test_a_save_whose_object_is_locked_writes_nothing_and_says_to_try_again() -> None:
    records = Records()
    records.object_busy = {f"{COLLECTION}/{1:064x}"}  # the digest the fake gives one byte
    with pytest.raises(errors.ConflictError):
        asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"x"), describe))
    assert records.objects == {}
    assert "register" not in records.events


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
    assert records.events[:2] == ["resolve maint", "discard before 2026-01-09"]
    # Deleting never takes the collection exclusively, so saves of other content are not held up.
    assert "lock exclusive" not in records.events
    assert records.events.index("try object locks") < records.events.index("delete")


def test_an_unused_object_whose_lock_is_held_is_left_for_the_next_pass() -> None:
    records = Records()
    saving, idle = (f"{COLLECTION}/{n:064x}" for n in (1, 2))
    records.objects = {saving: NOW - timedelta(days=2), idle: NOW - timedelta(days=2)}
    records.object_busy = {saving}  # a save of this content is between writing and recording
    result = asyncio.run(DocumentVault(records, records, now=lambda: NOW).reconcile(COLLECTION))
    assert result.removed == (idle,)
    assert result.busy == 1
    assert saving in records.objects
    records.object_busy = set()
    later = asyncio.run(DocumentVault(records, records, now=lambda: NOW).reconcile(COLLECTION))
    assert later.removed == (saving,)


def test_an_object_recorded_after_it_was_judged_unused_is_not_deleted() -> None:
    """The records are read again once the object's lock is held, so a save that finished after
    the first look, and recorded the version, protects its object."""
    records = Records()
    key = f"{COLLECTION}/{1:064x}"
    records.objects = {key: NOW - timedelta(days=2)}
    records.when_objects_are_locked = lambda: records.referenced.add(key)
    result = asyncio.run(DocumentVault(records, records, now=lambda: NOW).reconcile(COLLECTION))
    assert result.removed == ()
    assert key in records.objects
    assert "delete" not in records.events


def test_a_failed_deletion_is_not_reported_as_done_and_is_found_again_next_pass() -> None:
    records = Records()
    key = f"{COLLECTION}/{1:064x}"
    records.objects = {key: NOW - timedelta(days=2)}
    records.fail_delete = True
    vault = DocumentVault(records, records, now=lambda: NOW)
    with pytest.raises(errors.DependencyUnavailableError):
        asyncio.run(vault.reconcile(COLLECTION))
    assert key in records.objects
    records.fail_delete = False
    again = asyncio.run(vault.reconcile(COLLECTION))
    assert again.removed == (key,)  # nothing was remembered, so nothing is stuck


def test_a_large_collection_is_judged_in_bounded_batches() -> None:
    records = Records()
    count = DELETE_BATCH * 2 + 1
    records.objects = {f"{COLLECTION}/{n:064x}": NOW - timedelta(days=2) for n in range(1, count + 1)}
    result = asyncio.run(DocumentVault(records, records, now=lambda: NOW).reconcile(COLLECTION))
    assert len(result.removed) == count
    assert records.events.count("try object locks") == 3


def test_a_large_collection_is_scanned_with_a_pause_after_each_page_and_batch() -> None:
    records = Records()
    count = LIST_PAGE * 2 + DELETE_BATCH + 1  # two full listing pages, then batches of 500
    records.objects = {f"{COLLECTION}/{n:064x}": NOW - timedelta(days=2) for n in range(1, count + 1)}
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    pace = timedelta(milliseconds=40)
    vault = DocumentVault(records, records, now=lambda: NOW, sleep=sleep)
    result = asyncio.run(vault.reconcile(COLLECTION, pace=pace))
    assert len(result.removed) == count
    listing_pauses = count // LIST_PAGE
    judging_pauses = -(-count // LIST_PAGE) - 1  # records are asked about a page at a time
    batches = -(-count // DELETE_BATCH)
    assert pauses == [0.04] * (listing_pauses + judging_pauses + batches - 1)  # none after the last one


def test_a_pace_of_zero_never_waits_for_anything_but_still_completes() -> None:
    records = Records()
    records.objects = {f"{COLLECTION}/{n:064x}": NOW - timedelta(days=2) for n in range(1, 4)}
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    vault = DocumentVault(records, records, now=lambda: NOW, sleep=sleep)
    assert len(asyncio.run(vault.reconcile(COLLECTION, pace=timedelta(0))).removed) == 3
    assert not any(pauses)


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
    if old_object:  # a group was left: finishing that needs the collection to itself
        records.cleanup_group = "old"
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
    assert result.removed == (f"{COLLECTION}/{'1' * 64}",)  # the old unused object
    assert records.events[0] == "resolve maint"  # listed and swept first, outside any lock or request
    assert records.events[1].startswith("discard")
    assert "priority" in records.events
    assert "cleanup finished" in records.events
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
    assert "lock exclusive" not in records.events  # it gave way without ever taking the collection


def test_a_collection_with_nothing_old_enough_to_delete_is_never_locked_or_asked_for() -> None:
    records, clock = Records(), Clock()
    records.busy_attempts = 10_000  # it would be skipped if it needed the lock
    result = asyncio.run(
        priority_vault(records, clock, old_object=False).reconcile(COLLECTION, wait=timedelta(seconds=5))
    )
    assert result.removed == ()
    assert "priority" not in records.events
    assert "lock exclusive" not in records.events


# --- byte quotas -------------------------------------------------------------------------------


def test_a_save_records_the_size_of_what_it_stored() -> None:
    records = Records()
    _, registered = asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"12345"), describe))
    assert list(records.sizes.values()) == [5]
    assert registered is not None


def test_a_collection_at_its_quota_refuses_before_writing_anything() -> None:
    records = Records()
    records.quota = 10
    records.sizes["full"] = 10
    refused: list[int] = []
    vault = DocumentVault(records, records, quota_refused=lambda: refused.append(1))
    with pytest.raises(errors.StorageQuotaError):
        asyncio.run(vault.save(COLLECTION, body(b"x"), describe))
    assert "put" not in records.events
    assert refused == [1]


def test_content_that_does_not_fit_is_removed_and_never_recorded() -> None:
    records = Records()
    records.quota = 10
    records.sizes["old"] = 6
    refused: list[int] = []
    vault = DocumentVault(records, records, quota_refused=lambda: refused.append(1))
    with pytest.raises(errors.StorageQuotaError):
        asyncio.run(vault.save(COLLECTION, body(b"12345"), describe))  # 6 + 5 > 10
    assert records.objects == {}
    assert records.referenced == set()
    assert refused == [1]
    assert "register" not in records.events


def test_content_that_fits_exactly_is_accepted() -> None:
    records = Records()
    records.quota = 10
    records.sizes["old"] = 5
    asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"12345"), describe))
    assert sum(records.sizes.values()) == 10


def test_content_already_stored_is_not_counted_twice() -> None:
    records = Records()
    records.quota = 10
    asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"12345"), describe))
    asyncio.run(
        DocumentVault(records, records).save(COLLECTION, body(b"12345"), describe)
    )  # same bytes again
    assert len(records.referenced) == 1


def test_no_quota_means_no_limit_and_no_extra_calls_before_the_write() -> None:
    records = Records()
    asyncio.run(DocumentVault(records, records).save(COLLECTION, body(b"x" * 1000), describe))
    assert records.events == ["lock shared", "resolve rw", "lock object", "put", "register", "unlock"]


def test_a_quota_refusal_is_final_not_retryable_and_reported_as_insufficient_storage() -> None:
    from rag_engine.apps.problems import STATUS  # the map from error type to HTTP status

    error = errors.StorageQuotaError("full")
    assert not isinstance(error, errors.DependencyUnavailableError)
    assert STATUS[errors.StorageQuotaError] == 507


def test_reconciliation_fills_in_sizes_for_versions_recorded_without_one() -> None:
    records = Records()
    records.referenced.add(f"{COLLECTION}/{'a' * 64}")
    records.objects[f"{COLLECTION}/{'a' * 64}"] = NOW - timedelta(days=3)
    asyncio.run(DocumentVault(records, records, now=lambda: NOW).reconcile(COLLECTION))
    assert records.recorded_sizes == {f"{COLLECTION}/{'a' * 64}": 1}
