"""Parsing the Atom feed: valid records, unusable records, error answers and hostile XML."""

from datetime import UTC, datetime, timedelta

import pytest
from arxiv_support import T0, Paper, entry_xml, error_feed, feed

from rag_engine.adapters.arxiv.atom import parse_page
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError


def one(paper: Paper) -> bytes:
    return feed([entry_xml(paper)], 1, 0, 10)


def test_a_record_is_normalised_and_keeps_its_provenance() -> None:
    paper = Paper(
        "2412.01234", 3, published=T0, updated=T0 + timedelta(days=2),
        title="  Spaced\n  title ", authors=("A B", "C D"), categories=("cs.AI", "cs.LG", "cs.AI"),
    )  # fmt: skip
    page = parse_page(one(paper))
    (entry,) = page.entries
    assert (entry.arxiv_id, entry.version, entry.revision) == ("2412.01234", 3, "v3")
    assert entry.title == "Spaced title"
    assert entry.authors == ("A B", "C D")
    assert entry.categories == ("cs.AI", "cs.LG")  # duplicates removed, order kept
    assert entry.primary_category == "cs.AI"
    assert entry.published == T0
    assert entry.updated == T0 + timedelta(days=2)
    assert entry.updated.tzinfo is UTC
    assert entry.abs_url == "https://arxiv.org/abs/2412.01234v3"  # http upgraded for arXiv's own host
    assert entry.pdf_url == "https://arxiv.org/pdf/2412.01234v3"
    assert (page.total, page.start, page.per_page) == (1, 0, 10)


def test_old_style_identifiers_are_accepted() -> None:
    for identifier in ("hep-th/9901001", "math.GT/0309136", "cond-mat/0102536"):
        (entry,) = parse_page(one(Paper(identifier))).entries
        assert entry.arxiv_id == identifier


def test_a_missing_abstract_is_not_an_empty_one() -> None:
    assert parse_page(one(Paper("2412.00001", abstract=None))).entries[0].abstract is None
    assert parse_page(one(Paper("2412.00001", abstract=""))).entries[0].abstract == ""
    assert parse_page(one(Paper("2412.00001", abstract="  Some\ntext "))).entries[0].abstract == "Some text"


def test_no_licence_is_invented() -> None:
    entry = parse_page(one(Paper("2412.00001"))).entries[0]
    assert not hasattr(entry, "license")


@pytest.mark.parametrize(
    ("replace", "reason"),
    [
        ("<id>http://arxiv.org/abs/2412.00001v1</id>", "no id"),
        ("http://arxiv.org/abs/2412.00001v1", "not a versioned"),  # replaced by the next value below
    ],
)
def test_records_without_usable_identity_are_rejected_with_a_reason(replace: str, reason: str) -> None:
    xml = entry_xml(Paper("2412.00001"))
    broken = xml.replace(
        replace, "" if replace.startswith("<id>") else "http://evil.example/abs/2412.00001v1"
    )
    page = parse_page(feed([broken, entry_xml(Paper("2412.00002"))], 2, 0, 10))
    assert [e.arxiv_id for e in page.entries] == ["2412.00002"]
    assert len(page.rejected) == 1
    assert reason in page.rejected[0].reason
    assert page.returned == 2  # nothing vanishes: it is counted


@pytest.mark.parametrize(
    "edit",
    [
        lambda x: x.replace("<title>A title</title>", "<title>  </title>"),
        lambda x: x.replace("<author><name>Ada Lovelace</name></author>", ""),
        lambda x: x.replace("+00:00</published>", "</published>"),  # no time zone
        lambda x: x.replace("</published>", "x</published>"),
        lambda x: x.replace(
            "<published>2026-12-01T12:00:00", "<published>2027-12-01T12:00:00"
        ),  # after updated
        lambda x: x.replace("v1</id>", "v0</id>"),
    ],
)
def test_other_unusable_records_are_rejected_not_guessed(edit: object) -> None:
    broken = edit(entry_xml(Paper("2412.00001")))  # type: ignore[operator]
    page = parse_page(feed([broken], 1, 0, 10))
    assert page.entries == ()
    assert len(page.rejected) == 1


def test_an_error_answer_raises_instead_of_looking_empty() -> None:
    with pytest.raises(DependencyFailedError, match="incorrect id format"):
        parse_page(error_feed("incorrect id format for 1234.12345"))


def test_an_empty_result_is_a_valid_empty_page() -> None:
    page = parse_page(feed([], 0, 0, 10))
    assert (page.total, page.returned) == (0, 0)


@pytest.mark.parametrize(
    "data",
    [b"", b"<feed", b"not xml", b"<feed xmlns='http://www.w3.org/2005/Atom'><entry>"],
)
def test_truncated_or_malformed_xml_is_a_transient_failure(data: bytes) -> None:
    with pytest.raises(DependencyUnavailableError):
        parse_page(data)


def test_a_feed_without_totals_is_refused() -> None:
    with pytest.raises(DependencyFailedError):
        parse_page(b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>")


def test_something_else_is_not_a_feed() -> None:
    with pytest.raises(DependencyFailedError):
        parse_page(b"<html><body>Service unavailable</body></html>")


HOSTILE = [
    b'<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY a "aaaaaaaaaa">'
    b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><feed>&b;</feed>',
    b'<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY x SYSTEM "file:///etc/passwd">]><feed>&x;</feed>',
    b'<?xml version="1.0"?><!DOCTYPE feed SYSTEM "http://127.0.0.1/evil.dtd"><feed/>',
]


@pytest.mark.parametrize("data", HOSTILE)
def test_entity_expansion_and_external_references_are_refused(data: bytes) -> None:
    with pytest.raises(DependencyFailedError, match="refused"):
        parse_page(data)


def test_very_long_fields_are_bounded() -> None:
    page = parse_page(one(Paper("2412.00001", abstract="x" * 1_000_000)))
    assert len(page.entries[0].abstract or "") <= 100_000


def test_dates_are_utc_aware() -> None:
    plus = datetime(2026, 12, 1, 12, 0, tzinfo=UTC).astimezone(UTC)
    assert parse_page(one(Paper("2412.00001", published=plus))).entries[0].published == plus
