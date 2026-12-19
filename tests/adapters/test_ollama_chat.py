"""The chat adapter against a scripted server, and the reranker that is built on it."""

import asyncio
import functools
import json
import math
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import UUID

import httpx
import pytest

from rag_engine.adapters.ollama.chat import OllamaChat
from rag_engine.adapters.ollama.rerank import OllamaReranker
from rag_engine.engine.core.chat import ChatMessage, Completion
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.retrieval import Passage, Retrieved


def sync(test: Callable[[], Coroutine[Any, Any, None]]) -> Callable[[], None]:
    @functools.wraps(test)
    def run() -> None:
        asyncio.run(test())

    return run


def chat(handler: Callable[[httpx.Request], httpx.Response]) -> OllamaChat:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://ollama:11434")
    return OllamaChat("http://ollama:11434", client=client)


TAGS = {"models": [{"name": "qwen2.5:7b-instruct", "digest": "abc123"}]}
MESSAGES = [ChatMessage("system", "Be brief."), ChatMessage("user", "Hello")]


def answer(text: str = "Hi", **extra: Any) -> dict[str, Any]:
    return {
        "message": {"role": "assistant", "content": text}, "done": True, "done_reason": "stop",
        "prompt_eval_count": 12, "eval_count": 3, "total_duration": 2_500_000_000, **extra,
    }  # fmt: skip


@sync
async def test_a_completion_has_its_text_its_token_counts_and_the_models_digest() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=answer("Hi there"))

    done = await chat(handler).complete("qwen2.5:7b-instruct", MESSAGES, max_tokens=64)
    assert (done.text, done.model, done.prompt_tokens, done.completion_tokens) == (
        "Hi there", "qwen2.5:7b-instruct@sha256:abc123", 12, 3,
    )  # fmt: skip
    assert (done.seconds, done.finish_reason) == (2.5, "stop")
    body = seen[0]
    assert body["stream"] is False
    # deterministic, bounded, and with a context window that is set
    assert body["options"] == {"temperature": 0.0, "num_predict": 64, "seed": 0, "num_ctx": 6144}


@sync
async def test_an_answer_cut_by_the_token_limit_says_so() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        return httpx.Response(200, json={**answer("Half an ans"), "done_reason": "length"})

    done = await chat(handler).complete("qwen2.5:7b-instruct", MESSAGES, max_tokens=4)
    assert done.finish_reason == "length"


@sync
async def test_a_streamed_answer_arrives_in_pieces_and_ends_with_the_whole() -> None:
    lines = [
        {"message": {"content": "Hel"}, "done": False},
        {"message": {"content": "lo"}, "done": False},
        {**answer(""), "message": {"content": ""}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())

    pieces = [p async for p in chat(handler).stream("qwen2.5:7b-instruct", MESSAGES)]
    assert pieces[:2] == ["Hel", "lo"]
    final = pieces[-1]
    assert isinstance(final, Completion)
    assert (final.text, final.completion_tokens) == ("Hello", 3)


@sync
async def test_a_stream_that_ends_before_done_is_a_retryable_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=json.dumps({"message": {"content": "Hel"}, "done": False}).encode()
        )

    with pytest.raises(DependencyUnavailableError, match="early"):
        _ = [p async for p in chat(handler).stream("qwen2.5:7b-instruct", MESSAGES)]


@sync
async def test_failures_say_whether_trying_again_can_help_and_bad_requests_are_refused_before_sending() -> (
    None
):
    server = chat(lambda r: httpx.Response(503))
    with pytest.raises(DependencyUnavailableError):
        await server.complete("m", MESSAGES)
    with pytest.raises(DependencyFailedError, match="pull it first"):
        await chat(lambda r: httpx.Response(200, json={"models": []})).complete("missing", MESSAGES)
    calls: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=answer())

    quiet = chat(record)
    for bad in ([], [ChatMessage("user", "  ")]):
        with pytest.raises(InvalidInputError):
            await quiet.complete("m", bad)
    with pytest.raises(InvalidInputError):
        await quiet.complete("m", MESSAGES, max_tokens=0)
    with pytest.raises(InvalidInputError):
        await quiet.complete("m", MESSAGES, max_tokens=100_000)
    assert calls == []


def passage(chunk_id: str) -> Retrieved:
    p = Passage(
        chunk_id,
        UUID(int=1),
        UUID(int=2),
        UUID(int=3),
        "pmc",
        "PMC1",
        "A paper",
        f"text {chunk_id}",
        ("Methods",),
        1,
        1,
        True,
        False,
    )
    return Retrieved(p, 0.1)


def logprob_answer(yes: float, no: float) -> dict[str, Any]:
    entry = {"token": "Yes", "logprob": math.log(yes), "top_logprobs": [
        {"token": "Yes", "logprob": math.log(yes)}, {"token": " no", "logprob": math.log(no)},
    ]}  # fmt: skip
    return answer("Yes", logprobs=[entry])


@sync
async def test_the_reranker_orders_passages_by_the_probability_of_yes_and_never_by_the_text_written() -> None:
    probabilities = {"a": (0.2, 0.8), "b": (0.9, 0.1), "c": (0.5, 0.5)}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        user = json.loads(request.content)["messages"][1]["content"]
        chunk = next(c for c in probabilities if f"text {c}" in user)
        body = json.loads(request.content)
        assert body["options"]["num_predict"] == 1
        assert body["logprobs"] is True
        return httpx.Response(200, json=logprob_answer(*probabilities[chunk]))

    ranker = OllamaReranker(chat(handler), "qwen2.5:7b-instruct")
    ordered = await ranker.rerank("what?", [passage("a"), passage("b"), passage("c")], top_k=2)
    assert [h.passage.chunk_id for h in ordered] == ["b", "c"]
    assert ordered[0].score == pytest.approx(0.9)


@sync
async def test_a_server_without_log_probabilities_or_an_answer_that_is_neither_yes_nor_no_cannot_rerank() -> (
    None
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        return httpx.Response(200, json=answer("Yes"))

    with pytest.raises(DependencyFailedError, match="log probabilities"):
        await OllamaReranker(chat(handler), "qwen2.5:7b-instruct").rerank("q", [passage("a")], 1)

    def maybe(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        return httpx.Response(
            200,
            json=answer(
                "Maybe",
                logprobs=[
                    {"token": "Maybe", "logprob": -0.1, "top_logprobs": [{"token": "Maybe", "logprob": -0.1}]}
                ],
            ),
        )

    with pytest.raises(DependencyFailedError, match="neither Yes nor No"):
        await OllamaReranker(chat(maybe), "qwen2.5:7b-instruct").rerank("q", [passage("a")], 1)


@sync
async def test_a_prompt_that_fills_the_window_is_an_error_and_not_a_quietly_cut_prompt() -> None:
    """Found by the evaluation: the server's default window was 4,096 tokens, a longer prompt was cut at its
    start, and the model answered from what was left. The server reports the window's size as the count."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=TAGS)
        return httpx.Response(200, json={**answer("From what was left"), "prompt_eval_count": 6144})

    with pytest.raises(DependencyFailedError, match="context window"):
        await chat(handler).complete("qwen2.5:7b-instruct", MESSAGES, max_tokens=64)
    with pytest.raises(InvalidInputError):
        OllamaChat("http://ollama:11434", num_ctx=100)
