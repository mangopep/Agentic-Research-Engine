"""Turning discovery into durable work, and doing that work.

Discovery reads a source to its end, then commits all its jobs and the new checkpoint in one
transaction. A crash before the commit repeats the discovery, which creates nothing twice
because each job is keyed by the exact revision. A crash after it loses nothing.

A job checks the rights, then streams the document into storage under the collection's trust
group and registers the version. Whatever it cannot do it reports as a refusal or a failure
with a reason, never as a success: a document is not ingested until it is stored and recorded.
"""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from rag_engine.engine.core.documents import NewVersion, RegisteredVersion
from rag_engine.engine.core.errors import (
    ContentRightsError,
    DependencyFailedError,
    EngineError,
    IntegrityError,
    InvalidInputError,
    PayloadTooLargeError,
    RateLimitedError,
)
from rag_engine.engine.core.ingestion import IngestionStore, IngestJob
from rag_engine.engine.core.jobs import Job
from rag_engine.engine.core.rights import FULL_INGESTION, RightsDecision
from rag_engine.engine.core.sources import Checkpoint, DiscoveryReport, DocumentDownload, IncrementalSource
from rag_engine.engine.core.storage import ObjectRef
from rag_engine.engine.services.rights import ContentRights, LicensedSource

log = logging.getLogger("rag_engine.ingestion")


@dataclass(frozen=True)
class DiscoveryOutcome:
    report: DiscoveryReport
    created: int
    existing: int
    advanced: bool


class DiscoveryRunner:
    def __init__(
        self,
        source: IncrementalSource,
        store: IngestionStore,
        collection_id: UUID,
        *,
        checkpoint_key: str | None = None,
    ) -> None:
        self._source = source
        self._store = store
        self._collection_id = collection_id
        # Incremental discovery keeps its checkpoint under the source's own name. A backfill names its
        # own, so it can never read, move or replace the incremental one.
        self._key = checkpoint_key or source.name

    async def run(self) -> DiscoveryOutcome:
        """One discovery. Raises ConflictError if another one moved the checkpoint first: run again.

        Any error from the source stops the run before anything is committed."""
        name = self._source.name
        previous = await self._store.checkpoint(self._key, self._collection_id)
        # The source only recognises a checkpoint under its own name; the store keeps it under the key.
        seen = Checkpoint(name, previous.value) if previous else None
        discovery = self._source.discover_since(seen)
        jobs = [IngestJob.from_ref(name, self._collection_id, ref) async for ref in discovery]
        new = discovery.checkpoint
        committed = await self._store.commit_discovery(
            self._key,
            self._collection_id,
            previous,
            Checkpoint(self._key, new.value) if new else None,
            jobs,
        )
        log.info(
            "discovery committed",
            extra={
                "source": name,
                "checkpoint": self._key,
                "jobs_created": committed.created,
                "jobs_existing": committed.existing,
            },
        )
        return DiscoveryOutcome(discovery.report, committed.created, committed.existing, committed.advanced)


class Outcome(StrEnum):
    STORED = "stored"
    METADATA_ONLY = "metadata-only"  # the rights do not allow the content; metadata is kept


class Vault(Protocol):
    async def save(
        self, collection_id: UUID, content: DocumentDownload, describe: Callable[[ObjectRef], NewVersion]
    ) -> tuple[ObjectRef, RegisteredVersion]: ...


class Downloader(Protocol):
    name: str

    async def open(self, external_id: str, revision: str | None = None) -> DocumentDownload: ...


class IngestSource(Downloader, LicensedSource, Protocol):
    """What ingestion needs of a source: to read a document and to say what its rights are."""


class MetadataSink(Protocol):
    async def keep(self, job: IngestJob, decision: RightsDecision) -> None:
        """Record the descriptive metadata and the link, as far as the decision allows. Idempotent."""
        ...


PARSER_PENDING = "pending"  # nothing has parsed or chunked the document yet


class IngestionHandler:
    def __init__(
        self,
        source: IngestSource,
        rights: ContentRights,
        vault: Vault,
        metadata: MetadataSink,
    ) -> None:
        self._source = source
        self._rights = rights
        self._vault = vault
        self._metadata = metadata

    async def handle(self, job: Job) -> Outcome:
        work = IngestJob.from_payload(job.payload)
        ref = work.ref()
        try:
            decision = await self._rights.authorize(self._source, ref, FULL_INGESTION)
        except ContentRightsError:
            decision = await self._rights.decide(self._source, ref)  # the recorded, current decision
            await self._metadata.keep(work, decision)
            return Outcome.METADATA_ONLY
        download = await self._source.open(work.external_id, work.revision)
        async with download as stream:  # type: ignore[attr-defined]

            def describe(stored: ObjectRef) -> NewVersion:
                return NewVersion(
                    collection_id=work.collection_id,
                    source=work.source,
                    external_id=work.external_id,
                    content_hash=stored.sha256,
                    parser_version=PARSER_PENDING,
                    chunker_version=PARSER_PENDING,
                    observed_at=stream.observed_at,
                    title=work.title,
                    object_key=stored.key,
                    source_revision=work.revision,
                )

            await self._vault.save(work.collection_id, stream, describe)
        await self._metadata.keep(work, decision)
        return Outcome.STORED


class Queue(Protocol):
    async def claim(
        self, kinds: list[str], lease_seconds: float, match: Mapping[str, Any] | None = None
    ) -> Job | None: ...

    async def succeed(self, job: Job) -> None: ...

    async def fail(self, job: Job, error: str, *, retryable: bool, delay_seconds: float = 0) -> object: ...


FIRST_RETRY_SECONDS, RETRY_GROWTH, LONGEST_RETRY_SECONDS = 30.0, 4, 1800.0


def failure_for(error: EngineError, attempts: int = 1) -> tuple[bool, float]:
    """(retry?, seconds to wait) for each kind of error. Only what time can fix is retried.

    The wait grows with the attempts already made (30 s, 2 min, 8 min, then 30 min), so a job lasts
    through an outage of about 40 minutes before its attempts run out, instead of two minutes."""
    if isinstance(error, RateLimitedError):
        return True, float(error.retry_after_seconds or 60)
    if isinstance(
        error,
        (ContentRightsError, DependencyFailedError, IntegrityError, InvalidInputError, PayloadTooLargeError),
    ):
        return False, 0.0
    wait = min(FIRST_RETRY_SECONDS * RETRY_GROWTH ** max(attempts - 1, 0), LONGEST_RETRY_SECONDS)
    return error.retryable, wait


class JobHandler(Protocol):
    """Anything that does one job and says how it ended, as one of a fixed set of names."""

    async def handle(self, job: Job) -> StrEnum: ...


async def process_one(
    queue: Queue,
    handler: JobHandler,
    kinds: list[str],
    lease_seconds: float = 300,
    match: Mapping[str, Any] | None = None,
) -> str | None:
    """Claim one job, run it and record how it ended. Returns the outcome, or None if none was due."""
    job = await queue.claim(kinds, lease_seconds, match)
    if job is None:
        return None
    try:
        outcome = await handler.handle(job)
    except EngineError as error:
        retry, delay = failure_for(error, job.attempts)
        await queue.fail(job, f"{error.code}: {error.detail}", retryable=retry, delay_seconds=delay)
        return f"failed:{error.code}"
    await queue.succeed(job)
    return outcome.value
