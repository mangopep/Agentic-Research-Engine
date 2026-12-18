# ruff: noqa: PT018  (one-line asserts read better here)
"""The PDF extractor on PDFs built here, so every expectation is known exactly.

Real papers are measured separately (tests/integration/test_pdf_real.py). The OCR path is tested with a fake
reader for its logic and, when Tesseract is installed, once with the real one.
"""

import io
from collections import Counter

import pytest
from pypdf import PdfReader, PdfWriter

from rag_engine.adapters import pdf as pdf_module
from rag_engine.adapters.pdf import (
    IsolatedPdfExtractor,
    OcrPage,
    PdfExtractor,
    parse_tesseract_tsv,
    tesseract_available,
    tesseract_ocr,
)
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.extraction import BlockKind, ExtractedDocument, numeric_tokens

Line = tuple[float, bool, str]  # font size, bold, text
FILLER = "The participants took part in the study for twelve weeks and were seen every four weeks"


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(pages: list[list[Line]]) -> bytes:
    """A minimal PDF: Helvetica and Helvetica-Bold, one text line per row, from the top down."""
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids: list[int] = []
    for lines in pages:
        y = 760.0
        stream = []
        for size, bold, text in lines:
            stream.append(f"BT /F{2 if bold else 1} {size} Tf 56 {y} Td ({_escape(text)}) Tj ET")
            y -= size * 1.5
        body = "\n".join(stream).encode("latin-1")
        content_id = len(objects) + 2
        page_id = len(objects) + 1
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R "
            f"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> "
            f"/F2 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >> >> >> >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(body) + body + b"\nendstream")
        kids.append(page_id)
    objects[1] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    )
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def prose(n: int = 4, tag: str = "") -> list[Line]:
    """Body lines. Give each page its own `tag`: the same line on three pages is a running header."""
    return [(10.0, False, f"{FILLER} {tag}{i}.") for i in range(n)]


def with_blank_pages(text_pdf: bytes, blank: int) -> bytes:
    """The text pages followed by `blank` pages that hold nothing a text parser can read."""
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(text_pdf)))
    for _ in range(blank):
        writer.add_blank_page(612, 792)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def extract(pdf: bytes, **options: object) -> object:
    return PdfExtractor(use_tesseract=False, **options).extract(pdf, "application/pdf")  # type: ignore[arg-type]


def test_headings_become_blocks_and_paragraphs_know_their_section_and_page() -> None:
    pdf = make_pdf(
        [
            [(18.0, True, "Introduction"), *prose(), (14.0, True, "Aims")],
            [*prose(), (18.0, True, "Methods"), *prose()],
        ]
    )
    doc = extract(pdf)
    assert not doc.quality.quarantine  # type: ignore[attr-defined]
    blocks = doc.blocks  # type: ignore[attr-defined]
    headings = [(b.text, b.section_path, b.span.page) for b in blocks if b.kind is BlockKind.HEADING]
    assert headings == [
        ("Introduction", ("Introduction",), 1),
        ("Aims", ("Introduction", "Aims"), 1),
        ("Methods", ("Methods",), 2),
    ]
    paragraphs = [b for b in blocks if b.kind is BlockKind.PARAGRAPH]
    assert [(b.section_path, b.span.page, b.span.locator) for b in paragraphs] == [
        (("Introduction",), 1, "page:1/block:2"),
        (("Introduction", "Aims"), 2, "page:2/block:1"),  # the section carries over the page break
        (("Methods",), 2, "page:2/block:3"),
    ]
    assert all(b.span.format == "pdf" and 0 < b.confidence < 1 for b in blocks)


def test_a_table_row_stays_one_line_and_numbers_are_unchanged() -> None:
    table = [
        (10.0, False, "Dose 5 mg 12.4"),
        (10.0, False, "Placebo 0 mg 3.1"),
        (10.0, False, "Total 5 mg -15.5"),
    ]
    pdf = make_pdf([[*prose(), *table]])
    doc = extract(pdf)
    text = "\n".join(b.text for b in doc.blocks)  # type: ignore[attr-defined]
    assert "Dose 5 mg 12.4\nPlacebo 0 mg 3.1\nTotal 5 mg -15.5" in text
    sent = Counter(numeric_tokens(" ".join(t for _, _, t in table)))
    assert not (sent - numeric_tokens(text))  # nothing lost or changed


def test_a_page_without_text_is_flagged_and_too_many_quarantine_the_document() -> None:
    text = make_pdf([prose(), prose(), prose(), prose(), prose(), prose()])
    few = extract(with_blank_pages(text, 1))  # 1 of 7 pages
    assert not few.quality.quarantine  # type: ignore[attr-defined]
    assert "pages-without-text:1" in few.quality.flags  # type: ignore[attr-defined]
    many = extract(with_blank_pages(make_pdf([prose(), prose(), prose()]), 3))  # 3 of 6
    assert many.quality.quarantine  # type: ignore[attr-defined]
    assert "OCR is not available" in many.quality.reasons[0]  # type: ignore[attr-defined]
    assert many.blocks == ()  # type: ignore[attr-defined]


def test_ocr_reads_pages_without_text_and_marks_what_it_read() -> None:
    asked: list[int] = []

    def fake(pdf: bytes, page: int) -> str:
        asked.append(page)
        return "Scanned results\n" + "\n".join(f"{FILLER} scan {i}." for i in range(3)) + "\nDose 7 mg 8.5"

    pdf = with_blank_pages(make_pdf([prose()]), 2)
    doc = PdfExtractor(fake, use_tesseract=False).extract(pdf, "application/pdf")
    assert asked == [1, 2]  # zero-based, only the pages that had no text
    scanned = [b for b in doc.blocks if b.span.locator.endswith("/ocr")]
    assert [b.span.page for b in scanned] == [2, 3]
    assert all(b.confidence == 0.7 for b in scanned)
    assert all(
        b.attributes == {"ocr": True, "numbers_unverified": True}
        for b in scanned
        if any(c.isdigit() for c in b.text)
    )
    assert "ocr-pages:2" in doc.quality.flags and doc.metadata["ocr_pages"] == [2, 3]
    assert not doc.quality.quarantine
    assert "Dose 7 mg 8.5" in scanned[0].text


def test_a_failing_ocr_is_a_failed_page_and_too_many_quarantine() -> None:
    def broken(pdf: bytes, page: int) -> str:
        raise OSError("tesseract failed")

    pdf = with_blank_pages(make_pdf([prose()]), 1)
    doc = PdfExtractor(broken, use_tesseract=False).extract(pdf, "application/pdf")
    assert doc.quality.quarantine
    assert "1 of 2 pages could not be read" in doc.quality.reasons[0]


def test_garbled_text_is_quarantined_not_indexed() -> None:
    def garbage(pdf: bytes, page: int) -> str:
        return ("�" * 5 + " word") * 80

    doc = PdfExtractor(garbage, use_tesseract=False).extract(
        with_blank_pages(make_pdf([prose()]), 1), "application/pdf"
    )
    assert doc.quality.quarantine
    assert "garbled" in doc.quality.reasons[0]


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"", "not a PDF"),
        (b"this is a text file, not a PDF at all " * 20, "not a PDF"),
        (b"%PDF-1.4\n1 0 obj\n<< /Broken", "cannot be read"),
    ],
)
def test_a_file_that_is_not_a_readable_pdf_is_quarantined_with_a_reason(content: bytes, reason: str) -> None:
    doc = extract(content)
    assert doc.quality.quarantine and reason in doc.quality.reasons[0]  # type: ignore[attr-defined]
    assert doc.blocks == ()  # type: ignore[attr-defined]


def test_an_encrypted_pdf_is_quarantined() -> None:
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(make_pdf([prose()]))))
    writer.encrypt("secret")
    out = io.BytesIO()
    writer.write(out)
    doc = extract(out.getvalue())
    assert doc.quality.quarantine and "encrypted" in doc.quality.reasons[0]  # type: ignore[attr-defined]


def test_limits_and_wrong_media_types(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(InvalidInputError):
        PdfExtractor(use_tesseract=False).extract(make_pdf([prose()]), "application/xml")
    monkeypatch.setattr(pdf_module, "MAX_PAGES", 2)
    doc = extract(make_pdf([prose(), prose(), prose()]))
    assert doc.quality.quarantine and "more pages" in doc.quality.reasons[0]  # type: ignore[attr-defined]
    monkeypatch.setattr(pdf_module, "MAX_BYTES", 100)
    assert "larger than allowed" in extract(make_pdf([prose()])).quality.reasons[0]  # type: ignore[attr-defined]


def test_the_same_file_gives_the_same_blocks_and_ties_to_its_bytes() -> None:
    pdf = make_pdf([[(18.0, True, "Results"), *prose()]])
    first, second = extract(pdf), extract(pdf)
    assert first.blocks == second.blocks  # type: ignore[attr-defined]
    import hashlib

    assert first.source_sha256 == hashlib.sha256(pdf).hexdigest()  # type: ignore[attr-defined]


def test_the_isolated_extractor_gives_the_same_answer_and_survives_a_timeout() -> None:
    pdf = make_pdf([[(18.0, True, "Results"), *prose()]])
    inline = extract(pdf)
    isolated = IsolatedPdfExtractor(timeout=120, use_tesseract=False).extract(pdf, "application/pdf")
    assert isolated.blocks == inline.blocks  # type: ignore[attr-defined]
    stalled = IsolatedPdfExtractor(timeout=0.001, use_tesseract=False).extract(pdf, "application/pdf")
    assert stalled.quality.quarantine and "longer than allowed" in stalled.quality.reasons[0]


@pytest.mark.skipif(not tesseract_available(), reason="tesseract is not installed")
def test_real_tesseract_reads_a_scanned_page() -> None:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1700, 600), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=48)
    for row, text in enumerate(
        ["The patients received a dose of 12.5 mg daily", "Mortality fell by 38 percent in the treated group"]
    ):
        draw.text((60, 80 + row * 120), text, fill="black", font=font)
    out = io.BytesIO()
    image.save(out, format="PDF")
    page = tesseract_ocr(out.getvalue(), 0)
    text = page.text
    assert 0.6 < page.confidence <= 1.0
    assert "12.5" in text and "38" in text and "dose" in text.lower()


def test_digit_glyph_names_become_digits_and_nothing_else_is_guessed() -> None:
    from rag_engine.adapters.pdf import repair_glyph_names

    text, repaired, leftover = repair_glyph_names(
        "p = 0./zero.tnum/five.tnum, n = /one.lnum/two.onum, 10/two.sups, see /doi.org"
    )
    assert text == "p = 0.05, n = 12, 10/two.sups, see /doi.org"  # a superscript is not turned into a digit
    assert (repaired, leftover) == (4, 1)  # the .sups name is counted, the URL is not


def test_a_page_whose_digits_were_glyph_names_is_repaired_and_flagged() -> None:
    lines = [*prose(), (10.0, False, "The effect was 0./zero.tnum/five.tnum and n = /one.tnum/two.tnum")]
    doc = extract(make_pdf([lines]))
    text = "\n".join(b.text for b in doc.blocks)  # type: ignore[attr-defined]
    assert "0.05" in text and "n = 12" in text and ".tnum" not in text
    assert "glyph-names-repaired:4" in doc.quality.flags  # type: ignore[attr-defined]
    assert not doc.quality.quarantine  # type: ignore[attr-defined]


def test_words_split_by_a_hyphen_at_a_line_end_are_joined_and_nothing_else_is() -> None:
    from rag_engine.adapters.pdf import join_split_words

    assert join_split_words("hydrophobic interac-\ntions between") == "hydrophobic interactions between"
    assert join_split_words("range 10-\n12 mg") == "range 10-\n12 mg"  # a digit follows: not a split word
    assert join_split_words("see Fig.-\nA") == "see Fig.-\nA"  # an uppercase letter follows
    assert join_split_words("dose -\nresponse") == "dose -\nresponse"  # a spaced dash is not a split word
    assert join_split_words("end-\n") == "end-\n"  # nothing follows


def test_a_split_word_is_joined_in_the_blocks_and_the_numbers_still_agree() -> None:
    lines = [
        *prose(),
        (10.0, False, "The binding was seen in the interac-"),
        (10.0, False, "tions at 12.5 and 3.4"),
    ]
    doc = extract(make_pdf([lines]))
    text = "\n".join(b.text for b in doc.blocks)  # type: ignore[attr-defined]
    assert "interactions at 12.5 and 3.4" in text
    assert not doc.quality.quarantine  # type: ignore[attr-defined]


def sections(*names: str, extra: list[Line] | None = None) -> list[list[Line]]:
    """Pages where every named heading is set the same way, followed by body text."""
    pages = []
    for name in names:
        pages.append([(12.0, True, name), *prose(), *(extra or [])])
    return pages


def test_a_label_set_like_a_heading_is_not_taken_for_one() -> None:
    labels = [(8.0, True, "FIGURE 3"), (8.0, True, "KEYWORDS")]  # captions and field labels are set small
    pdf = make_pdf(
        [
            [(12.0, True, name), *prose(tag=name), *labels, *prose(tag=name + "b")]
            for name in ("Methods", "Results", "Discussion")
        ]
    )
    doc = extract(pdf)
    headings = [b.text for b in doc.blocks if b.kind is BlockKind.HEADING]  # type: ignore[attr-defined]
    assert "Methods" in headings
    assert not {"FIGURE 3", "KEYWORDS"} & set(headings)


def test_a_style_that_is_not_repeated_in_short_runs_is_body_text_not_headings() -> None:
    """A block of bold lines is a quoted passage or a box, not a series of headings."""
    block = [(10.0, True, f"{FILLER} {i}") for i in range(8)]
    doc = extract(make_pdf([[*prose(), *block, *prose()]]))
    assert not [b for b in doc.blocks if b.kind is BlockKind.HEADING]  # type: ignore[attr-defined]


def test_a_heading_wrapped_over_two_lines_is_one_heading() -> None:
    pages = [
        [(14.0, True, "Statins range in herbicidal"), (14.0, True, "activity across species"), *prose()],
        [(14.0, True, "Plant specific analogues"), (14.0, True, "of statins"), *prose()],
    ]
    doc = extract(make_pdf(pages))
    headings = [b.text for b in doc.blocks if b.kind is BlockKind.HEADING]  # type: ignore[attr-defined]
    assert headings == [
        "Statins range in herbicidal activity across species",
        "Plant specific analogues of statins",
    ]


def test_a_running_header_on_every_page_is_not_a_heading() -> None:
    pages = [
        [(12.0, True, "Journal of Examples 2026"), (12.0, True, name), *prose(tag=name)]
        for name in ("Aims", "Methods", "Results")
    ]
    doc = extract(make_pdf(pages))
    headings = [b.text for b in doc.blocks if b.kind is BlockKind.HEADING]  # type: ignore[attr-defined]
    assert "Journal of Examples 2026" not in headings
    assert headings == ["Aims", "Methods", "Results"]


def test_a_running_header_that_carries_the_page_number_is_not_a_heading() -> None:
    """Journals print `Nature Communications | (2022) 13:5560 3`; only the page number changes."""
    pages = [
        [
            (12.0, True, f"Journal of Examples | (2026) 13:5560 {n}"),
            (12.0, True, f"Journal of Examples {n:02d} examples.org"),
            (12.0, True, name),
            *prose(tag=name),
        ]
        for n, name in enumerate(("Aims", "Methods", "Results", "Discussion"), start=1)
    ]
    doc = extract(make_pdf(pages))
    headings = [b.text for b in doc.blocks if b.kind is BlockKind.HEADING]  # type: ignore[attr-defined]
    assert headings == ["Aims", "Methods", "Results", "Discussion"]


def test_every_block_has_its_own_locator_so_a_citation_can_name_the_block() -> None:
    pages = [
        [(14.0, True, name), *prose(tag=name), (14.0, True, name + " two"), *prose(tag=name + "x")]
        for name in ("Aims", "Methods", "Results")
    ]
    doc = extract(make_pdf(pages))
    locators = [b.span.locator for b in doc.blocks]  # type: ignore[attr-defined]
    assert len(locators) == len(set(locators)) > 6
    assert all(loc.startswith(f"page:{b.span.page}/") for loc, b in zip(locators, doc.blocks, strict=True))  # type: ignore[attr-defined]


def scanned_pdf(read: OcrPage | str, blank: int = 2) -> ExtractedDocument:
    pdf = with_blank_pages(make_pdf([prose()]), blank)
    return PdfExtractor(lambda _pdf, _page: read, use_tesseract=False).extract(pdf, "application/pdf")


def test_a_block_read_by_ocr_carries_how_sure_the_engine_was_but_never_more_than_a_text_layer() -> None:
    text = "Scanned results\n" + "\n".join(f"{FILLER} scan {i}." for i in range(3))
    sure = scanned_pdf(OcrPage(text, 0.82))
    unsure = scanned_pdf(OcrPage(text, 0.64))
    certain = scanned_pdf(OcrPage(text, 0.99))

    def ocr(doc: ExtractedDocument) -> set[float]:
        return {b.confidence for b in doc.blocks if b.attributes.get("ocr")}

    assert ocr(sure) == {0.82} and ocr(unsure) == {0.64} and ocr(certain) == {0.85}


def test_pages_the_ocr_engine_doubts_are_not_indexed_and_too_many_quarantine_the_document() -> None:
    text = "Scanned results\n" + "\n".join(f"{FILLER} scan {i}." for i in range(3))
    doubtful = scanned_pdf(OcrPage(text, 0.41), blank=1)  # 1 of 2 pages
    assert doubtful.quality.quarantine
    assert "1 of 2 pages could not be read" in doubtful.quality.reasons[0]
    assert "ocr-low-confidence:1" in doubtful.quality.flags
    assert doubtful.blocks == ()


def test_one_doubtful_page_among_many_is_left_out_and_reported() -> None:
    pages = [prose(tag=f"p{i}") for i in range(12)]
    pdf = with_blank_pages(make_pdf(pages), 1)
    text = "Scanned results\n" + "\n".join(f"{FILLER} scan {i}." for i in range(3))
    doc = PdfExtractor(lambda _p, _n: OcrPage(text, 0.3), use_tesseract=False).extract(pdf, "application/pdf")
    assert not doc.quality.quarantine
    assert {"unreadable-pages:1", "ocr-low-confidence:1"} <= set(doc.quality.flags)
    assert not [b for b in doc.blocks if b.attributes.get("ocr")]


def test_the_tesseract_table_becomes_lines_paragraphs_and_a_mean_confidence() -> None:
    head = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"

    def row(level: int, b: int, par: int, line: int, word: int, conf: float, text: str) -> str:
        return f"{level}\t1\t{b}\t{par}\t{line}\t{word}\t0\t0\t10\t10\t{conf}\t{text}"

    tsv = "\n".join(
        [
            head,
            row(1, 0, 0, 0, 0, -1, ""),
            row(5, 1, 1, 1, 1, 96, "Dose"),
            row(5, 1, 1, 1, 2, 90, "was"),
            row(5, 1, 1, 2, 1, 80, "12.5"),
            row(5, 2, 1, 1, 1, 70, "Next"),
            row(5, 2, 1, 1, 2, -1, ""),  # no word, no confidence
        ]
    )
    page = parse_tesseract_tsv(tsv)
    assert page.text == "Dose was\n12.5\n\nNext"
    assert page.confidence == pytest.approx((0.96 + 0.90 + 0.80 + 0.70) / 4)
    assert parse_tesseract_tsv(head) == OcrPage("", 0.0)


def test_a_block_read_by_ocr_that_holds_numbers_is_marked_as_not_verified() -> None:
    text = "Scanned results\n" + "\n".join(f"{FILLER} scan {i}." for i in range(3)) + "\nDose 7 mg 8.5"
    doc = scanned_pdf(OcrPage(text, 0.9))
    flagged = [b for b in doc.blocks if b.attributes.get("ocr") and any(c.isdigit() for c in b.text)]
    assert flagged
    assert all(b.attributes.get("numbers_unverified") is True for b in flagged)
    assert not [b for b in doc.blocks if not b.attributes.get("ocr") and "numbers_unverified" in b.attributes]


def test_a_page_whose_numbers_the_engine_doubts_is_refused_even_when_its_words_are_sure() -> None:
    text = "Scanned results\n" + "\n".join(f"{FILLER} scan {i}." for i in range(3))
    unsure_numbers = OcrPage(text, 0.92, number_confidence=0.55, number_words=12)
    doc = scanned_pdf(unsure_numbers, blank=1)  # 1 of 2 pages
    assert doc.quality.quarantine
    assert "ocr-numbers-unreliable:1" in doc.quality.flags
    assert doc.blocks == ()


def test_few_numbers_or_sure_numbers_do_not_refuse_a_page() -> None:
    text = "Scanned results\n" + "\n".join(f"{FILLER} scan {i}." for i in range(3))
    few = scanned_pdf(OcrPage(text, 0.9, number_confidence=0.3, number_words=2))  # too few to judge
    sure = scanned_pdf(OcrPage(text, 0.9, number_confidence=0.95, number_words=40))
    assert not few.quality.quarantine
    assert not sure.quality.quarantine


def test_the_tesseract_table_gives_the_confidence_of_the_words_that_hold_digits() -> None:
    head = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"

    def row(word: int, conf: float, text: str) -> str:
        return f"5\t1\t1\t1\t1\t{word}\t0\t0\t10\t10\t{conf}\t{text}"

    page = parse_tesseract_tsv("\n".join([head, row(1, 99, "Dose"), row(2, 80, "12.5"), row(3, 60, "mg2")]))
    assert page.number_words == 2
    assert page.number_confidence == pytest.approx(0.70)
    assert parse_tesseract_tsv("\n".join([head, row(1, 90, "word")])).number_confidence is None
