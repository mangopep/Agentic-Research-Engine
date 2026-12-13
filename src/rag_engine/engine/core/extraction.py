"""What extraction produces, and the rules it must keep.

Extraction turns a stored original into blocks of text with where each came from, how sure the
extractor is, and a quality verdict. The original is never altered. Cleaning is limited to what
cannot change meaning, and `normalise_text` is the only place it happens: it applies Unicode
normalisation and collapses runs of white space, and nothing else. It never changes a digit, a
sign, a unit, a decimal separator or a symbol, and `numeric_tokens` exists so that tests, and the
quality checks, can prove it.
"""

# ruff: noqa: RUF001  (this module deliberately names look-alike characters: spaces, minus signs)
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from rag_engine.engine.core.errors import InvalidInputError


class BlockKind(StrEnum):
    TITLE = "title"
    ABSTRACT = "abstract"
    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST_ITEM = "list-item"
    TABLE = "table"
    FIGURE_CAPTION = "figure-caption"
    EQUATION = "equation"
    REFERENCE = "reference"
    FOOTNOTE = "footnote"


@dataclass(frozen=True)
class SourceSpan:
    """Where a block came from in the original, so a citation can point back to it."""

    format: str  # "jats", "pdf", ...
    locator: str  # an element path for structured formats, "page:3" for a page
    page: int | None = None
    char_start: int | None = None  # offsets into the block's text, when it is part of a longer source text
    char_end: int | None = None


@dataclass(frozen=True)
class Block:
    kind: BlockKind
    text: str
    section_path: tuple[str, ...]  # headings from the top down
    span: SourceSpan
    confidence: float  # 1.0 for a structured source that was read exactly; lower when reconstructed
    attributes: Mapping[str, object] = field(default_factory=dict, hash=False, compare=False)

    def __post_init__(self) -> None:
        if not 0.0 <= self.confidence <= 1.0:
            raise InvalidInputError("confidence is between 0 and 1")


@dataclass(frozen=True)
class QualityReport:
    score: float  # 0 to 1, a summary: the flags are what to act on
    flags: tuple[str, ...]
    quarantine: bool  # unusable: do not index, keep the original
    reasons: tuple[str, ...]  # why, when quarantined
    counts: Mapping[str, int] = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True)
class ExtractedDocument:
    source_sha256: str  # of the original, so the extraction can be tied to exactly it
    extractor: str
    extractor_version: str
    blocks: tuple[Block, ...]
    quality: QualityReport
    # What the source says about the work itself: identifiers, dates, authors, article type, and
    # whether it is a correction, retraction or expression of concern.
    metadata: Mapping[str, object] = field(default_factory=dict, hash=False, compare=False)


class Extractor(Protocol):
    name: str
    version: str

    def extract(self, content: bytes, media_type: str) -> ExtractedDocument:
        """Never raises for a document that is merely bad: it returns a quarantined result with
        reasons. Raises InvalidInputError only for input it cannot even attempt (a wrong type)."""
        ...


_SPACES = re.compile(r"[ \t\r\f\v  -   　]+")
_NEWLINES = re.compile(r"\s*\n\s*")
# A number as a reader sees it: sign, digits with group or decimal separators, exponent, percent.
_NUMBER = re.compile(r"[+\-−]?\d(?:[\d.,  ]*\d)?(?:[eE][+\-−]?\d+)?%?")


_GROUP_SPACES = re.compile("[\u2009\u202f ]")  # thin, narrow no-break and plain space inside a number


def _collapse(match: re.Match[str]) -> str:
    """A run of space characters becomes one plain space, unless it is a single separator between two
    digits: a thin or no-break space there groups digits (1 234), and replacing it would change how
    the number reads."""
    run, text = match.group(), match.string
    start, end = match.span()
    if len(run) == 1 and start > 0 and end < len(text) and text[start - 1].isdigit() and text[end].isdigit():
        return run
    return " "


def normalise_text(text: str) -> str:
    """Unicode NFC and white space collapsed. Nothing else is ever changed, and a separator that
    sits between two digits is left exactly as it was."""
    folded = unicodedata.normalize("NFC", text)
    folded = _SPACES.sub(_collapse, folded)
    return _NEWLINES.sub("\n", folded).strip()


def numeric_tokens(text: str) -> Counter[str]:
    """Every number in the text, with its sign and separators, as the multiset a check compares.

    Spaces inside a number are dropped so that a thousands separator that is a narrow space and
    one that is not are the same number; the digits and signs themselves are never touched."""
    return Counter(
        re.sub(r"[   ]", "", m.group()) for m in _NUMBER.finditer(unicodedata.normalize("NFC", text))
    )
