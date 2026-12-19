"""Question in, checked passages out: keyword, vector or hybrid search, the PostgreSQL check, reranking."""

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence

from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.observe import NullObserver, Observer, SafeObserver
from rag_engine.engine.core.retrieval import (
    FAST,
    MAX_CANDIDATES,
    PRECISE,
    RERANK_PROFILES,
    Candidate,
    CandidateSearch,
    PassageStore,
    QueryEmbedder,
    RerankProfile,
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
        profiles: Mapping[str, RerankProfile] | None = None,
        observer: Observer | None = None,
        candidates: int = 50,
        weights: tuple[float, float] = (1.0, 1.0),
    ) -> None:
        """`candidates` is how many each engine returns before fusion: more than the caller wants, because the
        PostgreSQL check drops some and the fusion needs depth to work with. `weights` are for (keyword,
        vector); equal unless an evaluation shows otherwise."""
        if not 1 <= candidates <= MAX_CANDIDATES:
            raise InvalidInputError(f"candidates must be between 1 and {MAX_CANDIDATES}")
        self._search, self._passages, self._embedder = search, passages, embedder
        self._profiles = dict(profiles or {})
        self._observer: Observer = SafeObserver(observer or NullObserver())
        self._candidates, self._weights = candidates, weights

    def profile(self, name: str) -> RerankProfile | None:
        return self._profiles.get(name)

    async def retrieve(
        self,
        scope: AccessScope,
        question: str,
        *,
        top_k: int = 8,
        mode: SearchMode = SearchMode.HYBRID,
        rerank: bool | str = False,
    ) -> RetrievalResult:
        """`rerank`: False (the fused order), "fast" or "precise" (a profile); True means "precise"."""
        profile = _profile_name(rerank) or "off"
        with self._observer.span("rag.retrieve", mode=mode.value, rerank=profile, top_k=top_k) as span:
            result = await self._retrieve(scope, question, top_k, mode, rerank)
            if hasattr(span, "set_attribute"):
                span.set_attribute("rag.hits", len(result.hits))
                span.set_attribute("rag.candidates", result.candidates)
        outcome = "none"
        if profile != "off":
            if result.reranked:
                outcome = "ok"
            elif "not available" in result.degraded:
                outcome = "unavailable"
            elif "longer than" in result.degraded:
                outcome = "timeout"
            else:
                outcome = "failed"
        self._observer.retrieved(mode.value, profile, outcome, result.seconds, len(result.hits))
        return result

    async def _retrieve(
        self, scope: AccessScope, question: str, top_k: int, mode: SearchMode, rerank: bool | str
    ) -> RetrievalResult:
        if not question.strip():
            raise InvalidInputError("the question is empty")
        if len(question) > MAX_QUESTION_CHARS:
            raise InvalidInputError("the question is too long")
        if not 1 <= top_k <= MAX_TOP_K:
            raise InvalidInputError(f"top_k must be between 1 and {MAX_TOP_K}")
        wanted_profile = _profile_name(rerank)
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
        profile = self._profiles.get(wanted_profile) if wanted_profile else None
        if wanted_profile and profile is None:
            degraded = (degraded + "; " if degraded else "") + f"{wanted_profile} reranking is not available"
        if profile is not None and hits:
            pooled = hits[: max(profile.pool, top_k)]
            ranking = time.monotonic()
            try:
                with self._observer.span("rag.rerank", profile=wanted_profile, pool=len(pooled)):
                    hits = await asyncio.wait_for(
                        profile.reranker.rerank(question, pooled, top_k), profile.timeout_seconds
                    )
                reranked = True
            except TimeoutError:
                log.warning("reranking timed out; the fused order is kept", extra={"profile": wanted_profile})
                degraded = (degraded + "; " if degraded else "") + (
                    f"{wanted_profile} reranking took longer than {profile.timeout_seconds:g} s"
                )
            except (DependencyUnavailableError, DependencyFailedError) as error:
                log.warning("reranking failed; the fused order is kept", extra={"reason": error.detail})
                degraded = (
                    degraded + "; " if degraded else ""
                ) + f"{wanted_profile} reranking failed: {error.detail}"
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


def _profile_name(rerank: bool | str) -> str:
    """The profile asked for, "" for none; anything else is refused rather than silently ignored."""
    if rerank is False or rerank == "off":
        return ""
    if rerank is True:
        return PRECISE
    if rerank in RERANK_PROFILES:
        return rerank
    raise InvalidInputError(f"rerank must be false, true, {FAST!r} or {PRECISE!r}")
