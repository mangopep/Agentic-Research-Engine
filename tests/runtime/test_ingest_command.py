"""The scheduler's commands: arguments, policy from settings, bounded loops and exit statuses."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from rag_engine.apps import ingest
from rag_engine.apps.config import Settings
from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core.errors import ConflictError, DependencyUnavailableError
from rag_engine.engine.core.rights import EvidenceStatus, LicenceEvidence, Use
from rag_engine.engine.services.rights import Revalidation


def args(*extra: str) -> argparse.Namespace:
    return ingest.parser().parse_args(["work", "--source", "pmc", *extra])


def test_each_command_needs_a_source_and_knows_its_limits() -> None:
    parsed = ingest.parser().parse_args(["work", "--source", "pmc", "--max-jobs", "5", "--seconds", "30"])
    assert (parsed.command, parsed.max_jobs, parsed.seconds) == ("work", 5, 30)
    with pytest.raises(SystemExit):
        ingest.parser().parse_args(["work"])
    with pytest.raises(SystemExit):
        ingest.parser().parse_args(["bogus", "--source", "pmc"])


def test_discovering_from_arxiv_without_a_category_is_refused_up_front(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        ingest.main(["discover", "--source", "arxiv"])
    assert "category" in capsys.readouterr().err


def test_arxiv_content_stays_denied_until_an_arrangement_is_recorded() -> None:
    licence = ("https://creativecommons.org/licenses/by/4.0/",)
    evidence = LicenceEvidence(
        "arxiv", "2412.00001", "v1", EvidenceStatus.KNOWN, licence, "t", datetime.now(UTC)
    )
    none = ingest.policy_from(Settings(environment="test")).evaluate(evidence, revision_asked="v1")
    assert not none.allows(Use.DOWNLOAD)
    arranged = ingest.policy_from(Settings(environment="test", arxiv_arrangement="agreement 1")).evaluate(
        evidence, revision_asked="v1"
    )
    assert arranged.allows(Use.DOWNLOAD, Use.STORE)
    assert arranged.arrangement == "agreement 1"


def test_closing_the_services_uses_the_source_contracts_aclose() -> None:
    """The arXiv source implements `aclose` (the contract) and has no `close`. The command called
    `close`, so `revalidate --source arxiv` did its work and then exited 1 in the first real run."""
    closed: list[str] = []

    class Closes:
        def __init__(self, name: str, method: str) -> None:
            self._name = name
            setattr(self, method, self._close)

        async def _close(self) -> None:
            closed.append(self._name)

    services = ingest.Services(
        Closes("database", "close"),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        Closes("stores", "close"),  # type: ignore[arg-type]
        Closes("source", "aclose"),
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        Closes("instruments", "close"),  # type: ignore[arg-type]
    )
    asyncio.run(services.close())
    assert closed == ["source", "stores", "database", "instruments"]


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_arrangement_is_not_one_and_never_allows_arxiv_content(blank: str) -> None:
    """Blank is what Compose passes until an arrangement is recorded. It used to stop every command
    with a configuration error; it now counts as none, and content stays denied."""
    settings = Settings(environment="test", arxiv_arrangement=blank)
    assert settings.arxiv_arrangement is None
    licence = ("https://creativecommons.org/licenses/by/4.0/",)
    evidence = LicenceEvidence(
        "arxiv", "2412.00001", "v1", EvidenceStatus.KNOWN, licence, "t", datetime.now(UTC)
    )
    assert not ingest.policy_from(settings).evaluate(evidence, revision_asked="v1").allows(Use.DOWNLOAD)


class Services:
    """Only what the commands touch."""

    def __init__(self) -> None:
        self.rights = Rights()
        self.source = object()
        self.calls: list[str] = []


class Rights:
    def __init__(self) -> None:
        self.result = Revalidation(checked=3, changed=1)
        self.finish_error: Exception | None = None
        self.asked: dict[str, Any] = {}

    async def revalidate(self, source: object, *, older_than: timedelta, limit: int) -> Revalidation:
        self.asked = {"older_than": older_than, "limit": limit}
        return self.result

    async def finish_pending(self) -> int:
        if self.finish_error:
            raise self.finish_error
        return 2


def test_revalidate_asks_for_what_is_old_and_finishes_pending_remediation() -> None:
    services: Any = Services()
    parsed = args("--older-than-hours", "6", "--limit", "50")
    assert asyncio.run(ingest.revalidate(services, parsed)) == 0
    assert services.rights.asked == {"older_than": timedelta(hours=6), "limit": 50}


def test_revalidate_fails_when_a_document_could_not_be_checked_or_remediation_is_stuck() -> None:
    services: Any = Services()
    services.rights.result = Revalidation(checked=2, failed=1)
    assert asyncio.run(ingest.revalidate(services, args())) == 1
    services.rights.result = Revalidation(checked=2)
    services.rights.finish_error = DependencyUnavailableError("downstream is down")
    assert asyncio.run(ingest.revalidate(services, args())) == 1


COLLECTION = UUID("11111111-1111-1111-1111-111111111111")


class _Documents:
    async def ensure_collection(self, name: str) -> UUID:
        return COLLECTION


def _services(instruments: Telemetry | None = None) -> Any:
    source = type("Source", (), {"name": "pmc"})()
    return type(
        "S",
        (),
        {
            "queue": object(),
            "handler": object(),
            "documents": _Documents(),
            "source": source,
            "instruments": instruments or Telemetry(),
            "close": staticmethod(_none),
        },
    )()


def test_work_stops_at_the_job_limit_or_when_nothing_is_due(monkeypatch: pytest.MonkeyPatch) -> None:
    due = iter(["stored"] * 10)

    seen: list[object] = []

    async def fake(
        queue: object, handler: object, kinds: list[str], lease: float, match: object = None
    ) -> str | None:
        seen.append(match)
        return next(due, None)

    monkeypatch.setattr(ingest, "process_one", fake)
    services = _services()
    assert asyncio.run(ingest.work(services, args("--max-jobs", "3"))) == 0
    assert len(list(due)) == 7  # it stopped after three
    # Only this source's jobs for this collection, or one source's worker kills the other's jobs.
    assert set(map(str, seen)) == {str({"source": "pmc", "collection_id": str(COLLECTION)})}
    monkeypatch.setattr(ingest, "process_one", lambda *a, **k: _none())
    assert asyncio.run(ingest.work(services, args())) == 0


async def _none() -> None:
    return None


def test_work_respects_its_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def slow(
        queue: object, handler: object, kinds: list[str], lease: float, match: object = None
    ) -> str | None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return "stored"

    monkeypatch.setattr(ingest, "process_one", slow)
    services = _services()
    asyncio.run(ingest.work(services, args("--seconds", "0.2", "--max-jobs", "1000")))
    assert 2 <= calls <= 8


def test_a_run_that_meets_another_holding_the_checkpoint_asks_to_be_tried_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def build(settings: Settings, arguments: argparse.Namespace) -> Any:
        return _services()

    async def busy(services: object, arguments: argparse.Namespace) -> int:
        raise ConflictError("another discovery moved the checkpoint first")

    async def broken(services: object, arguments: argparse.Namespace) -> int:
        raise DependencyUnavailableError("database is unavailable")

    monkeypatch.setattr(ingest, "build", build)
    settings = Settings(environment="test")
    monkeypatch.setitem(ingest.COMMANDS, "discover", busy)
    parsed = ingest.parser().parse_args(["discover", "--source", "pmc"])
    assert asyncio.run(ingest.run(settings, parsed)) == 3
    monkeypatch.setitem(ingest.COMMANDS, "discover", broken)
    assert asyncio.run(ingest.run(settings, parsed)) == 1


def test_a_command_is_one_trace_with_a_span_per_job_and_its_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    tracers = TracerProvider()
    tracers.add_span_processor(SimpleSpanProcessor(exporter))
    instruments = Telemetry(tracers, MeterProvider())
    due = iter(["stored", "metadata-only", "failed:dependency-unavailable"])

    async def fake(
        queue: object, handler: object, kinds: list[str], lease: float, match: object = None
    ) -> str | None:
        return next(due, None)

    async def build(settings: Settings, arguments: argparse.Namespace) -> Any:
        return _services(instruments)

    monkeypatch.setattr(ingest, "process_one", fake)
    monkeypatch.setattr(ingest, "build", build)
    code = asyncio.run(ingest.run(Settings(environment="test"), args("--max-jobs", "10")))
    assert code == 0
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "rag.ingest.work")
    jobs = [s for s in spans if s.name == "rag.ingest.job"]
    assert [s.attributes["rag.outcome"] for s in jobs if s.attributes] == [
        "stored", "metadata-only", "failed:dependency-unavailable", "none-due",
    ]  # fmt: skip
    assert {s.context.trace_id for s in spans} == {root.context.trace_id}  # one trace
    assert all(s.parent is not None and s.parent.span_id == root.context.span_id for s in jobs)
    assert root.attributes is not None
    assert (root.attributes["rag.source"], root.attributes["rag.exit_code"]) == ("pmc", 0)
