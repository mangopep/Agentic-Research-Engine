"""The Ollama embedding adapter against a local server that speaks its HTTP interface over real sockets.

The server is a test double of Ollama's API, not Ollama: it checks that the adapter sends the right
requests and reacts correctly to each kind of answer. That the real server and a real model behave as
described is checked by the acceptance run on the machine that has them."""

# ruff: noqa: PT018, E501
import asyncio
import functools
import inspect
import json
from collections.abc import Callable
from typing import Any

import pytest

from rag_engine.adapters import ollama
from rag_engine.adapters.ollama import CharacterTokenizer, OllamaEmbeddings
from rag_engine.engine.core.embedding import InputKind, norm
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    InvalidInputError,
)
from rag_engine.engine.services.embedder import Embedder

TAGS = {"models": [{"name": "nomic-embed-text:latest", "digest": "0a109f422b47"}]}
SHOW = {
    "model_info": {
        "general.architecture": "nomic-bert",
        "nomic-bert.embedding_length": 4,
        "nomic-bert.context_length": 100,
    }
}


def unit(*values: float) -> list[float]:
    length = sum(v * v for v in values) ** 0.5
    return [v / length for v in values]


class Fake:
    """Routes by path. A route is (status, body) or a function of the parsed request body."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.routes: dict[tuple[str, str], Any] = {
            ("GET", "/api/tags"): (200, TAGS),
            ("POST", "/api/show"): (200, SHOW),
            ("POST", "/api/embed"): lambda body: (
                200,
                {"embeddings": [unit(1, 2, 3, 4) for _ in body["input"]]},
            ),
        }
        self.delay = 0.0
        self.raw: bytes | None = None
        self.active = self.peak = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        method, path, _ = lines[0].split(" ")
        length = next((int(h.split(":")[1]) for h in lines if h.lower().startswith("content-length")), 0)
        body = json.loads(await reader.readexactly(length)) if length else None
        self.requests.append((method, path, body))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            route = self.routes[(method, path)]
            status, payload = route(body) if callable(route) else route
            data = self.raw if self.raw is not None else json.dumps(payload).encode()
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        finally:
            self.active -= 1
            writer.close()


def served(test: Callable[..., Any]) -> Callable[..., None]:
    """Runs an async test body with a fake Ollama listening on a free local port."""
    signature = inspect.signature(test)
    kept = list(signature.parameters.values())[1:]  # the first parameter is the (fake, url) pair

    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        async def main() -> None:
            fake = Fake()
            srv = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            try:
                await test((fake, f"http://127.0.0.1:{port}"), *args, **kwargs)
            finally:
                srv.close()
                await srv.wait_closed()

        asyncio.run(main())

    wrapper.__signature__ = signature.replace(parameters=kept)  # type: ignore[attr-defined]
    return wrapper


async def connect(url: str, **options: Any) -> OllamaEmbeddings:
    return await OllamaEmbeddings.connect(url, "nomic-embed-text", **options)


@served
async def test_the_model_identity_comes_from_the_server(server: tuple[Fake, str]) -> None:
    _, url = server
    provider = await connect(url)
    try:
        m = provider.model
        assert (m.name, m.dimension, m.max_input_tokens) == ("nomic-embed-text", 4, 100)
        assert m.revision == "sha256:0a109f422b47"  # the digest, never "latest"
        assert m.identity == "nomic-embed-text@sha256:0a109f422b47/4"
    finally:
        await provider.aclose()


@served
async def test_a_replaced_model_under_the_same_name_is_a_different_revision(server: tuple[Fake, str]) -> None:
    fake, url = server
    first = await connect(url)
    fake.routes[("GET", "/api/tags")] = (
        200,
        {"models": [{"name": "nomic-embed-text:latest", "digest": "ffffffffffff"}]},
    )
    second = await connect(url)
    assert first.model.identity != second.model.identity
    await first.aclose()
    await second.aclose()


@served
async def test_embedding_sends_the_right_request_and_returns_the_vectors(server: tuple[Fake, str]) -> None:
    fake, url = server
    provider = await connect(url, document_prefix="search_document: ", query_prefix="search_query: ")
    try:
        vectors = await provider.embed(["a", "b"], InputKind.DOCUMENT)
        await provider.embed(["q"], InputKind.QUERY)
    finally:
        await provider.aclose()
    assert len(vectors) == 2 and all(abs(norm(v) - 1) < 1e-9 for v in vectors)
    docs, query = [b for m, p, b in fake.requests if p == "/api/embed"]
    assert docs["input"] == ["search_document: a", "search_document: b"] and query["input"] == [
        "search_query: q"
    ]
    assert docs["truncate"] is False and docs["model"] == "nomic-embed-text"
    assert provider.model.identity.endswith(
        "+search_document: |search_query: "
    )  # the text format is part of it


@served
async def test_the_embedder_works_end_to_end_with_this_provider(server: tuple[Fake, str]) -> None:
    _, url = server
    provider = await connect(url)
    try:
        result = await Embedder(provider).embed_query("what dose?")
    finally:
        await provider.aclose()
    assert result.model.startswith("nomic-embed-text@sha256:") and abs(norm(result.vector) - 1) < 1e-9


@served
async def test_an_unknown_model_is_a_clear_non_retryable_error(server: tuple[Fake, str]) -> None:
    fake, url = server
    fake.routes[("GET", "/api/tags")] = (200, {"models": []})
    with pytest.raises(DependencyFailedError, match="ollama pull"):
        await connect(url)


@served
async def test_a_text_the_model_refuses_is_an_input_error_not_an_outage(server: tuple[Fake, str]) -> None:
    fake, url = server
    fake.routes[("POST", "/api/embed")] = (400, {"error": "the input length exceeds the context length"})
    provider = await connect(url)
    try:
        with pytest.raises(InvalidInputError):
            await provider.embed(["x"], InputKind.DOCUMENT)
    finally:
        await provider.aclose()


@pytest.mark.parametrize(("status", "error"), [(500, DependencyUnavailableError), (503, DependencyUnavailableError),
                                               (429, DependencyUnavailableError), (401, DependencyFailedError),
                                               (302, DependencyFailedError)])  # fmt: skip
@served
async def test_statuses_are_classified_and_redirects_are_not_followed(
    server: tuple[Fake, str], status: int, error: type[Exception]
) -> None:
    fake, url = server
    provider = await connect(url)
    fake.routes[("POST", "/api/embed")] = (status, {})
    try:
        with pytest.raises(error):
            await provider.embed(["x"], InputKind.DOCUMENT)
    finally:
        await provider.aclose()


@served
async def test_an_answer_that_is_not_what_was_promised_is_refused(server: tuple[Fake, str]) -> None:
    fake, url = server
    provider = await connect(url)
    try:
        for payload in ({"embeddings": "no"}, {"other": 1}, ["list"]):
            fake.routes[("POST", "/api/embed")] = (200, payload)
            with pytest.raises(DependencyFailedError):
                await provider.embed(["x"], InputKind.DOCUMENT)
        fake.raw = b"not json"
        with pytest.raises(DependencyFailedError):
            await provider.embed(["x"], InputKind.DOCUMENT)
    finally:
        await provider.aclose()


@served
async def test_an_oversized_answer_is_refused_while_it_is_read(
    server: tuple[Fake, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake, url = server
    provider = await connect(url)
    monkeypatch.setattr(ollama, "MAX_RESPONSE_BYTES", 1000)
    fake.routes[("POST", "/api/embed")] = (200, {"embeddings": [[0.1] * 4] * 500})
    try:
        with pytest.raises(DependencyFailedError, match="larger than allowed"):
            await provider.embed(["x"], InputKind.DOCUMENT)
    finally:
        await provider.aclose()


@served
async def test_a_server_that_is_down_or_slow_is_reported_as_retryable(server: tuple[Fake, str]) -> None:
    fake, url = server
    slow = await connect(url, read_timeout=0.2)
    fake.delay = 1.0
    try:
        with pytest.raises(DependencyUnavailableError):
            await slow.embed(["x"], InputKind.DOCUMENT)
    finally:
        await slow.aclose()
    with pytest.raises(DependencyUnavailableError):
        await OllamaEmbeddings.connect("http://127.0.0.1:1", "nomic-embed-text", connect_timeout=0.5)


@served
async def test_at_most_the_configured_number_of_calls_run_at_once(server: tuple[Fake, str]) -> None:
    fake, url = server
    provider = await connect(url, max_concurrent=2)
    fake.delay = 0.05
    try:
        await asyncio.gather(*(provider.embed([str(i)], InputKind.DOCUMENT) for i in range(8)))
    finally:
        await provider.aclose()
    assert fake.peak <= 2


@pytest.mark.parametrize(
    "address",
    ["ftp://host", "http://user:pw@host", "http://host/api", "http://host?x=1", "host:11434", "http://", ""],
)
def test_the_server_address_must_be_a_plain_http_origin(address: str) -> None:
    with pytest.raises(InvalidInputError):
        asyncio.run(OllamaEmbeddings.connect(address, "m"))


def test_the_character_tokenizer_counts_high() -> None:
    assert CharacterTokenizer().count("") == 0
    assert CharacterTokenizer().count("abc") == 1 and CharacterTokenizer().count("abcd") == 2
