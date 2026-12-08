"""Keeping stored objects and document records consistent.

The two cannot share a transaction. The object is written first and recorded second, so a failure
between the two leaves an unused object, never a record without content. `reconcile` removes
unused objects later and reports any record whose content has gone.
"""

import asyncio
import time
from collections.abc import AsyncIterable, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.errors import ConflictError, InvalidInputError
from rag_engine.engine.core.storage import (
    DocumentRegistry,
    ObjectRef,
    ObjectStore,
    StillHeld,
    StoredObject,
    StoreResolver,
    StoreRole,
)

# Unused objects are kept this long after upload, and deleted documents this long after deletion.
DEFAULT_GRACE = timedelta(hours=24)
RETRY_SECONDS = 0.05  # between attempts to take the exclusive lock while saves drain


@dataclass(frozen=True)
class Reconciliation:
    removed: tuple[str, ...]  # unused objects that were deleted
    missing: tuple[str, ...]  # recorded keys with no object: data to restore or fetch again
    discarded: int = 0  # unfinished uploads whose parts were freed


class DocumentVault:
    def __init__(
        self,
        stores: StoreResolver,
        registry: DocumentRegistry,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._monotonic = monotonic
        self._sleep = sleep
        self._stores = stores
        self._registry = registry
        self._now = now

    async def save(
        self,
        collection_id: UUID,
        content: AsyncIterable[bytes],
        describe: Callable[[ObjectRef], NewVersion],
    ) -> tuple[ObjectRef, RegisteredVersion]:
        """Store the content, then record the version `describe` builds for it. Safe to repeat."""
        async with self._registry.collection_lock(collection_id, exclusive=False):
            # Resolved under the lock, so that a reassignment cannot change the group mid-save.
            store = await self._stores.for_collection(collection_id, StoreRole.READ_WRITE)
            stored = await store.put(collection_id, content)
            version = describe(stored.ref)
            # Without this reference the object would later be removed as unused.
            if version.object_key != stored.ref.key or version.collection_id != collection_id:
                raise InvalidInputError("the version does not refer to the stored object")
            registered = await self._registry.register_version(version)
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
    ) -> Reconciliation:
        """Remove what nothing needs and report what is gone. Safe to repeat or interrupt.

        Raises ConflictError if the collection is being written or reconciled: try again later.

        With `wait`, a collection that is written continuously is not skipped: the reconciliation
        first asks for it, which makes new saves pause for a bounded time while the ones in flight
        finish, and takes the exclusive lock within `wait`. It still raises ConflictError if that
        does not happen in time, and releases its request either way.
        """
        # Everything slow happens without a lock or a request, so saves are not held up for it:
        # listing, freeing old unfinished uploads, and finding recorded objects that are gone.
        store = await self._stores.for_collection(collection_id, StoreRole.MAINTENANCE)
        present = {stored.ref.key: stored async for stored in store.list(collection_id)}
        cutoff = self._now() - grace
        discarded = await store.discard_partial_uploads(collection_id, cutoff)
        live = await self._registry.referenced_object_keys(collection_id)
        # A key the listing did not show may belong to a save that finished since: look before saying so.
        missing = [
            key
            for key in sorted(live - present.keys())
            if await store.stat(ObjectRef(collection_id, key.rsplit("/", 1)[1])) is None
        ]
        # A deleted document keeps its content for the grace period, counted from deletion.
        retained = await self._registry.referenced_object_keys(collection_id, deleted_since=cutoff)
        # Old and unreferenced in this snapshot. A referenced object can only become unreferenced
        # later, which is the safe direction: it is kept until the next pass.
        candidates = [s for s in present.values() if s.modified_at <= cutoff and s.ref.key not in retained]
        cleanup = await self._registry.pending_cleanup_group(collection_id) is not None
        removed: tuple[str, ...] = ()
        if candidates or cleanup:  # only deleting needs the collection to itself
            removed = await self._remove(collection_id, store, candidates, cutoff, wait)
        return Reconciliation(removed, tuple(missing), discarded)

    async def _remove(
        self,
        collection_id: UUID,
        store: ObjectStore,
        candidates: list[StoredObject],
        cutoff: datetime,
        wait: timedelta,
    ) -> tuple[str, ...]:
        if wait <= timedelta(0):
            return await self._judge(collection_id, store, candidates, cutoff)
        async with self._registry.reconcile_priority(collection_id):
            deadline = self._monotonic() + wait.total_seconds()
            while True:
                try:
                    return await self._judge(collection_id, store, candidates, cutoff)
                except ConflictError:
                    if self._monotonic() >= deadline:
                        raise
                    await self._sleep(RETRY_SECONDS)

    async def _judge(
        self, collection_id: UUID, store: ObjectStore, candidates: list[StoredObject], cutoff: datetime
    ) -> tuple[str, ...]:
        """The short part, under the exclusive lock: of the old objects found, delete those no
        record needs. Only the candidates are checked, so it takes the same time however large the
        collection is."""
        removed: list[str] = []
        # Exclusive, so that no save is between its two steps while objects are judged unused.
        async with self._registry.collection_lock(collection_id, exclusive=True) as still_held:
            retained = await self._registry.referenced_among(
                collection_id, [c.ref.key for c in candidates], cutoff
            )
            await still_held()
            for stored in candidates:
                if stored.ref.key in retained:
                    continue
                # The listing is older than the lock: look again before deleting anything.
                await still_held()
                current = await store.stat(stored.ref)
                if current is None or current.modified_at > cutoff:
                    continue
                await store.delete(stored.ref)
                removed.append(stored.ref.key)
            await self._finish_cleanup(collection_id, "reconcile", still_held)
        return tuple(sorted(removed))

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
