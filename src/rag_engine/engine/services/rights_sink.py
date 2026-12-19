"""Undoing what rights no longer allow, in the stored documents, the embeddings and the search index.

What exists today: stored content, the chunks of extracted text, their vectors and the search index
(`REMOVE_FROM_INDEX`, `DELETE_EMBEDDINGS`, `STOP_QUOTING`). Each action is recorded as applied only when its
removal is done or when nothing of that kind exists, which is logged. Quotation by an answer, serving,
commercial use, external processing and training belong to stages that do not exist yet; the day one does it
must replace its entry in `NOTHING_YET`.

Stopping quotation removes the version from the index; the next index pass writes it again with quotation
marked as not allowed, if the rights still allow indexing.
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
    Action.STOP_SERVING: "documents are not served",
    Action.DISABLE_COMMERCIAL: "no commercial use is configured",
    Action.STOP_EXTERNAL_PROCESSING: "no external model provider is used",
    Action.EXCLUDE_FROM_TRAINING: "no model is trained on documents",
    Action.MARK_RETRACTED: "no retrieval yet: the stored decision records it and retrieval must read it",
}
HANDLED = {
    Action.DELETE_STORED_CONTENT,
    Action.DELETE_EXTRACTED_TEXT,
    Action.DELETE_DESCRIPTIVE_METADATA,
    Action.REMOVE_SOURCE_LINK,
    Action.DELETE_EMBEDDINGS,
    Action.REMOVE_FROM_INDEX,
    Action.STOP_QUOTING,
}
CONTENT_ACTIONS = {Action.DELETE_STORED_CONTENT, Action.DELETE_EXTRACTED_TEXT}
INDEX_ACTIONS = {Action.REMOVE_FROM_INDEX, Action.STOP_QUOTING}


class StoredVersionLike(Protocol):
    @property
    def collection_id(self) -> UUID: ...

    @property
    def version_id(self) -> UUID: ...

    @property
    def object_key(self) -> str | None: ...


class IndexRemover(Protocol):
    """The part of the search index this needs: removing one version's chunks. Safe to repeat."""

    async def delete_version(self, collection_id: UUID, version_id: UUID) -> int: ...


class Documents(Protocol):
    async def versions_of(
        self, source: str, external_id: str, revision: str | None
    ) -> Sequence[StoredVersionLike]: ...

    async def drop_extracted(self, version_id: UUID) -> None: ...

    async def drop_embeddings(self, version_id: UUID) -> None: ...

    async def withdraw_version(self, version_id: UUID) -> str | None: ...

    async def object_in_use(self, collection_id: UUID, object_key: str) -> bool: ...

    async def release_object(self, version_id: UUID) -> None: ...

    async def clear_descriptive_metadata(
        self, source: str, external_id: str, revision: str | None
    ) -> None: ...

    async def clear_source_link(self, source: str, external_id: str, revision: str | None) -> None: ...

    def collection_lock(
        self, collection_id: UUID, *, exclusive: bool
    ) -> AbstractAsyncContextManager[object]: ...


class DocumentDeletionSink:
    """Implements `DeletionSink` for the document records and the object store."""

    def __init__(
        self, documents: Documents, stores: StoreResolver, index: IndexRemover | None = None
    ) -> None:
        self._documents = documents
        self._stores = stores
        self._index = index  # None where no search index is configured: there is nothing in it to remove

    async def apply(
        self, source: str, external_id: str, revision: str | None, actions: Collection[Action]
    ) -> None:
        wanted = set(actions)
        for action in wanted & NOTHING_YET.keys():
            log.info("nothing to remove", extra={"action": action.value, "reason": NOTHING_YET[action]})
        if not wanted & HANDLED:
            return
        if Action.DELETE_DESCRIPTIVE_METADATA in wanted:
            await self._documents.clear_descriptive_metadata(source, external_id, revision)
        if Action.REMOVE_SOURCE_LINK in wanted:
            await self._documents.clear_source_link(source, external_id, revision)
        if wanted & (INDEX_ACTIONS | {Action.DELETE_EMBEDDINGS}):
            await self._undo_derived(source, external_id, revision, wanted)
        if not wanted & CONTENT_ACTIONS:
            return
        for version in await self._documents.versions_of(source, external_id, revision):
            if Action.DELETE_STORED_CONTENT in wanted:
                await self._withdraw(version)
            elif Action.DELETE_EXTRACTED_TEXT in wanted:
                await self._documents.drop_extracted(version.version_id)

    async def _undo_derived(
        self, source: str, external_id: str, revision: str | None, wanted: set[Action]
    ) -> None:
        """What was made from the document: its entries in the search index and its vectors."""
        for version in await self._documents.versions_of(source, external_id, revision):
            if wanted & INDEX_ACTIONS:
                if self._index is not None:
                    await self._index.delete_version(version.collection_id, version.version_id)
                else:
                    log.info("no search index is configured: nothing to remove from it")
            if Action.DELETE_EMBEDDINGS in wanted:
                await self._documents.drop_embeddings(version.version_id)

    async def _withdraw(self, version: StoredVersionLike) -> None:
        # Hide the version first, so nothing can serve it. It keeps its object key until the object
        # is really gone: a deletion that fails or is interrupted is then found and retried, instead
        # of looking finished while the content stays in storage.
        key = await self._documents.withdraw_version(version.version_id)
        if key is None:
            return
        async with self._documents.collection_lock(version.collection_id, exclusive=True):
            if not await self._documents.object_in_use(version.collection_id, key):
                store = await self._stores.for_collection(version.collection_id, StoreRole.MAINTENANCE)
                await store.delete(ObjectRef(version.collection_id, key.rsplit("/", 1)[1]))
            # Another revision with the same bytes still needs the object, or it was deleted.
            await self._documents.release_object(version.version_id)
