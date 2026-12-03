"""Keeping stored objects and document records consistent.

The two cannot share a transaction. The object is written first and recorded second, so a failure
between the two leaves an unused object, never a record without content. `reconcile` removes
unused objects later and reports any record whose content has gone.
"""

from collections.abc import AsyncIterable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.storage import DocumentRegistry, ObjectRef, ObjectStore

# Unused objects are kept this long after upload, and deleted documents this long after deletion.
DEFAULT_GRACE = timedelta(hours=24)


@dataclass(frozen=True)
class Reconciliation:
    removed: tuple[str, ...]  # unused objects that were deleted
    missing: tuple[str, ...]  # recorded keys with no object: data to restore or fetch again
    discarded: int = 0  # unfinished uploads whose parts were freed


class DocumentVault:
    def __init__(
        self,
        store: ObjectStore,
        registry: DocumentRegistry,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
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
            stored = await self._store.put(collection_id, content)
            version = describe(stored.ref)
            # Without this reference the object would later be removed as unused.
            if version.object_key != stored.ref.key or version.collection_id != collection_id:
                raise InvalidInputError("the version does not refer to the stored object")
            registered = await self._registry.register_version(version)
        return stored.ref, registered

    async def reconcile(self, collection_id: UUID, grace: timedelta = DEFAULT_GRACE) -> Reconciliation:
        """Remove what nothing needs and report what is gone. Safe to repeat or interrupt.

        Raises ConflictError if the collection is being written or reconciled: try again later.
        """
        removed: list[str] = []
        # Exclusive, so that no save is between its two steps while objects are judged unused.
        async with self._registry.collection_lock(collection_id, exclusive=True) as still_held:
            cutoff = self._now() - grace
            live = await self._registry.referenced_object_keys(collection_id)
            # A deleted document keeps its content for the grace period, counted from deletion.
            retained = await self._registry.referenced_object_keys(collection_id, deleted_since=cutoff)
            await still_held()
            discarded = await self._store.discard_partial_uploads(collection_id, cutoff)
            present: set[str] = set()
            async for stored in self._store.list(collection_id):
                key = stored.ref.key
                present.add(key)
                if key in retained or stored.modified_at > cutoff:
                    continue
                # If the lock was lost, a save may have run since the references were read.
                await still_held()
                current = await self._store.stat(stored.ref)
                if current is None or current.modified_at > cutoff:
                    continue
                await self._store.delete(stored.ref)
                removed.append(key)
        return Reconciliation(tuple(sorted(removed)), tuple(sorted(live - present)), discarded)
