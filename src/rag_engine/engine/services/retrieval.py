"""Question in, checked passages out: keyword, vector or hybrid search, the PostgreSQL check, reranking."""

import asyncio
import logging
import time
from collections.abc import Sequence

from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.retrieval import (
    MAX_CANDIDATES,
    Candidate,
    CandidateSearch,
    PassageStore,
    QueryEmbedder,
    Reranker,
    RetrievalResult,
    Retrieved,
    SearchMode,
    reciprocal_rank_fusion,
)

log = logging.getLogger("rag_engine.retrieval")

MAX_QUESTION_CHARS = 2000
MAX_TOP_K = 50


class Retriever:
    def __init__(
        self,
        search: CandidateSearch,
        passages: PassageStore,
        embedder: QueryEmbedder,
        *,
        reranker: Reranker | None = None,
        candidates: int = 50,
        weights: tuple[float, float] = (1.0, 1.0),
        rerank_pool: int = 20,
    ) -> None:
        """`candidates` is how many each engine returns before fusion: more than the caller wants, because the
        PostgreSQL check drops some and the fusion needs depth to work with. `weights` are for (keyword,
        vector); equal unless an evaluation shows otherwise."""
        if not 1 <= candidates <= MAX_CANDIDATES:
            raise InvalidInputError(f"candidates must be between 1 and {MAX_CANDIDATES}")
        self._search, self._passages, self._embedder = search, passages, embedder
        self._reranker, self._candidates, self._weights = reranker, candidates, weights
        self._pool = rerank_pool

    async def retrieve(
        self,
        scope: AccessScope,
        question: str,
        *,
        top_k: int = 8,
        mode: SearchMode = SearchMode.HYBRID,
        rerank: bool = False,
    ) -> RetrievalResult:
        if not question.strip():
            raise InvalidInputError("the question is empty")
        if len(question) > MAX_QUESTION_CHARS:
            raise InvalidInputError("the question is too long")
        if not 1 <= top_k <= MAX_TOP_K:
            raise InvalidInputError(f"top_k must be between 1 and {MAX_TOP_K}")
        seconds: dict[str, float] = {}
        started = time.monotonic()
        lists, degraded = await self._candidate_lists(scope, question, mode, seconds)
        fused = reciprocal_rank_fusion(lists, weights=self._weights if len(lists) == 2 else None)
        seconds["candidates"] = round(time.monotonic() - started, 4)

        checked = time.monotonic()
        wanted = [chunk_id for chunk_id, _, _ in fused]
        found = {
            p.chunk_id: p for p in await self._passages.passages(scope, self._embedder.model_identity, wanted)
        }
        hits = [
            Retrieved(found[chunk_id], score, ranks) for chunk_id, score, ranks in fused if chunk_id in found
        ]
        seconds["check"] = round(time.monotonic() - checked, 4)
        dropped = len(fused) - len(hits)
        if dropped:
            log.info(
                "search candidates no longer allowed by PostgreSQL were dropped", extra={"dropped": dropped}
            )

        reranked = False
        if rerank and self._reranker is not None and hits:
            pooled = hits[: max(self._pool, top_k)]
            ranking = time.monotonic()
            try:
                hits = await self._reranker.rerank(question, pooled, top_k)
                reranked = True
            except (DependencyUnavailableError, DependencyFailedError) as error:
                log.warning("reranking failed; the fused order is kept", extra={"reason": error.detail})
            seconds["rerank"] = round(time.monotonic() - ranking, 4)
        return RetrievalResult(
            question, mode, tuple(hits[:top_k]), len(fused), dropped, reranked, seconds, degraded
        )

    async def _candidate_lists(
        self, scope: AccessScope, question: str, mode: SearchMode, seconds: dict[str, float]
    ) -> tuple[Sequence[Sequence[Candidate]], str]:
        """The ranked lists, and the reason if hybrid search had to fall back to keyword search alone."""
        size = self._candidates
        if mode is SearchMode.KEYWORD:
            return [await self._search.keyword(scope, question, size)], ""
        embedded = time.monotonic()
        try:
            query = await self._embedder.embed_query(question)
        except (DependencyUnavailableError, DependencyFailedError) as error:
            if mode is SearchMode.VECTOR:
                raise
            log.warning(
                "embedding failed; hybrid search used keyword search only", extra={"reason": error.detail}
            )
            return [
                await self._search.keyword(scope, question, size)
            ], "the question could not be embedded; keyword search only"
        seconds["embed"] = round(time.monotonic() - embedded, 4)
        if mode is SearchMode.VECTOR:
            return [await self._search.vector(scope, query.vector, size)], ""
        keyword, vector = await asyncio.gather(
            self._search.keyword(scope, question, size), self._search.vector(scope, query.vector, size)
        )
        return [keyword, vector], ""
