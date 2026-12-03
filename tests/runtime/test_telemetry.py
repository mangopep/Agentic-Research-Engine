"""What is recorded, and that an unreachable collector changes nothing."""

import asyncio

import httpx
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from rag_engine.apps import telemetry
from rag_engine.apps.api import create_app
from rag_engine.apps.config import Settings


def request(app: object, *paths: str) -> list[int]:
    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return [(await client.get(path)).status_code for path in paths]

    return asyncio.run(run())


def test_records_route_templates_and_never_the_requested_path() -> None:
    spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
    tracers = TracerProvider()
    tracers.add_span_processor(SimpleSpanProcessor(spans))
    instruments = telemetry.Telemetry(tracers, MeterProvider(metric_readers=[reader]))
    app = create_app(Settings(), [], instruments)
    assert request(app, "/version?key=hidden", "/private-name", "/health/live") == [200, 404, 200]
    assert [span.name for span in spans.get_finished_spans()] == ["GET /version", "GET unmatched"]
    data = reader.get_metrics_data()
    assert data is not None
    recorded = data.to_json()
    assert "/health/live" in recorded
    for text in (recorded, *(span.to_json() for span in spans.get_finished_spans())):
        assert "private-name" not in text
        assert "hidden" not in text


def test_an_unreachable_collector_does_not_affect_requests() -> None:
    instruments = telemetry.configure("http://127.0.0.1:1", "test")
    app = create_app(Settings(), [], instruments)
    assert request(app, "/version", "/version") == [200, 200]
    asyncio.run(asyncio.wait_for(instruments.close(), 30))
