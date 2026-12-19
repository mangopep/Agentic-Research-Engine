"""Metrics and traces over OTLP. Off unless an endpoint is configured.

Export happens in the background: an unreachable collector loses telemetry and nothing else.
Only low-cardinality values are recorded, never paths as sent, query strings, bodies or messages.
"""

import asyncio
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from rag_engine.adapters.postgres.backup_runs import STATES, BackupSnapshot
from rag_engine.adapters.postgres.operations import OperationsSnapshot
from rag_engine.apps import runtime
from rag_engine.engine.core.context import current_context
from rag_engine.engine.core.documents import ReconciliationRun
from rag_engine.engine.core.errors import DependencyUnavailableError
from rag_engine.engine.core.storage import Capacity, StorageUsage

EXPORT_TIMEOUT_SECONDS = 5
EXPORT_INTERVAL_MILLISECONDS = 5000
_BUCKETS = (0.005, 0.025, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60)


class Telemetry:
    def __init__(self, tracers: TracerProvider | None = None, meters: MeterProvider | None = None) -> None:
        self._providers = (tracers, meters)
        self._tracer = (tracers or trace.NoOpTracerProvider()).get_tracer("rag_engine")
        meter = (meters or metrics.NoOpMeterProvider()).get_meter("rag_engine")
        self._duration = meter.create_histogram(
            "rag.http.server.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._up = meter.create_gauge("rag.dependency.up")
        self._storage = meter.create_histogram(
            "rag.storage.operation.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._stored = meter.create_counter("rag.storage.transferred", unit="By")
        self._reconciled = meter.create_gauge("rag.storage.reconcile.last")
        self._reconcile_age = meter.create_gauge("rag.storage.reconcile.age", unit="s")
        self._retries = meter.create_counter("rag.storage.retries")
        self._capacity = meter.create_gauge("rag.storage.capacity")
        self._quota = meter.create_gauge("rag.storage.quota")
        self._quota_refused = meter.create_counter("rag.storage.quota.refused")
        self._retrieval_seconds = meter.create_histogram(
            "rag.retrieval.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._rerank_total = meter.create_counter("rag.rerank.total")
        self._answer_total = meter.create_counter("rag.answer.total")
        self._answer_seconds = meter.create_histogram(
            "rag.answer.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._answer_repairs = meter.create_counter("rag.answer.repairs")
        self._answer_violations = meter.create_counter("rag.answer.violations")
        self._model_calls = meter.create_counter("rag.model.calls")
        self._model_seconds = meter.create_histogram(
            "rag.model.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._model_tokens = meter.create_counter("rag.model.tokens")
        self._first_claim = meter.create_histogram(
            "rag.answer.first_claim", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._cancelled = meter.create_counter("rag.answer.cancelled")
        self._feedback = meter.create_counter("rag.feedback")
        self._source_requests = meter.create_counter("rag.source.requests")
        self._source_request_seconds = meter.create_histogram(
            "rag.source.request.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._source_retries = meter.create_counter("rag.source.retries")
        self._source_limited = meter.create_counter("rag.source.rate_limited")
        self._source_documents = meter.create_counter("rag.source.documents")
        self._source_discovery = meter.create_histogram(
            "rag.source.discovery.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._source_bytes = meter.create_counter("rag.source.downloaded", unit="By")
        self._source_download = meter.create_histogram(
            "rag.source.download.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._source_checkpoint_age = meter.create_gauge("rag.source.checkpoint.age", unit="s")
        self._embed_calls = meter.create_counter("rag.embedding.requests")
        self._embed_seconds = meter.create_histogram(
            "rag.embedding.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._embed_texts = meter.create_counter("rag.embedding.texts")
        self._embed_tokens = meter.create_counter("rag.embedding.tokens")  # as the model's tokenizer counts
        self._embed_skipped = meter.create_counter("rag.embedding.skipped")
        self._process_jobs = meter.create_counter("rag.processing.jobs")
        self._process_seconds = meter.create_histogram(
            "rag.processing.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._chunk_documents = meter.create_counter("rag.chunking.documents")
        self._chunk_seconds = meter.create_histogram(
            "rag.chunking.duration", unit="s", explicit_bucket_boundaries_advisory=_BUCKETS
        )
        self._chunk_chunks = meter.create_counter("rag.chunking.chunks")
        self._chunk_flagged = meter.create_counter("rag.chunking.flagged")
        self._chunk_skipped_blocks = meter.create_counter("rag.chunking.skipped_blocks")
        self._backfill_passes = meter.create_counter("rag.backfill.passes")
        self._backfill_documents = meter.create_counter("rag.backfill.documents")
        self._backfill_runs = meter.create_gauge("rag.backfill.runs")
        # Scheduled work, read from the database by the worker so they hold between runs.
        self._open_failures = meter.create_gauge("rag.operations.task_failures.open")
        self._oldest_failure = meter.create_gauge("rag.operations.task_failures.oldest_age", unit="s")
        self._jobs = meter.create_gauge("rag.operations.jobs")
        self._oldest_queued = meter.create_gauge("rag.operations.jobs.oldest_queued_age", unit="s")
        self._rights_backlog = meter.create_gauge("rag.operations.rights.pending_actions")
        # Backups and restore drills, read from their ledger in the database, so they hold between runs.
        self._backup_success = meter.create_gauge("rag.backup.last_success.timestamp", unit="s")
        self._backup_state = meter.create_gauge("rag.backup.last_run")
        self._backup_duration = meter.create_gauge("rag.backup.last_duration", unit="s")
        self._backup_size = meter.create_gauge("rag.backup.last_size", unit="By")
        self._backup_dump_size = meter.create_gauge("rag.backup.last_dump_size", unit="By")
        self._backup_objects = meter.create_gauge("rag.backup.last_objects")
        self._backup_verified = meter.create_gauge("rag.backup.last_verified")
        self._backup_stalled = meter.create_gauge("rag.backup.running_heartbeat_age", unit="s")

    def start_span(self, name: str) -> trace.Span:
        """A span the caller ends. It is not made current."""
        span = self._tracer.start_span(name, record_exception=False, set_status_on_exception=False)
        if context := current_context():
            span.set_attribute("rag.request_id", context.request_id)
            span.set_attribute("rag.correlation_id", context.correlation_id)
        return span

    @contextmanager
    def span(self, name: str, **attributes: str | int | float | bool) -> Iterator[trace.Span]:
        # Exception messages are not recorded: they can carry data the logs would redact. Attributes are ids
        # and counts only; the caller never passes text from a question, a passage or an answer.
        with trace.use_span(
            self.start_span(name), end_on_exit=True, record_exception=False, set_status_on_exception=False
        ) as span:
            for key, value in attributes.items():
                span.set_attribute(f"rag.{key}", value)
            yield span

    # ---- the retrieval and answering path (the `Observer` port of engine/core/observe.py)

    def retrieved(
        self, mode: str, rerank: str, outcome: str, seconds: Mapping[str, float], hits: int
    ) -> None:
        for stage, value in seconds.items():
            if stage in {"candidates", "check", "rerank", "embed"}:
                self._retrieval_seconds.record(value, {"stage": stage, "mode": mode, "rerank": rerank})
        if rerank != "off":
            self._rerank_total.add(1, {"profile": rerank, "outcome": outcome})

    def model_call(
        self,
        purpose: str,
        model: str,
        outcome: str,
        seconds: float,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        name = model.split("@", 1)[0][:60]  # the name, not the digest: a bounded set
        self._model_calls.add(1, {"purpose": purpose, "model": name, "outcome": outcome})
        self._model_seconds.record(seconds, {"purpose": purpose, "model": name})
        self._model_tokens.add(prompt_tokens, {"purpose": purpose, "model": name, "direction": "prompt"})
        self._model_tokens.add(
            completion_tokens, {"purpose": purpose, "model": name, "direction": "completion"}
        )

    def answered(
        self, kind: str, status: str, attempts: int, seconds: float, violations: Sequence[str]
    ) -> None:
        self._answer_total.add(1, {"kind": kind, "status": status})
        self._answer_seconds.record(seconds, {"kind": kind})
        if attempts > 1:
            self._answer_repairs.add(attempts - 1, {"kind": kind})

    def rules_failed(self, kinds: Sequence[str]) -> None:
        for kind in kinds:
            self._answer_violations.add(1, {"kind": kind})

    def first_claim(self, seconds: float) -> None:
        self._first_claim.record(seconds)

    def answer_cancelled(self) -> None:
        self._cancelled.add(1)

    def feedback_given(self, rating: str) -> None:
        self._feedback.add(1, {"rating": rating})

    def request_finished(self, method: str, route: str, status: int, seconds: float) -> None:
        self._duration.record(
            seconds, {"http.request.method": method, "http.route": route, "http.response.status_code": status}
        )

    def storage_finished(self, operation: str, outcome: str, seconds: float) -> None:
        self._storage.record(seconds, {"operation": operation, "outcome": outcome})

    def stored_bytes(self, direction: str, size: int) -> None:
        self._stored.add(size, {"direction": direction})

    def storage_retried(self) -> None:
        self._retries.add(1)

    def storage_capacity(self, capacity: Capacity) -> None:
        """The store's volumes in use and allowed, and the share in use. Gauges: the latest reading."""
        self._capacity.set(capacity.volumes, {"measure": "volumes_used"})
        self._capacity.set(capacity.max_volumes, {"measure": "volumes_limit"})
        self._capacity.set(capacity.ratio, {"measure": "ratio"})

    def storage_quota(self, usages: Sequence[StorageUsage]) -> None:
        """Across the collections that have a quota: how many, the fullest, and how many are nearly full.
        No collection name is used as a label, so the number of series does not grow with collections."""
        ratios = [u.ratio for u in usages if u.ratio is not None]
        self._quota.set(len(ratios), {"measure": "collections"})
        self._quota.set(max(ratios, default=0.0), {"measure": "ratio_max"})
        self._quota.set(sum(1 for r in ratios if r >= 0.9), {"measure": "collections_over_90_percent"})

    def quota_refused(self) -> None:
        """A save was refused because the collection reached its quota."""
        self._quota_refused.add(1)

    def reconciliation(self, run: ReconciliationRun, age_seconds: float) -> None:
        """The latest recorded pass. Gauges, so they hold until a newer pass replaces them."""
        for name, value in (
            ("removed", run.removed),
            ("missing", run.missing),
            ("discarded", run.discarded),
            ("skipped", run.skipped),
            ("failed", run.failed),
        ):
            self._reconciled.set(value, {"result": name})
        self._reconcile_age.set(age_seconds)

    def operations(self, snapshot: OperationsSnapshot) -> None:
        """Failed tasks, job states, backlogs and how stale each source's checkpoint is."""
        self._open_failures.set(snapshot.open_failures)
        self._oldest_failure.set(snapshot.oldest_open_failure_seconds)
        for state in ("queued", "running", "succeeded", "dead"):  # every state, so a drained one reads 0
            self._jobs.set(snapshot.jobs.get(state, 0), {"state": state})
        self._oldest_queued.set(snapshot.oldest_queued_seconds)
        self._rights_backlog.set(snapshot.pending_rights_actions)
        for source, age in snapshot.checkpoint_ages.items():
            self._source_checkpoint_age.set(age, {"source": source})

    def backups(self, snapshot: BackupSnapshot) -> None:
        """Last success, latest outcome, size, duration and verification of each kind of run."""
        for kind, status in snapshot.kinds.items():
            labels = {"kind": kind}
            self._backup_success.set(status.last_success_epoch, labels)
            for state in (*STATES, "none"):  # every state, so one that no longer holds reads 0
                self._backup_state.set(int(status.last_state == state), {**labels, "state": state})
            self._backup_duration.set(status.last_duration_seconds, labels)
            self._backup_size.set(status.last_object_bytes, labels)
            self._backup_dump_size.set(status.last_dump_bytes, labels)
            self._backup_objects.set(status.last_objects, labels)
            self._backup_verified.set(int(status.last_verified), labels)
            self._backup_stalled.set(status.running_heartbeat_age_seconds, labels)

    # Sources. Labels are the source name and a few fixed words, never identifiers or URLs.
    def source_request(self, source: str, kind: str, status_class: str, seconds: float) -> None:
        self._source_requests.add(1, {"source": source, "kind": kind, "status_class": status_class})
        self._source_request_seconds.record(seconds, {"source": source, "kind": kind})

    def source_retry(self, source: str, kind: str, reason: str) -> None:
        self._source_retries.add(1, {"source": source, "kind": kind, "reason": reason})

    def source_rate_limited(self, source: str, kind: str) -> None:
        self._source_limited.add(1, {"source": source, "kind": kind})

    def source_discovery(
        self, source: str, outcome: str, seconds: float, yielded: int, duplicates: int, rejected: int
    ) -> None:
        self._source_discovery.record(seconds, {"source": source, "outcome": outcome})
        for result, count in (("yielded", yielded), ("duplicate", duplicates), ("rejected", rejected)):
            if count:
                self._source_documents.add(count, {"source": source, "result": result})

    def source_download(self, source: str, outcome: str, seconds: float, size: int) -> None:
        self._source_download.record(seconds, {"source": source, "outcome": outcome})
        if size:
            self._source_bytes.add(size, {"source": source})

    # Embeddings and chunking. Labels are the model name and fixed words; never text, document or chunk IDs.
    def embedding_call(
        self, model: str, kind: str, outcome: str, seconds: float, texts: int, tokens: int
    ) -> None:
        self._embed_calls.add(1, {"model": model, "kind": kind, "outcome": outcome})
        self._embed_seconds.record(seconds, {"model": model, "kind": kind})
        if outcome == "ok":
            self._embed_texts.add(texts, {"model": model, "kind": kind})
            self._embed_tokens.add(tokens, {"model": model})

    def processing_job(self, outcome: str, seconds: float) -> None:
        """One version processed. `outcome` is a fixed set (see `Outcome`), plus `retry` and `error`."""
        self._process_jobs.add(1, {"outcome": outcome})
        self._process_seconds.record(seconds, {"outcome": outcome})

    def embedding_skipped(self, model: str, code: str, count: int) -> None:
        if count:
            self._embed_skipped.add(count, {"model": model, "reason": code})

    def chunking_done(
        self, outcome: str, seconds: float, chunks: int, flags: dict[str, int], skipped_blocks: int
    ) -> None:
        self._chunk_documents.add(1, {"outcome": outcome})
        self._chunk_seconds.record(seconds, {"outcome": outcome})
        if outcome == "ok":
            self._chunk_chunks.add(chunks)
            self._chunk_skipped_blocks.add(skipped_blocks)
            for flag, count in flags.items():
                self._chunk_flagged.add(count, {"flag": flag})

    # Backfill. No window, category or document appears as a label.
    def backfill_pass(self, created: int, existing: int, rejected: int) -> None:
        self._backfill_passes.add(1)
        for result, count in (("created", created), ("existing", existing), ("rejected", rejected)):
            if count:
                self._backfill_documents.add(count, {"result": result})

    def backfill_runs(self, by_state: dict[str, int], stalled: int) -> None:
        """Windows by state, and how many marked running have not moved for a long time. Gauges."""
        for state in ("running", "completed", "cancelled", "failed"):
            self._backfill_runs.set(by_state.get(state, 0), {"state": state})
        self._backfill_runs.set(stalled, {"state": "stalled"})

    def source_checkpoint_age(self, source: str, seconds: float) -> None:
        """For the orchestrator, which knows when a checkpoint was last stored."""
        self._source_checkpoint_age.set(seconds, {"source": source})

    async def check(self, dependency: runtime.Dependency) -> None:
        """Check a dependency and record whether it answered."""
        attributes = {"dependency": dependency.name}
        try:
            await dependency.check()
        except DependencyUnavailableError:
            self._up.set(0, attributes)
            raise
        self._up.set(1, attributes)

    async def close(self) -> None:
        """Send what is buffered, without blocking the event loop."""
        for provider in self._providers:
            if provider is not None:
                await asyncio.to_thread(provider.shutdown)


def configure(endpoint: str | None, service: str) -> Telemetry:
    if not endpoint:
        return Telemetry()
    base = endpoint.rstrip("/")
    resource = Resource.create({"service.name": service, "service.version": runtime.VERSION})
    tracers = TracerProvider(resource=resource)
    tracers.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{base}/v1/traces", timeout=EXPORT_TIMEOUT_SECONDS))
    )
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=f"{base}/v1/metrics", timeout=EXPORT_TIMEOUT_SECONDS),
        export_interval_millis=EXPORT_INTERVAL_MILLISECONDS,
        export_timeout_millis=EXPORT_TIMEOUT_SECONDS * 1000,
    )
    return Telemetry(tracers, MeterProvider(resource=resource, metric_readers=[reader]))
