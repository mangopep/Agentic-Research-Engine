"""Retrieval: fusion, the PostgreSQL check, modes, reranking and what is refused."""

import asyncio
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from rag_engine.engine.core.embedding import Embedded
from rag_engine.engine.core.errors import DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.retrieval import (
    Candidate,
    Passage,
    RerankProfile,
    Retrieved,
    SearchMode,
    reciprocal_rank_fusion,
)
from rag_engine.engine.services.retrieval import Retriever

COLLECTION = UUID(int=1)
SCOPE = AccessScope(frozenset({COLLECTION}))
MODEL = "nomic@sha256:abc/3"


def precise(reranker: Any, pool: int = 20, timeout: float = 5.0) -> dict[str, RerankProfile]:
    return {"precise": RerankProfile(reranker, pool, timeout)}


def ranked(method: str, ids: Sequence[str]) -> list[Candidate]:
    return [Candidate(chunk_id, rank, 1.0 / rank, method) for rank, chunk_id in enumerate(ids, start=1)]


def passage(chunk_id: str, *, unverified: bool = False, quote: bool = True) -> Passage:
    return Passage(
        chunk_id, COLLECTION, UUID(int=2), UUID(int=3), "pmc", "PMC1", "A paper", f"text of {chunk_id}",
        ("Methods",), 2, 3, quote, unverified,
    )  # fmt: skip


class Search:
    def __init__(self, keyword: Sequence[str], vector: Sequence[str]) -> None:
        self.lists = {"keyword": ranked("keyword", keyword), "vector": ranked("vector", vector)}
        self.calls: list[tuple[str, int]] = []

    async def keyword(self, scope: AccessScope, text: str, size: int) -> list[Candidate]:
        assert scope is SCOPE
        self.calls.append(("keyword", size))
        return self.lists["keyword"]

    async def vector(self, scope: AccessScope, vector: Sequence[float], size: int) -> list[Candidate]:
        assert scope is SCOPE
        self.calls.append(("vector", size))
        return self.lists["vector"]


class Passages:
    def __init__(self, allowed: set[str], **unverified: bool) -> None:
        self.allowed, self.unverified = allowed, unverified
        self.asked: list[list[str]] = []

    async def passages(self, scope: AccessScope, model: str, chunk_ids: Sequence[str]) -> list[Passage]:
        assert model == MODEL
        self.asked.append(list(chunk_ids))
        return [
            passage(c, unverified=self.unverified.get(c, False))
            for c in reversed(chunk_ids)
            if c in self.allowed
        ]


class Embedder:
    model_identity = MODEL

    def __init__(self) -> None:
        self.asked = 0

    async def embed_query(self, text: str) -> Embedded:
        self.asked += 1
        return Embedded("query", (1.0, 0.0, 0.0), MODEL, True)


def run(retriever: Retriever, question: str = "what dose?", **options: Any) -> Any:
    return asyncio.run(retriever.retrieve(SCOPE, question, **options))


def test_a_chunk_found_by_both_engines_outranks_one_found_by_one() -> None:
    fused = reciprocal_rank_fusion([ranked("keyword", ["a", "b", "c"]), ranked("vector", ["c", "d", "a"])])
    assert [chunk for chunk, _, _ in fused][:2] == ["a", "c"]  # in both lists, so on top
    assert {c: r for c, _, r in fused}["a"] == (("keyword", 1), ("vector", 3))


@given(
    st.lists(st.sampled_from("abcdefgh"), unique=True, max_size=8),
    st.lists(st.sampled_from("abcdefgh"), unique=True, max_size=8),
)
def test_fusion_is_deterministic_has_each_chunk_once_and_never_loses_one(
    first: list[str], second: list[str]
) -> None:
    a, b = ranked("keyword", first), ranked("vector", second)
    once, again = reciprocal_rank_fusion([a, b]), reciprocal_rank_fusion([a, b])
    assert once == again
    ids = [c for c, _, _ in once]
    assert len(ids) == len(set(ids)) == len(set(first) | set(second))
    assert [s for _, s, _ in once] == sorted((s for _, s, _ in once), reverse=True)


def test_hybrid_asks_both_engines_embeds_once_and_returns_the_fused_order() -> None:
    search, embedder = Search(["a", "b", "c"], ["c", "d"]), Embedder()
    result = run(Retriever(search, Passages({"a", "b", "c", "d"}), embedder, candidates=20), top_k=3)
    assert [h.passage.chunk_id for h in result.hits] == ["c", "a", "b"]  # c is in both; b and d tie, b first
    assert [kind for kind, _ in search.calls] == ["keyword", "vector"]
    assert {size for _, size in search.calls} == {20}
    assert (embedder.asked, result.mode, result.reranked) == (1, SearchMode.HYBRID, False)


def test_hybrid_falls_back_to_keyword_and_says_so_when_embedding_fails_but_vector_search_cannot() -> None:
    class Broken(Embedder):
        async def embed_query(self, text: str) -> Embedded:
            raise DependencyUnavailableError("embedding server down")

    search = Search(["a", "b"], ["c"])
    retriever = Retriever(search, Passages({"a", "b", "c"}), Broken())
    result = run(retriever)
    assert [h.passage.chunk_id for h in result.hits] == ["a", "b"]
    assert "keyword search only" in result.degraded
    assert [kind for kind, _ in search.calls] == ["keyword"]
    with pytest.raises(DependencyUnavailableError):
        run(retriever, mode=SearchMode.VECTOR)  # nothing honest to fall back to


def test_keyword_search_does_not_call_the_embedding_model_and_vector_search_does_not_call_bm25() -> None:
    search, embedder = Search(["a"], ["b"]), Embedder()
    retriever = Retriever(search, Passages({"a", "b"}), embedder)
    assert [h.passage.chunk_id for h in run(retriever, mode=SearchMode.KEYWORD).hits] == ["a"]
    assert embedder.asked == 0
    assert [h.passage.chunk_id for h in run(retriever, mode=SearchMode.VECTOR).hits] == ["b"]
    assert [kind for kind, _ in search.calls] == ["keyword", "vector"]


def test_what_postgresql_no_longer_allows_is_dropped_and_counted() -> None:
    search = Search(["a", "gone", "c"], ["gone", "d"])
    result = run(Retriever(search, Passages({"a", "c", "d"}), Embedder()), top_k=10)
    assert sorted(h.passage.chunk_id for h in result.hits) == ["a", "c", "d"]
    assert (result.candidates, result.dropped) == (4, 1)


def test_the_returned_passage_comes_from_postgresql_with_its_number_warning() -> None:
    search = Search(["a", "b"], ["b"])
    result = run(Retriever(search, Passages({"a", "b"}, b=True), Embedder()))
    by_id = {h.passage.chunk_id: h.passage for h in result.hits}
    assert by_id["b"].numbers_unverified is True
    assert by_id["a"].numbers_unverified is False
    assert by_id["a"].text == "text of a"


def test_a_reranker_orders_the_hits_and_its_failure_keeps_the_fused_order() -> None:
    class Reverse:
        name = "reverse"

        async def rerank(self, question: str, hits: Sequence[Retrieved], top_k: int) -> list[Retrieved]:
            return list(reversed(hits))[:top_k]

    class Broken:
        name = "broken"

        async def rerank(self, question: str, hits: Sequence[Retrieved], top_k: int) -> list[Retrieved]:
            raise DependencyUnavailableError("the model is not answering")

    search = Search(["a", "b", "c"], ["a", "b", "c"])
    passages = Passages({"a", "b", "c"})
    plain = run(Retriever(search, passages, Embedder()), top_k=3)
    reversed_ = run(
        Retriever(search, passages, Embedder(), profiles=precise(Reverse())), top_k=3, rerank=True
    )
    assert reversed_.reranked
    assert [h.passage.chunk_id for h in reversed_.hits] == list(
        reversed([h.passage.chunk_id for h in plain.hits])
    )
    kept = run(Retriever(search, passages, Embedder(), profiles=precise(Broken())), top_k=3, rerank=True)
    assert not kept.reranked
    assert [h.passage.chunk_id for h in kept.hits] == [h.passage.chunk_id for h in plain.hits]
    unasked = run(
        Retriever(search, passages, Embedder(), profiles=precise(Reverse())), top_k=3
    )  # not asked to rerank
    assert not unasked.reranked


def test_an_empty_question_a_huge_one_and_bad_sizes_are_refused() -> None:
    retriever = Retriever(Search([], []), Passages(set()), Embedder())
    for question in ("", "   "):
        with pytest.raises(InvalidInputError):
            run(retriever, question)
    with pytest.raises(InvalidInputError):
        run(retriever, "x" * 2001)
    for top_k in (0, 51):
        with pytest.raises(InvalidInputError):
            run(retriever, top_k=top_k)
    with pytest.raises(InvalidInputError):
        Retriever(Search([], []), Passages(set()), Embedder(), candidates=0)


def test_a_search_with_no_collection_it_may_read_cannot_even_be_built() -> None:
    with pytest.raises(InvalidInputError):
        AccessScope(frozenset())


def test_fast_and_precise_profiles_have_their_own_pool_and_a_slow_one_is_cut_off() -> None:
    class Spy:
        name = "spy"

        def __init__(self) -> None:
            self.read: list[int] = []

        async def rerank(self, question: str, hits: Sequence[Retrieved], top_k: int) -> list[Retrieved]:
            self.read.append(len(hits))
            return list(hits)[:top_k]

    class Slow:
        name = "slow"

        async def rerank(self, question: str, hits: Sequence[Retrieved], top_k: int) -> list[Retrieved]:
            await asyncio.sleep(5)
            return list(hits)

    ids = [f"c{n}" for n in range(30)]
    search, passages = Search(ids, []), Passages(set(ids))
    fast, deep = Spy(), Spy()
    profiles = {"fast": RerankProfile(fast, 6, 1.0), "precise": RerankProfile(deep, 12, 1.0)}
    retriever = Retriever(search, passages, Embedder(), profiles=profiles)
    assert run(retriever, top_k=3, rerank="fast").reranked
    assert run(retriever, top_k=3, rerank=True).reranked  # True means precise
    assert (fast.read, deep.read) == ([6], [12])
    cut = run(
        Retriever(search, passages, Embedder(), profiles={"fast": RerankProfile(Slow(), 6, 0.05)}),
        top_k=3,
        rerank="fast",
    )
    assert not cut.reranked
    assert [h.passage.chunk_id for h in cut.hits] == ids[:3]
    assert "longer than 0.05 s" in cut.degraded
    missing = run(Retriever(search, passages, Embedder()), top_k=3, rerank="fast")
    assert not missing.reranked
    assert "not available" in missing.degraded
    with pytest.raises(InvalidInputError):
        run(retriever, rerank="turbo")
