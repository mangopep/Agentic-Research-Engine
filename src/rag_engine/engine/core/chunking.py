"""What chunking produces, and the rules it must keep.

A chunk is a piece of an extracted document that is small enough to embed and still means
something on its own. Chunks follow the document's structure first (a chunk never crosses a
section), then size. Three things are promised to the rest of the system:

* **The text is the original.** `Chunk.text` is made only of slices of extracted blocks, joined
  with a blank line. `spans` say exactly which slice of which block, so a citation can be checked
  against the source. The heading path is added only to `embed_text`, never to `text`.
* **Nothing is lost or changed.** Every number in the included blocks appears in the chunks. A cut
  never falls between two digits that are separated by a space (a thousands separator).
* **The same input gives the same chunks.** Identifiers are derived from the document's content
  hash, the chunker version and the position, with no clock or randomness.
"""

import hashlib
from dataclasses import dataclass, field
from typing import Protocol

from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.extraction import BlockKind, SourceSpan

CHUNKER_VERSION = "chunker-2"  # 2: a chunk says when its numbers were read by OCR

# Set when the text of a chunk could not be kept inside the token limit without changing its
# meaning: an equation, or a table row, that is longer than the limit. The embedding stage must
# decide (truncate openly, or leave the chunk out of vector search); the text is never cut here.
FLAG_OVERSIZE = "oversize"
FLAG_OVERLAP = "overlap"  # begins with sentences repeated from the previous chunk
FLAG_OCR_NUMBERS = "ocr-numbers-unverified"  # read by OCR and holds digits: no numerical claim may rest on it
FLAG_TABLE_SPLIT = "table-split"  # a table too large for one chunk: the header row is repeated


class Tokenizer(Protocol):
    """Counts tokens the way the embedding model will. Supplied by the embedding provider."""

    def count(self, text: str) -> int: ...


@dataclass(frozen=True)
class ChunkingConfig:
    max_tokens: int = 512  # hard limit, counted on `embed_text` (heading path included)
    target_tokens: int = 400  # a chunk is closed once the next sentence would pass this
    overlap_ratio: float = 0.15  # share of the target repeated at the start of the next chunk
    include_references: bool = False  # bibliography entries and footnotes are not indexed by default

    def __post_init__(self) -> None:
        if not 16 <= self.target_tokens <= self.max_tokens:
            raise InvalidInputError("target_tokens must be at least 16 and at most max_tokens")
        if not 0.0 <= self.overlap_ratio <= 0.5:
            raise InvalidInputError("overlap_ratio is between 0 and 0.5")

    @property
    def overlap_tokens(self) -> int:
        return int(self.target_tokens * self.overlap_ratio)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    ordinal: int  # position in the document, from 0
    text: str  # original content only
    embed_text: str  # heading path, then the text: what is embedded
    section_path: tuple[str, ...]
    kinds: tuple[BlockKind, ...]  # kinds of the blocks it was made from, in order, without repeats
    spans: tuple[SourceSpan, ...]  # one per slice of a block, with offsets into the block's text
    token_count: int  # of `embed_text`
    content_sha256: str  # of `text`, so a changed chunk can be told from an unchanged one
    overlap_tokens: int = 0  # tokens at the start that repeat the previous chunk
    flags: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class ChunkedDocument:
    source_sha256: str
    chunker_version: str
    chunks: tuple[Chunk, ...]
    skipped_blocks: int  # blocks left out on purpose (headings, references): reported, not hidden


def chunk_id(source_sha256: str, chunker_version: str, ordinal: int) -> str:
    """Derived from the document version, the chunker version and the position, so writing the
    same document again produces the same identifiers and a changed document produces new ones."""
    digest = hashlib.sha256(f"{source_sha256}\0{chunker_version}\0{ordinal}".encode()).hexdigest()
    return "ch_" + digest[:32]
