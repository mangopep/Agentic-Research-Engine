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

    async def versions_of(self, source: str, external_id: str, revision: str | None) -> Sequence[Any]:
        self.calls.append(("versions_of", (source, external_id, revision)))
        return []

    async def drop_extracted(self, version_id: UUID) -> None:
        self.calls.append(("drop_extracted", (version_id,)))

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


def apply(actions: Collection[Action]) -> list[str]:
    documents = Documents()
    asyncio.run(DocumentDeletionSink(documents, stores=None).apply("arxiv", "2412.1", "v1", actions))  # type: ignore[arg-type]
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
    assert apply({Action.DELETE_EMBEDDINGS, Action.REMOVE_FROM_INDEX}) == []


def test_clearing_is_repeatable() -> None:
    assert apply({Action.REMOVE_SOURCE_LINK}) == apply({Action.REMOVE_SOURCE_LINK})
