"""A chat model on a local Ollama server: one answer, or an answer as it is written.

Same rules as the embedding adapter (ADR 0004): the address is the operator's, redirects are never followed,
every wait is bounded, and a failure says whether trying again can help (an unreachable server or a 5xx answer
can; an unknown model or a malformed answer cannot). Specific to chat:

* the model is named by its digest too (`identity`), so an answer can be tied to the exact weights that wrote
  it, and a model replaced under the same name is a different model;
* decoding is deterministic by default (temperature 0 and a fixed seed), which is what evaluation needs;
* a number of tokens to write is always set, so no answer can run on without limit;
* the server runs one model at a time on this machine, so calls are queued (`max_concurrent`, default 1).
"""

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from rag_engine.adapters.ollama import _base_url, _request
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    InvalidInputError,
)

MAX_TOKENS_LIMIT = 4096
STREAM_LINE_LIMIT = 1024 * 1024


@dataclass(frozen=True)
class ChatMessage:
    role: str  # system, user or assistant
    content: str


@dataclass(frozen=True)
class Completion:
    text: str
    model: str  # identity: name and digest
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0
    finish_reason: str = ""  # stop, or length when the token limit cut the answer
    token_logprobs: tuple[dict[str, float], ...] = field(
        default=()
    )  # per token: candidate -> log probability


class OllamaChat:
    def __init__(
        self,
        base_url: str,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 300.0,
        max_concurrent: int = 1,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._slots = asyncio.Semaphore(max(1, max_concurrent))
        self._client = client or httpx.AsyncClient(
            base_url=_base_url(base_url),
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=max(1, max_concurrent) + 1),
        )
        self._identities: dict[str, str] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def identity(self, model: str) -> str:
        """`name@sha256:digest` of the model as the server has it now. Fails if it is not pulled."""
        if model not in self._identities:
            listing = await _request(self._client, "GET", "/api/tags", None)
            for entry in listing.get("models", []):
                if entry.get("name") in {model, f"{model}:latest"} and isinstance(entry.get("digest"), str):
                    self._identities[model] = f"{model}@sha256:{entry['digest']}"
                    break
            else:
                raise DependencyFailedError(
                    f"the model {model} is not on the server; pull it first (ollama pull {model})"
                )
        return self._identities[model]

    def _body(
        self,
        model: str,
        messages: Sequence[ChatMessage],
        *,
        temperature: float,
        max_tokens: int,
        seed: int,
        stream: bool,
        top_logprobs: int = 0,
        schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not messages or any(not m.content.strip() for m in messages):
            raise InvalidInputError("a chat needs messages with content")
        if not 1 <= max_tokens <= MAX_TOKENS_LIMIT:
            raise InvalidInputError(f"max_tokens must be between 1 and {MAX_TOKENS_LIMIT}")
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": stream,
            "options": {"temperature": temperature, "num_predict": max_tokens, "seed": seed},
            "keep_alive": "30m",
        }
        if top_logprobs:
            body["logprobs"] = True
            body["top_logprobs"] = top_logprobs
        if schema is not None:
            body["format"] = schema
        return body

    async def complete(
        self,
        model: str,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.0,
        max_tokens: int = 512,
        seed: int = 0,
        top_logprobs: int = 0,
        schema: dict[str, Any] | None = None,
    ) -> Completion:
        body = self._body(
            model, messages, temperature=temperature, max_tokens=max_tokens, seed=seed, stream=False,
            top_logprobs=top_logprobs, schema=schema,
        )  # fmt: skip
        async with self._slots:
            answer = await _request(self._client, "POST", "/api/chat", body)
        return await self._completion(model, answer)

    async def stream(
        self,
        model: str,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.0,
        max_tokens: int = 512,
        seed: int = 0,
    ) -> AsyncIterator[str | Completion]:
        """The text in pieces as it is written, then the whole as a `Completion`. Closing the iterator
        early closes the connection, which stops the server writing."""
        body = self._body(
            model, messages, temperature=temperature, max_tokens=max_tokens, seed=seed, stream=True
        )
        text: list[str] = []
        final: dict[str, Any] = {}
        async with self._slots:
            try:
                async with self._client.stream("POST", "/api/chat", json=body) as response:
                    if response.status_code != 200:
                        await response.aread()
                        _raise_for(response.status_code)
                    async for line in response.aiter_lines():
                        if len(line) > STREAM_LINE_LIMIT:
                            raise DependencyFailedError("the model server sent an oversized line")
                        if not line.strip():
                            continue
                        piece = _loads(line)
                        delta = piece.get("message", {}).get("content", "")
                        if delta:
                            text.append(delta)
                            yield delta
                        if piece.get("done"):
                            final = piece
            except httpx.HTTPError as error:
                raise DependencyUnavailableError(
                    f"the model server did not answer ({type(error).__name__})"
                ) from error
        if not final:
            raise DependencyUnavailableError("the model server ended the answer early")
        completion = await self._completion(model, final, "".join(text))
        yield completion

    async def _completion(self, model: str, answer: dict[str, Any], text: str | None = None) -> Completion:
        message = answer.get("message", {})
        written = text if text is not None else message.get("content", "")
        if not isinstance(written, str):
            raise DependencyFailedError("the model server's answer has no text")
        logprobs = tuple(
            {str(c.get("token", "")): float(c.get("logprob", 0.0)) for c in entry.get("top_logprobs", [])}
            for entry in answer.get("logprobs", []) or []
        )
        return Completion(
            text=written,
            model=await self.identity(model),
            prompt_tokens=int(answer.get("prompt_eval_count", 0)),
            completion_tokens=int(answer.get("eval_count", 0)),
            seconds=round(float(answer.get("total_duration", 0)) / 1e9, 3),
            finish_reason="length" if answer.get("done_reason") == "length" else "stop",
            token_logprobs=logprobs,
        )


def _loads(line: str) -> dict[str, Any]:
    try:
        value = json.loads(line)
    except ValueError as error:
        raise DependencyFailedError("the model server's answer is not JSON") from error
    if not isinstance(value, dict):
        raise DependencyFailedError("the model server's answer is not an object")
    return value


def _raise_for(status: int) -> None:
    if status in {429, 502, 503, 504} or status >= 500:
        raise DependencyUnavailableError(f"the model server answered {status}")
    raise DependencyFailedError(f"the model server answered {status}")
