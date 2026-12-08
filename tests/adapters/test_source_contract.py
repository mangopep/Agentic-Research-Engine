"""One contract, every source: what ingestion may rely on, whichever source it is given."""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from arxiv_support import FakeArxiv, Paper, day, make_client

from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.adapters.local_files import LocalFileSource
from rag_engine.engine.core.sources import DocumentRef, DocumentSource, IncrementalSource, StreamingSource

Factory = Callable[[Path], AsyncIterator[DocumentRef]]


def local(tmp_path: Path) -> AsyncIterator[DocumentRef]:
    (tmp_path / "a.md").write_text("# a")
    (tmp_path / "b.txt").write_text("b")
    (tmp_path / "c.pdf").write_bytes(b"%PDF-1.7 c")
    return LocalFileSource(tmp_path).discover()


def arxiv(tmp_path: Path) -> AsyncIterator[DocumentRef]:
    fake = FakeArxiv([Paper(f"2412.{i:05d}", published=day(i)) for i in range(3)])
    return aiter(ArxivSource(ArxivConfig(categories=("cs.AI",)), make_client(fake)).discover_since(None))


@pytest.fixture(params=[local, arxiv], ids=["local", "arxiv"])
def refs(request: pytest.FixtureRequest, tmp_path: Path) -> list[DocumentRef]:
    async def collect() -> list[DocumentRef]:
        return [ref async for ref in request.param(tmp_path)]

    return asyncio.run(collect())


def test_every_reference_names_a_document_stably(refs: list[DocumentRef]) -> None:
    assert refs
    assert len({r.external_id for r in refs}) == len(refs)  # one reference per document in a run
    for ref in refs:
        assert ref.external_id
        assert ref.external_id == ref.external_id.strip()
        assert ref.media_type


def test_times_have_time_zones_and_revisions_are_labels_or_none(refs: list[DocumentRef]) -> None:
    for ref in refs:
        assert ref.revision is None or ref.revision.strip() == ref.revision != ""
        assert ref.updated_at is None or ref.updated_at.tzinfo is not None


def test_metadata_is_plain_data(refs: list[DocumentRef]) -> None:
    import json

    for ref in refs:
        json.dumps(dict(ref.metadata))  # storable as it is


def test_capabilities_are_declared_by_what_the_source_can_do(tmp_path: Path) -> None:
    files = LocalFileSource(tmp_path)
    remote = ArxivSource(ArxivConfig(categories=("cs.AI",)), make_client(FakeArxiv()))
    assert isinstance(files, DocumentSource)
    assert not isinstance(files, IncrementalSource)
    assert not isinstance(files, StreamingSource)
    assert isinstance(remote, IncrementalSource)
    assert isinstance(remote, StreamingSource)
    assert not isinstance(remote, DocumentSource)  # nothing meaningless is forced on it
    assert {files.name, remote.name} == {"local", "arxiv"}
