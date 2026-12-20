"""The cross-encoder reranker: order, stable ties, bounded input, clear failures (no download)."""

import asyncio
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from rag_engine.adapters.crossencoder import pinned
from rag_engine.adapters.crossencoder.rerank import CrossEncoderReranker
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError
from rag_engine.engine.core.retrieval import Passage, Retrieved

PINNED = "Xenova/ms-marco-MiniLM-L-6-v2"


def hit(chunk_id: str, text: str) -> Retrieved:
    passage = Passage(
        chunk_id, UUID(int=1), UUID(int=2), UUID(int=3), "pmc", "PMC1", "A paper", text,
        ("Methods",), 2, 3, True, False,
    )  # fmt: skip
    return Retrieved(passage, 0.5, (("keyword", 1),))


class FakeEncoder:
    def __init__(self, scores: list[float] | Exception) -> None:
        self.scores = scores
        self.seen: list[str] = []

    def rerank(self, question: str, texts: list[str]) -> list[float]:
        self.seen = texts
        if isinstance(self.scores, Exception):
            raise self.scores
        return self.scores


def reranker(encoder: Any, **options: Any) -> CrossEncoderReranker:
    r = CrossEncoderReranker("fake/model", **options)
    r._encoder = encoder  # already "loaded": no download in a unit test
    return r


def rerank(r: CrossEncoderReranker, hits: list[Retrieved], top_k: int) -> list[Retrieved]:
    return asyncio.run(r.rerank("question?", hits, top_k))


def test_hits_are_ordered_by_score_cut_to_top_k_and_ties_break_by_chunk_id() -> None:
    hits = [hit("a", "x"), hit("b", "y"), hit("c", "z"), hit("d", "w")]
    done = rerank(reranker(FakeEncoder([0.1, 0.9, 0.9, 0.5])), hits, top_k=3)
    assert [h.passage.chunk_id for h in done] == ["b", "c", "d"]
    assert done[0].score == 0.9
    assert done[0].ranks == (("keyword", 1),)  # where the passage came from is kept


def test_a_long_passage_is_cut_before_scoring() -> None:
    encoder = FakeEncoder([0.2])
    rerank(reranker(encoder, max_passage_chars=10), [hit("a", "x" * 500)], top_k=1)
    assert encoder.seen == ["x" * 10]


def test_no_hits_need_no_model() -> None:
    assert rerank(CrossEncoderReranker("fake/model"), [], top_k=3) == []


def test_a_failing_model_is_a_dependency_failure_so_the_fused_order_is_kept() -> None:
    with pytest.raises(DependencyFailedError, match="reranking model failed"):
        rerank(reranker(FakeEncoder(RuntimeError("boom"))), [hit("a", "x")], top_k=1)


def test_a_model_that_cannot_be_loaded_says_why(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("fastembed")  # the optional `rerank` extra
    import fastembed.rerank.cross_encoder as module

    def broken(**_: Any) -> None:
        raise OSError("no such file")

    monkeypatch.setattr(module, "TextCrossEncoder", broken)
    monkeypatch.setattr(
        pinned, "ensure", lambda name, cache: tmp_path
    )  # the pinned files are not the point here
    with pytest.raises(DependencyFailedError, match="could not be loaded: no such file"):
        CrossEncoderReranker(PINNED).load()


def test_the_loader_gets_a_local_folder_and_no_permission_to_use_the_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("fastembed")
    import fastembed.rerank.cross_encoder as module

    given: dict[str, Any] = {}

    def capture(**options: Any) -> object:
        given.update(options)
        return object()

    monkeypatch.setattr(module, "TextCrossEncoder", capture)
    monkeypatch.setattr(pinned, "ensure", lambda name, cache: tmp_path)
    CrossEncoderReranker(PINNED).load()
    assert given["specific_model_path"] == str(tmp_path)
    assert given["local_files_only"] is True


def test_a_model_that_is_not_pinned_is_refused_before_anything_is_loaded() -> None:
    with pytest.raises(DependencyFailedError, match="not a pinned reranking model"):
        CrossEncoderReranker("fake/model").load()


def test_while_the_model_is_still_loading_a_request_is_told_so_at_once_and_not_made_to_wait() -> None:
    r = CrossEncoderReranker("fake/model")
    r.warm()
    with pytest.raises(DependencyUnavailableError, match="still loading"):
        rerank(r, [hit("a", "x")], top_k=1)
    r._encoder = FakeEncoder([0.5])
    r._warming = False
    assert [h.passage.chunk_id for h in rerank(r, [hit("a", "x")], top_k=1)] == ["a"]
    assert r.loaded
