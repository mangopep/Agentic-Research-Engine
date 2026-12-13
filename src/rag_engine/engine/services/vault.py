"""Keeping stored objects and document records consistent.

The two cannot share a transaction. The object is written first and recorded second, so a failure
between the two leaves an unused object, never a record without content. `reconcile` removes
unused objects later and reports any record whose content has gone.
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterable, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.errors import ConflictError, InvalidInputError, StorageQuotaError
from rag_engine.engine.core.storage import (
    DocumentRegistry,
    ObjectRef,
    ObjectStore,
    StillHeld,
    StoredObject,
    StoreResolver,
    StoreRole,
)

log = logging.getLogger(__name__)

# Unused objects are kept this long after upload, and deleted documents this long after deletion.
DEFAULT_GRACE = timedelta(hours=24)
RETRY_SECONDS = 0.05  # between attempts to take the exclusive lock while saves drain
DELETE_BATCH = 500  # objects judged and removed under one set of object locks
# Listing and deleting a large collection slows the saves that run alongside it, even without any
# lock: on a trial with 33,000 objects, saves took 132 ms at the 95th percentile during a listing
# against 22 ms without one. A short pause after each page keeps the scan from crowding them out
# (38 ms with 250 ms per 1,000 objects on 80,000 objects). The scan takes longer; nothing waits for it.
LIST_PAGE = 1000
DEFAULT_PACE = timedelta(milliseconds=250)


@dataclass(frozen=True)
class Reconciliation:
    removed: tuple[str, ...]  # unused objects that were deleted
    missing: tuple[str, ...]  # recorded keys with no object: data to restore or fetch again
    discarded: int = 0  # unfinished uploads whose parts were freed
    busy: int = 0  # unused objects left for the next pass because a save of the same content was running


class DocumentVault:
    def __init__(
        self,
        stores: StoreResolver,
        registry: DocumentRegistry,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        quota_refused: Callable[[], None] | None = None,
    ) -> None:
        self._quota_refused = quota_refused  # for a metric: called when a save is refused for quota
        self._monotonic = monotonic
        self._sleep = sleep
        self._stores = stores
        self._registry = registry
        self._now = now

    def _refused(self) -> None:
        if self._quota_refused is not None:
            self._quota_refused()

    async def save(
        self,
        collection_id: UUID,
        content: AsyncIterable[bytes],
        describe: Callable[[ObjectRef], NewVersion],
    ) -> tuple[ObjectRef, RegisteredVersion]:
        """Store the content, then record the version `describe` builds for it. Safe to repeat."""
        async with self._registry.collection_lock(collection_id, exclusive=False) as held:
            # Resolved under the lock, so that a reassignment cannot change the group mid-save.
            store = await self._stores.for_collection(collection_id, StoreRole.READ_WRITE)

            async def fence(ref: ObjectRef) -> None:
                # Held until the version is recorded: a deletion of this content cannot fall between
                # the object being written and the record that needs it.
                await held.lock_object(ref.key)

            usage = await self._registry.storage_usage(collection_id)
            if usage.max_bytes is not None and usage.used_bytes >= usage.max_bytes:
                self._refused()
                raise StorageQuotaError("the collection has reached its storage quota")
            stored = await store.put(collection_id, content, fence)
            version = describe(stored.ref)
            if version.size_bytes == 0:
                version = replace(version, size_bytes=stored.size)
            # Without this reference the object would later be removed as unused.
            if version.object_key != stored.ref.key or version.collection_id != collection_id:
                raise InvalidInputError("the version does not refer to the stored object")
            try:
                registered = await self._registry.register_version(version)
            except StorageQuotaError:
                # The record refused it, atomically, because the collection would pass its quota. The
                # object's lock is held, so no other save or reconciliation is using it: remove it now,
                # unless another version already refers to it.
                try:
                    if not await self._registry.object_in_use(collection_id, stored.ref.key):
                        await store.delete(stored.ref)
                except Exception:
                    # The refusal is the answer. A failed cleanup must not replace it, or a job would
                    # retry a save that can never succeed. The object is unused, so reconciliation
                    # removes it after its grace period.
                    log.warning("could not remove an object a refused save wrote; reconciliation will")
                self._refused()
                raise
        return stored.ref, registered

    async def require_storage(self, collection_id: UUID) -> None:
        """Raise unless the collection has a group whose key works. Call it before accepting work
        that will store content, so that a configuration problem is refused up front instead of
        failing, and being retried, later."""
        store = await self._stores.for_collection(collection_id, StoreRole.READ_WRITE)
        await store.check()

    async def assign(self, collection_id: UUID, group: str) -> None:
        """Check that `group` can be used, before a collection is given to it."""
        store = await self._stores.for_group(group, StoreRole.READ_WRITE)
        await store.check()

    async def reconcile(
        self,
        collection_id: UUID,
        grace: timedelta = DEFAULT_GRACE,
        *,
        wait: timedelta = timedelta(0),
        pace: timedelta = DEFAULT_PACE,
    ) -> Reconciliation:
        """Remove what nothing needs and report what is gone. Safe to repeat or interrupt.

        Raises ConflictError if the collection is being written or reconciled: try again later.

        With `wait`, a collection that is written continuously is not skipped: the reconciliation
        first asks for it, which makes new saves pause for a bounded time while the ones in flight
        finish, and takes the exclusive lock within `wait`. It still raises ConflictError if that
        does not happen in time, and releases its request either way.

        `pace` is the pause after each page of objects listed or batch deleted, so that a large
        collection is scanned without slowing the saves that run at the same time.
        """
        # Everything slow happens without a lock or a request, so saves are not held up for it:
        # listing, freeing old unfinished uploads, and finding recorded objects that are gone.
        store = await self._stores.for_collection(collection_id, StoreRole.MAINTENANCE)
        present: dict[str, StoredObject] = {}
        async for stored in store.list(collection_id):
            present[stored.ref.key] = stored
            if len(present) % LIST_PAGE == 0:
                await self._sleep(pace.total_seconds())
        cutoff = self._now() - grace
        discarded = await store.discard_partial_uploads(collection_id, cutoff)
        live = await self._registry.referenced_object_keys(collection_id)
        # A key the listing did not show may belong to a save that finished since: look before saying so.
        missing = [
            key
            for key in sorted(live - present.keys())
            if await store.stat(ObjectRef(collection_id, key.rsplit("/", 1)[1])) is None
        ]
        # Versions recorded before sizes were kept have 0; the listing knows the real size.
        sizes = {key: present[key].size for key in live if key in present}
        keys = list(sizes)
        for start in range(0, len(keys), LIST_PAGE):
            await self._registry.record_sizes(
                collection_id, {k: sizes[k] for k in keys[start : start + LIST_PAGE]}
            )
        # Old and unreferenced in this snapshot. A referenced object can only become unreferenced
        # later, which is the safe direction: it is kept until the next pass. A deleted document
        # keeps its content for the grace period, counted from deletion. The records are asked about
        # one page of keys at a time, with a pause, instead of reading every recorded key at once.
        old = [s for s in present.values() if s.modified_at <= cutoff]
        candidates: list[StoredObject] = []
        for start in range(0, len(old), LIST_PAGE):
            page = old[start : start + LIST_PAGE]
            retained = await self._registry.referenced_among(collection_id, [s.ref.key for s in page], cutoff)
            candidates.extend(s for s in page if s.ref.key not in retained)
            if start + LIST_PAGE < len(old):
                await self._sleep(pace.total_seconds())
        removed: tuple[str, ...] = ()
        busy = 0
        if candidates:
            removed, busy = await self._delete_unused(collection_id, candidates, cutoff, pace)
        if await self._registry.pending_cleanup_group(collection_id) is not None:
            await self._cleanup(collection_id, wait)  # leaving a trust group needs the collection to itself
        return Reconciliation(removed, tuple(missing), discarded, busy)

    async def _delete_unused(
        self, collection_id: UUID, candidates: list[StoredObject], cutoff: datetime, pace: timedelta
    ) -> tuple[tuple[str, ...], int]:
        """Delete the old objects no record needs, without holding up saves of other content.

        Each batch runs under the collection lock held shared, which is what keeps the group from
        changing, and under the lock of every object in it that is free. An object whose lock is
        taken is being saved right now: it is about to be recorded, so it is left. For the rest the
        records are read again with the locks held, which is the read a save's record cannot slip
        past, and only objects still unused are deleted."""
        removed: list[str] = []
        busy = 0
        for start in range(0, len(candidates), DELETE_BATCH):
            batch = candidates[start : start + DELETE_BATCH]
            async with self._registry.collection_lock(collection_id, exclusive=False) as held:
                store = await self._stores.for_collection(collection_id, StoreRole.MAINTENANCE)
                taken = await held.try_lock_objects([c.ref.key for c in batch])
                busy += len(batch) - len(taken)
                retained = await self._registry.referenced_among(collection_id, sorted(taken), cutoff)
                await held()
                unused = [c.ref for c in batch if c.ref.key in taken and c.ref.key not in retained]
                if unused:
                    await store.delete_many(unused)
                    removed.extend(ref.key for ref in unused)
            if start + DELETE_BATCH < len(candidates):
                await self._sleep(pace.total_seconds())
        return tuple(sorted(removed)), busy

    async def _cleanup(self, collection_id: UUID, wait: timedelta) -> None:
        """Finish what a reassignment left behind. Needs the collection to itself."""
        if wait <= timedelta(0):
            await self._exclusive_cleanup(collection_id)
            return
        async with self._registry.reconcile_priority(collection_id):
            deadline = self._monotonic() + wait.total_seconds()
            while True:
                try:
                    await self._exclusive_cleanup(collection_id)
                    return
                except ConflictError:
                    if self._monotonic() >= deadline:
                        raise
                    await self._sleep(RETRY_SECONDS)

    async def _exclusive_cleanup(self, collection_id: UUID) -> None:
        async with self._registry.collection_lock(collection_id, exclusive=True) as still_held:
            await self._finish_cleanup(collection_id, "reconcile", still_held)

    async def reassign(self, collection_id: UUID, group: str, actor: str) -> None:
        """Move the collection's objects to another trust group. Safe to repeat after a failure.

        Copy and verify first, then switch the record, then remove the old copy. Everything runs
        under the exclusive lock, so no save sees a half-moved collection. A failure before the
        switch removes the copies already made, and if that fails too the next attempt copies
        again. A failure after the switch leaves the old group recorded as pending cleanup, which
        the next reconciliation finishes. Raises ConflictError if the collection is in use.
        """
        async with self._registry.collection_lock(collection_id, exclusive=True) as still_held:
            source = await self._registry.trust_group(collection_id)
            if source == group:
                return
            if await self._registry.pending_cleanup_group(collection_id):
                raise ConflictError("the previous reassignment has not been cleaned up")
            old = await self._stores.for_group(source, StoreRole.MAINTENANCE)
            new = await self._stores.for_group(group, StoreRole.READ_WRITE)
            await new.check()
            try:
                async for stored in old.list(collection_id):
                    await still_held()
                    copied = await new.put(collection_id, old.get(stored.ref))  # verifies the digest
                    if copied.ref != stored.ref:
                        raise ConflictError("an object changed while it was being copied")
                for key in await self._registry.referenced_object_keys(collection_id):
                    ref = ObjectRef(collection_id, key.rsplit("/", 1)[1])
                    # Recorded content that was already missing stays missing and is reported.
                    if await new.stat(ref) is None and await old.stat(ref) is not None:
                        raise ConflictError("a copied object is not present in the new group")
                await still_held()
                await self._registry.switch_trust_group(collection_id, group, actor)
            except BaseException:
                await self._discard_copies(collection_id, source, new)
                raise
            await self._finish_cleanup(collection_id, actor, still_held)

    async def _discard_copies(self, collection_id: UUID, source: str, new: ObjectStore) -> None:
        """Remove the copies a failed reassignment made. Only while the record still names the
        source: if it cannot be read, or names the new group, the copies are the live ones."""
        with suppress(Exception):
            if await self._registry.trust_group(collection_id) != source:
                return
            async for stored in new.list(collection_id):
                await new.delete(stored.ref)
            await new.discard_partial_uploads(collection_id, self._now() + timedelta(minutes=1))

    async def _finish_cleanup(self, collection_id: UUID, actor: str, still_held: StillHeld) -> None:
        """Remove what is left in the group a collection left. Needs the exclusive lock."""
        previous = await self._registry.pending_cleanup_group(collection_id)
        if previous is None:
            return
        old = await self._stores.for_group(previous, StoreRole.MAINTENANCE)
        new = await self._stores.for_collection(collection_id, StoreRole.MAINTENANCE)
        async for stored in old.list(collection_id):
            await still_held()
            # Never delete the only copy, even if the new group lost it meanwhile.
            if await new.stat(stored.ref) is not None:
                await old.delete(stored.ref)
        await old.discard_partial_uploads(collection_id, self._now() + timedelta(minutes=1))
        remaining = [item async for item in old.list(collection_id)]
        if not remaining:
            await self._registry.finish_cleanup(collection_id, actor)
