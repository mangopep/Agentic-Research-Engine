"""`python -m rag_engine.apps.ingest discover|work|revalidate|backfill|... --source pmc|arxiv ...`

The commands a scheduler runs. Each is one bounded pass that is safe to repeat, so a DAG task only
calls it and holds no logic of its own.

discover    read the source from its checkpoint and commit its jobs and the new checkpoint together
work        run due ingestion jobs until none is due, or a limit is reached
revalidate  ask the source again about documents not verified recently, then finish pending remediation
backfill    read a fixed range of a source's past, window by window, apart from normal discovery
            (arxiv only). Each window has its own checkpoint, so the incremental one is never touched
backfill-status, backfill-cancel
            show the windows of a backfill, or ask the running ones to stop after their current pass
reset-checkpoint
            an audited administrative recovery: delete one checkpoint so discovery under that key reads
            from the start again. It is never part of a backfill

Exit status: 0 done, 1 failed (run it again), 3 another run holds what this one needs, or a backfill stopped
at its budget or while ingestion catches up (run it again to continue).
"""

import argparse
import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from opentelemetry import trace

from rag_engine.adapters.arxiv.client import ArxivClient, ClientConfig
from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.adapters.opensearch.index import OpenSearchIndex
from rag_engine.adapters.pmc.source import PmcConfig, PmcSource
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.backfill import BackfillStore
from rag_engine.adapters.postgres.ingestion import IngestionStore
from rag_engine.adapters.postgres.metadata import MetadataStore
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.apps import runtime, telemetry
from rag_engine.apps.config import Settings
from rag_engine.apps.search_settings import index_config
from rag_engine.apps.source_telemetry import SourceObserver
from rag_engine.apps.storage import GroupStores, ObservedStore
from rag_engine.engine.core.backfill import BackfillPlan, Window, split_windows
from rag_engine.engine.core.context import request_context
from rag_engine.engine.core.errors import ConflictError, EngineError
from rag_engine.engine.core.ingestion import INGEST_KIND
from rag_engine.engine.core.rights import RightsPolicy
from rag_engine.engine.services.backfill import BackfillRunner
from rag_engine.engine.services.ingestion import DiscoveryRunner, IngestionHandler, process_one
from rag_engine.engine.services.rights import ContentRights
from rag_engine.engine.services.rights_sink import DocumentDeletionSink
from rag_engine.engine.services.vault import DocumentVault

log = logging.getLogger("rag_engine.ingest")


def policy_from(settings: Settings) -> RightsPolicy:
    """The rights policy. An arrangement is applied only because the operator recorded one."""
    policy = RightsPolicy()
    if settings.arxiv_arrangement:
        policy = policy.with_arrangement("arxiv", settings.arxiv_arrangement)
    return policy


@dataclass
class Services:
    database: Database
    documents: DocumentStore
    stores: GroupStores
    source: Any
    rights: ContentRights
    handler: IngestionHandler
    queue: JobQueue
    ingestion: IngestionStore
    instruments: telemetry.Telemetry
    remover: OpenSearchIndex | None = None  # removes index entries when a right is withdrawn

    async def close(self) -> None:
        if self.remover:
            await self.remover.aclose()
        await self.source.aclose()
        await self.stores.close()
        await self.database.close()
        await self.instruments.close()


def build_source(arguments: argparse.Namespace, instruments: telemetry.Telemetry) -> Any:
    observer = SourceObserver(arguments.source, instruments)
    if arguments.source == "pmc":
        pmc = PmcConfig(max_documents=arguments.max_documents, max_scan_keys=arguments.max_scan_keys)
        return PmcSource(pmc, observer=observer)
    # Categories only shape discovery. Working and revalidating read one document at a time, so a
    # placeholder satisfies the configuration check there.
    categories = tuple(arguments.arxiv_category) or ("cs.AI",)
    arxiv = ArxivConfig(categories=categories, max_documents=arguments.max_documents)
    return ArxivSource(arxiv, ArxivClient(ClientConfig(), observer=observer))


async def build(settings: Settings, arguments: argparse.Namespace) -> Services | None:
    instruments = telemetry.configure(settings.otlp_endpoint, "rag-ingest")
    database = runtime.database_from(settings)
    documents = DocumentStore(database)
    stores = GroupStores.from_settings(
        settings,
        documents,
        on_retry=instruments.storage_retried,
        wrap=lambda store: ObservedStore(store, instruments),
    )
    if stores is None:
        log.error("object storage is not configured")
        await instruments.close()
        return None
    await database.open()
    source = build_source(arguments, instruments)
    search = index_config(settings, writer=True)
    remover = OpenSearchIndex(search, None) if search else None
    rights = ContentRights(
        policy_from(settings),
        RightsStore(database),
        DocumentDeletionSink(documents, stores, remover),
        commercial=settings.commercial_deployment,
    )
    handler = IngestionHandler(source, rights, DocumentVault(stores, documents), MetadataStore(database))
    return Services(
        database,
        documents,
        stores,
        source,
        rights,
        handler,
        JobQueue(database),
        IngestionStore(database),
        instruments,
        remover,
    )


async def discover(services: Services, arguments: argparse.Namespace) -> int:
    collection = await services.documents.ensure_collection(arguments.collection)
    await services.documents.trust_group(collection)  # refuse early if the collection has no group
    outcome = await DiscoveryRunner(services.source, services.ingestion, collection).run()
    log.info(
        "discovered",
        extra={
            "jobs_created": outcome.created,
            "jobs_existing": outcome.existing,
            "rejected": len(outcome.report.rejected),
            "truncated": outcome.report.truncated,
        },
    )
    return 0


async def work(services: Services, arguments: argparse.Namespace) -> int:
    deadline = time.monotonic() + arguments.seconds
    done = 0
    collection_id = await services.documents.ensure_collection(arguments.collection)
    # Only this source's jobs for this collection: another source's job, given to this worker, is
    # refused as invalid and is then dead for good.
    mine = {"source": services.source.name, "collection_id": str(collection_id)}
    while done < arguments.max_jobs and time.monotonic() < deadline:
        with services.instruments.span("rag.ingest.job") as span:
            outcome = await process_one(
                services.queue, services.handler, [INGEST_KIND], arguments.lease_seconds, mine
            )
            span.set_attribute("rag.outcome", outcome or "none-due")
        if outcome is None:
            break
        done += 1
        log.info("job finished", extra={"outcome": outcome})
    log.info("worked", extra={"jobs": done})
    return 0


async def revalidate(services: Services, arguments: argparse.Namespace) -> int:
    result = await services.rights.revalidate(
        services.source, older_than=timedelta(hours=arguments.older_than_hours), limit=arguments.limit
    )
    pending = 0
    try:
        pending = await services.rights.finish_pending()
    except EngineError as error:  # remediation stays recorded and is retried by the next run
        log.error("remediation is still pending", extra={"reason": error.detail})
        return 1
    log.info(
        "revalidated",
        extra={"checked": result.checked, "changed": result.changed, "pending_finished": pending},
    )
    return 1 if result.failed else 0


def _when(text: str) -> datetime:
    """A date or a date and time, taken as UTC. A bad value is a usage error, not a crash."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("a date such as 2020-01-01") from None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


async def backfill(services: Services, arguments: argparse.Namespace) -> int:
    if arguments.source != "arxiv":
        log.error("only arxiv can be backfilled by date")
        return 1
    if not (arguments.date_from and arguments.date_to and arguments.arxiv_category and arguments.actor):
        log.error("a backfill needs --from, --to, at least one --arxiv-category and --actor")
        return 1
    collection = await services.documents.ensure_collection(arguments.collection)
    await services.documents.trust_group(collection)  # refuse early if the collection has no group
    categories = tuple(arguments.arxiv_category)
    plan = BackfillPlan(
        "arxiv",
        collection,
        categories,
        split_windows(arguments.date_from, arguments.date_to, arguments.window_days),
    )
    client = ArxivClient(
        ClientConfig(), observer=SourceObserver("arxiv", services.instruments)
    )  # one client: one pace

    def source_for(window: Window) -> ArxivSource:
        config = ArxivConfig(
            categories=categories,
            submitted_from=window.start,
            submitted_to=window.end,
            max_documents=arguments.max_documents,
        )
        return ArxivSource(config, client)

    runner = BackfillRunner(
        plan,
        BackfillStore(services.database),
        services.ingestion,
        source_for,
        max_queued=arguments.max_queued,
        max_passes=arguments.max_passes,
        seconds=arguments.seconds,
        on_pass=services.instruments.backfill_pass,
    )
    try:
        report = await runner.run(arguments.actor)
    finally:
        await client.close()
    log.info(
        "backfill ended",
        extra={
            "windows": len(plan.windows),
            "completed": report.completed,
            "already_completed": report.already_completed,
            "cancelled": report.cancelled,
            "failed": report.failed,
            "busy": report.busy,
            "passes": report.passes,
            "jobs_created": report.created,
            "jobs_existing": report.existing,
            "rejected": report.rejected,
            "stopped": report.stopped,
        },
    )
    if report.failed:
        return 1
    return 3 if report.unfinished or report.busy else 0


async def backfill_status(services: Services, arguments: argparse.Namespace) -> int:
    collection = await services.documents.ensure_collection(arguments.collection)
    for run_ in await BackfillStore(services.database).runs(collection, arguments.source):
        w = run_.window
        print(
            f"{w.start:%Y-%m-%d}..{w.end:%Y-%m-%d} {run_.state.value:<9} passes={run_.passes} "
            f"created={run_.created} existing={run_.existing} rejected={run_.rejected}"
            f"{' cancel-requested' if run_.cancel_requested and run_.state.value == 'running' else ''}"
            f"{' error=' + run_.last_error if run_.last_error else ''} id={run_.id}"
        )
    return 0


async def backfill_cancel(services: Services, arguments: argparse.Namespace) -> int:
    if not arguments.actor:
        log.error("cancelling needs --actor")
        return 1
    collection = await services.documents.ensure_collection(arguments.collection)
    asked = await BackfillStore(services.database).request_cancel(
        collection, arguments.source, arguments.actor, arguments.run_id
    )
    log.info("cancel requested", extra={"runs": asked})
    return 0


async def reset_checkpoint(services: Services, arguments: argparse.Namespace) -> int:
    if not (arguments.checkpoint_key and arguments.actor and arguments.reason):
        log.error("a checkpoint reset needs --checkpoint-key, --actor and --reason")
        return 1
    collection = await services.documents.ensure_collection(arguments.collection)
    await BackfillStore(services.database).reset_checkpoint(
        arguments.checkpoint_key, collection, arguments.actor, arguments.reason
    )
    log.warning("checkpoint reset", extra={"checkpoint": arguments.checkpoint_key, "actor": arguments.actor})
    return 0


async def requeue_dead(services: Services, arguments: argparse.Namespace) -> int:
    if not (arguments.actor and arguments.reason):
        log.error("a requeue needs --actor and --reason")
        return 1
    collection_id = await services.documents.ensure_collection(arguments.collection)
    mine = {"source": services.source.name, "collection_id": str(collection_id)}
    moved = await services.queue.requeue_dead(
        [INGEST_KIND],
        mine,
        error_prefix=arguments.error_prefix or "",
        actor=arguments.actor,
        reason=arguments.reason,
        limit=arguments.limit,
    )
    log.warning("dead jobs requeued", extra={"jobs": moved, "actor": arguments.actor})
    return 0


COMMANDS = {
    "discover": discover,
    "work": work,
    "revalidate": revalidate,
    "backfill": backfill,
    "backfill-status": backfill_status,
    "backfill-cancel": backfill_cancel,
    "reset-checkpoint": reset_checkpoint,
    "requeue-dead": requeue_dead,
}


def parser() -> argparse.ArgumentParser:
    p = runtime.argument_parser(__doc__ or "")
    p.add_argument("command", choices=sorted(COMMANDS))
    p.add_argument("--source", choices=["pmc", "arxiv"], required=True)
    p.add_argument("--collection", default="default", help="the collection (it needs a trust group)")
    p.add_argument("--max-documents", type=int, default=1000)
    p.add_argument("--max-scan-keys", type=int, default=50_000, help="pmc: keys read per run")
    p.add_argument("--arxiv-category", action="append", default=[], help="arxiv: repeat for several")
    p.add_argument("--arxiv-categories", help="arxiv: several at once, separated by commas")
    p.add_argument("--max-jobs", type=int, default=1000, help="work: jobs per run")
    p.add_argument("--seconds", type=float, default=600, help="work: time per run")
    p.add_argument("--lease-seconds", type=float, default=300)
    p.add_argument("--older-than-hours", type=float, default=24, help="revalidate")
    p.add_argument("--limit", type=int, default=1000, help="revalidate: documents per run")
    p.add_argument(
        "--from", dest="date_from", type=_when, help="backfill: start, UTC, inclusive (2020-01-01)"
    )
    p.add_argument("--to", dest="date_to", type=_when, help="backfill: end, UTC, exclusive")
    p.add_argument("--window-days", type=int, default=31, help="backfill: days in each window")
    p.add_argument("--max-passes", type=int, default=50, help="backfill: discovery passes per command")
    p.add_argument(
        "--max-queued", type=int, default=2000, help="backfill: wait while this many jobs are waiting"
    )
    p.add_argument("--actor", help="who is doing this (recorded)")
    p.add_argument("--run-id", type=lambda v: __import__("uuid").UUID(v), help="backfill-cancel: one run")
    p.add_argument(
        "--checkpoint-key", help="reset-checkpoint: the key, for example arxiv or arxiv.backfill.<key>"
    )
    p.add_argument("--reason", help="reset-checkpoint, requeue-dead: why (recorded)")
    p.add_argument(
        "--error-prefix",
        help="requeue-dead: only jobs whose last error starts with this, for example dependency-unavailable",
    )
    return p


async def run(settings: Settings, arguments: argparse.Namespace) -> int:
    services = await build(settings, arguments)
    if services is None:
        return 1
    try:
        # One trace per command. Storage and source spans nest under it, and the correlation id the
        # scheduler passed in is on it, so a task's trace can be found from the Airflow run.
        with services.instruments.span(f"rag.ingest.{arguments.command}") as span:
            span.set_attribute("rag.source", arguments.source)
            span.set_attribute("rag.collection", arguments.collection)
            code = await _guarded(services, arguments)
            span.set_attribute("rag.exit_code", code)
            if code == 1:
                span.set_status(trace.StatusCode.ERROR)
            return code
    finally:
        await services.close()


async def _guarded(services: Services, arguments: argparse.Namespace) -> int:
    try:
        return await COMMANDS[arguments.command](services, arguments)
    except ConflictError as error:
        log.warning("another run holds it", extra={"reason": error.detail})
        return 3
    except EngineError as error:
        log.error("failed", extra={"reason": error.detail})
        return 1


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    arguments = parser().parse_args(argv)
    if arguments.arxiv_categories:
        arguments.arxiv_category += [c for c in arguments.arxiv_categories.split(",") if c]
    if (
        arguments.source == "arxiv"
        and arguments.command in {"discover", "backfill"}
        and not arguments.arxiv_category
    ):
        parser().error("discovering from arxiv needs at least one --arxiv-category")
    return arguments


def main(argv: list[str] | None = None) -> int:
    arguments = parse(argv)
    settings = runtime.start(arguments)
    try:
        with request_context(f"ingest-{uuid4().hex}", arguments.correlation_id):
            return asyncio.run(run(settings, arguments))
    except Exception:
        log.exception("ingest command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
