"""PDF documents as extracted blocks, read with pypdf, with OCR for pages that have no text.

Chosen by measurement on real papers (docs/adr/0016): pypdf kept reading order, numbers and table rows
best at about 0.02 s and 17 MiB a page; Docling used 3 GiB and pdfminer read tables down their columns.

What this adapter adds to a plain text extraction:

* every block says which page it came from, and a heading is a block of its own, found by font size,
  so a citation can name the section and the page;
* a table row stays one line, because lines are kept inside a block, never joined into prose;
* a page with no text layer is read by OCR when OCR is available, and its blocks say so and carry a
  lower confidence;
* a document that cannot be trusted is returned as quarantined with its reasons, never raised and never
  indexed as empty or half-read: encrypted, not a PDF, too large, too many unreadable pages, text
  that is garbled, pages that need OCR when there is none, or a number that changed on the way.

The PDF is untrusted. It is never executed: no JavaScript, no launch actions, no network.
`IsolatedPdfExtractor` runs the parser in a separate process with a time limit, so a hostile or huge file
cannot stall the caller.
"""

import hashlib
import io
import multiprocessing
import re
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from multiprocessing.connection import Connection
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.extraction import (
    Block,
    BlockKind,
    ExtractedDocument,
    QualityReport,
    SourceSpan,
    normalise_text,
    numeric_tokens,
)

MEDIA_TYPES = {"application/pdf"}
MAX_BYTES = 100 * 1024 * 1024
MAX_PAGES = 1000
MAX_BLOCK_CHARS = 4000
NO_TEXT_CHARS = 25  # a page with fewer letters and digits than this has no text layer worth keeping
MAX_FAILED_PAGE_SHARE = 0.10
MAX_NO_TEXT_SHARE_WITHOUT_OCR = 0.30
MAX_GARBLED_SHARE = 0.01
MIN_WORDS = 50
MAX_GLYPH_NAME_SHARE = 0.02
TITLE_SIZE_RATIO = 1.4
MIN_STYLE_SIZE = 0.9  # a style set smaller than the body is labels and notes, not headings
MIN_STYLE_LINES = 2
MAX_STYLE_SHARE = 0.15
MAX_STYLE_WORDS = 20.0
MAX_STYLE_PROSE = 0.35
MAX_STYLE_NUMERIC = 0.30
MIN_STYLE_CAPITAL = 0.60
MIN_RUN_IN_WORDS = 5  # a run-in heading must be followed by this many words of text on its line
MAX_STYLE_RUN = 2.5  # on average, lines of a heading style come one to three in a row
MAX_HEADING_LINES = 3  # a heading that wraps over more lines than this is a paragraph
MAX_HEADING_CHARS = 200
MAX_HEADING_WORDS = 28
OCR_CONFIDENCE = 0.7
TEXT_CONFIDENCE = 0.95  # reconstructed from layout, so never 1.0
REPLACEMENT = "�"
_WORD = re.compile(r"\w+")
_SENTENCE_END = re.compile(r"[;,]$|-$")
_PROSE = re.compile(r"[.!?]\s+[A-Za-z]|\(\d{1,3}(?:[,\u2013-]\d{1,3})*\)|\b(?:e\.g\.|i\.e\.|et al\.?)")

OCR_MIN_CONFIDENCE = 0.60  # a page Tesseract itself is this unsure of is not indexed: it counts as unreadable
OCR_MIN_NUMBER_CONFIDENCE = 0.70  # the same for the words that hold digits, which matter most in a paper
MIN_NUMBERS_TO_JUDGE = 5  # fewer numeric words than this say too little about a page's numbers
OCR_MAX_CONFIDENCE = 0.85  # a block read from an image is never as sure as one read from a text layer


@dataclass(frozen=True)
class OcrPage:
    """What an OCR engine read from one page, and how sure it was (the mean over its words, 0 to 1)."""

    text: str
    confidence: float
    number_confidence: float | None = (
        None  # the mean over the words that hold digits; None when there are none
    )
    number_words: int = 0


OcrFunction = Callable[
    [bytes, int], "str | OcrPage"
]  # (pdf bytes, zero-based page) -> text; may raise OSError


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def tesseract_ocr(pdf: bytes, page: int, timeout: float = 120.0) -> OcrPage:
    """Draw the page at 300 dpi (pypdfium2) and read it with Tesseract, keeping its confidence in each word.
    Needs the `ocr` extra and the tesseract program; raises OSError when either is missing, so the caller can
    quarantine honestly."""
    try:
        import pypdfium2  # optional dependency, only needed here
    except ImportError as error:
        raise OSError("OCR needs the ocr extra (pypdfium2)") from error
    document = pypdfium2.PdfDocument(pdf)
    try:
        image = document[page].render(scale=300 / 72).to_pil()
    finally:
        document.close()
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    done = subprocess.run(  # the command is fixed and the image goes in on stdin
        ["tesseract", "stdin", "stdout", "-l", "eng", "tsv"],  # noqa: S607
        input=buffer.getvalue(),
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if done.returncode:
        raise OSError("tesseract failed")
    return parse_tesseract_tsv(done.stdout.decode(errors="replace"))


def parse_tesseract_tsv(tsv: str) -> OcrPage:
    """Text in reading order (a line per line, a blank line per paragraph) and the mean word confidence."""
    lines: list[str] = []
    words: list[str] = []
    confidences: list[float] = []
    number_confidences: list[float] = []
    place: tuple[str, str, str] | None = None
    for row in tsv.splitlines()[1:]:
        cells = row.split("\t", 11)
        if len(cells) < 12 or cells[0] != "5" or not cells[11].strip():
            continue  # only words: pages, blocks, paragraphs and lines are the structure around them
        try:
            confidence = float(cells[10])
        except ValueError:
            continue
        if confidence < 0:
            continue
        here = (cells[2], cells[3], cells[4])  # block, paragraph, line
        if place is not None and here != place:
            lines.append(" ".join(words))
            if here[:2] != place[:2]:
                lines.append("")
            words = []
        place = here
        words.append(cells[11].strip())
        confidences.append(confidence / 100)
        if any(c.isdigit() for c in cells[11]):
            number_confidences.append(confidence / 100)
    if words:
        lines.append(" ".join(words))
    return OcrPage(
        "\n".join(lines),
        sum(confidences) / len(confidences) if confidences else 0.0,
        sum(number_confidences) / len(number_confidences) if number_confidences else None,
        len(number_confidences),
    )


def _pdf_block(
    kind: BlockKind,
    text: str,
    path: tuple[str, ...],
    locator: str,
    page: int,
    confidence: float,
    **attributes: object,
) -> Block:
    return Block(kind, text, path, SourceSpan("pdf", locator, page=page), confidence, attributes)


class _Line:
    __slots__ = ("bold", "font", "lead", "raw_length", "size", "text")

    def __init__(
        self, text: str, size: float, bold: bool, font: str = "", lead: "_Line | None" = None
    ) -> None:
        self.text, self.size, self.bold, self.font = text, size, bold, font
        self.lead = lead  # a run-in heading: the bold words a paragraph starts with, as a line of their own
        self.raw_length = len(text)  # for a lead: how much of the line it covered, before trimming


_BOLD_NAME = re.compile(r"bold|black|heavy|demi|semibold|[-_.]bd\b|[-_.]b(?:i|ol)?$", re.IGNORECASE)


def _family(name: str) -> str:
    """The font's name without the subset prefix, which differs between files."""
    return name.rsplit("+", 1)[-1]


def _bold_font(name: str) -> bool:
    """Bold by the font's name: `Arial-BoldMT`, or a publisher's `AdvOT3b30f6db.B`. Font descriptors in these
    files carry no weight, so the name is all there is."""
    return bool(_BOLD_NAME.search(name.rsplit("+", 1)[-1]))


_DIGIT_NAMES = {
    name: str(digit)
    for digit, name in enumerate(
        ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
    )
}
# `/two.tnum`: the glyph for a digit in tabular, lining, proportional or old-style figures. Some fonts have no
# character code for it, so the parser prints its name. It is the digit itself, so the repair is exact.
# `.sups` and `.subs` (superscript, subscript) are not repaired: 10 to the power 2 must not become 102.
_DIGIT_GLYPH = re.compile(r"/(zero|one|two|three|four|five|six|seven|eight|nine)\.(?:tnum|pnum|lnum|onum)\b")
_OTHER_GLYPH = re.compile(
    r"/(?:uni[0-9A-Fa-f]{4,6}|[a-z]+\.(?:sups|subs|tnum|pnum|lnum|onum|smcp|c2sc|salt|ss\d\d))\b"
)


def repair_glyph_names(text: str) -> tuple[str, int, int]:
    """The text with digit glyph names turned into digits, how many were repaired, and how many glyph names
    of other kinds are still in it (left as they are, and reported)."""
    repaired, count = _DIGIT_GLYPH.subn(lambda m: _DIGIT_NAMES[m.group(1)], text)
    return repaired, count, len(_OTHER_GLYPH.findall(repaired))


_SPLIT_WORD = re.compile(r"(?<=[^\W\d_])-\n(?=[^\W\d_A-Z])")


def join_split_words(text: str) -> str:
    """Join a word that a line break split with a hyphen (`interac-` and `tions`). Only when a letter comes
    before the hyphen and a lowercase letter after the break, so `10-` / `12`, `Fig.-` / `A` and a line that
    really ends in a dash are left alone. A real compound broken at its hyphen (`well-` / `known`) loses the
    hyphen; that is the lesser harm, because every unjoined word is two wrong words in a search."""
    return _SPLIT_WORD.sub("", text)


def _effective_size(cm: Any, tm: Any, size: Any) -> float:
    """The size text is drawn at. The font size operand is often 1, with the real size in the matrices
    (current transformation and text matrix), so it is the operand times the scale they give together."""
    try:
        det = abs((tm[0] * tm[3] - tm[1] * tm[2]) * (cm[0] * cm[3] - cm[1] * cm[2]))
        return float(abs(float(size or 0.0)) * float(det) ** 0.5)
    except (TypeError, IndexError, ValueError):
        return abs(float(size or 0.0))


def _page_lines(page: Any) -> tuple[str, list[tuple[str, float, bool, str]]]:
    """The page's text in reading order, and the text pieces with their font size and boldness."""
    pieces: list[tuple[str, float, bool, str]] = []

    def visit(text: str, cm: Any, tm: Any, font: Any, size: Any) -> None:
        stripped = text.strip()
        if stripped:
            name = str(font.get("/BaseFont", "")) if font else ""
            pieces.append(
                (
                    repair_glyph_names(stripped)[0],
                    _effective_size(cm, tm, size),
                    _bold_font(name),
                    _family(name),
                )
            )

    return page.extract_text(visitor_text=visit) or "", pieces


def _label_lines(text: str, pieces: list[tuple[str, float, bool, str]]) -> list[_Line]:
    """Give each line of the page text the style most of its characters are set in. One italic name or one
    subscript in a line must not change how the whole line is read."""
    normalised = [(normalise_text(p), size, bold, font) for p, size, bold, font in pieces]
    lines: list[_Line] = []
    for raw in text.split("\n"):
        line = normalise_text(raw)
        if not line:
            continue
        weight: Counter[tuple[float, bool, str]] = Counter()
        for piece, piece_size, piece_bold, piece_font in normalised:
            # A piece belongs to the line if it lies inside it, or if the line is the start or end of a longer
            # piece. A piece that only mentions the line's words (a sentence containing "Methods") does not.
            if piece and (piece in line or piece.startswith(line) or piece.endswith(line)):
                weight[(round(piece_size, 1), piece_bold, piece_font)] += min(len(piece), len(line))
        if weight:
            (size, bold, font), _ = max(weight.items(), key=lambda item: (item[1], item[0][0]))
        else:
            size, bold, font = 0.0, False, ""
        lead = None
        for piece, piece_size, piece_bold, piece_font in normalised:
            different = (piece_font, round(piece_size, 1), piece_bold) != (font, size, bold)
            closed = piece.rstrip().endswith(
                (".", ":")
            )  # a run-in heading by convention ends like a sentence
            if (
                (piece_bold or (different and closed))
                and len(piece) + 3 <= len(line)
                and line.startswith(piece)
            ):
                lead = _Line(piece.rstrip(" .:\u2013-"), piece_size, piece_bold, piece_font)
                lead.raw_length = len(piece)  # bold words, then ordinary text, on one line
                break
        lines.append(_Line(line, size, bold, font, lead))
    return lines


StyleKey = tuple[str, float, bool]  # font, size, bold


_DIGITS = re.compile(r"\d+")


def _repeat_key(text: str) -> str:
    """A line with its numbers blanked: `Journal | 13:5560 3` and `... 4` are one running header."""
    return _DIGITS.sub("#", text)


def _style_key(line: _Line) -> StyleKey:
    return (line.font, round(line.size, 1), line.bold)


class _Style:
    """What one document looks like: its body style, the styles that behave like headings, and which lines
    are running headers. Headings are found by style, not line by line, because the headings of a paper share
    one look (every Methods, Results and Discussion is set the same way), while author names, captions and
    odd sentences are scattered over many styles."""

    def __init__(self, body: StyleKey, headings: frozenset[StyleKey], repeated: frozenset[str]) -> None:
        self.body, self.headings, self.repeated = body, headings, repeated


def _prose_like(text: str) -> bool:
    return bool(_SENTENCE_END.search(text) or _PROSE.search(text) or "@" in text or "http" in text.lower())


_CAPTION_LABEL = re.compile(
    r"^(?:supplementary\s+)?(?:fig(?:ure)?s?|tables?|scheme|box)\b\.?\s*[\dA-Z]", re.IGNORECASE
)
_UNIT_TAIL = re.compile(r"\([^()]{1,12}\)\s*$")
_AFFILIATION_MARK = re.compile(r"\b[A-Z][a-z]+\d{1,2}(?:,\d{1,2})*[\u2020*,]?(?=\s|$)|[\u2020*]$")


def _label_like(text: str) -> bool:
    """Text that is a label, not a heading: a caption label (`FIGURE 3`), an axis or a table header (a unit
    in brackets, an equals sign, tiny words), or a name with affiliation numbers (`Mattera3`)."""
    words = text.split()
    tiny = len(words) >= 2 and sum(len(w) for w in words) / len(words) < 3.0
    return bool(
        _CAPTION_LABEL.match(text)
        or _UNIT_TAIL.search(text)
        or _AFFILIATION_MARK.search(text)
        or "=" in text
        or "%" in text
        or tiny
    )


def _numeric_row(text: str) -> bool:
    words = text.split()
    numbers = sum(token.replace(".", "").replace(",", "").isdigit() for token in words)
    return sum(c.isdigit() for c in text) > 0.4 * len(text) or numbers >= 2


def _heading_styles(
    pages: list[list[_Line]], body: StyleKey, repeated: frozenset[str]
) -> frozenset[StyleKey]:
    """The styles whose lines, taken together, look like headings: rare, short, capitalised at the start of
    a run, rarely sentences or rows of numbers, and set in short runs of lines, not blocks of text."""
    flat: list[_Line] = []  # in reading order; a run-in heading comes just before the line it starts
    for lines in pages:
        for line in lines:
            if line.lead and line.lead.text:
                flat.append(line.lead)
            flat.append(line)
    total_chars = sum(len(line.text) for line in flat) or 1
    stats: dict[StyleKey, dict[str, float]] = {}
    previous: StyleKey | None = None
    for line in flat:
        if _repeat_key(line.text) in repeated:
            continue  # a running header is invisible here: no candidate, and not held against its style
        key = _style_key(line)
        leader = key != previous  # the first line of a run of lines in one style
        previous = key
        if key == body:
            continue
        entry = stats.setdefault(
            key, {"lines": 0, "chars": 0, "words": 0, "prose": 0, "numeric": 0, "runs": 0, "capital": 0}
        )
        entry["lines"] += 1
        entry["chars"] += len(line.text)
        entry["words"] += len(line.text.split())
        entry["prose"] += _prose_like(line.text) or _label_like(line.text)
        entry["numeric"] += _numeric_row(line.text)
        if leader:
            entry["runs"] += 1
            entry["capital"] += line.text[:1].isupper() or line.text[:1].isdigit()
    found = set()
    for key, e in stats.items():
        n, runs = e["lines"], max(e["runs"], 1)
        title = key[1] >= body[1] * TITLE_SIZE_RATIO  # the paper's own title is set large
        if (n < MIN_STYLE_LINES and not title) or key[1] < body[1] * MIN_STYLE_SIZE:
            continue
        if (
            e["chars"] / total_chars <= MAX_STYLE_SHARE
            and e["words"] / n <= MAX_STYLE_WORDS
            and e["prose"] / n <= MAX_STYLE_PROSE
            and e["numeric"] / n <= MAX_STYLE_NUMERIC
            and e["capital"] / runs >= MIN_STYLE_CAPITAL
            and n / runs <= MAX_STYLE_RUN
        ):
            found.add(key)
    return frozenset(found)


def _plausible_heading(line: _Line, style: _Style, *, wrapped: bool) -> bool:
    """A line in a heading style that is not a running header, an address, a label or a row of numbers."""
    text, words = line.text, line.text.split()
    if (
        _style_key(line) not in style.headings
        or not 1 <= len(words) <= MAX_HEADING_WORDS
        or len(text) > MAX_HEADING_CHARS
    ):
        return False
    if _repeat_key(text) in style.repeated or _prose_like(text) or _label_like(text) or _numeric_row(text):
        return False
    return wrapped or text[0].isupper() or text[0].isdigit()


def _classified(lines: list[_Line], style: _Style) -> list[tuple[_Line, bool]]:
    """Each line with whether it is a heading. A heading that wrapped over a few lines is one heading."""
    out: list[tuple[_Line, bool]] = []
    joined_lines = 1  # how many lines the heading being built has
    for line in lines:
        lead = line.lead
        rest = line.text[lead.raw_length :].lstrip(" .:\u2013-") if lead else ""
        # The start of a paragraph, not a bold row label: the rest of the line must read as text.
        paragraph_start = len(rest.split()) >= MIN_RUN_IN_WORDS and not _numeric_row(rest)
        if lead and lead.text and paragraph_start and _plausible_heading(lead, style, wrapped=False):
            joined_lines = 1  # a run-in heading: its words are a heading, and the rest of the line is text
            out.append((lead, True))
            if rest:
                out.append((_Line(rest, line.size, line.bold, line.font), False))
            continue
        previous = out[-1] if out else None
        wrapped = bool(
            previous
            and previous[1]
            and joined_lines < MAX_HEADING_LINES
            and _style_key(previous[0]) == _style_key(line)
        )
        heading = _plausible_heading(line, style, wrapped=wrapped)
        if heading and wrapped and previous:
            joined = f"{previous[0].text} {line.text}"
            if len(joined) <= MAX_HEADING_CHARS:
                out[-1] = (_Line(joined, previous[0].size, previous[0].bold, previous[0].font), True)
                joined_lines += 1
                continue
        joined_lines = 1
        out.append((line, heading))
    return out


def _garbled_share(text: str) -> float:
    if not text:
        return 0.0
    bad = text.count(REPLACEMENT) + sum(1 for c in text if ord(c) < 32 and c not in "\n\t\r")
    return bad / len(text)


class PdfExtractor:
    name = "pypdf"
    version = "2"  # 2: a running header with a page number is not a heading

    def __init__(self, ocr: OcrFunction | None = None, *, use_tesseract: bool = True) -> None:
        """`ocr` reads one page that has no text. Without one, tesseract is used when it is installed."""
        self._ocr: OcrFunction | None = ocr
        if ocr is None and use_tesseract and tesseract_available():
            self._ocr = tesseract_ocr

    def extract(self, content: bytes, media_type: str) -> ExtractedDocument:
        if media_type.split(";")[0].strip().lower() not in MEDIA_TYPES:
            raise InvalidInputError("not a PDF document")
        digest = hashlib.sha256(content).hexdigest()

        def quarantined(reason: str, flags: tuple[str, ...] = ()) -> ExtractedDocument:
            report = QualityReport(0.0, ("quarantined", *flags), True, (reason,))
            return ExtractedDocument(digest, self.name, self.version, (), report, {})

        if len(content) > MAX_BYTES:
            return quarantined("the document is larger than allowed")
        if not content.lstrip()[:1024].startswith(b"%PDF-") and b"%PDF-" not in content[:1024]:
            return quarantined("the document is not a PDF")
        try:
            reader = PdfReader(io.BytesIO(content), strict=False)
            if reader.is_encrypted:
                return quarantined("the document is encrypted")
            pages = len(reader.pages)
        except (PyPdfError, ValueError, OSError, KeyError, RecursionError, TypeError, AttributeError):
            return quarantined("the document cannot be read as a PDF")
        if pages == 0:
            return quarantined("the document has no pages")
        if pages > MAX_PAGES:
            return quarantined("the document has more pages than allowed")
        return self._read(reader, content, digest, pages, quarantined)

    def _read(
        self,
        reader: PdfReader,
        content: bytes,
        digest: str,
        pages: int,
        quarantined: Callable[..., ExtractedDocument],
    ) -> ExtractedDocument:
        page_lines: list[tuple[int, list[_Line], bool]] = []  # page number, lines, read by OCR
        failed: list[int] = []
        empty: list[int] = []
        ocr_pages: list[int] = []
        ocr_confidence: dict[int, float] = {}  # page -> how sure the OCR engine was
        unsure: list[int] = []
        number_doubt: list[int] = []
        raw_texts: list[str] = []
        repaired_total = leftover_total = 0
        for number, page in enumerate(reader.pages, start=1):
            try:
                text, pieces = _page_lines(page)
            except Exception:  # any parser failure is a failed page, not a crash
                failed.append(number)
                continue
            text, repaired, leftover = repair_glyph_names(text)
            repaired_total, leftover_total = repaired_total + repaired, leftover_total + leftover
            letters = sum(c.isalnum() for c in text)
            if letters < NO_TEXT_CHARS:
                empty.append(number)
                if self._ocr is None:
                    continue
                try:
                    read = self._ocr(content, number - 1)
                except (OSError, subprocess.SubprocessError):
                    failed.append(number)
                    continue
                text, pieces = (read, []) if isinstance(read, str) else (read.text, [])
                if sum(c.isalnum() for c in text) < NO_TEXT_CHARS:
                    continue  # a genuinely blank page
                sure = OCR_CONFIDENCE if isinstance(read, str) else read.confidence
                if sure < OCR_MIN_CONFIDENCE:
                    unsure.append(number)  # the engine doubts its own reading: do not index it
                    failed.append(number)
                    continue
                if (
                    not isinstance(read, str)
                    and read.number_confidence is not None
                    and read.number_words >= MIN_NUMBERS_TO_JUDGE
                    and read.number_confidence < OCR_MIN_NUMBER_CONFIDENCE
                ):
                    number_doubt.append(
                        number
                    )  # its numbers are not trusted, and a wrong number looks like data
                    failed.append(number)
                    continue
                ocr_pages.append(number)
                ocr_confidence[number] = min(sure, OCR_MAX_CONFIDENCE)
            raw_texts.append(text)
            page_lines.append((number, _label_lines(text, pieces), number in ocr_pages))

        flags: list[str] = []
        if failed:
            flags.append(f"unreadable-pages:{len(failed)}")
        if unsure:
            flags.append(f"ocr-low-confidence:{len(unsure)}")
        if number_doubt:
            flags.append(f"ocr-numbers-unreliable:{len(number_doubt)}")
        if len(failed) / pages > MAX_FAILED_PAGE_SHARE:
            return quarantined(f"{len(failed)} of {pages} pages could not be read", tuple(flags))
        needs_ocr = [n for n in empty if n not in ocr_pages and n not in failed and self._ocr is None]
        if needs_ocr:
            flags.append(f"pages-without-text:{len(needs_ocr)}")
            if len(needs_ocr) / pages > MAX_NO_TEXT_SHARE_WITHOUT_OCR:
                return quarantined(
                    f"{len(needs_ocr)} of {pages} pages have no text and OCR is not available", tuple(flags)
                )
        if ocr_pages:
            flags.append(f"ocr-pages:{len(ocr_pages)}")
        if repaired_total:
            flags.append(f"glyph-names-repaired:{repaired_total}")
        if leftover_total:
            flags.append(f"glyph-names-in-text:{leftover_total}")
        joined = "\n".join(raw_texts)
        if _garbled_share(joined) > MAX_GARBLED_SHARE:
            return quarantined("the text is garbled (a font could not be decoded)", tuple(flags))
        if leftover_total > MAX_GLYPH_NAME_SHARE * max(len(_WORD.findall(joined)), 1):
            return quarantined("the text holds glyph names where letters should be", tuple(flags))
        if len(_WORD.findall(joined)) < MIN_WORDS:
            return quarantined("the document has almost no readable text", tuple(flags))

        pages_with: Counter[str] = Counter()
        chars_by_style: Counter[StyleKey] = Counter()
        text_pages = [lines for _, lines, by_ocr in page_lines if not by_ocr]
        for lines in text_pages:
            # the same line on 3+ pages, apart from its numbers, is a running header
            pages_with.update({_repeat_key(line.text) for line in lines})
            for line in lines:
                chars_by_style[_style_key(line)] += len(line.text)
        body = max(chars_by_style, key=lambda k: chars_by_style[k], default=("", 0.0, False))
        repeated = frozenset(text for text, n in pages_with.items() if n >= 3)
        style = _Style(body, _heading_styles(text_pages, body, repeated), repeated)
        blocks = self._blocks(page_lines, style, ocr_confidence)
        if not any(b.kind is BlockKind.HEADING for b in blocks):
            flags.append("no-headings-found")

        kept = Counter[str]()
        for block in blocks:
            kept += numeric_tokens(block.text)
        wanted = Counter[str]()
        for text in raw_texts:
            wanted += numeric_tokens(normalise_text(text))
        if kept != wanted:  # normalise_text must never change a digit, sign or unit
            return quarantined("a number differs from the source text", tuple(flags))

        by_kind = Counter(b.kind.value for b in blocks)
        score = max(
            0.0,
            1.0
            - 0.15 * len([f for f in flags if not f.startswith(("ocr-pages", "glyph-names-repaired"))])
            - 0.1 * bool(ocr_pages),
        )
        report = QualityReport(score, tuple(flags), False, (), dict(by_kind))
        return ExtractedDocument(
            digest, self.name, self.version, tuple(blocks), report, {"pages": pages, "ocr_pages": ocr_pages}
        )

    def _blocks(
        self,
        page_lines: list[tuple[int, list[_Line], bool]],
        style: _Style,
        ocr_confidence: dict[int, float],
    ) -> list[Block]:
        blocks: list[Block] = []
        stack: list[tuple[float, str]] = []  # (heading size, heading text) from outermost to innermost

        def path() -> tuple[str, ...]:
            return tuple(text for _, text in stack)

        for number, lines, by_ocr in page_lines:
            run: list[str] = []
            run_chars = 0
            made = 0  # blocks made on this page: each locator names exactly one block

            def next_locator(number: int, by_ocr: bool) -> str:
                nonlocal made
                made += 1
                return f"page:{number}/block:{made}" + ("/ocr" if by_ocr else "")

            def flush(number: int = number, by_ocr: bool = by_ocr) -> None:
                nonlocal run, run_chars
                if run:
                    text = normalise_text(join_split_words("\n".join(run)))
                    if text:
                        locator = next_locator(number, by_ocr)
                        confidence = ocr_confidence.get(number, OCR_CONFIDENCE) if by_ocr else TEXT_CONFIDENCE
                        attributes: dict[str, object] = {"ocr": True} if by_ocr else {}
                        if by_ocr and any(c.isdigit() for c in text):
                            attributes["numbers_unverified"] = True  # OCR digits are never certified
                        blocks.append(
                            _pdf_block(
                                BlockKind.PARAGRAPH, text, path(), locator, number, confidence, **attributes
                            )
                        )
                run, run_chars = [], 0

            for line, is_heading in _classified(lines, style) if not by_ocr else [(x, False) for x in lines]:
                if is_heading:
                    flush()
                    rank = line.size + (0.5 if line.bold else 0.0)
                    while stack and stack[-1][0] <= rank:
                        stack.pop()
                    stack.append((rank, line.text))
                    blocks.append(
                        _pdf_block(
                            BlockKind.HEADING,
                            line.text,
                            path(),
                            next_locator(number, by_ocr),
                            number,
                            TEXT_CONFIDENCE,
                            font_size=line.size,
                        )
                    )
                    continue
                if run_chars + len(line.text) > MAX_BLOCK_CHARS:
                    flush()
                run.append(line.text)
                run_chars += len(line.text) + 1
            flush()
        return blocks


def _child(connection: Connection, content: bytes, media_type: str, use_tesseract: bool) -> None:
    try:
        connection.send(PdfExtractor(use_tesseract=use_tesseract).extract(content, media_type))
    except BaseException as error:  # the parent decides; this process is about to end
        connection.send(error)
    finally:
        connection.close()


class IsolatedPdfExtractor:
    """`PdfExtractor` in a fresh process with a time limit. A file that hangs the parser, or grows without
    bound, ends as a quarantined document instead of stopping the caller. The child is started with
    `spawn`, so it shares nothing with the caller."""

    name = PdfExtractor.name
    version = PdfExtractor.version

    def __init__(self, timeout: float = 300.0, *, use_tesseract: bool = True) -> None:
        self._timeout, self._use_tesseract = timeout, use_tesseract

    def extract(self, content: bytes, media_type: str) -> ExtractedDocument:
        if media_type.split(";")[0].strip().lower() not in MEDIA_TYPES:
            raise InvalidInputError("not a PDF document")
        digest = hashlib.sha256(content).hexdigest()
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        process = context.Process(target=_child, args=(send, content, media_type, self._use_tesseract))
        process.start()
        send.close()
        try:
            if receive.poll(self._timeout):
                answer = receive.recv()
                if isinstance(answer, ExtractedDocument):
                    return answer
                reason = "the parser failed"
            else:
                reason = "the parser took longer than allowed"
        except (EOFError, OSError):
            reason = "the parser stopped without an answer"
        finally:
            process.join(1.0)
            if process.is_alive():
                process.terminate()
                process.join()
            process.close()
            receive.close()
        report = QualityReport(0.0, ("quarantined",), True, (reason,))
        return ExtractedDocument(digest, self.name, self.version, (), report, {})


__all__ = ["IsolatedPdfExtractor", "PdfExtractor", "tesseract_available", "tesseract_ocr"]
