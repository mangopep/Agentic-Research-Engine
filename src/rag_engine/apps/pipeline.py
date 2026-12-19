"""`python -m rag_engine.apps.pipeline`: keeps stored documents turning into searchable passages.

One loop, forever, until asked to stop: for each collection, read, chunk and embed what is stored but not yet
processed (`process run`), then make the search index equal what PostgreSQL says is searchable (`index sync`).
Both steps are safe to repeat and bounded, so this is only a scheduler: a crash, a restart or two copies of it
cost nothing but time, and everything it does can be seen in the document list.

It is what makes an uploaded file show up in answers a minute later without anyone running a command. Airflow
does the same for bulk ingestion; this loop is for a person working with their own papers.

Health: a file is touched after every pass that finished; `--healthcheck` exits 0 while the file is fresh.
"""

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from uuid import uuid4

from rag_engine.adapters.opensearch.index import OpenSearchIndex
from rag_engine.adapters.postgres.index_source import PostgresIndexSource
from rag_engine.apps import process, runtime
from rag_engine.apps.config import Settings
from rag_engine.apps.search_settings import index_config
from rag_engine.engine.core.context import request_context
from rag_engine.engine.core.errors import ConflictError, DependencyUnavailableError, EngineError
from rag_engine.engine.services.index_sync import IndexSync

log = logging.getLogger("rag_engine.pipeline")

HEARTBEAT = Path("/tmp/pipeline-heartbeat")  # noqa: S108  # inside the container; one file, no secrets
PASS_SECONDS = 10.0


def beat(heartbeat: Path, *, healthy: bool) -> None:
    """One tiny local file operation, quick enough to run on the event loop."""
    if healthy:
        heartbeat.touch()
    else:
        heartbeat.unlink(missing_ok=True)


def is_fresh(heartbeat: Path, max_age: float) -> bool:
    try:
        return time.time() - heartbeat.stat().st_mtime <= max_age
    except OSError:
        return False


async def one_pass(services: process.Services, sync: IndexSync, seconds: float) -> dict[str, int]:
    """Every collection once. A collection that cannot be processed (no trust group yet, a store that is
    down) is skipped and reported, and the others go on."""
    done = {"collections": 0, "failed": 0}
    async with services.database.transaction() as connection:
        rows = await connection.fetch("SELECT id, name FROM collections ORDER BY created_at")
    for row in rows:
        arguments = argparse.Namespace(
            collection=row["name"], max_versions=200, seconds=seconds, lease_seconds=900
        )
        try:
            await process.run(services, arguments)
            await sync.sync_collection(row["id"])
            done["collections"] += 1
        except ConflictError:
            log.info("another run holds the collection", extra={"collection": row["name"]})
        except EngineError as error:
            done["failed"] += 1
            log.warning(
                "the collection could not be processed this pass",
                extra={"collection": row["name"], "reason": error.detail[:200]},
            )
    return done


async def until_available[T](
    open_: Callable[[], Awaitable[T]], stop: asyncio.Event, heartbeat: Path, wait: float = PASS_SECONDS
) -> T | None:
    """Keep trying while a dependency (the model server, the search index) is down, instead of dying.

    The process stays up and reports itself unhealthy meanwhile: a restart loop would say the same and hide
    the reason. Returns None only when asked to stop.
    """
    while not stop.is_set():
        try:
            return await open_()
        except DependencyUnavailableError as error:
            beat(heartbeat, healthy=False)
            log.warning("waiting for a dependency", extra={"reason": error.detail[:200]})
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=wait)
    return None


async def serve(settings: Settings, stop: asyncio.Event, heartbeat: Path = HEARTBEAT) -> int:
    config = index_config(settings, writer=True)
    if config is None:
        log.error("the search index is not configured (RAG_OPENSEARCH_*)")
        return 2
    services = await until_available(lambda: process.build(settings), stop, heartbeat)
    if services is None:
        return 2 if not stop.is_set() else 0
    index = OpenSearchIndex(config, services.provider.model)
    try:
        if await until_available(index.ensure, stop, heartbeat) is None and stop.is_set():
            return 0
        sync = IndexSync(PostgresIndexSource(services.database), index, services.provider.model.identity)
        log.info("started", extra={"version": runtime.VERSION})
        while not stop.is_set():
            started = time.monotonic()
            try:
                with request_context(f"pipeline-{uuid4().hex}", None):
                    outcome = await one_pass(services, sync, seconds=120)
                beat(heartbeat, healthy=True)
                if outcome["failed"]:
                    log.warning("a pass finished with failures", extra=outcome)
            except EngineError as error:  # the index or a dependency is down: say so, wait, try again
                beat(heartbeat, healthy=False)
                log.warning("a pass could not run", extra={"reason": error.detail[:200]})
            wait = max(1.0, PASS_SECONDS - (time.monotonic() - started))
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=wait)
        log.info("stopping")
        return 0
    finally:
        await index.aclose()
        await services.close()


def main(argv: list[str] | None = None) -> int:
    parser = runtime.argument_parser("Keep stored documents processed and indexed.")
    parser.add_argument("--healthcheck", action="store_true", help="exit 0 if a running pipeline is healthy")
    arguments = parser.parse_args(argv)
    if arguments.healthcheck:
        return 0 if is_fresh(HEARTBEAT, 6 * PASS_SECONDS + 120) else 1
    settings = runtime.start(arguments)

    async def run() -> int:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for number in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(number, stop.set)
        return await serve(settings, stop)

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
