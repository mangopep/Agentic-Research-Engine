# ruff: noqa: RUF001, E501, PT018  (minus signs are the point; one-line asserts read better here)
"""Chunking rules, checked on small documents built by hand and on random ones.

The properties are the promises in `engine/core/chunking.py`: limits hold, text is the original,
no number is lost or cut, nothing crosses a section, and the same input gives the same chunks.
"""

import re
from itertools import pairwise

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from rag_engine.engine.core.chunking import (
    CHUNKER_VERSION,
    FLAG_OCR_NUMBERS,
    FLAG_OVERLAP,
    FLAG_OVERSIZE,
    FLAG_TABLE_SPLIT,
    Chunk,
    ChunkingConfig,
    chunk_id,
)
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.extraction import (
    Block,
    BlockKind,
    ExtractedDocument,
    QualityReport,
    SourceSpan,
    numeric_tokens,
)
from rag_engine.engine.services.chunker import ApproximateTokenizer, Chunker

TOKENIZER = ApproximateTokenizer()
SMALL = ChunkingConfig(max_tokens=60, target_tokens=40, overlap_ratio=0.4)  # a sentence is about 11 tokens
QUALITY = QualityReport(1.0, (), False, ())


_LOCATORS: dict[tuple[object, ...], int] = {}


def block(kind: BlockKind, text: str, path: tuple[str, ...] = ("Methods",), **attributes: object) -> Block:
    # The same block always has the same locator, and different blocks never share one, as in a real
    # document where a locator is an element path. (A hash modulo 10,000 collided now and then, and
    # the random-document test then looked a block up under another block's locator.)
    n = _LOCATORS.setdefault((kind, text, path), len(_LOCATORS))
    return Block(kind, text, path, SourceSpan("jats", f"/article/body/p[{n}]"), 1.0, attributes)


def para(text: str, path: tuple[str, ...] = ("Methods",)) -> Block:
    return block(BlockKind.PARAGRAPH, text, path)


def document(*blocks: Block, sha: str = "a" * 64) -> ExtractedDocument:
    return ExtractedDocument(sha, "jats", "1", tuple(blocks), QUALITY)


def run(doc: ExtractedDocument, config: ChunkingConfig = SMALL) -> list[Chunk]:
    return list(Chunker(TOKENIZER, config).chunk(doc).chunks)


def sentences(n: int, word: str = "alpha") -> str:
    return " ".join(f"This is sentence {i} about {word} dosing in mice." for i in range(n))


# --- structure ---------------------------------------------------------------------------------


def test_a_chunk_never_crosses_a_section() -> None:
    doc = document(para(sentences(3), ("A",)), para(sentences(3), ("B",)), para(sentences(3), ("A", "C")))
    chunks = run(doc)
    assert [c.section_path for c in chunks] == [("A",), ("B",), ("A", "C")]
    assert all(c.text.count("\n\n") == 0 for c in chunks)


def test_heading_path_is_in_the_embedded_text_only() -> None:
    (chunk,) = run(document(para("One short sentence here.", ("Results", "Dose"))))
    assert chunk.embed_text == "Results > Dose\n\nOne short sentence here."
    assert chunk.text == "One short sentence here."
    assert chunk.token_count == TOKENIZER.count(chunk.embed_text)


def test_heading_blocks_and_references_are_skipped_and_counted() -> None:
    doc = document(
        block(BlockKind.HEADING, "Methods"),
        para("A real paragraph."),
        block(BlockKind.REFERENCE, "Smith J. 2020. A paper."),
        block(BlockKind.FOOTNOTE, "A footnote."),
    )
    result = Chunker(TOKENIZER, SMALL).chunk(doc)
    assert [c.text for c in result.chunks] == ["A real paragraph."]
    assert result.skipped_blocks == 3
    kept = Chunker(TOKENIZER, ChunkingConfig(max_tokens=60, target_tokens=40, include_references=True)).chunk(
        doc
    )
    assert any("Smith J." in c.text for c in kept.chunks)


def test_title_and_abstract_are_chunks_of_their_own() -> None:
    doc = document(
        block(BlockKind.TITLE, "Dose and response", ()),
        block(BlockKind.ABSTRACT, "We find a reduction.", ()),
        para("Mice received a dose.", ()),
    )
    assert [c.kinds for c in run(doc)] == [(BlockKind.TITLE,), (BlockKind.ABSTRACT,), (BlockKind.PARAGRAPH,)]


def test_small_paragraphs_in_one_section_are_packed_together() -> None:
    (chunk,) = run(document(para("First."), para("Second."), para("Third.")))
    assert chunk.text == "First.\n\nSecond.\n\nThird."
    assert len(chunk.spans) == 3


# --- sizes, overlap ----------------------------------------------------------------------------


def test_long_text_is_cut_between_sentences_within_the_limit() -> None:
    chunks = run(document(para(sentences(30))))
    assert len(chunks) > 3
    assert all(c.token_count <= SMALL.max_tokens for c in chunks)
    assert all(c.text.rstrip().endswith(".") for c in chunks)


def test_neighbouring_chunks_repeat_a_few_sentences_and_say_so() -> None:
    chunks = run(document(para(sentences(30))))
    assert FLAG_OVERLAP not in chunks[0].flags
    for before, after in pairwise(chunks):
        assert FLAG_OVERLAP in after.flags
        assert 0 < after.overlap_tokens <= SMALL.overlap_tokens
        repeated = after.text[: after.text.index(".") + 1]
        assert repeated in before.text


def test_no_overlap_across_a_section_boundary_or_with_zero_ratio() -> None:
    chunks = run(document(para(sentences(10), ("A",)), para(sentences(10), ("B",))))
    first_of_b = next(c for c in chunks if c.section_path == ("B",))
    assert FLAG_OVERLAP not in first_of_b.flags
    flat = run(
        document(para(sentences(30))), ChunkingConfig(max_tokens=60, target_tokens=40, overlap_ratio=0.0)
    )
    assert all(FLAG_OVERLAP not in c.flags for c in flat)


def test_an_abbreviation_does_not_end_a_sentence() -> None:
    text = "Smith et al. reported a result. See Fig. 3 for details. The dose was 5 mg."
    chunks = run(document(para(text)), ChunkingConfig(max_tokens=20, target_tokens=16, overlap_ratio=0.0))
    for c in chunks:
        assert not c.text.rstrip().endswith(("et al.", "Fig."))


def test_a_sentence_too_long_for_a_chunk_is_cut_between_words_and_loses_nothing() -> None:
    words = [f"word{i}" for i in range(200)]
    text = " ".join(words)
    chunks = run(document(para(text)), ChunkingConfig(max_tokens=40, target_tokens=30, overlap_ratio=0.0))
    assert all(c.token_count <= 40 for c in chunks)
    assert " ".join(c.text for c in chunks).split() == words


def test_a_cut_never_falls_inside_a_number_with_a_space_separator() -> None:
    text = " ".join(f"{i} 234" for i in range(100, 160))  # "100 234 101 234 ..." digit, space, digit
    chunks = run(document(para(text)), ChunkingConfig(max_tokens=24, target_tokens=20, overlap_ratio=0.0))
    assert len(chunks) > 3
    for before, after in pairwise(chunks):
        assert not (before.text[-1].isdigit() and after.text[0].isdigit()) or before.text.split()[-1] == "234"


def test_a_single_word_longer_than_the_limit_is_kept_whole_and_flagged() -> None:
    (chunk,) = run(document(para("x" * 600)), ChunkingConfig(max_tokens=40, target_tokens=30))
    assert chunk.text == "x" * 600
    assert FLAG_OVERSIZE in chunk.flags


# --- tables and equations ----------------------------------------------------------------------


def table(rows: list[list[str]], caption: str = "Doses used.", label: str = "Table 1") -> Block:
    return block(BlockKind.TABLE, caption, ("Results",), rows=rows, label=label)


def test_a_small_table_is_one_chunk_with_label_caption_and_rows() -> None:
    (chunk,) = run(document(table([["Group", "Dose"], ["A", "5 mg"], ["B", "10 mg"]])))
    assert chunk.kinds == (BlockKind.TABLE,)
    assert chunk.text == "Table 1 Doses used.\nGroup | Dose\nA | 5 mg\nB | 10 mg"
    assert chunk.flags == ()


def test_a_large_table_is_cut_between_rows_and_every_part_keeps_the_header() -> None:
    rows = [["Group", "Dose"], *[[f"G{i}", f"{i}.5 mg"] for i in range(40)]]
    chunks = run(document(table(rows)))
    assert len(chunks) > 2
    assert all(FLAG_TABLE_SPLIT in c.flags and "Group | Dose" in c.text for c in chunks)
    assert all(c.token_count <= SMALL.max_tokens for c in chunks)
    body = [
        line
        for c in chunks
        for line in c.text.splitlines()
        if line.startswith("G") and "|" in line and line != "Group | Dose"
    ]
    assert body == [f"G{i} | {i}.5 mg" for i in range(40)]  # every row once, in order, none cut


def test_a_table_is_never_mixed_with_the_prose_around_it() -> None:
    doc = document(
        block(BlockKind.PARAGRAPH, "Before the table.", ("Results",)),
        table([["a", "b"], ["1", "2"]]),
        block(BlockKind.PARAGRAPH, "After the table.", ("Results",)),
    )
    assert [c.kinds for c in run(doc)] == [(BlockKind.PARAGRAPH,), (BlockKind.TABLE,), (BlockKind.PARAGRAPH,)]


def test_an_equation_is_one_chunk_and_never_cut_even_when_too_long() -> None:
    short = block(BlockKind.EQUATION, r"E = mc^2", ("Theory",))
    long = block(BlockKind.EQUATION, r"\sum_{i=1}^{n} " * 30, ("Theory",))
    chunks = run(document(short, long))
    assert chunks[0].text == r"E = mc^2" and chunks[0].flags == ()
    assert chunks[1].text == r"\sum_{i=1}^{n} " * 30 and FLAG_OVERSIZE in chunks[1].flags
    assert chunks[0].spans[0].char_start == 0 and chunks[0].spans[0].char_end == len(chunks[0].text)


# --- identifiers and versions ------------------------------------------------------------------


def test_same_input_gives_the_same_chunks_and_ids() -> None:
    doc = document(para(sentences(30)), table([["a"], ["1"]]))
    assert run(doc) == run(doc)


def test_ids_depend_on_the_document_version_the_chunker_version_and_the_position() -> None:
    a = run(document(para(sentences(20)), sha="a" * 64))
    b = run(document(para(sentences(20)), sha="b" * 64))
    assert len({c.chunk_id for c in a + b}) == len(a) + len(b)
    assert a[3].chunk_id == chunk_id("a" * 64, CHUNKER_VERSION, 3)
    assert chunk_id("a" * 64, "chunker-other", 3) != a[3].chunk_id
    assert all(c.ordinal == i for i, c in enumerate(a))


def test_content_hash_changes_only_when_the_text_changes() -> None:
    one = run(document(para("The dose was 5 mg.")))[0]
    same = run(document(para("The dose was 5 mg."), sha="c" * 64))[0]
    other = run(document(para("The dose was 6 mg.")))[0]
    assert one.content_sha256 == same.content_sha256 != other.content_sha256
    assert one.chunk_id != same.chunk_id


def test_provenance_points_back_to_the_exact_slice_of_the_block() -> None:
    text = sentences(12)
    b = para(text)
    doc = document(b)
    for chunk in run(doc):
        pieces = [text[s.char_start : s.char_end] for s in chunk.spans]
        assert chunk.text == "\n\n".join(pieces)
        assert all(s.locator == b.span.locator and s.format == "jats" for s in chunk.spans)


def test_offsets_add_to_a_block_that_is_itself_part_of_a_longer_text() -> None:
    inner = Block(
        BlockKind.PARAGRAPH,
        "Hello there. Second one.",
        ("A",),
        SourceSpan("pdf", "page:3", 3, 1000, 1024),
        0.9,
    )
    (chunk,) = run(document(inner))
    assert (chunk.spans[0].char_start, chunk.spans[0].char_end, chunk.spans[0].page) == (1000, 1024, 3)


@pytest.mark.parametrize(
    "settings_",
    [
        {"max_tokens": 100, "target_tokens": 200},
        {"max_tokens": 100, "target_tokens": 8},
        {"overlap_ratio": 0.9},
    ],
)
def test_bad_settings_are_refused(settings_: dict[str, float]) -> None:
    with pytest.raises(InvalidInputError):
        ChunkingConfig(**settings_)  # type: ignore[arg-type]


def test_an_empty_or_blank_document_gives_no_chunks() -> None:
    assert run(document()) == []
    assert run(document(para("   \n "))) == []


# --- properties on random documents ------------------------------------------------------------

WORDS = st.sampled_from(
    ["dose", "mice", "5", "12.5%", "−0.42", "1 234", "p<0.05", "(n=3)", "Fig.", "et", "al.", "of", "the"]
)
TEXT = st.lists(WORDS, min_size=1, max_size=120).map(" ".join)
PATH = st.sampled_from([("A",), ("A", "B"), ("C",)])
PARA = st.builds(para, TEXT, PATH)


@settings(max_examples=150, suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(st.lists(PARA, min_size=1, max_size=8), st.integers(40, 120))
def test_properties_hold_on_random_documents(blocks: list[Block], limit: int) -> None:
    config = ChunkingConfig(max_tokens=limit, target_tokens=max(16, limit * 2 // 3), overlap_ratio=0.2)
    doc = document(*blocks)
    chunks = run(doc, config)
    assert chunks == run(doc, config)  # deterministic
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert c.token_count <= limit or FLAG_OVERSIZE in c.flags
        paths = {tuple(b.section_path) for b in blocks if any(s.locator == b.span.locator for s in c.spans)}
        assert paths == {c.section_path}  # one section only
        sources = {s.locator: b for b in blocks for s in c.spans if s.locator == b.span.locator}
        pieces = [sources[s.locator].text[s.char_start : s.char_end] for s in c.spans]
        assert c.text == "\n\n".join(pieces)  # the text is only slices of the original
    wanted = numeric_tokens(" ".join(b.text for b in blocks))
    got = numeric_tokens(" ".join(c.text for c in chunks))
    assert not (wanted - got), "a number was lost or changed"  # overlap may repeat numbers, never drop them


@settings(max_examples=100, deadline=None)
@given(TEXT)
def test_every_word_survives_when_there_is_no_overlap(text: str) -> None:
    config = ChunkingConfig(max_tokens=30, target_tokens=20, overlap_ratio=0.0)
    chunks = run(document(para(text)), config)
    assert re.sub(r"\s+", " ", " ".join(c.text for c in chunks)).strip() == re.sub(r"\s+", " ", text).strip()


# --- from a real extractor ---------------------------------------------------------------------

ARTICLE = b"""<?xml version="1.0"?>
<article article-type="research-article" xmlns:mml="http://www.w3.org/1998/Math/MathML">
<front><article-meta><title-group><article-title>Dose and response</article-title></title-group>
<abstract><p>We find a 12.5% reduction (p = 0.003, n = 1,204).</p></abstract></article-meta></front>
<body><sec><title>Methods</title>
<p>Mice received 5 mg/kg for 14 days at 37 &#xB0;C. Effect size was &#x2212;0.42 (95% CI &#x2212;0.8 to &#x2212;0.1).</p>
<table-wrap><label>Table 1</label><caption><p>Doses.</p></caption><table><tr><th>Group</th><th>Dose</th></tr>
<tr><td>A</td><td>5 mg</td></tr><tr><td>B</td><td>10 mg</td></tr></table></table-wrap>
<disp-formula><tex-math>E = mc^2</tex-math></disp-formula>
</sec></body></article>"""


def test_chunks_from_a_jats_article_keep_every_number_and_the_structure() -> None:
    from rag_engine.adapters.jats import JatsExtractor

    extracted = JatsExtractor().extract(ARTICLE, "application/xml")
    result = Chunker(TOKENIZER, ChunkingConfig()).chunk(extracted)
    kinds = [c.kinds for c in result.chunks]
    assert (BlockKind.TABLE,) in kinds and (BlockKind.EQUATION,) in kinds and (BlockKind.ABSTRACT,) in kinds
    chunked = " ".join(c.text for c in result.chunks)
    assert "Table 1 Doses." in chunked and "A | 5 mg" in chunked and "E = mc^2" in chunked
    source = " ".join(b.text for b in extracted.blocks if b.kind is not BlockKind.HEADING)
    assert not (numeric_tokens(source) - numeric_tokens(chunked))
    assert "−0.42" in chunked and "1,204" in chunked  # the minus sign and the separators are untouched
    assert result.source_sha256 == extracted.source_sha256 and result.chunker_version == CHUNKER_VERSION


def test_a_very_long_text_of_short_sentences_is_chunked_whole_and_correctly() -> None:
    """The sentence check once looked back to the start of the text for every full stop, so run time
    grew with the square of the length (11 s for 400,000 characters). It now looks back a few characters."""
    text = " ".join(f"Dose {i} was 1 234.5 mg." for i in range(6000))  # about 150,000 characters
    chunks = run(document(para(text)), ChunkingConfig())
    assert len(chunks) > 50
    assert not (numeric_tokens(text) - numeric_tokens(" ".join(c.text for c in chunks)))
    assert all(c.token_count <= 512 for c in chunks)


def test_the_test_helper_gives_different_blocks_different_locators() -> None:
    first, second = para("one"), para("two")
    assert first.span.locator != second.span.locator
    assert para("one").span.locator == first.span.locator


def test_a_chunk_read_by_ocr_that_holds_digits_says_its_numbers_are_unverified() -> None:
    """The flag is on the chunk, so it is conservative: a chunk that joins an OCR paragraph with others carries it.
    Chunks never join text across sections, so these three are separate chunks."""
    ocr = block(
        BlockKind.PARAGRAPH, "The dose was 12.5 mg daily for the whole of the study period.",
        ocr=True, numbers_unverified=True,
    )  # fmt: skip
    plain = block(
        BlockKind.PARAGRAPH, "No digits are written anywhere in this sentence.", ("Results",), ocr=True
    )
    text_layer = block(BlockKind.PARAGRAPH, "A born digital paragraph with 7 samples in it.", ("Discussion",))
    chunks = Chunker(TOKENIZER, SMALL).chunk(document(ocr, plain, text_layer)).chunks
    flagged = [c for c in chunks if FLAG_OCR_NUMBERS in c.flags]
    assert flagged
    assert all("12.5" in c.text for c in flagged)
    assert not [c for c in chunks if "7 samples" in c.text and FLAG_OCR_NUMBERS in c.flags]
    assert not [c for c in chunks if "No digits" in c.text and FLAG_OCR_NUMBERS in c.flags]
