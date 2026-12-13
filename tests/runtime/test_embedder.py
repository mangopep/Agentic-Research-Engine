# ruff: noqa: PT018  (one-line asserts read better here)
"""Embedding rules. The provider here is a test double that returns vectors computed from the text,
so the rules can be checked exactly; a real model is exercised by the provider's own acceptance run."""

import asyncio
import hashlib
import math
from collections.abc import Coroutine, Sequence
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from rag_engine.engine.core.chunking import Chunk
from rag_engine.engine.core.embedding import (
    EmbeddingLimits,
    EmbeddingModel,
    InputKind,
    check_vectors,
    norm,
)
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.services.chunker import ApproximateTokenizer
from rag_engine.engine.services.embedder import Embedder

TOKENIZER = ApproximateTokenizer()


def model(**changes: object) -> EmbeddingModel:
    values: dict[str, object] = {
        "name": "test-embed",
        "revision": "sha256:abc",
        "dimension": 8,
        "max_input_tokens": 50,
        "tokenizer": TOKENIZER,
    }
    return EmbeddingModel(**(values | changes))  # type: ignore[arg-type]


class Provider:
    """Vectors from a hash of the text: the same text always gives the same vector."""

    def __init__(self, m: EmbeddingModel, *, scale: float = 1.0, broken: str = "") -> None:
        self.model, self.scale, self.broken = m, scale, broken
        self.calls: list[tuple[list[str], InputKind]] = []

    async def embed(self, texts: Sequence[str], kind: InputKind) -> list[list[float]]:
        self.calls.append((list(texts), kind))
        if self.broken == "down":
            raise DependencyUnavailableError("the model service is not reachable")
        out = []
        for text in texts:
            raw = hashlib.sha256(text.encode()).digest()[: self.model.dimension]
            vector = [(b + 1) / 256 for b in raw]
            length = math.sqrt(sum(x * x for x in vector))
            out.append([x / length * self.scale for x in vector] if self.model.normalised else vector)
        if self.broken == "short":
            out = out[:-1]
        if self.broken == "dimension":
            out = [v[:-1] for v in out]
        if self.broken == "nan":
            out[0][0] = math.nan
        return out


def chunk(n: int, text: str | None = None) -> Chunk:
    body = text if text is not None else f"Sentence number {n} about dosing in mice."
    return Chunk(f"ch_{n}", n, body, body, (), (), (), TOKENIZER.count(body), "h")


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def test_vectors_carry_the_model_identity_and_arrive_in_order() -> None:
    provider = Provider(model())
    result = run(Embedder(provider).embed_chunks([chunk(i) for i in range(5)]))
    assert [e.item_id for e in result.embedded] == [f"ch_{i}" for i in range(5)]
    assert all(
        e.model == "test-embed@sha256:abc/8" and len(e.vector) == 8 and e.unit_length for e in result.embedded
    )
    assert result.skipped == ()
    assert all(kind is InputKind.DOCUMENT for _, kind in provider.calls)


def test_batches_respect_the_item_and_token_limits() -> None:
    provider = Provider(model())
    chunks = [chunk(i) for i in range(10)]
    run(Embedder(provider, EmbeddingLimits(max_items=4, max_tokens=10_000)).embed_chunks(chunks))
    assert [len(t) for t, _ in provider.calls] == [4, 4, 2]
    provider = Provider(model())
    per = TOKENIZER.count(chunks[0].embed_text)
    run(Embedder(provider, EmbeddingLimits(max_items=100, max_tokens=per * 2 + 1)).embed_chunks(chunks))
    assert all(len(t) <= 2 for t, _ in provider.calls) and sum(len(t) for t, _ in provider.calls) == 10


def test_a_text_over_the_model_limit_is_skipped_with_a_reason_and_never_sent() -> None:
    provider = Provider(model(max_input_tokens=20))
    long = chunk(1, "word " * 200)
    result = run(Embedder(provider).embed_chunks([chunk(0), long, chunk(2, "   ")]))
    assert [e.item_id for e in result.embedded] == ["ch_0"]
    assert {s.item_id: s.reason for s in result.skipped}["ch_1"].endswith("limit of 20")
    assert {s.item_id: s.reason for s in result.skipped}["ch_2"] == "the text is empty"
    assert all(long.embed_text not in texts for texts, _ in provider.calls)


@pytest.mark.parametrize("broken", ["short", "dimension", "nan"])
def test_an_answer_that_cannot_be_trusted_is_refused(broken: str) -> None:
    with pytest.raises(DependencyFailedError):
        run(Embedder(Provider(model(), broken=broken)).embed_chunks([chunk(0), chunk(1)]))


def test_a_model_that_promises_unit_vectors_but_does_not_deliver_is_refused() -> None:
    with pytest.raises(DependencyFailedError, match="unit vectors"):
        run(Embedder(Provider(model(), scale=2.0)).embed_chunks([chunk(0)]))


def test_vectors_are_made_unit_length_when_the_model_does_not() -> None:
    result = run(Embedder(Provider(model(normalised=False))).embed_chunks([chunk(0)]))
    assert abs(norm(result.embedded[0].vector) - 1.0) < 1e-9 and result.embedded[0].unit_length
    raw = run(Embedder(Provider(model(normalised=False)), unit_length=False).embed_chunks([chunk(0)]))
    assert not raw.embedded[0].unit_length and norm(raw.embedded[0].vector) != pytest.approx(1.0)


def test_an_unreachable_service_is_reported_as_retryable() -> None:
    with pytest.raises(DependencyUnavailableError):
        run(Embedder(Provider(model(), broken="down")).embed_chunks([chunk(0)]))


def test_a_query_is_embedded_as_a_query_and_must_fit() -> None:
    provider = Provider(model(max_input_tokens=10))
    embedded = run(Embedder(provider).embed_query("what dose?"))
    assert provider.calls[-1][1] is InputKind.QUERY and embedded.model.startswith("test-embed@")
    for bad in ("", "  ", "word " * 100):
        with pytest.raises(InvalidInputError):
            run(Embedder(provider).embed_query(bad))


@pytest.mark.parametrize("revision", ["", "latest", "LATEST"])
def test_a_model_without_an_immutable_revision_is_refused(revision: str) -> None:
    with pytest.raises(InvalidInputError):
        model(revision=revision)


def test_check_vectors_accepts_a_good_answer() -> None:
    check_vectors(model(), ["a"], [[1.0] + [0.0] * 7])


@settings(max_examples=60, deadline=None)
@given(st.integers(0, 40), st.integers(1, 9), st.integers(1, 400))
def test_the_result_does_not_depend_on_how_the_texts_are_grouped(n: int, items: int, tokens: int) -> None:
    chunks = [chunk(i) for i in range(n)]
    whole = run(
        Embedder(Provider(model()), EmbeddingLimits(max_items=1000, max_tokens=10**6)).embed_chunks(chunks)
    )
    split = run(
        Embedder(Provider(model()), EmbeddingLimits(max_items=items, max_tokens=tokens)).embed_chunks(chunks)
    )
    assert whole == split


class PickyProvider(Provider):
    """Refuses any call that contains a text with the word 'poison', like a server whose token count
    for that text is higher than ours."""

    async def embed(self, texts: Sequence[str], kind: InputKind) -> list[list[float]]:
        if any("poison" in t for t in texts):
            self.calls.append((list(texts), kind))
            raise InvalidInputError("a text is longer than the embedding model accepts")
        return await super().embed(texts, kind)


def test_one_text_the_provider_refuses_does_not_lose_the_rest_of_its_batch() -> None:
    provider = PickyProvider(model(max_input_tokens=500))
    chunks = [chunk(n) for n in range(6)]
    chunks[3] = chunk(3, "poison 1 2 3")
    result = asyncio.run(Embedder(provider).embed_chunks(chunks))
    assert [e.item_id for e in result.embedded] == ["ch_0", "ch_1", "ch_2", "ch_4", "ch_5"]
    assert [(s.item_id, s.code) for s in result.skipped] == [("ch_3", "rejected")]


def test_a_provider_that_refuses_every_text_skips_each_one_and_stops() -> None:
    provider = PickyProvider(model(max_input_tokens=500))
    chunks = [chunk(n, f"poison {n}") for n in range(4)]
    result = asyncio.run(Embedder(provider).embed_chunks(chunks))
    assert not result.embedded and len(result.skipped) == 4
    assert len(provider.calls) <= 2 * len(chunks)  # halving, not retrying without end
