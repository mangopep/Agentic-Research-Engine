"""Undoing what rights no longer allow, in the stored documents.

What exists today: stored content and the chunks of extracted text. Embeddings, index entries,
quotation and serving belong to stages that are not built yet. Each of those actions is recorded
as applied only because there is nothing of that kind to remove, which is logged, so the day such
a stage exists it must be added to `HANDLERS`: `test_every_action_has_a_decision` fails until it is.
"""

import logging
from collections.abc import Collection, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Protocol
from uuid import UUID

from rag_engine.engine.core.rights import Action
from rag_engine.engine.core.storage import ObjectRef, StoreResolver, StoreRole

log = logging.getLogger("rag_engine.rights")

# Actions with nothing to remove yet, and why. A stage that creates such data must replace its entry.
NOTHING_YET = {
    Action.DELETE_EMBEDDINGS: "no embedding stage exists",
    Action.REMOVE_FROM_INDEX: "no search index exists",
    Action.STOP_QUOTING: "nothing quotes documents yet",
    Action.STOP_SERVING: "documents are not served",
    Action.DISABLE_COMMERCIAL: "no commercial use is configured",
}
HANDLED = {Action.DELETE_STORED_CONTENT, Action.DELETE_EXTRACTED_TEXT}


class StoredVersionLike(Protocol):
    @property
    def collection_id(self) -> UUID: ...

    @property
    def version_id(self) -> UUID: ...

    @property
    def object_key(self) -> str | None: ...


class Documents(Protocol):
    async def versions_of(
        self, source: str, external_id: str, revision: str | None
    ) -> Sequence[StoredVersionLike]: ...

    async def drop_extracted(self, version_id: UUID) -> None: ...

    async def withdraw_version(self, version_id: UUID) -> str | None: ...

    async def object_in_use(self, collection_id: UUID, object_key: str) -> bool: ...

    def collection_lock(
        self, collection_id: UUID, *, exclusive: bool
    ) -> AbstractAsyncContextManager[object]: ...


class DocumentDeletionSink:
    """Implements `DeletionSink` for the document records and the object store."""

    def __init__(self, documents: Documents, stores: StoreResolver) -> None:
        self._documents = documents
        self._stores = stores

    async def apply(
        self, source: str, external_id: str, revision: str | None, actions: Collection[Action]
    ) -> None:
        wanted = set(actions)
        for action in wanted & NOTHING_YET.keys():
            log.info("nothing to remove", extra={"action": action.value, "reason": NOTHING_YET[action]})
        if not wanted & HANDLED:
            return
        for version in await self._documents.versions_of(source, external_id, revision):
            if Action.DELETE_STORED_CONTENT in wanted:
                await self._withdraw(version)
            elif Action.DELETE_EXTRACTED_TEXT in wanted:
                await self._documents.drop_extracted(version.version_id)

    async def _withdraw(self, version: StoredVersionLike) -> None:
        # The record lets go of the object first. If the process stops before the object is deleted,
        # the object is unreferenced and reconciliation removes it; the reverse order could leave a
        # record that points at nothing.
        key = await self._documents.withdraw_version(version.version_id)
        if key is None:
            return
        async with self._documents.collection_lock(version.collection_id, exclusive=True):
            if await self._documents.object_in_use(version.collection_id, key):
                return  # another revision has the same bytes and still needs them
            store = await self._stores.for_collection(version.collection_id, StoreRole.MAINTENANCE)
            await store.delete(ObjectRef(version.collection_id, key.rsplit("/", 1)[1]))
