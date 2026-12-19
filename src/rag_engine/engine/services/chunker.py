"""Turns an extracted document into chunks that follow its structure.

Rules, in the order they apply (the reasons are in `docs/design/chunking.md`):

1. A chunk never crosses a section: a new heading path starts a new chunk.
2. Title and abstract are chunks of their own.
3. A table or an equation is never mixed with prose. A table that is too large is cut between rows,
   and the header row is repeated in each part. An equation is never cut.
4. Prose is cut between sentences. A sentence that cannot fit is cut between words, never inside a
   number: a space between two digits (a thousands separator) is not a place to cut.
5. A chunk may start with a few sentences repeated from the one before it, so a statement that
   crosses a boundary is whole in at least one of them. Never across a section, table or equation.

The heading path is added to `embed_text` only. `text` stays a slice of the original blocks, and
`spans` say which slice.
"""

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from math import ceil

from rag_engine.engine.core.chunking import (
    CHUNKER_VERSION,
    FLAG_OCR_NUMBERS,
    FLAG_OVERLAP,
    FLAG_OVERSIZE,
    FLAG_TABLE_SPLIT,
    Chunk,
    ChunkedDocument,
    ChunkingConfig,
    Tokenizer,
    chunk_id,
)
from rag_engine.engine.core.extraction import Block, BlockKind, ExtractedDocument, SourceSpan

_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\[\"'“])")
_ABBREVIATIONS = (
    *("et al.", "fig.", "figs.", "eq.", "eqs.", "vs.", "e.g.", "i.e."),
    *("approx.", "no.", "ref.", "refs.", "cf.", "sec.", "dr."),
)
_LONGEST_ABBREVIATION = max(
    len(a) for a in _ABBREVIATIONS
)  # look back this far, not to the start of the text
_WORD = re.compile(r"\S+")
_TOKEN_PIECES = re.compile(r"\w+|[^\w\s]")
_BLANK_LINE = "\n\n"
_SKIPPED_KINDS = {BlockKind.REFERENCE, BlockKind.FOOTNOTE}


class ApproximateTokenizer:
    """A deliberately cautious stand-in for a model's tokenizer: a word counts one token per six
    characters, and every punctuation mark counts one. It is for tests and for development before a
    model is chosen. The embedding provider supplies the real tokenizer, which can differ."""

    def count(self, text: str) -> int:
        return sum(
            ceil(len(p) / 6) if p[0].isalnum() or p[0] == "_" else 1 for p in _TOKEN_PIECES.findall(text)
        )


@dataclass(frozen=True)
class _Unit:
    """A slice of one block's text that is packed into a chunk as a whole."""

    block: int
    start: int
    end: int


class Chunker:
    version = CHUNKER_VERSION

    def __init__(self, tokenizer: Tokenizer, config: ChunkingConfig | None = None) -> None:
        self._count = tokenizer.count
        self._config = config or ChunkingConfig()

    def chunk(self, document: ExtractedDocument) -> ChunkedDocument:
        run = _Run(document, self._count, self._config)
        run.go()
        return ChunkedDocument(document.source_sha256, self.version, tuple(run.chunks), run.skipped)


class _Run:
    def __init__(
        self, document: ExtractedDocument, count: Callable[[str], int], config: ChunkingConfig
    ) -> None:
        self.document, self.count, self.config = document, count, config
        self.blocks: Sequence[Block] = document.blocks
        self.chunks: list[Chunk] = []
        self.skipped = 0
        self.path: tuple[str, ...] = ()
        self.kind: BlockKind | None = None
        self.current: list[_Unit] = []
        self.carried = 0  # how many leading units of `current` repeat the previous chunk
        self.unverified = {b.span.locator for b in self.blocks if b.attributes.get("numbers_unverified")}

    # --- the walk over blocks ---------------------------------------------------------------

    def go(self) -> None:
        for index, block in enumerate(self.blocks):
            if block.kind is BlockKind.HEADING or (
                block.kind in _SKIPPED_KINDS and not self.config.include_references
            ):
                self.skipped += 1
                continue
            has_rows = block.kind is BlockKind.TABLE and bool(block.attributes.get("rows"))
            if not block.text.strip() and not has_rows:
                self.skipped += 1
                continue
            if block.section_path != self.path or self._standalone(block.kind) or self._standalone(self.kind):
                self.flush()
                self.path = block.section_path
            self.kind = block.kind
            if block.kind is BlockKind.TABLE:
                self.flush()
                self.table(index, block)
            elif block.kind is BlockKind.EQUATION:
                self.flush()
                self.equation(index, block)
            else:
                for unit in self.units(index, block):
                    self.add(unit)
        self.flush()

    @staticmethod
    def _standalone(kind: BlockKind | None) -> bool:
        return kind in {BlockKind.TITLE, BlockKind.ABSTRACT}

    # --- text -------------------------------------------------------------------------------

    def prefix(self) -> str:
        return " > ".join(self.path) + _BLANK_LINE if self.path else ""

    def text_of(self, units: Sequence[_Unit]) -> tuple[str, tuple[SourceSpan, ...]]:
        """The slices joined with a blank line between blocks, and where each came from."""
        parts: list[str] = []
        spans: list[SourceSpan] = []
        run: list[_Unit] = []

        def close() -> None:
            if not run:
                return
            block = self.blocks[run[0].block]
            start, end = run[0].start, run[-1].end
            parts.append(block.text[start:end])
            base = block.span.char_start or 0
            spans.append(
                SourceSpan(block.span.format, block.span.locator, block.span.page, base + start, base + end)
            )
            run.clear()

        for unit in units:
            if run and (unit.block != run[-1].block):
                close()
            run.append(unit)
        close()
        return _BLANK_LINE.join(parts), tuple(spans)

    def tokens(self, units: Sequence[_Unit]) -> int:
        return self.count(self.prefix() + self.text_of(units)[0])

    def units(self, index: int, block: Block) -> list[_Unit]:
        """Sentences, or pieces of a sentence that is too long for a chunk on its own."""
        text = block.text
        cuts = [0]
        for match in _SENTENCE_BOUNDARY.finditer(text):
            if (
                not text[max(0, match.start() - _LONGEST_ABBREVIATION) : match.start()]
                .lower()
                .endswith(_ABBREVIATIONS)
            ):
                cuts.append(match.end())
        cuts.append(len(text) + 1)  # the +1 is removed below; it ends the last sentence
        units: list[_Unit] = []
        for left, right in pairwise(cuts):
            start, end = left, min(right, len(text))
            while end > start and text[end - 1].isspace():
                end -= 1
            while start < end and text[start].isspace():
                start += 1
            if start < end:
                units.extend(self.fit(index, start, end))
        return units

    def fit(self, index: int, start: int, end: int) -> list[_Unit]:
        """The slice itself if it fits a chunk alone. Otherwise pieces cut between words, as long as
        each fits. A cut is never made between two digits (a thousands separator), and a single
        word is never split, even if it alone is too long: that piece is flagged oversize later."""
        whole = _Unit(index, start, end)
        if self.tokens([whole]) <= self.config.max_tokens:
            return [whole]
        text = self.blocks[index].text
        words = list(_WORD.finditer(text, start, end))
        pieces: list[_Unit] = []
        piece_start, first, fits_to, i = start, 0, None, 0
        while i < len(words):
            if (
                fits_to is None
                or self.tokens([_Unit(index, piece_start, words[i].end())]) <= self.config.max_tokens
            ):
                fits_to, i = i, i + 1
                continue
            cut = fits_to
            while (
                cut > first
                and text[words[cut].end() - 1].isdigit()
                and text[words[cut + 1].start()].isdigit()
            ):
                cut -= 1
            if text[words[cut].end() - 1].isdigit() and text[words[cut + 1].start()].isdigit():
                cut = fits_to  # no better place: keep the longest piece that fits
            pieces.append(_Unit(index, piece_start, words[cut].end()))
            piece_start, first, fits_to, i = words[cut + 1].start(), cut + 1, None, cut + 1
        pieces.append(_Unit(index, piece_start, end))
        return pieces

    def add(self, unit: _Unit) -> None:
        while self.current:
            if self.tokens([*self.current, unit]) <= self.config.target_tokens:
                break
            if len(self.current) == self.carried:  # only repeated sentences so far: drop them
                self.current, self.carried = [], 0
                continue
            self.flush(keep_overlap=True)
        self.current.append(unit)

    # --- emitting ---------------------------------------------------------------------------

    def flush(self, keep_overlap: bool = False) -> None:
        units = self.current
        if not units:
            return
        own = units[self.carried :]
        text, spans = self.text_of(units)
        kinds = self._kinds(units)
        flags: list[str] = []
        overlap_tokens = 0
        if self.carried:
            flags.append(FLAG_OVERLAP)
            overlap_tokens = self.count(self.text_of(units[: self.carried])[0])
        embed = self.prefix() + text
        if self.count(embed) > self.config.max_tokens:
            flags.append(FLAG_OVERSIZE)
        self.emit(text, embed, spans, kinds, tuple(flags), overlap_tokens)
        self.current, self.carried = [], 0
        if keep_overlap and len(own) > 1:
            keep: list[_Unit] = []
            for unit in reversed(own):
                if self.count(self.text_of([unit, *keep])[0]) > self.config.overlap_tokens:
                    break
                keep = [unit, *keep]
            keep = keep[-(len(own) - 1) :]  # never repeat the whole chunk
            self.current, self.carried = keep, len(keep)

    def _kinds(self, units: Sequence[_Unit]) -> tuple[BlockKind, ...]:
        seen: list[BlockKind] = []
        for unit in units:
            kind = self.blocks[unit.block].kind
            if kind not in seen:
                seen.append(kind)
        return tuple(seen)

    def emit(
        self,
        text: str,
        embed: str,
        spans: tuple[SourceSpan, ...],
        kinds: tuple[BlockKind, ...],
        flags: tuple[str, ...],
        overlap_tokens: int = 0,
    ) -> None:
        ordinal = len(self.chunks)
        if any(s.locator in self.unverified for s in spans) and any(c.isdigit() for c in text):
            flags = (*flags, FLAG_OCR_NUMBERS)
        self.chunks.append(
            Chunk(
                chunk_id=chunk_id(self.document.source_sha256, CHUNKER_VERSION, ordinal),
                ordinal=ordinal,
                text=text,
                embed_text=embed,
                section_path=self.path,
                kinds=kinds,
                spans=spans,
                token_count=self.count(embed),
                content_sha256=hashlib.sha256(text.encode()).hexdigest(),
                overlap_tokens=overlap_tokens,
                flags=flags,
            )
        )

    def equation(self, index: int, block: Block) -> None:
        text = block.text
        embed = self.prefix() + text
        base = block.span.char_start or 0
        span = SourceSpan(block.span.format, block.span.locator, block.span.page, base, base + len(text))
        flags = (FLAG_OVERSIZE,) if self.count(embed) > self.config.max_tokens else ()
        self.emit(text, embed, (span,), (BlockKind.EQUATION,), flags)

    def table(self, index: int, block: Block) -> None:
        """Label and caption, then one line per row with cells separated by ' | '. The span has no
        offsets because the text is built from the table's cells, not sliced from one string."""
        rows = [[str(cell) for cell in row] for row in block.attributes.get("rows", []) if row]  # type: ignore[attr-defined]
        label = str(block.attributes.get("label", "")).strip()
        title = " ".join(t for t in (label, block.text.strip()) if t)
        span = SourceSpan(block.span.format, block.span.locator, block.span.page)
        lines = [" | ".join(row) for row in rows]

        def build(body: list[str], header: str | None) -> str:
            head = [title] if title else []
            if header is not None:
                head.append(header)
            return "\n".join([*head, *body])

        whole = build(lines, None)
        if self.count(self.prefix() + whole) <= self.config.max_tokens or len(lines) <= 1:
            flags = (FLAG_OVERSIZE,) if self.count(self.prefix() + whole) > self.config.max_tokens else ()
            self.emit(whole, self.prefix() + whole, (span,), (BlockKind.TABLE,), flags)
            return
        header, body = lines[0], lines[1:]
        part: list[str] = []
        for line in body:
            if part and self.count(self.prefix() + build([*part, line], header)) > self.config.max_tokens:
                self.emit_table_part(build(part, header), span)
                part = []
            part.append(line)
        if part:
            self.emit_table_part(build(part, header), span)

    def emit_table_part(self, text: str, span: SourceSpan) -> None:
        embed = self.prefix() + text
        flags = [FLAG_TABLE_SPLIT]
        if self.count(embed) > self.config.max_tokens:
            flags.append(FLAG_OVERSIZE)
        self.emit(text, embed, (span,), (BlockKind.TABLE,), tuple(flags))
