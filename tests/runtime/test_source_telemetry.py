"""The adapter really reports: names, labels and values are read back from a metric reader."""

import asyncio
from typing import Any

import httpx
from arxiv_support import PDF, FakeArxiv, Paper, day
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from rag_engine.adapters.arxiv.client import ArxivClient, ClientConfig, RateLimiter
from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.apps.source_telemetry import SourceObserver
from rag_engine.apps.telemetry import Telemetry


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


def build(fake: FakeArxiv) -> tuple[ArxivSource, InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    observer = SourceObserver("arxiv", Telemetry(None, MeterProvider(metric_readers=[reader])))
    client = ArxivClient(
        ClientConfig(
            min_interval_seconds=0, backoff_base_seconds=0.001, backoff_cap_seconds=0.002, attempts=3
        ),
        transport=httpx.MockTransport(fake.handler),
        limiter=RateLimiter(0),
        observer=observer,
    )
    return ArxivSource(ArxivConfig(categories=("cs.AI",), page_size=3), client), reader


def test_discovery_and_requests_are_measured() -> None:
    fake = FakeArxiv([Paper(f"2412.{i:05d}", published=day(i)) for i in range(7)])
    source, reader = build(fake)

    async def go() -> None:
        async for _ in source.discover_since(None):
            pass

    asyncio.run(go())
    metrics = points(reader)
    assert sum(v for a, v in metrics["rag.source.requests"] if a["status_class"] == "2xx") == 3
    assert metrics["rag.source.discovery.duration"][0][0] == {"source": "arxiv", "outcome": "ok"}
    documents = {a["result"]: v for a, v in metrics["rag.source.documents"]}
    assert documents == {"yielded": 7}


def test_retries_rate_limits_and_failures_are_counted() -> None:
    answers = iter([429, 503, 200])

    def intercept(n: int, request: httpx.Request) -> httpx.Response | None:
        status = next(answers, 200)
        return httpx.Response(status, headers={"retry-after": "0"}) if status != 200 else None

    fake = FakeArxiv([Paper("2412.00001")], intercept=intercept)
    source, reader = build(fake)

    async def go() -> None:
        async for _ in source.discover_since(None):
            pass

    asyncio.run(go())
    metrics = points(reader)
    assert sum(v for _, v in metrics["rag.source.rate_limited"]) >= 1
    assert {a["reason"] for a, _ in metrics["rag.source.retries"]} >= {"rate-limited"}
    classes = {a["status_class"] for a, _ in metrics["rag.source.requests"]}
    assert {"2xx", "4xx"} <= classes


def test_downloads_are_measured_by_outcome_and_bytes() -> None:
    fake = FakeArxiv([Paper("2412.00001")])
    source, reader = build(fake)

    async def go() -> None:
        async with await source.open("2412.00001", "v1") as stream:
            _ = [piece async for piece in stream]

    asyncio.run(go())
    metrics = points(reader)
    assert metrics["rag.source.downloaded"] == [({"source": "arxiv"}, len(PDF))]
    assert metrics["rag.source.download.duration"][0][0] == {"source": "arxiv", "outcome": "ok"}


def test_no_label_can_carry_an_identifier_a_url_or_a_query() -> None:
    fake = FakeArxiv([Paper("2412.00001")])
    source, reader = build(fake)

    async def go() -> None:
        async for _ in source.discover_since(None):
            pass
        async with await source.open("2412.00001", "v1") as stream:
            _ = [piece async for piece in stream]

    asyncio.run(go())
    for series in points(reader).values():
        for attributes, _ in series:
            for value in attributes.values():
                assert "2412" not in str(value)
                assert "arxiv.org" not in str(value)
                assert len(str(value)) < 20


def test_a_cancelled_discovery_is_recorded_as_cancelled() -> None:
    fake = FakeArxiv([Paper(f"2412.{i:05d}", published=day(i)) for i in range(7)])
    source, reader = build(fake)

    async def go() -> None:
        iterator = aiter(source.discover_since(None))
        await anext(iterator)
        await iterator.aclose()  # type: ignore[attr-defined]

    asyncio.run(go())
    assert points(reader)["rag.source.discovery.duration"][0][0]["outcome"] == "cancelled"
