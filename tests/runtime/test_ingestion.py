"""Discovery to jobs, and jobs to stored documents, over the real arXiv adapter and a fake arXiv."""

import asyncio
import hashlib
from collections.abc import Callable, Coroutine, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from arxiv_support import FakeArxiv, Paper, day, make_client
from rights_support import Registry, Sink

from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import (
    ConflictError,
    ContentRightsError,
    DependencyFailedError,
    DependencyUnavailableError,
    EngineError,
    IntegrityError,
    InvalidInputError,
    PayloadTooLargeError,
    RateLimitedError,
)
from rag_engine.engine.core.ingestion import INGEST_KIND, Committed, IngestJob
from rag_engine.engine.core.jobs import Job
from rag_engine.engine.core.rights import Action, RightsDecision, RightsPolicy
from rag_engine.engine.core.sources import Checkpoint, DocumentDownload
from rag_engine.engine.core.storage import ObjectRef
from rag_engine.engine.services.ingestion import (
    DiscoveryRunner,
    IngestionHandler,
    Outcome,
    failure_for,
    process_one,
)
from rag_engine.engine.services.rights import ContentRights

COLLECTION = uuid4()
ARRANGED = RightsPolicy().with_arrangement("arxiv", "test arrangement")


class Store:
    """Jobs and a checkpoint with the same rules as the PostgreSQL store, in memory."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, object]] = {}
        self.checkpoints: dict[tuple[str, UUID], str] = {}
        self.fail_commit = False

    async def checkpoint(self, source: str, collection_id: UUID) -> Checkpoint | None:
        value = self.checkpoints.get((source, collection_id))
        return Checkpoint(source, value) if value else None

    async def commit_discovery(
        self,
        source: str,
        collection_id: UUID,
        previous: Checkpoint | None,
        new: Checkpoint | None,
        jobs: Sequence[IngestJob],
    ) -> Committed:
        if self.fail_commit:
            raise DependencyUnavailableError("database is unavailable")
        stored = self.checkpoints.get((source, collection_id))
        if stored != (previous.value if previous else None):
            raise ConflictError("another discovery moved the checkpoint first")
        created = 0
        for job in jobs:
            if job.idempotency_key in self.jobs:
                if self.jobs[job.idempotency_key] != job.to_payload():
                    raise ConflictError("this idempotency key was used for a different request")
                continue
            self.jobs[job.idempotency_key] = job.to_payload()
            created += 1
        if new is not None:
            self.checkpoints[(source, collection_id)] = new.value
        return Committed(
            created, len(jobs) - created, new is not None and (previous is None or new != previous)
        )


def arxiv(papers: list[Paper], **fake: Any) -> tuple[ArxivSource, FakeArxiv]:
    fake_server = FakeArxiv(papers, **fake)
    # A short deadline: a long Retry-After is reported at once instead of being waited for.
    client = make_client(fake_server, deadline_seconds=2)
    return ArxivSource(ArxivConfig(categories=("cs.AI",), page_size=3), client), fake_server


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def papers(n: int) -> list[Paper]:
    return [Paper(f"2412.{i:05d}", published=day(i)) for i in range(n)]


# --- the job -----------------------------------------------------------------------------------


def job_for(paper_id: str = "2412.00001", revision: str | None = "v1") -> IngestJob:
    source, _ = arxiv(papers(2))

    async def first() -> IngestJob:
        async for ref in source.discover_since(None):
            if ref.external_id == paper_id:
                return IngestJob.from_ref("arxiv", COLLECTION, ref)
        raise AssertionError("not found")

    return asyncio.run(first())


def test_the_payload_is_stable_and_names_the_revision() -> None:
    first, second = job_for(), job_for()
    assert first.to_payload() == second.to_payload()  # discovery time is not in it, so it never differs
    assert "discovered_at" not in first.metadata
    assert first.idempotency_key == f"ingest:arxiv:{COLLECTION}:2412.00001:v1"
    assert IngestJob.from_payload(first.to_payload()).to_payload() == first.to_payload()


@pytest.mark.parametrize(
    "damage",
    [
        lambda p: p.pop("external_id"),
        lambda p: p.update(collection_id="not-a-uuid"),
        lambda p: p.update(updated_at="yesterday"),
        lambda p: p.update(metadata=[]),
        lambda p: p.update(source="BAD SOURCE"),
    ],
)
def test_a_damaged_payload_is_refused(damage: Callable[[dict[str, Any]], object]) -> None:
    payload = job_for().to_payload()
    damage(payload)
    with pytest.raises(InvalidInputError):
        IngestJob.from_payload(payload)


# --- discovery ---------------------------------------------------------------------------------


def test_a_first_discovery_creates_one_job_per_revision_and_moves_the_checkpoint() -> None:
    source, _ = arxiv(papers(7))
    store = Store()
    outcome = run(DiscoveryRunner(source, store, COLLECTION).run())
    assert (outcome.created, outcome.existing, outcome.advanced) == (7, 0, True)
    assert len(store.jobs) == 7
    assert store.checkpoints


def test_repeating_a_discovery_creates_nothing_twice() -> None:
    source, _ = arxiv(papers(7))
    store = Store()
    run(DiscoveryRunner(source, store, COLLECTION).run())
    again = run(DiscoveryRunner(source, store, COLLECTION).run())
    assert again.created == 0  # the overlap re-reads some, and every one already has its job
    assert len(store.jobs) == 7


def test_a_new_revision_is_a_new_job_and_the_old_one_stays() -> None:
    fake = papers(3)
    source, server = arxiv(fake)
    store = Store()
    run(DiscoveryRunner(source, store, COLLECTION).run())
    server.papers.append(Paper("2412.00001", 2, published=day(1), updated=day(9)))
    outcome = run(DiscoveryRunner(source, store, COLLECTION).run())
    assert outcome.created == 1
    assert f"ingest:arxiv:{COLLECTION}:2412.00001:v1" in store.jobs
    assert f"ingest:arxiv:{COLLECTION}:2412.00001:v2" in store.jobs


def test_an_outage_midway_commits_nothing_and_a_rerun_completes_it() -> None:
    server = FakeArxiv(papers(9), intercept=lambda n, r: httpx.Response(500) if n >= 3 else None)
    source = ArxivSource(ArxivConfig(categories=("cs.AI",), page_size=3), make_client(server))
    store = Store()
    with pytest.raises(DependencyUnavailableError):
        run(DiscoveryRunner(source, store, COLLECTION).run())
    assert store.jobs == {}  # no job and no checkpoint without the whole run
    assert store.checkpoints == {}
    server.intercept = None
    assert run(DiscoveryRunner(source, store, COLLECTION).run()).created == 9


def test_a_failed_commit_leaves_the_checkpoint_where_it_was() -> None:
    source, _ = arxiv(papers(4))
    store = Store()
    store.fail_commit = True
    with pytest.raises(DependencyUnavailableError):
        run(DiscoveryRunner(source, store, COLLECTION).run())
    assert store.checkpoints == {}
    store.fail_commit = False
    assert run(DiscoveryRunner(source, store, COLLECTION).run()).created == 4


def test_two_discoveries_cannot_both_advance_the_checkpoint() -> None:
    source, _ = arxiv(papers(5))
    store = Store()
    first = DiscoveryRunner(source, store, COLLECTION)
    second = DiscoveryRunner(source, store, COLLECTION)

    async def race() -> list[object]:
        return list(await asyncio.gather(first.run(), second.run(), return_exceptions=True))

    results = run(race())
    assert sum(isinstance(r, ConflictError) for r in results) <= 1
    assert len(store.jobs) == 5  # whichever won, there is one job per revision
    assert len(store.checkpoints) == 1


# --- doing the work ----------------------------------------------------------------------------


class Vault:
    def __init__(self) -> None:
        self.saved: list[tuple[NewVersion, bytes]] = []
        self.fail: Exception | None = None

    async def save(
        self, collection_id: UUID, content: DocumentDownload, describe: Callable[[ObjectRef], NewVersion]
    ) -> tuple[ObjectRef, Any]:
        data = b"".join([piece async for piece in content])
        if self.fail:
            raise self.fail
        ref = ObjectRef(collection_id, hashlib.sha256(data).hexdigest())
        self.saved.append((describe(ref), data))
        return ref, None


class Metadata:
    def __init__(self) -> None:
        self.kept: list[tuple[IngestJob, RightsDecision]] = []

    async def keep(self, job: IngestJob, decision: RightsDecision) -> None:
        self.kept.append((job, decision))


def handler(
    papers_: list[Paper], policy: RightsPolicy = ARRANGED
) -> tuple[IngestionHandler, ArxivSource, FakeArxiv, Vault, Metadata, Sink]:
    source, server = arxiv(papers_)
    vault, metadata, sink = Vault(), Metadata(), Sink()
    rights = ContentRights(policy, Registry(), sink)
    return IngestionHandler(source, rights, vault, metadata), source, server, vault, metadata, sink


def job(work: IngestJob) -> Job:
    return Job(uuid4(), INGEST_KIND, work.to_payload(), 1, 5, uuid4())


def test_a_permitted_document_is_checked_downloaded_stored_and_registered() -> None:
    h, _, server, vault, metadata, _ = handler([Paper("2412.00001", 1)])
    outcome = run(h.handle(job(job_for())))
    assert outcome is Outcome.STORED
    ((version, data),) = vault.saved
    assert version.external_id == "2412.00001"
    assert version.content_hash == hashlib.sha256(data).hexdigest()
    assert version.object_key == f"{version.collection_id}/{version.content_hash}"
    assert version.observed_at.tzinfo is not None
    assert len(metadata.kept) == 1
    assert metadata.kept[0][0] == job_for()
    assert metadata.kept[0][1].metadata.allowed
    paths = [call.url.path for call in server.calls]
    assert paths.index("/oai") < paths.index("/pdf/2412.00001v1")  # rights first, content second


@pytest.mark.parametrize(
    "licence",
    [
        "https://arxiv.org/licenses/nonexclusive-distrib/1.0/",
        "http://creativecommons.org/licenses/by-nc-nd/4.0/",
        "",
    ],
)
def test_without_the_right_nothing_is_downloaded_and_the_metadata_is_kept(licence: str) -> None:
    h, _, server, vault, metadata, _ = handler(
        [Paper("2412.00001", 1, licences=(licence,) if licence else ())]
    )
    assert run(h.handle(job(job_for()))) is Outcome.METADATA_ONLY
    assert vault.saved == []
    assert not any(
        call.url.path.startswith("/pdf/") for call in server.calls
    )  # the bytes were never requested
    ((_, decision),) = metadata.kept
    assert decision.metadata.allowed
    assert decision.link.allowed


def test_the_default_arxiv_policy_downloads_nothing_whatever_the_licence() -> None:
    h, _, server, vault, metadata, _ = handler([Paper("2412.00001", 1)], policy=RightsPolicy())
    assert run(h.handle(job(job_for()))) is Outcome.METADATA_ONLY
    assert vault.saved == []
    assert len(metadata.kept) == 1
    assert not any(call.url.path.startswith("/pdf/") for call in server.calls)


def test_a_withdrawal_found_while_ingesting_stops_it_and_unwinds_what_exists() -> None:
    h, _, server, vault, _, sink = handler([Paper("2412.00001", 1)])
    run(h.handle(job(job_for())))
    server.papers[0].deleted = True
    h._rights._max_age = __import__("datetime").timedelta(0)
    assert run(h.handle(job(job_for()))) is Outcome.METADATA_ONLY
    assert Action.DELETE_STORED_CONTENT in sink.applied[-1][2]
    assert Action.REMOVE_FROM_INDEX in sink.applied[-1][2]
    assert len(vault.saved) == 1  # nothing new was stored


def test_an_unverifiable_licence_is_an_error_to_retry_not_a_download() -> None:
    h, _, server, vault, _, _ = handler([Paper("2412.00001", 1)])
    server.intercept = lambda n, r: httpx.Response(503)
    with pytest.raises(DependencyUnavailableError):
        run(h.handle(job(job_for())))
    assert vault.saved == []


def test_a_document_that_fails_verification_is_not_stored() -> None:
    h, _, _, vault, _, _ = handler([Paper("2412.00001", 1, pdf=b"<html>not a pdf</html>")])
    with pytest.raises(InvalidInputError):
        run(h.handle(job(job_for())))
    assert vault.saved == []


@pytest.mark.parametrize(
    ("error", "retry", "delay"),
    [
        (RateLimitedError("slow", 120), True, 120.0),
        (RateLimitedError("slow"), True, 60.0),
        (DependencyUnavailableError("down"), True, 30.0),
        (ContentRightsError("no"), False, 0.0),
        (DependencyFailedError("404"), False, 0.0),
        (IntegrityError("short"), False, 0.0),
        (InvalidInputError("bad"), False, 0.0),
        (PayloadTooLargeError("big"), False, 0.0),
    ],
)
def test_only_what_time_can_fix_is_retried_and_rate_limits_set_the_wait(
    error: EngineError, retry: bool, delay: float
) -> None:
    assert failure_for(error) == (retry, delay)


def test_waits_grow_with_attempts_and_a_job_outlasts_about_an_hour_of_outage() -> None:
    error = DependencyUnavailableError("down")
    waits = [failure_for(error, attempt)[1] for attempt in range(1, 8)]
    assert waits == [30.0, 120.0, 480.0, 1800.0, 1800.0, 1800.0, 1800.0]
    assert sum(waits[:4]) >= 40 * 60  # the four waits a job of five attempts spends before it is dead


class Queue:
    def __init__(self, job_: Job | None) -> None:
        self.job = job_
        self.result: Any = None

    async def claim(
        self, kinds: list[str], lease_seconds: float, match: Mapping[str, Any] | None = None
    ) -> Job | None:
        self.match = match
        return self.job

    async def succeed(self, job_: Job) -> None:
        self.result = "succeeded"

    async def fail(self, job_: Job, error: str, *, retryable: bool, delay_seconds: float = 0) -> object:
        self.result = (error, retryable, delay_seconds)
        return None


def test_the_runner_records_success_retries_and_permanent_failures() -> None:
    h, _, server, vault, _, _ = handler([Paper("2412.00001", 1)])
    ok = Queue(job(job_for()))
    assert run(process_one(ok, h, [INGEST_KIND])) == "stored"
    assert ok.result == "succeeded"

    server.intercept = lambda n, r: httpx.Response(429, headers={"retry-after": "90"})
    h._rights._max_age = __import__("datetime").timedelta(0)
    limited = Queue(job(job_for()))
    assert run(process_one(limited, h, [INGEST_KIND])) == "failed:rate-limited"
    assert limited.result[1:] == (True, 90.0)

    # The limiter now keeps the whole client quiet for the 90 seconds arXiv asked for; a fresh one
    # stands in for a later run.
    h, _, server, vault, _, _ = handler([Paper("2412.00001", 1)])
    vault.fail = IntegrityError("the stored content does not match its digest")
    broken = Queue(job(job_for()))
    assert run(process_one(broken, h, [INGEST_KIND])) == "failed:integrity-error"
    assert broken.result[1] is False

    assert run(process_one(Queue(None), h, [INGEST_KIND])) is None


def test_the_discovery_time_is_not_the_observed_time_of_a_document() -> None:
    h, _, _, vault, _, _ = handler([Paper("2412.00001", 1)])
    before = datetime.now(UTC)
    run(h.handle(job(job_for())))
    assert vault.saved[0][0].observed_at >= before
