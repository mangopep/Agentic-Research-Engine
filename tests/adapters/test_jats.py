# ruff: noqa: RUF001, E501
"""JATS extraction. The fixtures are small hand-written articles with known structure: development
fixtures that check the rules. They are not the human-reviewed ground truth the extraction milestone
must be judged against (see docs/design/ingestion.md)."""

import hashlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from rag_engine.adapters.jats import MAX_DEPTH, JatsExtractor
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.extraction import BlockKind, normalise_text, numeric_tokens

ARTICLE = """<?xml version="1.0"?>
<!DOCTYPE article PUBLIC "-//NLM//DTD JATS (Z39.96) Journal Archiving and Interchange DTD v1.3 20210610//EN" "JATS-archivearticle1-3.dtd">
<article article-type="research-article" xmlns:mml="http://www.w3.org/1998/Math/MathML">
<front><article-meta>
  <article-id pub-id-type="pmcid">PMC123</article-id><article-id pub-id-type="doi">10.1/x</article-id>
  <title-group><article-title>Dose   and <italic>response</italic></article-title></title-group>
  <contrib-group><contrib contrib-type="author"><name><surname>Lovelace</surname><given-names>Ada</given-names></name></contrib></contrib-group>
  <pub-date><day>3</day><month>11</month><year>2025</year></pub-date>
  <abstract><p>We find a 12.5% reduction (p = 0.003, n = 1,204).</p></abstract>
</article-meta></front>
<body>
 <sec><title>Methods</title>
   <p>Mice received 5 mg/kg for 14 days at 37 &#xB0;C.</p>
   <sec><title>Statistics</title><p>Effect size was &#x2212;0.42 (95% CI &#x2212;0.8 to &#x2212;0.1).</p></sec>
 </sec>
 <sec><title>Results</title>
   <p>See <xref ref-type="table" rid="t1">Table 1</xref>.</p>
   <list><list-item><p>first point</p></list-item><list-item><p>second point</p></list-item></list>
   <table-wrap id="t1"><label>Table 1</label><caption><p>Responses</p></caption>
     <table><tr><th>Dose</th><th>n</th></tr><tr><td>5</td><td>1,204</td></tr></table></table-wrap>
   <fig id="f1"><label>Figure 1</label><caption><p>Survival curve</p></caption></fig>
   <disp-formula id="e1"><alternatives><tex-math>E = mc^2</tex-math>
     <mml:math><mml:mi>E</mml:mi><mml:mo>=</mml:mo><mml:mi>m</mml:mi></mml:math></alternatives></disp-formula>
 </sec>
</body>
<back><ref-list><ref id="r1"><mixed-citation>Smith J. A study. 2020;5:1-9. <pub-id pub-id-type="doi">10.2/y</pub-id></mixed-citation></ref></ref-list></back>
</article>"""


def extract(xml: str) -> object:
    return JatsExtractor().extract(xml.encode(), "application/xml")


def blocks(xml: str = ARTICLE, kind: BlockKind | None = None) -> list:  # type: ignore[type-arg]
    document = JatsExtractor().extract(xml.encode(), "application/xml")
    return [b for b in document.blocks if kind is None or b.kind is kind]


def test_the_structure_of_the_source_is_kept() -> None:
    document = JatsExtractor().extract(ARTICLE.encode(), "application/xml")
    assert not document.quality.quarantine
    assert document.quality.flags == ()
    kinds = [b.kind.value for b in document.blocks]
    assert kinds[:2] == ["title", "abstract"]
    assert kinds.count("heading") == 3
    assert document.quality.counts["table"] == 1
    assert document.quality.counts["figure-caption"] == 1
    assert document.quality.counts["equation"] == 1
    assert document.quality.counts["reference"] == 1
    assert all(b.confidence == 1.0 for b in document.blocks)  # read exactly, not reconstructed


def test_the_section_hierarchy_is_recorded_on_every_block() -> None:
    by_text = {b.text: b for b in blocks()}
    assert by_text["Mice received 5 mg/kg for 14 days at 37 °C."].section_path == ("Methods",)
    assert by_text["Effect size was −0.42 (95% CI −0.8 to −0.1)."].section_path == ("Methods", "Statistics")
    assert by_text["first point"].section_path == ("Results",)


def test_numbers_signs_and_units_come_through_exactly() -> None:
    text = " ".join(b.text for b in blocks())
    for expected in (
        "12.5%",
        "p = 0.003",
        "n = 1,204",
        "5 mg/kg",
        "14 days",
        "37 °C",
        "−0.42",
        "−0.8",
        "−0.1",
        "95%",
    ):
        assert expected in text, expected
    assert "−" in text  # the real minus sign was not turned into a hyphen


def test_white_space_is_collapsed_and_nothing_else() -> None:
    (title,) = blocks(kind=BlockKind.TITLE)
    assert title.text == "Dose and response"


def test_a_table_keeps_its_caption_label_and_cells() -> None:
    (table,) = blocks(kind=BlockKind.TABLE)
    assert table.text == "Responses"
    assert table.attributes["label"] == "Table 1"
    assert table.attributes["rows"] == [["Dose", "n"], ["5", "1,204"]]


def test_an_equation_keeps_its_source_unchanged() -> None:
    (equation,) = blocks(kind=BlockKind.EQUATION)
    assert equation.attributes["tex"] == "E = mc^2"
    assert "<mml:mi>E</mml:mi>" in str(equation.attributes["mathml"])  # the MathML, with its own prefix


def test_a_reference_keeps_its_identifiers() -> None:
    (reference,) = blocks(kind=BlockKind.REFERENCE)
    assert "A study" in reference.text
    assert reference.attributes["ids"] == {"doi": "10.2/y"}


def test_every_block_says_where_it_came_from() -> None:
    document = JatsExtractor().extract(ARTICLE.encode(), "application/xml")
    locators = [b.span.locator for b in document.blocks]
    assert all(loc.startswith("/article/") for loc in locators)
    assert len(set(locators)) == len(locators)  # distinct, so a citation can point at exactly one
    assert document.source_sha256 == hashlib.sha256(ARTICLE.encode()).hexdigest()
    assert all(b.span.format == "jats" for b in document.blocks)


def test_the_works_own_identity_and_dates_are_preserved() -> None:
    meta = JatsExtractor().extract(ARTICLE.encode(), "application/xml").metadata
    assert meta["ids"] == {"pmcid": "PMC123", "doi": "10.1/x"}
    assert meta["published"] == {"year": "2025", "month": "11", "day": "3"}
    assert meta["authors"] == ["Ada Lovelace"] or meta["authors"] == ["Lovelace Ada"]
    assert meta["article_type"] == "research-article"
    assert meta["status_flags"] == []


@pytest.mark.parametrize(
    ("change", "flag"),
    [
        ('article-type="research-article"', "retraction"),
        ('article-type="research-article"', "correction"),
    ],
)
def test_corrections_and_retractions_are_signalled_by_the_article_type(change: str, flag: str) -> None:
    xml = ARTICLE.replace(change, f'article-type="{flag}"')
    assert JatsExtractor().extract(xml.encode(), "application/xml").metadata["status_flags"] == [flag]


def test_a_notice_that_names_the_retracted_article_is_found_too() -> None:
    xml = ARTICLE.replace(
        "</article-meta>",
        '<related-article related-article-type="retracted-article" ext-link-type="doi" xlink:href="10.1/z"/></article-meta>',
    ).replace("<article ", '<article xmlns:xlink="http://www.w3.org/1999/xlink" ', 1)
    assert JatsExtractor().extract(xml.encode(), "application/xml").metadata["status_flags"] == ["retraction"]


def test_missing_parts_are_flagged_not_invented() -> None:
    xml = ARTICLE.replace("<abstract><p>We find a 12.5% reduction (p = 0.003, n = 1,204).</p></abstract>", "")
    document = JatsExtractor().extract(xml.encode(), "application/xml")
    assert "no-abstract" in document.quality.flags
    assert document.quality.score < 1.0
    assert not document.quality.quarantine  # usable, with a flag


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "not well-formed"),
        (b"<article><front>", "not well-formed"),
        (b"<html><body>nope</body></html>", "not a JATS article"),
        (b'<?xml version="1.0"?><article><front/><body/></article>', "no body text"),
        (b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><article>&x;</article>', "refused"),
        (
            b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/passwd">]><article>&x;</article>',
            "refused",
        ),
    ],
)
def test_a_document_that_is_bad_is_quarantined_with_a_reason_and_never_raised(
    content: bytes, reason: str
) -> None:
    document = JatsExtractor().extract(content, "application/xml")
    assert document.quality.quarantine
    assert document.blocks == ()  # nothing is indexed as empty or guessed
    assert reason in " ".join(document.quality.reasons)


def test_only_xml_is_accepted() -> None:
    with pytest.raises(InvalidInputError):
        JatsExtractor().extract(b"%PDF-1.7", "application/pdf")


def test_nesting_is_bounded() -> None:
    deep = "<sec><title>t</title>" * (MAX_DEPTH + 5) + "<p>x</p>" + "</sec>" * (MAX_DEPTH + 5)
    xml = f"<article><front/><body>{deep}</body></article>"
    document = JatsExtractor().extract(xml.encode(), "application/xml")
    assert document.quality.quarantine
    assert "nested deeper" in " ".join(document.quality.reasons)


def test_replacement_characters_are_flagged() -> None:
    xml = ARTICLE.replace("first point", "first � point")
    assert "replacement-characters" in JatsExtractor().extract(xml.encode(), "application/xml").quality.flags


# --- the rule that cleaning must not change scientific meaning ---------------------------------


@given(st.text(max_size=200))
def test_normalising_never_changes_a_number_sign_or_unit(text: str) -> None:
    assert numeric_tokens(normalise_text(text)) == numeric_tokens(text)


@given(st.text(max_size=100))
def test_normalising_twice_is_the_same_as_once(text: str) -> None:
    once = normalise_text(text)
    assert normalise_text(once) == once


@pytest.mark.parametrize(
    "text",
    ["p < 0.05", "−3.2 mm", "1 234 patients", "2.5e-4 mol/L", "100%", "5 mg/kg", "x ≥ 10"],
)
def test_the_symbols_and_units_a_reader_relies_on_survive(text: str) -> None:
    out = normalise_text(text)
    for symbol in ("<", "−", "≥", "%", "e-4", "mg/kg", "mol/L", "mm"):
        assert (symbol in text) == (symbol in out)
    assert numeric_tokens(out) == numeric_tokens(text)


def test_a_number_at_the_end_of_a_sentence_does_not_keep_the_punctuation() -> None:
    """`2.` and `3.1,` are the numbers 2 and 3.1; keeping the mark made one number two tokens."""
    from rag_engine.engine.core.extraction import numeric_tokens

    assert dict(numeric_tokens("k = 2. Then 3.1, and p<0.05.")) == {"2": 1, "3.1": 1, "0.05": 1}
    assert dict(numeric_tokens("n=1,234.5 and -4 and 5e-3%")) == {"1,234.5": 1, "-4": 1, "5e-3%": 1}


def test_a_figure_credit_line_with_digits_is_left_out_without_failing_the_number_check() -> None:
    """Found on a real PMC article: a figure's credit line held a link with a long hex identifier. The
    extractor keeps a figure's label and caption only, but its check collected the numbers of the whole figure
    and called the credit's digits 'lost', quarantining a good article."""
    credit = '<attrib>Map: <ext-link ext-link-type="uri" xlink:href="https://m.example/v?id=805046dd7e72460e">https://m.example/v?id=805046dd7e72460e</ext-link></attrib>'
    xml = ARTICLE.replace(
        "<caption><p>Survival curve</p></caption></fig>",
        f"<caption><p>Survival curve</p></caption>{credit}</fig>",
    ).replace(
        'xmlns:mml="http://www.w3.org/1998/Math/MathML"',
        'xmlns:mml="http://www.w3.org/1998/Math/MathML" xmlns:xlink="http://www.w3.org/1999/xlink"',
    )
    document = JatsExtractor().extract(xml.encode(), "application/xml")
    assert not document.quality.quarantine, document.quality.reasons
    (figure,) = [b for b in document.blocks if b.kind is BlockKind.FIGURE_CAPTION]
    assert figure.text == "Figure 1 Survival curve"  # the caption, not the credit
    assert "805046" not in figure.text


def test_a_number_that_a_bug_changes_is_still_caught_and_the_article_quarantined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Simulates a normaliser that alters a digit: the kept text then differs from the source."""
    from rag_engine.adapters import jats

    monkeypatch.setattr(jats, "normalise_text", lambda text: text.replace("37", "38"))
    document = JatsExtractor().extract(ARTICLE.encode(), "application/xml")
    assert document.quality.quarantine
    assert "a number differs from the source text" in document.quality.reasons
