"""PMC source: discovery and resumption, rights evidence from the version record, checked downloads."""

import asyncio
import hashlib
import json
from datetime import timedelta
from typing import Any

import pytest
from pmc_support import JATS, Article, FakeS3, later

from rag_engine.adapters.pmc.source import ObjectDownload, PmcConfig, PmcSource
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    IntegrityError,
    InvalidInputError,
    NotFoundError,
    PayloadTooLargeError,
)
from rag_engine.engine.core.rights import FULL_INGESTION, EvidenceStatus, RightsPolicy, Use
from rag_engine.engine.core.sources import Checkpoint, DocumentRef, IncrementalSource, StreamingSource

POLICY = RightsPolicy()


def source(s3: FakeS3, **config: Any) -> PmcSource:
    settings: dict[str, Any] = {"page_size": 3, "overlap": timedelta(0)} | config
    return PmcSource(PmcConfig(**settings), client=s3)


def collect(
    src: PmcSource, checkpoint: Checkpoint | None = None
) -> tuple[list[DocumentRef], Checkpoint | None, Any]:
    async def go() -> tuple[list[DocumentRef], Checkpoint | None, Any]:
        discovery = src.discover_since(checkpoint)
        refs = [r async for r in discovery]
        return refs, discovery.checkpoint, discovery.report

    return asyncio.run(go())


def articles(n: int, **fields: Any) -> list[Article]:
    return [Article(1000 + i, modified=later(i), **fields) for i in range(n)]


def test_it_declares_the_capabilities_it_has() -> None:
    src = source(FakeS3())
    assert isinstance(src, IncrementalSource)
    assert isinstance(src, StreamingSource)


def test_a_pass_walks_the_bucket_in_key_order_across_pages_and_loses_nothing() -> None:
    s3 = FakeS3(articles(8))
    refs, checkpoint, report = collect(source(s3))
    assert [r.external_id for r in refs] == sorted(f"PMC{1000 + i}" for i in range(8))
    assert report.yielded == 8
    assert not report.truncated
    assert checkpoint is not None
    assert sum(c[0] == "list" for c in s3.calls) == 3  # 3 + 3 + 2


def test_references_carry_identity_revision_and_provenance() -> None:
    (ref,), _, _ = collect(
        source(FakeS3([Article(42, 2, title="  Spaced\n title ", license_code="CC0", modified=later(3))]))
    )
    assert (ref.external_id, ref.revision, ref.media_type) == ("PMC42", "v2", "application/xml")
    assert ref.title == "Spaced title"
    assert ref.updated_at == later(3)
    assert ref.source_url == "https://pmc.ncbi.nlm.nih.gov/articles/PMC42/"
    assert ref.metadata["license_code"] == "CC0"
    assert ref.metadata["doi"] == "10.1/42"
    assert "discovered_at" not in ref.metadata


def test_two_versions_of_one_article_are_two_references() -> None:
    refs, _, _ = collect(source(FakeS3([Article(7, 1), Article(7, 2)])))
    assert [(r.external_id, r.revision) for r in refs] == [("PMC7", "v1"), ("PMC7", "v2")]


def test_unusable_records_are_reported_with_a_reason_and_not_skipped_silently() -> None:
    s3 = FakeS3(articles(2))
    s3.raw["metadata/PMC5.1.json"] = b"not json"
    s3.raw["metadata/PMC6.1.json"] = json.dumps(
        {"pmcid": "PMC999", "version": 1, "title": "x"}
    ).encode()  # wrong
    s3.raw["metadata/PMC8.1.json"] = json.dumps({"pmcid": "PMC8", "version": 1, "title": " "}).encode()
    s3.raw["metadata/README"] = b"not a version"
    refs, _, report = collect(source(s3))
    assert len(refs) == 2
    assert len(report.rejected) == 3
    joined = " ".join(report.rejected)
    assert "not JSON" in joined
    assert "does not describe the version" in joined
    assert "no title" in joined


def test_a_run_limit_stops_the_walk_and_the_next_run_resumes_without_a_gap() -> None:
    s3 = FakeS3(articles(10))
    first, cp1, report = collect(source(s3, max_documents=4))
    assert len(first) == 4
    assert report.truncated
    second, cp2, _ = collect(source(s3, max_documents=4), cp1)
    third, cp3, report3 = collect(source(s3, max_documents=4), cp2)
    seen = [r.external_id for r in (*first, *second, *third)]
    assert seen == sorted(f"PMC{1000 + i}" for i in range(10))  # everything, once, in order
    assert not report3.truncated
    assert cp3 is not None
    assert json.loads(cp3.value)["cursor"] == ""  # the pass finished
    assert "watermark" in json.loads(cp3.value)


def test_the_scan_limit_bounds_a_pass_over_a_quiet_bucket() -> None:
    s3 = FakeS3(articles(10))
    refs, checkpoint, report = collect(source(s3, max_scan_keys=5, max_documents=100))
    assert len(refs) == 5
    assert report.truncated
    assert checkpoint is not None


def test_a_later_pass_reads_what_changed_and_the_boundary_but_nothing_older() -> None:
    s3 = FakeS3(articles(6))  # modified on days 0 to 5
    src = source(s3)
    _, checkpoint, _ = collect(src)
    s3.articles[2].modified = later(8)
    s3.articles.append(Article(2000, modified=later(9)))
    refs, newer, _ = collect(src, checkpoint)
    # Day 5 is the boundary and is read again; days 0 to 4 are not, except the one that changed.
    assert sorted(r.external_id for r in refs) == ["PMC1002", "PMC1005", "PMC2000"]
    assert newer != checkpoint


def test_a_quiet_bucket_returns_only_what_is_at_the_boundary() -> None:
    s3 = FakeS3(articles(4))
    src = source(s3)
    _, checkpoint, _ = collect(src)
    refs, _, _ = collect(src, checkpoint)
    assert [r.external_id for r in refs] == ["PMC1003"]  # the newest, modified at the watermark


def test_the_overlap_widens_what_a_later_pass_rereads() -> None:
    s3 = FakeS3(articles(6))
    _, checkpoint, _ = collect(source(s3))
    refs, _, _ = collect(source(s3, overlap=timedelta(days=2)), checkpoint)
    assert [r.external_id for r in refs] == ["PMC1003", "PMC1004", "PMC1005"]


def test_a_failure_while_listing_is_an_error_with_no_checkpoint() -> None:
    s3 = FakeS3(articles(9), fail_listing_from=2)

    async def go() -> None:
        discovery = source(s3).discover_since(None)
        with pytest.raises(DependencyUnavailableError):
            _ = [r async for r in discovery]
        assert not discovery.finished

    asyncio.run(go())


@pytest.mark.parametrize("value", ["junk", "{}", '{"v": 2, "scan": "x"}', '{"v": 1, "scan": "other"}', "[1]"])
def test_a_damaged_or_foreign_checkpoint_is_refused(value: str) -> None:
    with pytest.raises(InvalidInputError):
        collect(source(FakeS3(articles(1))), Checkpoint("pmc", value))
    with pytest.raises(InvalidInputError):
        collect(source(FakeS3(articles(1))), Checkpoint("arxiv", "{}"))


# --- rights ------------------------------------------------------------------------------------


def evidence(article: Article, s3: FakeS3 | None = None) -> Any:
    src = source(s3 or FakeS3([article]))
    return asyncio.run(src.licence_evidence(article.pmcid, f"v{article.version}"))


@pytest.mark.parametrize(
    ("code", "full_ingestion"),
    [("CC0", True), ("CC BY", True), ("CC BY-SA", True), ("CC BY-NC", True), ("CC BY-NC-SA", True),
     ("CC BY-ND", False), ("CC BY-NC-ND", False), ("TDM", False)],
)  # fmt: skip
def test_the_licence_code_decides_what_may_be_done_without_any_arrangement(
    code: str, full_ingestion: bool
) -> None:
    found = evidence(Article(1, license_code=code))
    assert found.status is EvidenceStatus.KNOWN
    assert found.revision == "v1"
    decision = POLICY.evaluate(found, revision_asked="v1")
    assert decision.allows(*FULL_INGESTION) is full_ingestion
    assert decision.notice is not None
    assert "PubMed Central" in decision.notice


def test_commercial_use_follows_the_licence() -> None:
    assert POLICY.evaluate(evidence(Article(1, license_code="CC BY")), revision_asked="v1").allows(
        Use.COMMERCIAL
    )
    assert not POLICY.evaluate(evidence(Article(1, license_code="CC BY-NC")), revision_asked="v1").allows(
        Use.COMMERCIAL
    )


def test_a_text_mining_manuscript_may_be_mined_but_nothing_more_is_assumed() -> None:
    decision = POLICY.evaluate(evidence(Article(1, license_code="TDM", manuscript=True)), revision_asked="v1")
    assert decision.allows(Use.DOWNLOAD, Use.STORE, Use.EXTRACT)
    assert not decision.allows(Use.EMBED)
    assert not decision.allows(Use.REDISTRIBUTE)


@pytest.mark.parametrize(
    ("article", "status"),
    [
        (Article(1, license_code=None), EvidenceStatus.MISSING),
        (Article(1, license_code=""), EvidenceStatus.MISSING),
        (Article(1, license_code="Custom license"), EvidenceStatus.MALFORMED),
    ],
)
def test_missing_unknown_and_retracted_evidence_allows_nothing(
    article: Article, status: EvidenceStatus
) -> None:
    found = evidence(article)
    assert found.status is status
    assert not POLICY.evaluate(found, revision_asked="v1").allows(Use.DOWNLOAD)


def test_a_version_that_is_no_longer_in_the_bucket_is_a_withdrawal() -> None:
    found = asyncio.run(source(FakeS3(articles(1))).licence_evidence("PMC99999", "v1"))
    assert found.status is EvidenceStatus.WITHDRAWN


def test_the_licence_of_one_version_is_not_the_licence_of_another() -> None:
    s3 = FakeS3([Article(5, 1, license_code="CC BY-ND"), Article(5, 2, license_code="CC BY")])
    src = source(s3)
    one = asyncio.run(src.licence_evidence("PMC5", "v1"))
    two = asyncio.run(src.licence_evidence("PMC5", "v2"))
    assert (one.revision, two.revision) == ("v1", "v2")
    assert not POLICY.evaluate(one, revision_asked="v1").allows(Use.EMBED)
    assert POLICY.evaluate(two, revision_asked="v2").allows(Use.EMBED)


def test_without_a_revision_the_newest_version_is_used() -> None:
    s3 = FakeS3([Article(5, 1), Article(5, 2), Article(50, 9)])
    found = asyncio.run(source(s3).licence_evidence("PMC5"))
    assert found.revision == "v2"  # not PMC50's version 9


@pytest.mark.parametrize("identifier", ["", "pmc1", "PMC1/../x", "PMC1.1", "../PMC1", "PMC" + "9" * 12])
def test_only_identifier_shapes_reach_a_request(identifier: str) -> None:
    s3 = FakeS3()
    with pytest.raises(InvalidInputError):
        asyncio.run(source(s3).licence_evidence(identifier, "v1"))
    assert s3.calls == []


@pytest.mark.parametrize("revision", ["1", "v0", "v1.1", "V1", "v1/../x", "latest"])
def test_only_revision_shapes_reach_a_request(revision: str) -> None:
    s3 = FakeS3()
    with pytest.raises(InvalidInputError):
        asyncio.run(source(s3).licence_evidence("PMC1", revision))
    assert s3.calls == []


# --- download ----------------------------------------------------------------------------------


def download(s3: FakeS3, **config: Any) -> bytes:
    async def go() -> bytes:
        async with await source(s3, **config).open("PMC1000", "v1") as stream:
            return b"".join([piece async for piece in stream])

    return asyncio.run(go())


def test_the_document_streams_and_is_checked_against_the_checksum_in_its_record() -> None:
    s3 = FakeS3(articles(1))

    async def go() -> None:
        async with await source(s3).open("PMC1000", "v1") as stream:
            assert stream.media_type == "application/xml"
            data = b"".join([piece async for piece in stream])
            assert data == JATS
            assert stream.sha256 == hashlib.sha256(JATS).hexdigest()
            assert stream.size == len(JATS)

    asyncio.run(go())


def test_content_that_does_not_match_its_recorded_checksum_is_refused_at_the_end() -> None:
    with pytest.raises(IntegrityError, match="checksum"):
        download(FakeS3(articles(1, lie_about_md5=True)))


@pytest.mark.parametrize("body", [b"<html>denied</html>", b"%PDF-1.7 not xml", b"{}  json"])
def test_content_that_is_not_xml_is_refused(body: bytes) -> None:
    with pytest.raises(InvalidInputError, match="not XML"):
        download(FakeS3(articles(1, xml=body)))


def test_an_oversized_document_is_refused_before_and_while_reading() -> None:
    with pytest.raises(PayloadTooLargeError):
        download(FakeS3(articles(1, xml=JATS + b"x" * 5000)), max_bytes=1000)


def test_an_interrupted_transfer_is_transient() -> None:
    s3 = FakeS3(articles(1, xml=JATS + b" " * 3_000_000), body_fail_after=1)
    with pytest.raises(DependencyUnavailableError):
        download(s3)


def test_a_missing_object_or_checksum_is_a_clear_failure() -> None:
    s3 = FakeS3(articles(1))
    with pytest.raises(NotFoundError):
        asyncio.run(source(s3).open("PMC4040", "v1"))
    s3.raw["metadata/PMC9.1.json"] = json.dumps(
        {"pmcid": "PMC9", "version": 1, "title": "t", "xml_url": "s3://x/y"}
    ).encode()
    with pytest.raises(DependencyFailedError, match="checksum"):
        asyncio.run(source(s3).open("PMC9", "v1"))


def test_a_download_is_read_once_and_closing_twice_is_harmless() -> None:
    s3 = FakeS3(articles(1))

    async def go() -> None:
        stream: ObjectDownload = await source(s3).open("PMC1000", "v1")
        _ = [piece async for piece in stream]
        with pytest.raises(InvalidInputError):
            aiter(stream)
        await stream.aclose()
        await stream.aclose()

    asyncio.run(go())


def test_closing_an_unread_download_releases_the_connection() -> None:
    s3 = FakeS3(articles(1))

    async def go() -> None:
        stream = await source(s3).open("PMC1000", "v1")
        await stream.aclose()
        assert stream._body.closed

    asyncio.run(go())


def test_a_retracted_article_keeps_its_licence_and_is_excluded_from_retrieval_with_a_warning() -> None:
    found = evidence(Article(1, license_code="CC BY", retracted=True))
    assert found.status is EvidenceStatus.KNOWN
    assert found.retracted
    decision = POLICY.evaluate(found, revision_asked="v1")
    assert decision.retracted
    assert decision.warnings
    assert decision.allows(Use.DOWNLOAD, Use.STORE)
    assert not decision.allows(Use.INDEX)


def test_a_public_domain_article_may_go_to_a_provider_and_a_cc_by_article_may_not() -> None:
    zero = POLICY.evaluate(evidence(Article(1, license_code="CC0")), revision_asked="v1")
    by = POLICY.evaluate(evidence(Article(1, license_code="CC BY")), revision_asked="v1")
    assert zero.allows(Use.EXTERNAL_PROCESSING, Use.TRAIN)
    assert not by.allows(Use.EXTERNAL_PROCESSING)
    assert not by.allows(Use.TRAIN)
