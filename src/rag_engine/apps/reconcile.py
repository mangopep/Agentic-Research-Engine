"""`python -m rag_engine.apps.reconcile`: remove unused objects and report missing ones, then exit.

One bounded pass that is safe to repeat, so a scheduler can run it. The result is recorded in
the database; the worker reports it as metrics. Exit status:

0  every collection was checked, or was busy and will be checked next time
1  the pass, or at least one collection, failed: run it again
2  a recorded document has no content: restore it or ingest it again
"""

import asyncio
import logging
import sys
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

from rag_engine.adapters.postgres import DocumentStore
from rag_engine.apps import runtime, telemetry
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores, ObservedStore
from rag_engine.engine.core.context import request_context
from rag_engine.engine.core.documents import ReconciliationRun
from rag_engine.engine.core.errors import ConflictError, EngineError, StorageNotConfiguredError
from rag_engine.engine.services.vault import DocumentVault

log = logging.getLogger("rag_engine.reconcile")

# A busy collection is asked for rather than skipped: new saves pause for at most this long while
# the ones in flight finish. A collection still in use after it is skipped and counted as before.
PRIORITY_WAIT = timedelta(seconds=30)


async def reconcile_all(
    vault: DocumentVault, documents: DocumentStore, wait: timedelta = PRIORITY_WAIT
) -> ReconciliationRun:
    """Check every collection. A busy or failing one does not stop the others."""
    total = ReconciliationRun()
    for collection_id in await documents.collection_ids():
        extra = {"collection_id": str(collection_id)}
        try:
            result = await vault.reconcile(collection_id, wait=wait)
        except ConflictError:
            log.info("collection is in use; skipped", extra=extra)
            total = replace(total, skipped=total.skipped + 1)
        except StorageNotConfiguredError as error:
            # Nothing can have been stored for it. Content that is recorded but unreachable is not
            # something to hide: that counts as a failure.
            if await documents.referenced_object_keys(collection_id):
                log.error("recorded content has no trust group", extra=extra | {"reason": error.detail})
                total = replace(total, failed=total.failed + 1)
            else:
                log.info("collection has no trust group and no content; skipped", extra=extra)
        except EngineError as error:
            log.warning("collection could not be reconciled", extra=extra | {"reason": error.detail})
            total = replace(total, failed=total.failed + 1)
        else:
            log.info(
                "reconciled",
                extra=extra
                | {
                    "removed": len(result.removed),
                    "discarded_uploads": result.discarded,
                    "missing": list(result.missing[:20]),
                },
            )
            total = replace(
                total,
                removed=total.removed + len(result.removed),
                missing=total.missing + len(result.missing),
                discarded=total.discarded + result.discarded,
            )
    return total


async def reconcile(settings: Settings) -> int:
    instruments = telemetry.configure(settings.otlp_endpoint, "rag-reconcile")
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
        return 1
    await database.open()
    try:
        total = await reconcile_all(DocumentVault(stores, documents), documents)
        await documents.record_reconciliation(total)
    finally:
        await database.close()
        await stores.close()
        await instruments.close()
    if total.missing:
        return 2
    return 1 if total.failed else 0


def main(argv: list[str] | None = None) -> int:
    arguments = runtime.argument_parser(__doc__ or "").parse_args(argv)
    settings = runtime.start(arguments)
    try:
        # The identifier ties its logs and spans together.
        with request_context(f"reconcile-{uuid4().hex}", arguments.correlation_id):
            return asyncio.run(reconcile(settings))
    except Exception:
        log.exception("reconciliation failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
