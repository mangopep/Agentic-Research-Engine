"""Finding passages for a question, and what comes back.

Search runs in four steps, and each is a port so that each can be tested and replaced alone:

1. **Candidates.** Keyword (BM25) and vector (k-NN) search over the index, both always limited to the
   collections the caller may read (`AccessScope`, which cannot be empty).
2. **Fusion.** Reciprocal rank fusion of the two lists: a chunk found by both ranks high, and the scores of
   two engines, which are not comparable, are never added up.
3. **The PostgreSQL check.** Every candidate is read again from PostgreSQL under the same rules that put it
   in the index (active version, live document, rights, vector of this model). A stale or removed entry is
   dropped here, so the index can lag without leaking anything. The passage that is returned comes from
   PostgreSQL, not from the index.
4. **Reranking** (optional): a model that reads the question and each passage together.

A passage says where it came from (document, version, pages, section), what it may be used for
(`quote_allowed`), and whether its numbers can be trusted (`numbers_unverified`: OCR read digits in it).
Answer generation must not base a numerical claim on such a passage.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from rag_engine.engine.core.embedding import Embedded
from rag_engine.engine.core.indexing import AccessScope

RRF_K = 60  # the usual constant of reciprocal rank fusion: how fast the value of a rank falls
MAX_CANDIDATES = 200  # of each kind, however many the caller asks for


class SearchMode(StrEnum):
    KEYWORD = "keyword"
    VECTOR = "vector"
    HYBRID = "hybrid"


@dataclass(frozen=True)
class Candidate:
    """One entry of one engine's ranked list. The score means something only within its own list."""

    chunk_id: str
    rank: int  # 1 for the best
    score: float
    method: str  # keyword or vector


@dataclass(frozen=True)
class Passage:
    """A chunk as PostgreSQL has it now, with what a citation and a rights check need."""

    chunk_id: str
    collection_id: UUID
    document_id: UUID
    version_id: UUID
    source: str
    external_id: str
    title: str  # empty when the rights do not allow descriptive metadata
    text: str
    section_path: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    quote_allowed: bool
    numbers_unverified: bool
    flags: tuple[str, ...] = ()
    licence: str | None = None
    attribution: str | None = None


@dataclass(frozen=True)
class Retrieved:
    passage: Passage
    score: float  # fused score, or the reranker's
    ranks: tuple[tuple[str, int], ...] = ()  # (method, rank) for each list the passage was in


@dataclass(frozen=True)
class RetrievalResult:
    question: str
    mode: SearchMode
    hits: tuple[Retrieved, ...]
    candidates: int  # distinct candidates before the PostgreSQL check
    dropped: int  # candidates PostgreSQL no longer allows: how stale the index was
    reranked: bool = False
    seconds: dict[str, float] = field(default_factory=dict)
    degraded: str = (
        ""  # why the result is not what was asked for, e.g. hybrid search that fell back to keyword
    )


class CandidateSearch(Protocol):
    """The index's read side. Both calls carry the scope; neither returns text, only identifiers and ranks."""

    async def keyword(self, scope: AccessScope, text: str, size: int) -> list[Candidate]: ...

    async def vector(self, scope: AccessScope, vector: Sequence[float], size: int) -> list[Candidate]: ...


class PassageStore(Protocol):
    async def passages(self, scope: AccessScope, model: str, chunk_ids: Sequence[str]) -> list[Passage]:
        """The requested chunks that are indexable now and in the scope, whatever order."""
        ...


class QueryEmbedder(Protocol):
    @property
    def model_identity(self) -> str: ...

    async def embed_query(self, text: str) -> Embedded: ...


class Reranker(Protocol):
    name: str

    async def rerank(self, question: str, hits: Sequence[Retrieved], top_k: int) -> list[Retrieved]:
        """The hits ordered by how well each answers the question, at most `top_k`. May raise a
        dependency error; the caller then keeps the fused order."""
        ...


FAST = "fast"
PRECISE = "precise"
RERANK_PROFILES = (FAST, PRECISE)


@dataclass(frozen=True)
class RerankProfile:
    """One way of reranking: which reranker, how many fused candidates it reads, and how long it may take
    before the fused order is kept instead. `fast` is a small cross-encoder, `precise` a chat model."""

    reranker: Reranker
    pool: int
    timeout_seconds: float


def reciprocal_rank_fusion(
    lists: Sequence[Sequence[Candidate]], *, weights: Sequence[float] | None = None, k: int = RRF_K
) -> list[tuple[str, float, tuple[tuple[str, int], ...]]]:
    """(chunk id, score, ranks) best first. A chunk in several lists collects a share from each; ties are
    broken by the identifier so the order is the same on every run."""
    weights = weights or [1.0] * len(lists)
    scores: dict[str, float] = {}
    ranks: dict[str, list[tuple[str, int]]] = {}
    for weight, ranked in zip(weights, lists, strict=True):
        for candidate in ranked:
            scores[candidate.chunk_id] = scores.get(candidate.chunk_id, 0.0) + weight / (k + candidate.rank)
            ranks.setdefault(candidate.chunk_id, []).append((candidate.method, candidate.rank))
    ordered = sorted(scores, key=lambda chunk_id: (-scores[chunk_id], chunk_id))
    return [(chunk_id, scores[chunk_id], tuple(ranks[chunk_id])) for chunk_id in ordered]
