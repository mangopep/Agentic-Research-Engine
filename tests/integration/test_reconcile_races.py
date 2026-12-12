"""Saving and reconciling the same content at the same time, on real services.

The dangerous case is an object that is old and unused (the leftover of a failed save) which a new
save stores again while a reconciliation is deleting it. The save must never be acknowledged with
its content gone. Pass criteria, fixed before the first run:

* 6 contents, each stored as an old orphan, then saved by writers while reconciliations run back to
  back, for 20 rounds.
* Every acknowledged save has its object present and its digest intact afterwards.
* Every recorded key has an object (reconciliation reports nothing missing).
* Deletions did happen. How often a deletion skipped an object because a save held it is reported,
  not required: it depends on timing.

Run with `make test-stack`.
"""

import asyncio
import json
import os
import random
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from test_storage import Services, run
from test_storage import services as services

from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import ConflictError, EngineError
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack

CONTENTS, ROUNDS, WRITERS = 6, 20, 4


def test_a_save_of_an_unused_object_being_deleted_is_never_acknowledged_without_its_content(
    services: Services,
) -> None:
    async def scenario() -> dict[str, int]:
        database = Database(**services.database(), timeout=10)
        await database.open()
        documents = DocumentStore(database, max_pause_seconds=5.0)
        stores = services.stores(documents)
        vault = DocumentVault(stores, documents)
        reconciler = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        collection = await documents.ensure_collection(f"races-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "races")
        store = await stores.for_collection(collection, StoreRole.READ_WRITE)
        acknowledged: list[ObjectRef] = []
        removed = busy = refused = 0

        for _ in range(ROUNDS):
            payloads = [os.urandom(3000) + uuid4().bytes for _ in range(CONTENTS)]

            async def one(data: bytes) -> AsyncIterator[bytes]:
                yield data

            for data in payloads:  # old orphans: stored, never recorded
                await store.put(collection, one(data))
            stop = asyncio.Event()

            async def reconcile_loop(stop: asyncio.Event = stop) -> None:
                nonlocal removed, busy
                while not stop.is_set():
                    try:
                        result = await reconciler.reconcile(collection)
                    except ConflictError:
                        continue
                    removed += len(result.removed)
                    busy += result.busy

            async def save(data: bytes) -> None:
                nonlocal refused
                # Saves arrive at different moments, so some meet a reconciliation before it has judged
                # the orphan and some after: both orders must be safe, and the first is what deletes.
                await asyncio.sleep(random.uniform(0, 0.15))  # noqa: S311  (timing jitter, not security)

                def describe(ref: ObjectRef) -> NewVersion:
                    return NewVersion(
                        collection,
                        "races",
                        ref.sha256,
                        ref.sha256,
                        "p",
                        "c",
                        datetime.now(UTC),
                        object_key=ref.key,
                    )

                try:
                    ref, _ = await vault.save(collection, one(data), describe)
                except EngineError:
                    refused += 1  # asked to try again: never acknowledged
                    return
                acknowledged.append(ref)

            loop_task = asyncio.create_task(reconcile_loop())
            await asyncio.gather(*(save(data) for data in payloads for _ in range(WRITERS)))
            stop.set()
            await loop_task

        for ref in acknowledged:
            assert await store.stat(ref) is not None, f"acknowledged save lost its object: {ref.key}"
        for ref in acknowledged[:: max(1, len(acknowledged) // 100)]:
            _ = [piece async for piece in store.get(ref)]  # the digest is verified at the end
        assert (await reconciler.reconcile(collection)).missing == ()
        await stores.close()
        await database.close()
        return {
            "acknowledged": len(acknowledged),
            "removed": removed,
            "skipped_busy": busy,
            "refused": refused,
        }

    report = run(scenario())
    print("RACE_TRIAL " + json.dumps(report))
    assert report["acknowledged"] > 0
    assert report["removed"] > 0, report  # deletions did happen
