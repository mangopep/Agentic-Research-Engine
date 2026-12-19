"""What a withdrawn right removes: the sink clears exactly what each action names, and nothing more."""

import asyncio
from collections.abc import Collection, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from rag_engine.engine.core.rights import Action
from rag_engine.engine.services.rights_sink import DocumentDeletionSink


class Documents:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    versions: Sequence[Any] = ()

    async def versions_of(self, source: str, external_id: str, revision: str | None) -> Sequence[Any]:
        self.calls.append(("versions_of", (source, external_id, revision)))
        return self.versions

    async def drop_extracted(self, version_id: UUID) -> None:
        self.calls.append(("drop_extracted", (version_id,)))

    async def drop_embeddings(self, version_id: UUID) -> None:
        self.calls.append(("drop_embeddings", (version_id,)))

    async def withdraw_version(self, version_id: UUID) -> str | None:
        return None

    async def object_in_use(self, collection_id: UUID, object_key: str) -> bool:
        return False

    async def release_object(self, version_id: UUID) -> None: ...

    async def clear_descriptive_metadata(self, source: str, external_id: str, revision: str | None) -> None:
        self.calls.append(("clear_descriptive_metadata", (source, external_id, revision)))

    async def clear_source_link(self, source: str, external_id: str, revision: str | None) -> None:
        self.calls.append(("clear_source_link", (source, external_id, revision)))

    @asynccontextmanager
    async def collection_lock(self, collection_id: UUID, *, exclusive: bool) -> Any:
        yield object()


class Index:
    def __init__(self) -> None:
        self.deleted: list[tuple[UUID, UUID]] = []

    async def delete_version(self, collection_id: UUID, version_id: UUID) -> int:
        self.deleted.append((collection_id, version_id))
        return 1


class Version:
    def __init__(self, collection: UUID, version: UUID) -> None:
        self.collection_id, self.version_id, self.object_key = collection, version, None


def apply(
    actions: Collection[Action], documents: Documents | None = None, index: Index | None = None
) -> list[str]:
    documents = documents or Documents()
    asyncio.run(
        DocumentDeletionSink(documents, stores=None, index=index).apply("arxiv", "2412.1", "v1", actions)  # type: ignore[arg-type]
    )
    return [name for name, _ in documents.calls]


def test_withdrawing_descriptive_metadata_clears_it_and_touches_no_content() -> None:
    assert apply({Action.DELETE_DESCRIPTIVE_METADATA}) == ["clear_descriptive_metadata"]


def test_withdrawing_the_link_clears_only_the_link() -> None:
    assert apply({Action.REMOVE_SOURCE_LINK}) == ["clear_source_link"]


def test_metadata_and_content_actions_together_do_both() -> None:
    names = apply(
        {Action.DELETE_DESCRIPTIVE_METADATA, Action.REMOVE_SOURCE_LINK, Action.DELETE_EXTRACTED_TEXT}
    )
    assert names[:2] == ["clear_descriptive_metadata", "clear_source_link"]
    assert "versions_of" in names


def test_actions_with_nothing_to_remove_yet_touch_nothing() -> None:
    assert (
        apply({Action.STOP_EXTERNAL_PROCESSING, Action.EXCLUDE_FROM_TRAINING, Action.DISABLE_COMMERCIAL})
        == []
    )


def versions() -> tuple[Documents, list[Version]]:
    documents = Documents()
    found = [Version(UUID(int=1), UUID(int=10)), Version(UUID(int=1), UUID(int=11))]
    documents.versions = found
    return documents, found


def test_removing_from_the_index_takes_every_version_of_the_work_out() -> None:
    documents, found = versions()
    index = Index()
    apply({Action.REMOVE_FROM_INDEX}, documents, index)
    assert index.deleted == [(v.collection_id, v.version_id) for v in found]
    assert "drop_embeddings" not in [name for name, _ in documents.calls]  # only what was asked


def test_stopping_quotation_removes_the_entries_so_the_next_index_pass_writes_them_as_not_quotable() -> None:
    documents, found = versions()
    index = Index()
    apply({Action.STOP_QUOTING}, documents, index)
    assert len(index.deleted) == len(found)


def test_deleting_embeddings_drops_each_versions_vectors_and_leaves_the_index_alone() -> None:
    documents, found = versions()
    index = Index()
    names = apply({Action.DELETE_EMBEDDINGS}, documents, index)
    assert names.count("drop_embeddings") == len(found)
    assert index.deleted == []


def test_where_no_index_is_configured_removal_from_it_is_nothing_to_do_and_vectors_are_still_dropped() -> (
    None
):
    documents, found = versions()
    names = apply({Action.REMOVE_FROM_INDEX, Action.DELETE_EMBEDDINGS}, documents, index=None)
    assert names.count("drop_embeddings") == len(found)


def test_undoing_derived_data_is_repeatable() -> None:
    documents, _ = versions()
    index = Index()
    apply({Action.REMOVE_FROM_INDEX, Action.DELETE_EMBEDDINGS}, documents, index)
    apply({Action.REMOVE_FROM_INDEX, Action.DELETE_EMBEDDINGS}, documents, index)
    assert len(index.deleted) == 4  # the second pass finds nothing and the index says so


def test_clearing_is_repeatable() -> None:
    assert apply({Action.REMOVE_SOURCE_LINK}) == apply({Action.REMOVE_SOURCE_LINK})
