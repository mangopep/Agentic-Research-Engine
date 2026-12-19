"""`python -m rag_engine.apps.index sync|status|rebuild`: the search index, derived from PostgreSQL.

`sync` makes the index equal to what PostgreSQL says is searchable: it removes what must not be there (a
withdrawn version, a deleted document, an old version a newer one replaced, a chunk whose rights were
narrowed) and writes what is missing. One bounded pass, safe to repeat and to run after any crash, so a
scheduler only calls it. `--collection NAME` limits it to one collection.

`status` compares, per collection, what should be indexed with what the index holds, and changes nothing.

`rebuild` fills a new generation of the index from PostgreSQL while the alias still serves the old one, checks
that it holds exactly what should be there, then moves the alias in one call and keeps the old generation
unless `--retire-old` is given. Searches never see a half-filled index. Use it after a mapping change.

Exit status: 0 done, 1 failed or incomplete (run it again), 2 a setting is missing.
"""

import argparse
import asyncio
import logging
import sys
from uuid import UUID, uuid4

from rag_engine.adapters.ollama import OllamaEmbeddings
from rag_engine.adapters.opensearch import mapping
from rag_engine.adapters.opensearch.index import OpenSearchIndex
from rag_engine.adapters.postgres import DocumentStore
from rag_engine.adapters.postgres.index_source import PostgresIndexSource
from rag_engine.apps import runtime
from rag_engine.apps.config import Settings
from rag_engine.apps.search_settings import index_config
from rag_engine.engine.core.context import request_context
from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.services.index_sync import IndexSync

log = logging.getLogger("rag_engine.index")


async def run(settings: Settings, arguments: argparse.Namespace) -> int:
    config = index_config(settings, writer=True)
    if config is None or not settings.ollama_url:
        log.error(
            "the search index or the embedding server is not configured (RAG_OPENSEARCH_*, RAG_OLLAMA_URL)"
        )
        return 2
    database = runtime.database_from(settings)
    documents = DocumentStore(database)
    await database.open()
    provider = await OllamaEmbeddings.connect(
        settings.ollama_url,
        settings.embedding_model,
        document_prefix=settings.embedding_document_prefix,
        query_prefix=settings.embedding_query_prefix,
    )
    index = OpenSearchIndex(config, provider.model)
    try:
        source = PostgresIndexSource(database)
        collections = [await documents.ensure_collection(name) for name in arguments.collection] or None
        if arguments.command == "rebuild":
            return await rebuild(settings, index, source, provider.model.identity, arguments)
        await index.ensure()
        sync = IndexSync(source, index, provider.model.identity)
        if arguments.command == "status":
            return await status(sync, source, collections)
        reports = await sync.sync_all(collections)
        incomplete = [r for r in reports if not r.complete]
        log.info(
            "index pass finished",
            extra={"collections": len(reports), "added": sum(r.added for r in reports),
                   "removed": sum(r.removed for r in reports), "incomplete": len(incomplete)},
        )  # fmt: skip
        return 1 if incomplete else 0
    finally:
        await index.aclose()
        await provider.aclose()
        await database.close()


async def status(sync: IndexSync, source: PostgresIndexSource, collections: list[UUID] | None) -> int:
    """Per collection: what should be indexed, what is, and the difference. Exit 1 if they differ."""
    differs = 0
    for collection_id in collections or await source.collections_to_index():
        wanted, held, missing, extra = await sync.compare(collection_id)
        differs += bool(missing or extra)
        log.info(
            "collection",
            extra={"collection": str(collection_id), "should_be_indexed": wanted, "indexed": held,
                   "missing": missing, "extra": extra},
        )  # fmt: skip
    return 1 if differs else 0


async def rebuild(
    settings: Settings,
    index: OpenSearchIndex,
    source: PostgresIndexSource,
    model: str,
    arguments: argparse.Namespace,
) -> int:
    old = await index.current()
    generation = await index.generation() + 1
    name = await index.create_generation(generation)
    config = index_config(settings, writer=True)
    if config is None:
        return 2
    builder = OpenSearchIndex(config, index.model, target=name)  # the same model, another target
    try:
        reports = await IndexSync(source, builder, model).sync_all()
    finally:
        await builder.aclose()
    wanted = sum(r.wanted for r in reports)
    held = await index.count_of(name)
    if any(not r.complete for r in reports) or held != wanted:
        log.error("the new index does not hold what it should; the alias was not moved",
                  extra={"index": name, "wanted": wanted, "held": held})  # fmt: skip
        return 1
    await index.swap(old, name)
    if old and arguments.retire_old:
        await index.retire(old)
    log.info("index rebuilt", extra={"index": name, "chunks": wanted, "alias": mapping.ALIAS})
    return 0


def parser() -> argparse.ArgumentParser:
    p = runtime.argument_parser(__doc__ or "")
    p.add_argument("command", choices=["sync", "status", "rebuild"])
    p.add_argument("--collection", action="append", default=[], help="limit to this collection (repeatable)")
    p.add_argument("--retire-old", action="store_true", help="rebuild: delete the previous generation")
    return p


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    settings = runtime.start(arguments)
    try:
        with request_context(f"index-{uuid4().hex}", arguments.correlation_id):
            return asyncio.run(run(settings, arguments))
    except EngineError as error:
        log.error("the index pass failed", extra={"reason": error.detail})
        return 1
    except Exception:
        log.exception("index command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
