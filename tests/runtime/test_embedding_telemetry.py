# ruff: noqa: PT018
"""Chunking and embedding report what they do, and leak nothing they should not.

Read back from real in-memory span and metric readers and from the log capture. The privacy test
puts a recognisable string in the texts and checks that it appears nowhere."""

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from rag_engine.apps.embedding import ObservedChunker, ObservedProvider, outcome_of, record_embedding_result
from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core.chunking import ChunkingConfig
from rag_engine.engine.core.embedding import EmbeddingModel, InputKind
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.extraction import Block, BlockKind, ExtractedDocument, QualityReport, SourceSpan
from rag_engine.engine.services.chunker import ApproximateTokenizer, Chunker
from rag_engine.engine.services.embedder import Embedder

MARKER = "RESTRICTED-PASSAGE-7f3a"
TOKENIZER = ApproximateTokenizer()


def points(reader: InMemoryMetricReader) -> dict[str, list[tuple[dict[str, Any], float]]]:
    found: dict[str, list[tuple[dict[str, Any], float]]] = {}
    data = reader.get_metrics_data()
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    value = getattr(point, "value", None)
                    number: float = getattr(point, "sum", 0) if value is None else value
                    found.setdefault(metric.name, []).append((dict(point.attributes or {}), number))
    return found


def build() -> tuple[Telemetry, InMemoryMetricReader, InMemorySpanExporter]:
    reader, spans = InMemoryMetricReader(), InMemorySpanExporter()
    tracers = TracerProvider()
    tracers.add_span_processor(SimpleSpanProcessor(spans))
    return Telemetry(tracers, MeterProvider(metric_readers=[reader])), reader, spans


class Provider:
    def __init__(self, failure: Exception | None = None) -> None:
        self.model = EmbeddingModel("m", "sha256:1", 4, 40, TOKENIZER, normalised=True)
        self.failure = failure

    async def embed(self, texts: Sequence[str], kind: InputKind) -> list[list[float]]:
        if self.failure:
            raise self.failure
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def doc(*texts: str, kind: BlockKind = BlockKind.PARAGRAPH) -> ExtractedDocument:
    blocks = tuple(Block(kind, t, ("A",), SourceSpan("jats", f"/p[{i}]"), 1.0) for i, t in enumerate(texts))
    return ExtractedDocument("a" * 64, "jats", "1", blocks, QualityReport(1.0, (), False, ()))


def test_a_successful_call_is_counted_timed_and_traced() -> None:
    telemetry, reader, spans = build()
    provider = ObservedProvider(Provider(), telemetry)
    asyncio.run(provider.embed(["one", "two"], InputKind.DOCUMENT))
    found = points(reader)
    assert found["rag.embedding.requests"] == [({"model": "m", "kind": "document", "outcome": "ok"}, 1)]
    assert found["rag.embedding.texts"][0][1] == 2
    assert found["rag.embedding.tokens"][0][1] == TOKENIZER.count("one") + TOKENIZER.count("two")
    (span,) = spans.get_finished_spans()
    assert span.name == "rag.embedding.embed"
    assert span.attributes is not None and span.attributes["rag.embedding.texts"] == 2


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (DependencyUnavailableError("down"), "unavailable"),
        (DependencyFailedError("bad answer"), "failed"),
        (InvalidInputError("too long"), "invalid"),
        (RuntimeError("bug"), "error"),
    ],
)
def test_failures_are_classified_and_raised_unchanged(
    error: Exception, outcome: str, caplog: pytest.LogCaptureFixture
) -> None:
    telemetry, reader, spans = build()
    provider = ObservedProvider(Provider(error), telemetry)
    with caplog.at_level(logging.WARNING), pytest.raises(type(error)) as raised:
        asyncio.run(provider.embed(["x"], InputKind.QUERY))
    assert raised.value is error
    found = points(reader)
    assert found["rag.embedding.requests"] == [({"model": "m", "kind": "query", "outcome": outcome}, 1)]
    assert "rag.embedding.texts" not in found  # nothing was embedded
    (span,) = spans.get_finished_spans()
    assert span.attributes is not None and span.attributes["rag.outcome"] == outcome
    assert any(r.name == "rag_engine.embedding" and r.levelno == logging.WARNING for r in caplog.records)
    assert outcome_of(error) == outcome


def test_skipped_chunks_are_counted_by_reason() -> None:
    telemetry, reader, _ = build()
    chunker = Chunker(TOKENIZER, ChunkingConfig(max_tokens=200, target_tokens=100))
    chunks = chunker.chunk(doc("Short one.", "word " * 100)).chunks
    provider = Provider()
    provider.model = EmbeddingModel("m", "sha256:1", 4, 40, TOKENIZER)
    result = asyncio.run(Embedder(provider).embed_chunks(chunks))
    record_embedding_result(telemetry, provider.model, result)
    skipped = points(reader)["rag.embedding.skipped"]
    assert skipped == [({"model": "m", "reason": "too-long"}, len(result.skipped))] and result.skipped


def test_chunking_reports_counts_flags_and_time() -> None:
    telemetry, reader, spans = build()
    observed = ObservedChunker(
        Chunker(TOKENIZER, ChunkingConfig(max_tokens=30, target_tokens=20, overlap_ratio=0.0)), telemetry
    )
    result = observed.chunk(
        doc("x" * 400, "Fine.")
    )  # one word longer than the limit, so one chunk is flagged oversize
    found = points(reader)
    assert found["rag.chunking.documents"] == [({"outcome": "ok"}, 1)]
    assert found["rag.chunking.chunks"][0][1] == len(result.chunks)
    assert ({"flag": "oversize"}, 1) in found["rag.chunking.flagged"]
    assert [s.name for s in spans.get_finished_spans()] == ["rag.chunking.chunk"]
    assert observed.version == result.chunker_version


def test_a_chunking_failure_is_counted_and_raised() -> None:
    telemetry, reader, _ = build()

    class Broken(Chunker):
        def chunk(self, document: ExtractedDocument) -> Any:
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError):
        ObservedChunker(Broken(TOKENIZER), telemetry).chunk(doc("x"))
    assert points(reader)["rag.chunking.documents"] == [({"outcome": "error"}, 1)]


def test_no_text_or_identifier_reaches_a_log_a_span_or_a_metric(caplog: pytest.LogCaptureFixture) -> None:
    telemetry, reader, spans = build()
    chunker = ObservedChunker(Chunker(TOKENIZER, ChunkingConfig(max_tokens=60, target_tokens=40)), telemetry)
    provider = ObservedProvider(Provider(DependencyUnavailableError(f"upstream said {MARKER}")), telemetry)
    with caplog.at_level(logging.DEBUG):
        chunks = chunker.chunk(doc(f"The dose was {MARKER} mg. " * 5)).chunks
        with pytest.raises(DependencyUnavailableError):
            asyncio.run(provider.embed([c.embed_text for c in chunks], InputKind.DOCUMENT))
    logs = " ".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    assert MARKER not in logs
    assert MARKER not in str(points(reader))
    assert all(c.chunk_id not in str(points(reader)) for c in chunks)
    assert all(MARKER not in s.to_json() for s in spans.get_finished_spans())
