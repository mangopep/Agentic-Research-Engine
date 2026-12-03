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
from rag_engine.engine.core.storage import DocumentRegistry, ObjectRef, ObjectStore

# An unused object is kept this long, which also serves as the retention of deleted documents.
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
            registered = await self._registry.register_version(describe(stored.ref))
        return stored.ref, registered

    async def reconcile(self, collection_id: UUID, grace: timedelta = DEFAULT_GRACE) -> Reconciliation:
        removed: list[str] = []
        # Exclusive, so that no save is between its two steps while objects are judged unused.
        async with self._registry.collection_lock(collection_id, exclusive=True):
            referenced = await self._registry.referenced_object_keys(collection_id)
            present: set[str] = set()
            cutoff = self._now() - grace
            discarded = await self._store.discard_partial_uploads(collection_id, cutoff)
            async for stored in self._store.list(collection_id):
                present.add(stored.ref.key)
                if stored.ref.key not in referenced and stored.modified_at <= cutoff:
                    await self._store.delete(stored.ref)
                    removed.append(stored.ref.key)
        return Reconciliation(tuple(sorted(removed)), tuple(sorted(referenced - present)), discarded)
