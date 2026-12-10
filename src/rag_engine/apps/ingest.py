"""`python -m rag_engine.apps.ingest discover|work|revalidate --source pmc|arxiv ...`

The commands a scheduler runs. Each is one bounded pass that is safe to repeat, so a DAG task only
calls it and holds no logic of its own.

discover    read the source from its checkpoint and commit its jobs and the new checkpoint together
work        run due ingestion jobs until none is due, or a limit is reached
revalidate  ask the source again about documents not verified recently, then finish pending remediation

Exit status: 0 done, 1 failed (run it again), 3 another run holds what this one needs (try later).
"""

import argparse
import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

from rag_engine.adapters.arxiv.client import ArxivClient, ClientConfig
from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.adapters.pmc.source import PmcConfig, PmcSource
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.ingestion import IngestionStore
from rag_engine.adapters.postgres.metadata import MetadataStore
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.apps import runtime, telemetry
from rag_engine.apps.config import Settings
from rag_engine.apps.source_telemetry import SourceObserver
from rag_engine.apps.storage import GroupStores, ObservedStore
from rag_engine.engine.core.context import request_context
from rag_engine.engine.core.errors import ConflictError, EngineError
from rag_engine.engine.core.ingestion import INGEST_KIND
from rag_engine.engine.core.rights import RightsPolicy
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

    async def close(self) -> None:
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
    rights = ContentRights(
        policy_from(settings),
        RightsStore(database),
        DocumentDeletionSink(documents, stores),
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
    )


async def discover(services: Services, arguments: argparse.Namespace) -> int:
    collection = await services.documents.ensure_collection(arguments.collection)
    await services.documents.trust_group(collection)  # refuse early if the collection has no group
    outcome = await DiscoveryRunner(services.source, services.ingestion, collection).run()
    log.info(
        "discovered",
        extra={
            "created": outcome.created,
            "existing": outcome.existing,
            "rejected": len(outcome.report.rejected),
            "truncated": outcome.report.truncated,
        },
    )
    return 0


async def work(services: Services, arguments: argparse.Namespace) -> int:
    deadline = time.monotonic() + arguments.seconds
    done = 0
    while done < arguments.max_jobs and time.monotonic() < deadline:
        outcome = await process_one(services.queue, services.handler, [INGEST_KIND], arguments.lease_seconds)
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


COMMANDS = {"discover": discover, "work": work, "revalidate": revalidate}


def parser() -> argparse.ArgumentParser:
    p = runtime.argument_parser(__doc__ or "")
    p.add_argument("command", choices=sorted(COMMANDS))
    p.add_argument("--source", choices=["pmc", "arxiv"], required=True)
    p.add_argument("--collection", default="default", help="the collection (it needs a trust group)")
    p.add_argument("--max-documents", type=int, default=1000)
    p.add_argument("--max-scan-keys", type=int, default=50_000, help="pmc: keys read per run")
    p.add_argument("--arxiv-category", action="append", default=[], help="arxiv: repeat for several")
    p.add_argument("--max-jobs", type=int, default=1000, help="work: jobs per run")
    p.add_argument("--seconds", type=float, default=600, help="work: time per run")
    p.add_argument("--lease-seconds", type=float, default=300)
    p.add_argument("--older-than-hours", type=float, default=24, help="revalidate")
    p.add_argument("--limit", type=int, default=1000, help="revalidate: documents per run")
    return p


async def run(settings: Settings, arguments: argparse.Namespace) -> int:
    services = await build(settings, arguments)
    if services is None:
        return 1
    try:
        return await COMMANDS[arguments.command](services, arguments)
    except ConflictError as error:
        log.warning("another run holds it", extra={"reason": error.detail})
        return 3
    except EngineError as error:
        log.error("failed", extra={"reason": error.detail})
        return 1
    finally:
        await services.close()


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    if arguments.source == "arxiv" and arguments.command == "discover" and not arguments.arxiv_category:
        parser().error("discovering from arxiv needs at least one --arxiv-category")
    settings = runtime.start(arguments)
    try:
        with request_context(f"ingest-{uuid4().hex}", arguments.correlation_id):
            return asyncio.run(run(settings, arguments))
    except Exception:
        log.exception("ingest command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
