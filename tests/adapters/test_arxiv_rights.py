"""Licence evidence from OAI-PMH: every shape the licence element can take."""

import asyncio

import httpx
import pytest
from arxiv_support import FakeArxiv, Paper, make_client

from rag_engine.adapters.arxiv.oai import parse_record
from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.rights import EvidenceStatus, RightsPolicy, Use

BY = "http://creativecommons.org/licenses/by/4.0/"
NC_ND = "http://creativecommons.org/licenses/by-nc-nd/4.0/"
POLICY = RightsPolicy().with_arrangement("arxiv", "test arrangement")


def evidence(papers: list[Paper], external_id: str = "2412.00001", **fake: object):  # type: ignore[no-untyped-def]
    source = ArxivSource(ArxivConfig(categories=("cs.AI",)), make_client(FakeArxiv(papers, **fake)))  # type: ignore[arg-type]
    return asyncio.run(source.licence_evidence(external_id))


def test_a_stated_licence_is_known_and_tied_to_the_latest_revision() -> None:
    found = evidence([Paper("2412.00001", 1), Paper("2412.00001", 2, licences=(NC_ND,))])
    assert found.status is EvidenceStatus.KNOWN
    assert found.licence_uris == (NC_ND,)
    assert found.revision == "v2"
    assert "OAI-PMH" in found.provenance
    assert found.verified_at.tzinfo is not None
    assert found.credit is not None
    assert found.credit.source_url == "https://arxiv.org/abs/2412.00001v2"
    assert found.credit.authors == ("Ada Lovelace",)


@pytest.mark.parametrize(
    ("licences", "status"),
    [
        ((), EvidenceStatus.MISSING),
        (("",), EvidenceStatus.MALFORMED),
        ((BY, ""), EvidenceStatus.MALFORMED),
        ((BY, NC_ND), EvidenceStatus.CONFLICTING),
        ((BY, BY), EvidenceStatus.KNOWN),  # the same value twice says one thing
    ],
)
def test_missing_empty_and_conflicting_licence_elements_are_told_apart(
    licences: tuple[str, ...], status: EvidenceStatus
) -> None:
    found = evidence([Paper("2412.00001", licences=licences)])
    assert found.status is status
    decision = POLICY.evaluate(found, revision_asked="v1")
    if status is not EvidenceStatus.KNOWN:
        assert not decision.allows(Use.DOWNLOAD)


def test_a_deleted_record_is_a_withdrawal() -> None:
    found = evidence([Paper("2412.00001", deleted=True)])
    assert found.status is EvidenceStatus.WITHDRAWN
    assert not POLICY.evaluate(found, revision_asked="v1").allows(Use.STORE)


def test_a_paper_arxiv_does_not_know_proves_nothing() -> None:
    found = evidence([Paper("2412.00001")], external_id="2412.00099")
    assert found.status is EvidenceStatus.MISSING
    assert found.revision is None


def test_the_licence_of_the_latest_revision_is_not_applied_to_an_older_one() -> None:
    found = evidence([Paper("2412.00001", 1, licences=(NC_ND,)), Paper("2412.00001", 2, licences=(BY,))])
    assert POLICY.evaluate(found, revision_asked="v2").allows(Use.EMBED)
    older = POLICY.evaluate(found, revision_asked="v1")
    assert older.status is EvidenceStatus.UNVERIFIED_REVISION
    assert not older.allows(Use.DOWNLOAD)


def test_the_request_is_a_single_getrecord_for_the_raw_format() -> None:
    fake = FakeArxiv([Paper("2412.00001")])
    source = ArxivSource(ArxivConfig(categories=("cs.AI",)), make_client(fake))
    asyncio.run(source.licence_evidence("2412.00001"))
    (call,) = fake.calls
    assert call.url.host == "oaipmh.arxiv.org"
    assert dict(call.url.params) == {
        "verb": "GetRecord",
        "identifier": "oai:arXiv.org:2412.00001",
        "metadataPrefix": "arXivRaw",
    }


@pytest.mark.parametrize("identifier", ["../x", "2412.00001 ", "oai:arXiv.org:2412.00001", "", "2412.1"])
def test_only_identifier_shapes_reach_the_request(identifier: str) -> None:
    fake = FakeArxiv()
    source = ArxivSource(ArxivConfig(categories=("cs.AI",)), make_client(fake))
    with pytest.raises(InvalidInputError):
        asyncio.run(source.licence_evidence(identifier))
    assert fake.calls == []


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"", DependencyUnavailableError),
        (b"<OAI-PMH", DependencyUnavailableError),
        (b"<html/>", DependencyFailedError),
        (
            b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
            b'<error code="badArgument">x</error></OAI-PMH>',
            DependencyFailedError,
        ),
        (b'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"/>', DependencyFailedError),
        (
            b'<!DOCTYPE x [<!ENTITY a "b">]><OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">&a;</OAI-PMH>',
            DependencyFailedError,
        ),
    ],
)
def test_unusable_answers_are_failures_not_evidence(data: bytes, error: type[Exception]) -> None:
    with pytest.raises(error):
        parse_record(data)


def test_a_failing_service_is_an_error_never_an_empty_licence() -> None:
    fake = FakeArxiv([Paper("2412.00001")], intercept=lambda n, r: httpx.Response(503))
    source = ArxivSource(ArxivConfig(categories=("cs.AI",)), make_client(fake))
    with pytest.raises(DependencyUnavailableError):
        asyncio.run(source.licence_evidence("2412.00001"))
