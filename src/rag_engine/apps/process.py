"""`python -m rag_engine.apps.process run|requeue-failed --collection NAME`: processing.

`run` finds the stored versions of a collection that have no chunks yet, makes one job for each (the key is
the version, so running it again makes no second job), and works those jobs: read, extract, chunk,
embed, save.
It is one bounded pass, safe to repeat, so a scheduler only calls it.

`requeue-failed` puts failed versions back, for an operator who has fixed what failed them (a smaller chunk
size, a model that is back, an extractor fixed). It names who and why in the admin audit.

Exit status: 0 done, 1 failed, 2 a setting is missing (the embedding server's address).
"""

import argparse
import asyncio
import logging
import sys
import time
from dataclasses import dataclass
from uuid import uuid4

from rag_engine.adapters.jats import JatsExtractor
from rag_engine.adapters.ollama import OllamaEmbeddings
from rag_engine.adapters.pdf import IsolatedPdfExtractor
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.apps import runtime, telemetry
from rag_engine.apps.config import Settings
from rag_engine.apps.embedding import ObservedChunker, ObservedProvider
from rag_engine.apps.storage import GroupStores, ObservedStore
from rag_engine.engine.core.chunking import ChunkingConfig
from rag_engine.engine.core.context import request_context
from rag_engine.engine.core.embedding import EmbeddingLimits
from rag_engine.engine.core.errors import ConflictError, EngineError
from rag_engine.engine.core.extraction import ExtractedDocument
from rag_engine.engine.core.processing import PROCESS_KIND
from rag_engine.engine.services.chunker import Chunker
from rag_engine.engine.services.embedder import Embedder
from rag_engine.engine.services.ingestion import process_one
from rag_engine.engine.services.processing import ProcessingHandler

log = logging.getLogger("rag_engine.process")

PARSERS = "pypdf+jats"
MAX_ATTEMPTS = 5
ENQUEUE_BATCH = 500


@dataclass
class Services:
    database: Database
    documents: DocumentStore
    stores: GroupStores
    queue: JobQueue
    handler: ProcessingHandler
    provider: OllamaEmbeddings
    instruments: telemetry.Telemetry

    async def close(self) -> None:
        await self.provider.aclose()
        await self.stores.close()
        await self.database.close()
        await self.instruments.close()


def extract(content: bytes, kind: str) -> ExtractedDocument:
    """Blocking; the handler runs it in a thread. A PDF is read in a separate process with a time limit."""
    if kind == "pdf":
        return IsolatedPdfExtractor(timeout=300).extract(content, "application/pdf")
    return JatsExtractor().extract(content, "application/xml")


async def build(settings: Settings) -> Services | None:
    instruments = telemetry.configure(settings.otlp_endpoint, "rag-process")
    if not settings.ollama_url:
        log.error("the embedding server is not configured (set RAG_OLLAMA_URL)")
        await instruments.close()
        return None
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
    provider = await OllamaEmbeddings.connect(
        settings.ollama_url,
        settings.embedding_model,
        document_prefix=settings.embedding_document_prefix,
        query_prefix=settings.embedding_query_prefix,
    )
    model = provider.model
    config = ChunkingConfig(
        max_tokens=min(512, model.max_input_tokens), target_tokens=400, overlap_ratio=0.15
    )
    embedder = Embedder(
        ObservedProvider(provider, instruments), EmbeddingLimits(max_items=16, max_tokens=8192)
    )
    handler = ProcessingHandler(
        stores,
        documents,
        extract,
        ObservedChunker(Chunker(model.tokenizer, config), instruments),
        embedder,
        model.identity,
        PARSERS,
    )
    return Services(database, documents, stores, JobQueue(database), handler, provider, instruments)


async def run(services: Services, arguments: argparse.Namespace) -> int:
    collection = await services.documents.ensure_collection(arguments.collection)
    await services.documents.trust_group(collection)  # refuse early if the collection has no group
    for document_id, version_id in await services.documents.unactivated_versions(collection):
        await services.documents.activate(document_id, version_id)  # a crash, or a newest version that failed
    made = 0
    while True:
        batch = await services.documents.pending_versions(collection, ENQUEUE_BATCH)
        fresh = 0
        for version_id in batch:
            _, created = await services.queue.enqueue(
                PROCESS_KIND,
                f"process:{version_id}",
                {"version_id": str(version_id), "collection_id": str(collection)},
                max_attempts=MAX_ATTEMPTS,
            )
            fresh += created
        made += fresh
        if fresh == 0 or len(batch) < ENQUEUE_BATCH:
            break
    mine = {"collection_id": str(collection)}
    deadline = time.monotonic() + arguments.seconds
    done = 0
    results: dict[str, int] = {}
    while done < arguments.max_versions and time.monotonic() < deadline:
        started = time.monotonic()
        with services.instruments.span("rag.process.version") as span:
            outcome = await process_one(
                services.queue, services.handler, [PROCESS_KIND], arguments.lease_seconds, mine
            )
            span.set_attribute("rag.outcome", outcome or "none-due")
        if outcome is None:
            break
        services.instruments.processing_job(
            outcome.split(":")[0] if outcome.startswith("failed") else outcome, time.monotonic() - started
        )
        results[outcome] = results.get(outcome, 0) + 1
        done += 1
        log.info("version processed", extra={"outcome": outcome})
    log.info(
        "processed", extra={"enqueued": made, "versions": done, **{f"n_{k}": v for k, v in results.items()}}
    )
    return 0


async def requeue_failed(services: Services, arguments: argparse.Namespace) -> int:
    if not (arguments.actor and arguments.reason):
        log.error("a requeue needs --actor and --reason")
        return 1
    collection = await services.documents.ensure_collection(arguments.collection)
    moved = await services.documents.requeue_failed_versions(
        collection,
        failure_prefix=arguments.failure_prefix or "",
        actor=arguments.actor,
        reason=arguments.reason,
    )
    log.warning("failed versions requeued", extra={"versions": moved, "actor": arguments.actor})
    return 0


COMMANDS = {"run": run, "requeue-failed": requeue_failed}


def parser() -> argparse.ArgumentParser:
    p = runtime.argument_parser(__doc__ or "")
    p.add_argument("command", choices=sorted(COMMANDS))
    p.add_argument("--collection", default="default", help="the collection (it needs a trust group)")
    p.add_argument("--max-versions", type=int, default=1000)
    p.add_argument("--seconds", type=float, default=600)
    p.add_argument("--lease-seconds", type=float, default=900)
    p.add_argument("--actor", help="requeue-failed: who (recorded)")
    p.add_argument("--reason", help="requeue-failed: why (recorded)")
    p.add_argument("--failure-prefix", help="requeue-failed: only versions whose failure starts with this")
    return p


async def main_async(settings: Settings, arguments: argparse.Namespace) -> int:
    services = await build(settings)
    if services is None:
        return 2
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
    settings = runtime.start(arguments)
    try:
        with request_context(f"process-{uuid4().hex}", arguments.correlation_id):
            return asyncio.run(main_async(settings, arguments))
    except Exception:
        log.exception("process command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
