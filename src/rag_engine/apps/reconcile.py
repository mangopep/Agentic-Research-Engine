"""`python -m rag_engine.apps.reconcile`: remove unused objects and report missing ones, then exit.

Exit status 2 means a recorded document has no content: restore it or ingest it again.
"""

import asyncio
import logging
import sys

from rag_engine.adapters.postgres import DocumentStore
from rag_engine.apps import runtime, telemetry
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import ObservedStore, store_from
from rag_engine.engine.services.vault import DocumentVault

log = logging.getLogger("rag_engine.reconcile")


async def reconcile(settings: Settings) -> int:
    instruments = telemetry.configure(settings.otlp_endpoint, "rag-reconcile")
    store = store_from(settings, on_retry=instruments.storage_retried)
    if store is None:
        log.error("object storage is not configured")
        await instruments.close()
        return 1
    database = runtime.database_from(settings)
    await database.open()
    missing = 0
    try:
        documents = DocumentStore(database)
        vault = DocumentVault(ObservedStore(store, instruments), documents)
        for collection_id in await documents.collection_ids():
            result = await vault.reconcile(collection_id)
            instruments.reconciled(len(result.removed), len(result.missing))
            missing += len(result.missing)
            log.info(
                "reconciled",
                extra={
                    "collection_id": str(collection_id),
                    "removed": len(result.removed),
                    "discarded_uploads": result.discarded,
                    "missing": list(result.missing[:20]),
                },
            )
    finally:
        await database.close()
        await store.close()
        await instruments.close()
    return 2 if missing else 0


def main(argv: list[str] | None = None) -> int:
    settings = runtime.start(runtime.argument_parser(__doc__ or "").parse_args(argv))
    try:
        return asyncio.run(reconcile(settings))
    except Exception:
        log.exception("reconciliation failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
