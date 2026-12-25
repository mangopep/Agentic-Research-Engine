"""Embeddings from a local Ollama server.

Ollama is the default provider (ADR 0004) because it runs on the machine that holds the documents.
What this adapter adds to a bare HTTP call:

* the model's identity comes from the server: the digest of the pulled model is the revision, and
  the dimension and context length come from the model's own description, so a model that was
  replaced under the same name is a different revision and its vectors are never mixed in;
* a text longer than the model accepts is refused by the server (`truncate` is off) instead of being
  cut without notice;
* every wait is bounded: a connect timeout, a read timeout, a cap on how many calls run at once, and
  a cap on the size of an answer;
* redirects are never followed, and the address is the operator's setting, not request data;
* failures are named: an unreachable server or a 5xx answer is retryable, an unknown model or a
  malformed answer is not.

Ollama does not publish its tokenizer, so `CharacterTokenizer` estimates tokens from characters and
errs high. It makes over-long texts rare; the server's refusal is the safeguard.
"""

import asyncio
import json
import math
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from rag_engine.engine.core.embedding import EmbeddingModel, InputKind
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    InvalidInputError,
)

MAX_RESPONSE_BYTES = 64 * 1024 * 1024
DEFAULT_CONTEXT_TOKENS = 2048  # used only when the model does not state its own context length


class CharacterTokenizer:
    """Three characters to a token. Real tokenizers average about four for English prose and fewer
    for numbers and symbols, so this counts high, which is the safe side for a limit."""

    def count(self, text: str) -> int:
        return math.ceil(len(text) / 3)


def _base_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise InvalidInputError("the Ollama address must be http(s)://host[:port] without credentials")
    if parts.path not in {"", "/"} or parts.query or parts.fragment:
        raise InvalidInputError("the Ollama address must not contain a path, query or fragment")
    return f"{parts.scheme}://{parts.netloc}"


class OllamaEmbeddings:
    def __init__(
        self,
        model: EmbeddingModel,
        client: httpx.AsyncClient,
        *,
        document_prefix: str = "",
        query_prefix: str = "",
        max_concurrent: int = 2,
        keep_alive: str = "5m",
    ) -> None:
        self.model = model
        self._client = client
        self._document_prefix, self._query_prefix = document_prefix, query_prefix
        self._slots = asyncio.Semaphore(max(1, max_concurrent))
        self._keep_alive = keep_alive

    @classmethod
    async def connect(
        cls,
        base_url: str,
        name: str,
        *,
        document_prefix: str = "",
        query_prefix: str = "",
        connect_timeout: float = 5.0,
        read_timeout: float = 120.0,
        max_concurrent: int = 2,
        client: httpx.AsyncClient | None = None,
    ) -> "OllamaEmbeddings":
        """Asks the server which model `name` is now, and fixes its identity for this provider."""
        http = client or httpx.AsyncClient(
            base_url=_base_url(base_url),
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            follow_redirects=False,
            limits=limits_for(max_concurrent),
        )
        try:
            digest = await cls._digest(http, name)
            info = await cls._post(http, "/api/show", {"model": name})
        except BaseException:
            if client is None:
                await http.aclose()
            raise
        details: dict[str, Any] = info.get("model_info") or {}
        dimension = next((v for k, v in details.items() if k.endswith(".embedding_length")), None)
        context = next(
            (v for k, v in details.items() if k.endswith(".context_length")), DEFAULT_CONTEXT_TOKENS
        )
        if not isinstance(dimension, int) or not isinstance(context, int):
            raise DependencyFailedError(f"the server did not state the dimension of the model {name}")
        fmt = "|".join(p for p in (document_prefix, query_prefix) if p)
        model = EmbeddingModel(
            name=name,
            revision=digest,
            dimension=dimension,
            max_input_tokens=context,
            tokenizer=CharacterTokenizer(),
            normalised=False,  # most models return unit vectors, but the server does not promise it
            text_format=fmt,
        )
        return cls(model, http, document_prefix=document_prefix, query_prefix=query_prefix,
                   max_concurrent=max_concurrent)  # fmt: skip

    async def aclose(self) -> None:
        await self._client.aclose()

    async def embed(self, texts: Sequence[str], kind: InputKind) -> list[list[float]]:
        prefix = self._query_prefix if kind is InputKind.QUERY else self._document_prefix
        body = {
            "model": self.model.name,
            "input": [prefix + t for t in texts],
            "truncate": False,  # a refusal is better than a silent cut
            "keep_alive": self._keep_alive,
        }
        async with self._slots:
            answer = await self._post(self._client, "/api/embed", body)
        vectors = answer.get("embeddings")
        if not isinstance(vectors, list) or not all(isinstance(v, list) for v in vectors):
            raise DependencyFailedError("the server's answer has no list of embeddings")
        return [[float(x) for x in v] for v in vectors]

    @staticmethod
    async def _digest(client: httpx.AsyncClient, name: str) -> str:
        listing = await _request(client, "GET", "/api/tags", None)
        for entry in listing.get("models", []):
            if entry.get("name") in {name, f"{name}:latest"} and isinstance(entry.get("digest"), str):
                return f"sha256:{entry['digest']}"
        raise DependencyFailedError(
            f"the model {name} is not on the server; pull it first (ollama pull {name})"
        )

    @staticmethod
    async def _post(client: httpx.AsyncClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return await _request(client, "POST", path, body)


def limits_for(max_concurrent: int) -> httpx.Limits:
    """No connection is kept for reuse. The server is on this machine, often behind a container's host proxy;
    when it restarts, that proxy can keep the old connection open, and a request written to it is never
    answered until the read timeout. A new connection costs milliseconds against calls that take seconds."""
    return httpx.Limits(max_connections=max(1, max_concurrent) + 1, max_keepalive_connections=0)


async def _request(
    client: httpx.AsyncClient, method: str, path: str, body: dict[str, Any] | None
) -> dict[str, Any]:
    """One call. The answer is read in pieces and refused as soon as it passes the size cap, so a
    misbehaving server cannot make this process hold an unbounded answer."""
    data = bytearray()
    try:
        async with client.stream(method, path, json=body) as response:
            async for piece in response.aiter_bytes():
                data += piece
                if len(data) > MAX_RESPONSE_BYTES:
                    raise DependencyFailedError("the embedding server's answer is larger than allowed")
            status = response.status_code
    except httpx.HTTPError as error:
        raise DependencyUnavailableError(
            f"the embedding server did not answer ({type(error).__name__})"
        ) from error
    return _parse(status, bytes(data))


def _parse(status: int, content: bytes) -> dict[str, Any]:
    if status == 400 and b"context" in content[:2000].lower():
        raise InvalidInputError("a text is longer than the embedding model accepts")
    if status == 404:
        raise DependencyFailedError("the embedding server does not know the model (ollama pull it first)")
    if status >= 500 or status == 429:
        raise DependencyUnavailableError(f"the embedding server answered {status}")
    if status != 200:
        raise DependencyFailedError(f"the embedding server answered {status}")
    try:
        value = json.loads(content)
    except ValueError as error:
        raise DependencyFailedError("the embedding server's answer is not JSON") from error
    if not isinstance(value, dict):
        raise DependencyFailedError("the embedding server's answer is not an object")
    return value
