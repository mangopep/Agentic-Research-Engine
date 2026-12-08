"""Discovery: pagination, incremental runs, revisions, drift, backfill, checkpoints, failures."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from arxiv_support import FakeArxiv, Paper, day, error_feed, make_client

from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.engine.core.errors import (
    ConflictError,
    DependencyFailedError,
    DependencyUnavailableError,
    InvalidInputError,
)
from rag_engine.engine.core.sources import Checkpoint, DiscoveryReport, DocumentRef, IncrementalSource

CATEGORIES = ("cs.AI", "cs.LG")


def source(fake: FakeArxiv, **config: object) -> ArxivSource:
    settings = {"categories": CATEGORIES, "page_size": 3, "max_documents": 100} | config
    return ArxivSource(ArxivConfig(**settings), make_client(fake))  # type: ignore[arg-type]


def collect(
    src: ArxivSource, checkpoint: Checkpoint | None = None
) -> tuple[list[DocumentRef], Checkpoint | None, DiscoveryReport]:
    async def go() -> tuple[list[DocumentRef], Checkpoint | None, DiscoveryReport]:
        discovery = src.discover_since(checkpoint)
        refs = [ref async for ref in discovery]
        return refs, discovery.checkpoint, discovery.report

    return asyncio.run(go())


def papers(n: int, start: int = 0) -> list[Paper]:
    return [Paper(f"2412.{i:05d}", published=day(i)) for i in range(start, start + n)]


def test_it_is_an_incremental_source_and_not_a_document_source() -> None:
    from rag_engine.engine.core.sources import DocumentSource, StreamingSource

    src = source(FakeArxiv())
    assert isinstance(src, IncrementalSource)
    assert isinstance(src, StreamingSource)
    assert not isinstance(src, DocumentSource)  # no meaningless operations are forced on it


def test_a_first_run_pages_through_everything_newest_first_and_loses_nothing() -> None:
    fake = FakeArxiv(papers(10))
    refs, checkpoint, report = collect(source(fake))
    assert [r.external_id for r in refs] == [f"2412.{i:05d}" for i in range(9, -1, -1)]
    assert report.yielded == 10
    assert report.duplicates == 0
    assert not report.truncated
    assert checkpoint is not None
    assert checkpoint.source == "arxiv"
    assert len(fake.calls) == 4  # 3 + 3 + 3 + 1


def test_references_carry_identity_revision_and_provenance() -> None:
    fake = FakeArxiv([Paper("2412.00007", 2, published=day(0), updated=day(3), abstract="")])
    (ref,), _, _ = collect(source(fake))
    assert (ref.external_id, ref.revision, ref.media_type) == ("2412.00007", "v2", "application/pdf")
    assert ref.updated_at == day(3)
    assert ref.updated_at.tzinfo is not None
    assert ref.source_url == "https://arxiv.org/abs/2412.00007v2"
    assert ref.metadata["abstract"] == ""  # present and empty is not missing
    assert ref.metadata["license"] is None  # not invented
    assert ref.metadata["published"] == day(0).isoformat()
    assert ref.metadata["authors"] == ["Ada Lovelace"]


def test_a_repeated_run_returns_only_what_overlaps_and_nothing_older() -> None:
    fake = FakeArxiv(papers(10))
    src = source(fake, overlap=timedelta(days=2))
    _, checkpoint, _ = collect(src)
    refs, again, _ = collect(src, checkpoint)
    # Newest is day 9; the cutoff is day 7: days 9, 8, 7 are re-read (the overlap), nothing older.
    assert [r.external_id for r in refs] == ["2412.00009", "2412.00008", "2412.00007"]
    assert again == checkpoint


def test_a_new_revision_and_new_papers_are_found_after_a_checkpoint() -> None:
    fake = FakeArxiv(papers(5))
    src = source(fake, overlap=timedelta(0))
    _, checkpoint, _ = collect(src)
    fake.papers[1] = Paper("2412.00001", 2, published=day(1), updated=day(8))  # revised, old paper
    fake.papers.append(Paper("2412.00005", published=day(9)))
    refs, newer, _ = collect(src, checkpoint)
    # The boundary is inclusive: the paper at the watermark itself is read again.
    assert [(r.external_id, r.revision) for r in refs] == [
        ("2412.00005", "v1"),
        ("2412.00001", "v2"),
        ("2412.00004", "v1"),
    ]
    assert newer != checkpoint


def test_papers_arriving_during_paging_repeat_records_but_never_skip_one() -> None:
    fake = FakeArxiv(papers(9))
    arrivals = iter([Paper("2412.01000", published=day(20)), Paper("2412.01001", published=day(21))])

    def drift(call: int, request: httpx.Request) -> httpx.Response | None:
        if call in (2, 3):  # new papers appear between pages, pushing older ones down
            fake.papers.append(next(arrivals))
        return None

    fake.intercept = drift
    refs, _, report = collect(source(fake))
    found = [r.external_id for r in refs]
    assert len(found) == len(set(found))  # repeats were removed
    assert {f"2412.{i:05d}" for i in range(9)} <= set(found)  # every paper that existed at the start
    assert report.duplicates >= 1


def test_the_run_limit_cuts_a_run_short_without_advancing_a_checkpoint() -> None:
    fake = FakeArxiv(papers(10))
    src = source(fake, overlap=timedelta(0))
    _, first, _ = collect(src)
    fake.papers += [Paper(f"2412.{i:05d}", published=day(i)) for i in range(10, 20)]
    capped = source(fake, overlap=timedelta(0), max_documents=4)
    refs, checkpoint, report = collect(capped, first)
    assert len(refs) == 4
    assert report.truncated
    assert checkpoint == first  # 6 new papers were not seen, so nothing may move forward


def test_a_truncated_first_run_still_records_where_it_started() -> None:
    fake = FakeArxiv(papers(10))
    refs, checkpoint, report = collect(source(fake, max_documents=4))
    assert len(refs) == 4
    assert report.truncated
    assert checkpoint is not None  # a first run takes the newest slice; history is for backfill


def test_the_checkpoint_is_unavailable_until_every_reference_has_been_read() -> None:
    fake = FakeArxiv(papers(6))

    async def go() -> None:
        discovery = source(fake).discover_since(None)
        assert not discovery.finished
        with pytest.raises(ConflictError):
            _ = discovery.checkpoint
        iterator = aiter(discovery)
        await anext(iterator)  # an interrupted run
        with pytest.raises(ConflictError):
            _ = discovery.checkpoint
        with pytest.raises(ConflictError):
            aiter(discovery)  # and it cannot be read twice

    asyncio.run(go())


def test_a_checkpoint_of_another_query_is_not_used_and_misses_nothing() -> None:
    fake = FakeArxiv(papers(6))
    _, checkpoint, _ = collect(source(fake, overlap=timedelta(0)))
    refs, _, _ = collect(source(fake, categories=("cs.CV",), overlap=timedelta(0)), checkpoint)
    assert len(refs) == 6  # started over rather than trusting a watermark of a different question


@pytest.mark.parametrize("value", ["not json", "{}", '{"v": 2, "query": "x"}', "[1]"])
def test_a_damaged_checkpoint_is_refused_not_ignored(value: str) -> None:
    with pytest.raises(InvalidInputError):
        collect(source(FakeArxiv(papers(1))), Checkpoint("arxiv", value))


def test_a_checkpoint_of_another_source_is_refused() -> None:
    with pytest.raises(InvalidInputError):
        collect(source(FakeArxiv()), Checkpoint("local", "{}"))


def test_nothing_found_is_empty_but_an_error_answer_is_not() -> None:
    refs, checkpoint, _ = collect(source(FakeArxiv()))
    assert refs == []
    assert checkpoint is None
    fake = FakeArxiv(papers(3), intercept=lambda n, r: httpx.Response(200, content=error_feed("boom")))
    with pytest.raises(DependencyFailedError):
        collect(source(fake))


def test_an_outage_is_raised_never_returned_as_an_empty_result() -> None:
    fake = FakeArxiv(papers(3), intercept=lambda n, r: httpx.Response(503))
    with pytest.raises(DependencyUnavailableError):
        collect(source(fake))


def test_an_outage_midway_raises_and_the_run_has_no_checkpoint() -> None:
    fake = FakeArxiv(papers(9), intercept=lambda n, r: httpx.Response(500) if n >= 3 else None)

    async def go() -> None:
        discovery = source(fake).discover_since(None)
        with pytest.raises(DependencyUnavailableError):
            _ = [r async for r in discovery]
        with pytest.raises(ConflictError):
            _ = discovery.checkpoint

    asyncio.run(go())


def test_an_empty_page_while_results_remain_is_an_upstream_fault() -> None:
    from arxiv_support import feed

    fake = FakeArxiv(papers(9))
    fake.intercept = lambda n, r: httpx.Response(200, content=feed([], 9, 3, 3)) if n == 2 else None
    with pytest.raises(DependencyUnavailableError, match="empty page"):
        collect(source(fake))


def test_a_short_page_while_results_remain_is_an_upstream_fault() -> None:
    from arxiv_support import entry_xml, feed

    fake = FakeArxiv(papers(9))

    def short(n: int, r: httpx.Request) -> httpx.Response | None:
        return httpx.Response(200, content=feed([entry_xml(papers(1)[0])], 9, 3, 3)) if n == 2 else None

    fake.intercept = short
    with pytest.raises(DependencyUnavailableError, match="short page"):
        collect(source(fake))


def test_unusable_records_are_reported_not_silently_dropped() -> None:
    from arxiv_support import entry_xml, feed

    good, bad = Paper("2412.00001"), entry_xml(Paper("2412.00002")).replace("<title>A title</title>", "")
    fake = FakeArxiv(
        [good], intercept=lambda n, r: httpx.Response(200, content=feed([entry_xml(good), bad], 2, 0, 3))
    )
    refs, _, report = collect(source(fake))
    assert [r.external_id for r in refs] == ["2412.00001"]
    assert len(report.rejected) == 1
    assert "no title" in report.rejected[0]


def test_the_same_revision_twice_in_one_run_is_counted_and_yielded_once() -> None:
    from arxiv_support import entry_xml, feed

    p = Paper("2412.00001")
    fake = FakeArxiv(
        [p], intercept=lambda n, r: httpx.Response(200, content=feed([entry_xml(p), entry_xml(p)], 2, 0, 3))
    )
    refs, _, report = collect(source(fake))
    assert len(refs) == 1
    assert report.duplicates == 1


def test_the_query_is_built_only_from_validated_parts() -> None:
    fake = FakeArxiv(papers(1))
    collect(source(fake, search="ti:transformer"))
    query = fake.calls[0].url.params["search_query"]
    assert query == "(cat:cs.AI OR cat:cs.LG) AND (ti:transformer)"
    assert fake.calls[0].url.params["sortBy"] == "lastUpdatedDate"
    assert fake.calls[0].url.params["sortOrder"] == "descending"


@pytest.mark.parametrize(
    "options",
    [
        {"categories": ()},
        {"categories": ("cs.AI) OR (all:x",)},
        {"categories": ("cs.AI\n",)},
        {"page_size": 0},
        {"page_size": 2001},
        {"max_documents": 30001},
        {"submitted_from": datetime(2026, 1, 1)},
        {"submitted_to": datetime(2026, 1, 1, tzinfo=UTC)},
        {
            "submitted_from": datetime(2026, 2, 1, tzinfo=UTC),
            "submitted_to": datetime(2026, 1, 1, tzinfo=UTC),
        },
    ],
)
def test_bad_configuration_is_refused_early(options: dict[str, object]) -> None:
    with pytest.raises(InvalidInputError):
        ArxivConfig(**({"categories": CATEGORIES} | options))  # type: ignore[arg-type]


# --- backfill ---------------------------------------------------------------------------------


def window(start: int, end: int, **config: object) -> ArxivConfig:
    return ArxivConfig(
        categories=CATEGORIES, page_size=3, max_documents=config.pop("max_documents", 100),  # type: ignore[arg-type]
        submitted_from=day(start), submitted_to=day(end), backfill_overlap=timedelta(0), **config,  # type: ignore[arg-type]
    )  # fmt: skip


def test_backfill_walks_a_window_oldest_first_and_resumes_after_a_cut() -> None:
    fake = FakeArxiv(papers(12))
    first = ArxivSource(window(2, 10, max_documents=4), make_client(fake))
    refs, checkpoint, report = collect(first)
    assert [r.external_id for r in refs] == [f"2412.{i:05d}" for i in (2, 3, 4, 5)]
    assert report.truncated
    assert checkpoint is not None
    resumed = ArxivSource(window(2, 10, max_documents=100), make_client(fake))
    more, done, report = collect(resumed, checkpoint)
    ids = [r.external_id for r in refs] + [r.external_id for r in more]
    assert sorted(set(ids)) == [f"2412.{i:05d}" for i in range(2, 11)]  # whole window, nothing missed
    assert not report.truncated
    assert done is not None


def test_backfill_uses_the_documented_date_filter_and_sort() -> None:
    fake = FakeArxiv(papers(3))
    collect(ArxivSource(window(0, 5), make_client(fake)))
    q = fake.calls[0].url.params
    assert q["sortBy"] == "submittedDate"
    assert q["sortOrder"] == "ascending"
    assert "submittedDate:[202612011200 TO 202612061200]" in q["search_query"]


def test_a_window_larger_than_the_api_can_page_is_refused() -> None:
    from arxiv_support import feed

    fake = FakeArxiv(papers(1), intercept=lambda n, r: httpx.Response(200, content=feed([], 30_001, 0, 3)))
    with pytest.raises(InvalidInputError, match="Narrow"):
        collect(ArxivSource(window(0, 5), make_client(fake)))
