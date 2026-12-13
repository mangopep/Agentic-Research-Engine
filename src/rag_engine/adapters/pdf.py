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
HEADING_SIZE_RATIO = 1.12
MAX_HEADING_LINES = 3  # a heading that wraps over more lines than this is a paragraph
SHORT_LINE_SHARE = 0.6  # a heading set only by its font is shorter than this share of a typical body line
MAX_HEADING_CHARS = 120
OCR_CONFIDENCE = 0.7
TEXT_CONFIDENCE = 0.95  # reconstructed from layout, so never 1.0
REPLACEMENT = "�"
_WORD = re.compile(r"\w+")
_SENTENCE_END = re.compile(r"[.;,]$|-$")
_PROSE = re.compile(r"[.!?]\s+[A-Za-z]|\(\d{1,3}(?:[,\u2013-]\d{1,3})*\)|\b(?:e\.g\.|i\.e\.|et al\.?)")

OcrFunction = Callable[[bytes, int], str]  # (pdf bytes, zero-based page) -> text; may raise OSError


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def tesseract_ocr(pdf: bytes, page: int, timeout: float = 120.0) -> str:
    """Draw the page at 300 dpi (pypdfium2) and read it with Tesseract. Needs the `ocr` extra and the
    tesseract program; raises OSError when either is missing, so the caller can quarantine honestly."""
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
        ["tesseract", "stdin", "stdout", "-l", "eng"],  # noqa: S607
        input=buffer.getvalue(),
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if done.returncode:
        raise OSError("tesseract failed")
    return done.stdout.decode(errors="replace")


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
    __slots__ = ("bold", "font", "size", "text")

    def __init__(self, text: str, size: float, bold: bool, font: str = "") -> None:
        self.text, self.size, self.bold, self.font = text, size, bold, font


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
    """Give each line of the page text the largest font size of the pieces it contains."""
    normalised = [(normalise_text(p), size, bold, font) for p, size, bold, font in pieces]
    lines: list[_Line] = []
    for raw in text.split("\n"):
        line = normalise_text(raw)
        if not line:
            continue
        size, bold, font = 0.0, False, ""
        for piece, piece_size, piece_bold, piece_font in normalised:
            if piece and (piece in line or line in piece) and piece_size > size:
                size, bold, font = piece_size, piece_bold, piece_font
        lines.append(_Line(line, size, bold, font))
    return lines


class _Style:
    """What the body of one document looks like, so a heading can be told apart from it."""

    def __init__(self, size: float, font: str, repeated: frozenset[str], line_length: float) -> None:
        self.size, self.font, self.repeated, self.line_length = size, font, repeated, line_length


def _looks_like_heading(line: _Line, style: _Style, *, wrapped: bool) -> bool:
    """General rules for how headings are set, not tuned to one paper: a line larger than the body, a short
    line in capitals, or a short line in a bold or different font. Never a sentence, a running header, an
    address, a list of names or a row of numbers."""
    text, words = line.text, line.text.split()
    if not 1 <= len(words) <= 16 or len(text) > MAX_HEADING_CHARS or not any(c.isalpha() for c in text):
        return False
    if text in style.repeated or _SENTENCE_END.search(text) or "@" in text or "http" in text.lower():
        return False
    if _PROSE.search(text):
        return False  # a sentence break, a citation or "et al." inside the line: running text
    if not (text[0].isupper() or text[0].isdigit() or wrapped):
        return False
    numeric_words = sum(token.replace(".", "").replace(",", "").isdigit() for token in words)
    if sum(c.isdigit() for c in text) > 0.4 * len(text) or numeric_words >= 2:
        return False
    if style.size and line.size >= style.size * HEADING_SIZE_RATIO:
        return True
    if len(words) <= 6 and text.isupper() and len(text) >= 4:
        return True
    shorter_than_body = not style.line_length or len(text) <= SHORT_LINE_SHARE * style.line_length
    short = (
        len(words) <= 10
        and "," not in text
        and shorter_than_body
        and (not style.size or line.size >= style.size * 0.95)
    )
    different_font = bool(line.font) and line.font != style.font and not line.font.endswith((".I", "Italic"))
    return short and (line.bold or different_font)


def _classified(lines: list[_Line], style: _Style) -> list[tuple[_Line, bool]]:
    """Each line with whether it is a heading. A heading that wrapped over several lines is one heading, and
    a font that differs from the body counts only when body text follows it on the page."""
    out: list[tuple[_Line, bool]] = []
    joined_lines = 1  # how many lines the heading being built has
    for index, line in enumerate(lines):
        previous = out[-1] if out else None
        wrapped = bool(
            previous
            and previous[1]
            and joined_lines < MAX_HEADING_LINES
            and abs(previous[0].size - line.size) < 0.5
            and previous[0].bold == line.bold
        )
        heading = _looks_like_heading(line, style, wrapped=wrapped)
        if (
            heading
            and not line.bold
            and line.size < style.size * HEADING_SIZE_RATIO
            and not line.text.isupper()
        ):
            following = lines[index + 1] if index + 1 < len(lines) else None
            heading = wrapped or bool(following and following.font == style.font)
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
    version = "1"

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
                    text, pieces = self._ocr(content, number - 1), []
                except (OSError, subprocess.SubprocessError):
                    failed.append(number)
                    continue
                if sum(c.isalnum() for c in text) < NO_TEXT_CHARS:
                    continue  # a genuinely blank page
                ocr_pages.append(number)
            raw_texts.append(text)
            page_lines.append((number, _label_lines(text, pieces), number in ocr_pages))

        flags: list[str] = []
        if failed:
            flags.append(f"unreadable-pages:{len(failed)}")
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

        sizes, fonts = Counter[float](), Counter[str]()
        lengths: list[int] = []
        pages_with: Counter[str] = Counter()
        for _, lines, by_ocr in page_lines:
            if by_ocr:
                continue
            pages_with.update({line.text for line in lines})  # the same line on 3+ pages is a running header
            for line in lines:
                sizes[round(line.size, 1)] += len(line.text)
                fonts[line.font] += len(line.text)
                lengths.append(len(line.text))
        style = _Style(
            max((v for v in sizes if v > 0), key=lambda v: sizes[v], default=0.0),
            max(fonts, key=lambda f: fonts[f], default=""),
            frozenset(text for text, n in pages_with.items() if n >= 3),
            float(sorted(lengths)[int(len(lengths) * 0.75)])
            if lengths
            else 0.0,  # long lines, not paragraph ends
        )
        blocks = self._blocks(page_lines, style)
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

    def _blocks(self, page_lines: list[tuple[int, list[_Line], bool]], style: _Style) -> list[Block]:
        blocks: list[Block] = []
        stack: list[tuple[float, str]] = []  # (heading size, heading text) from outermost to innermost

        def path() -> tuple[str, ...]:
            return tuple(text for _, text in stack)

        for number, lines, by_ocr in page_lines:
            run: list[str] = []
            run_chars = 0

            def flush(number: int = number, by_ocr: bool = by_ocr) -> None:
                nonlocal run, run_chars
                if run:
                    text = normalise_text(join_split_words("\n".join(run)))
                    if text:
                        locator = f"page:{number}" + ("/ocr" if by_ocr else "")
                        confidence = OCR_CONFIDENCE if by_ocr else TEXT_CONFIDENCE
                        attributes: dict[str, object] = {"ocr": True} if by_ocr else {}
                        blocks.append(
                            _pdf_block(
                                BlockKind.PARAGRAPH, text, path(), locator, number, confidence, **attributes
                            )
                        )
                run, run_chars = [], 0

            for line, is_heading in _classified(lines, style) if not by_ocr else [(x, False) for x in lines]:
                if is_heading:
                    flush()
                    while stack and stack[-1][0] <= line.size:
                        stack.pop()
                    stack.append((line.size, line.text))
                    blocks.append(
                        _pdf_block(
                            BlockKind.HEADING,
                            line.text,
                            path(),
                            f"page:{number}",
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
