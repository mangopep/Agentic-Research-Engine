"""The quota command's parsing. Real-database tests are in tests/integration/test_quota.py."""

import pytest

from rag_engine.apps.quota import parse_bytes
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.storage import StorageUsage


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", 1),
        ("500", 500),
        ("10KiB", 10240),
        ("2 MiB", 2 * 1024**2),
        ("5gib", 5 * 1024**3),
        ("1TiB", 1024**4),
        ("none", None),
        ("NONE", None),
    ],
)
def test_sizes_are_parsed(text: str, expected: int | None) -> None:
    assert parse_bytes(text) == expected


@pytest.mark.parametrize("text", ["", "0", "-5", "1.5GiB", "ten", "5GB", "5 kb", "1e9", "0MiB"])
def test_anything_else_is_refused(text: str) -> None:
    with pytest.raises(InvalidInputError):
        parse_bytes(text)


def test_usage_reports_what_remains_and_the_ratio() -> None:
    assert StorageUsage(25, 100).remaining == 75
    assert StorageUsage(25, 100).ratio == 0.25
    assert StorageUsage(120, 100).remaining == 0  # over the limit after the limit was lowered
    assert StorageUsage(5, None).remaining is None
    assert StorageUsage(5, None).ratio is None


def test_quota_metrics_have_the_names_and_labels_the_alert_rules_read() -> None:
    from typing import Any

    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from rag_engine.apps.telemetry import Telemetry

    reader = InMemoryMetricReader()
    telemetry = Telemetry(None, MeterProvider(metric_readers=[reader]))
    telemetry.storage_quota([StorageUsage(95, 100), StorageUsage(10, 100), StorageUsage(5, None)])
    telemetry.quota_refused()
    telemetry.quota_refused()
    found: dict[str, list[tuple[dict[str, Any], Any]]] = {}
    data = reader.get_metrics_data()
    assert data is not None
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    value = getattr(point, "value", None)
                    found.setdefault(metric.name, []).append((dict(point.attributes or {}), value))
    gauges = {a["measure"]: v for a, v in found["rag.storage.quota"]}
    assert gauges == {
        "collections": 2,
        "ratio_max": 0.95,
        "collections_over_90_percent": 1,
    }  # no limit, not counted
    assert found["rag.storage.quota.refused"] == [({}, 2)]
