"""The Langfuse exporter against a scripted server: what is sent, and what is never sent."""

import asyncio
import json
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest

from rag_engine.adapters.langfuse import LangfuseExporter
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.llm_calls import LlmCall

CALL = LlmCall(
    UUID(int=7), "trace-1", "answer", "qwen2.5:7b-instruct@sha256:abc", "answer", 1, "a" * 64,
    datetime(2026, 12, 19, 10, 0, tzinfo=UTC), 2.0, 900, 120, "stop", "ok", "", {"passages": 6},
)  # fmt: skip


def exporter(handler: httpx.MockTransport) -> LangfuseExporter:
    client = httpx.AsyncClient(transport=handler, base_url="http://langfuse:3000", auth=("pk", "sk"))
    return LangfuseExporter("http://langfuse:3000", "pk", "sk", client=client)


def test_a_call_is_sent_as_a_trace_and_a_generation_with_counts_and_no_text() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(207, json={"successes": [{}], "errors": []})

    asyncio.run(exporter(httpx.MockTransport(handler)).record(CALL))
    request = seen[0]
    assert request.url.path == "/api/public/ingestion"
    assert request.headers["authorization"].startswith("Basic ")
    batch = json.loads(request.content)["batch"]
    assert [e["type"] for e in batch] == ["trace-create", "generation-create"]
    generation = batch[1]["body"]
    assert (generation["traceId"], generation["model"]) == ("trace-1", CALL.model)
    assert generation["usage"] == {"input": 900, "output": 120, "unit": "TOKENS"}
    assert generation["metadata"]["prompt_sha256"] == "a" * 64
    assert generation["endTime"].startswith("2026-12-19T10:00:02")
    assert "input" not in generation
    assert "output" not in generation  # no prompt text and no answer text leave this process


def test_failures_say_whether_to_try_again() -> None:
    for status, expected in (
        (503, DependencyUnavailableError),
        (429, DependencyUnavailableError),
        (401, DependencyFailedError),
    ):
        with pytest.raises(expected):
            asyncio.run(exporter(httpx.MockTransport(lambda r, s=status: httpx.Response(s))).record(CALL))

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(DependencyUnavailableError):
        asyncio.run(exporter(httpx.MockTransport(down)).record(CALL))
    with pytest.raises(DependencyFailedError, match="rejected"):
        asyncio.run(
            exporter(
                httpx.MockTransport(lambda r: httpx.Response(207, json={"errors": [{"id": "x"}]}))
            ).record(CALL)
        )


def test_the_address_and_keys_are_checked() -> None:
    for bad in ("ftp://x", "http://user:pw@x", "x"):
        with pytest.raises(InvalidInputError):
            LangfuseExporter(bad, "pk", "sk")
    with pytest.raises(InvalidInputError):
        LangfuseExporter("http://langfuse:3000", "", "sk")
