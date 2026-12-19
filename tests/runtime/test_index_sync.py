"""Keeping the index equal to what PostgreSQL says is searchable: adding, removing, repeating, failing."""

import asyncio
from collections.abc import Sequence
from uuid import UUID

from rag_engine.engine.core.indexing import IndexedChunk, IndexResult, WriteFailure
from rag_engine.engine.services.index_sync import LOAD_BATCH, IndexSync

COLLECTION = UUID(int=1)
MODEL = "nomic@sha256:abc/3"


def chunk(n: int) -> IndexedChunk:
    return IndexedChunk(
        chunk_id=f"c{n:05d}", collection_id=COLLECTION, document_id=UUID(int=2), version_id=UUID(int=3),
        source="pmc", external_id="PMC1", ordinal=n, text=f"text {n}", section_path=("A",), page_start=1,
        page_end=1, content_sha256="x", chunker_version="chunker-2", embedding_model=MODEL,
        vector=(0.1, 0.2, 0.3), quote_allowed=True,
    )  # fmt: skip


class Source:
    def __init__(self, wanted: set[str]) -> None:
        self.wanted = wanted
        self.loads: list[int] = []
        self.gone: set[str] = set()  # chunks that stop being indexable between the two reads

    async def collections_to_index(self) -> list[UUID]:
        return [COLLECTION]

    async def indexable_chunk_ids(self, collection_id: UUID, model: str) -> set[str]:
        assert model == MODEL
        return set(self.wanted)

    async def chunks_to_index(
        self, collection_id: UUID, model: str, chunk_ids: Sequence[str]
    ) -> list[IndexedChunk]:
        self.loads.append(len(chunk_ids))
        return [chunk(int(i[1:])) for i in chunk_ids if i not in self.gone]


class Index:
    def __init__(self, held: set[str] | None = None) -> None:
        self.held = set(held or ())
        self.refuse: set[str] = set()
        self.refreshes = 0

    async def refresh(self) -> None:
        self.refreshes += 1

    async def chunk_ids(self, collection_id: UUID) -> list[str]:
        return sorted(self.held)

    async def delete_chunks(self, collection_id: UUID, chunk_ids: Sequence[str]) -> int:
        self.held -= set(chunk_ids)
        return len(chunk_ids)

    async def upsert(self, chunks: Sequence[IndexedChunk]) -> IndexResult:
        failures = tuple(
            WriteFailure(c.chunk_id, "full queue", True) for c in chunks if c.chunk_id in self.refuse
        )
        ok = [c for c in chunks if c.chunk_id not in self.refuse]
        self.held |= {c.chunk_id for c in ok}
        return IndexResult(len(ok), failures)


def run(source: Source, index: Index) -> object:
    return asyncio.run(IndexSync(source, index, MODEL).sync_collection(COLLECTION))  # type: ignore[arg-type]


def ids(n: range | list[int]) -> set[str]:
    return {f"c{i:05d}" for i in n}


def test_a_chunk_that_should_be_searchable_is_added_and_one_that_should_not_is_removed() -> None:
    source, index = Source(ids([1, 2, 3])), Index(ids([3, 4]))
    report = run(source, index)
    assert (report.wanted, report.added, report.removed) == (3, 2, 1)  # type: ignore[attr-defined]
    assert index.held == ids([1, 2, 3])
    assert index.refreshes == 1  # what was written is searchable when the run ends


def test_running_again_changes_nothing() -> None:
    source, index = Source(ids(range(50))), Index()
    run(source, index)
    again = run(source, index)
    assert (again.added, again.removed) == (0, 0)  # type: ignore[attr-defined]
    assert source.loads == [50]  # the second run did not even read a chunk


def test_an_emptied_collection_leaves_nothing_in_the_index() -> None:
    index = Index(ids(range(10)))
    report = run(Source(set()), index)
    assert (report.wanted, report.removed) == (0, 10)  # type: ignore[attr-defined]
    assert index.held == set()


def test_a_rebuild_is_the_same_call_on_an_empty_index_and_loads_in_bounded_batches() -> None:
    count = LOAD_BATCH * 2 + 5
    source, index = Source(ids(range(count))), Index()
    report = run(source, index)
    assert report.added == count  # type: ignore[attr-defined]
    assert source.loads == [LOAD_BATCH, LOAD_BATCH, 5]


def test_a_failed_write_is_reported_and_the_next_run_finishes_it() -> None:
    source, index = Source(ids(range(5))), Index()
    index.refuse = ids([2])
    first = run(source, index)
    assert not first.complete  # type: ignore[attr-defined]
    assert [f.chunk_id for f in first.failed] == ["c00002"]  # type: ignore[attr-defined]
    assert index.held == ids([0, 1, 3, 4])
    index.refuse = set()
    second = run(source, index)
    assert second.complete  # type: ignore[attr-defined]
    assert (second.added, index.held == ids(range(5))) == (1, True)  # type: ignore[attr-defined]


def test_a_chunk_withdrawn_between_the_two_reads_is_not_an_error() -> None:
    source, index = Source(ids(range(4))), Index()
    source.gone = ids([1])
    report = run(source, index)
    assert report.complete  # type: ignore[attr-defined]
    assert index.held == ids([0, 2, 3])
    source.wanted = ids([0, 2, 3])  # the next run agrees
    assert run(source, index).added == 0  # type: ignore[attr-defined]
