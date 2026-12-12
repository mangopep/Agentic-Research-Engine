"""Backfill metrics have the names and labels the alert rules read, and no window or document is a label."""

from typing import Any

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from rag_engine.apps.telemetry import Telemetry


def read(reader: InMemoryMetricReader) -> dict[str, list[tuple[dict[str, Any], Any]]]:
    found: dict[str, list[tuple[dict[str, Any], Any]]] = {}
    data = reader.get_metrics_data()
    assert data is not None
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    found.setdefault(metric.name, []).append(
                        (dict(point.attributes or {}), getattr(point, "value", None))
                    )
    return found


def test_passes_documents_and_run_states_are_reported_with_fixed_labels() -> None:
    reader = InMemoryMetricReader()
    telemetry = Telemetry(None, MeterProvider(metric_readers=[reader]))
    telemetry.backfill_pass(10, 3, 1)
    telemetry.backfill_pass(0, 5, 0)
    telemetry.backfill_runs({"running": 2, "completed": 7, "failed": 1}, stalled=1)
    found = read(reader)
    assert found["rag.backfill.passes"] == [({}, 2)]
    assert {a["result"]: v for a, v in found["rag.backfill.documents"]} == {
        "created": 10,
        "existing": 8,
        "rejected": 1,
    }
    runs = {a["state"]: v for a, v in found["rag.backfill.runs"]}
    assert runs == {"running": 2, "completed": 7, "cancelled": 0, "failed": 1, "stalled": 1}
    labels = {k for series in found.values() for attributes, _ in series for k in attributes}
    assert labels <= {"result", "state"}  # no window, category, collection or document name
