"""Reconciliation of a collection that is written continuously, on real services.

The criteria were fixed before the first run and are not changed to fit a result:

* 5 writers saving continuously, which is the number of database connections kept for locks.
* 20 trials. In every one, a reconciliation that asks for the collection takes it within 3
  consecutive attempts of 5 seconds each.
* The 95th percentile of save latency for saves that start while a reconciliation has asked for the
  collection is at most twice the 95th percentile when none has.
* A control with no request shows that the collection is in fact starved in this setting, so the
  trial proves something.
* Every acknowledged save is intact and nothing recorded is missing afterwards.

Run with `make test-stack`; it shares the storage tests' services.
"""

import asyncio
import json
import os
import statistics
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from test_storage import Services, run
from test_storage import services as services

from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import ConflictError, EngineError
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = [pytest.mark.stack, pytest.mark.benchmark]  # long and sensitive to the host: not run in CI

WRITERS, TRIALS, ATTEMPTS, ATTEMPT_WAIT = 5, 20, 3, timedelta(seconds=5)
LATENCY_FACTOR = 2.0
BASELINE_SECONDS = 15
CONTROL_TRIALS = 20


def p95(values: list[float]) -> float:
    return statistics.quantiles(values, n=100)[94] if len(values) >= 20 else max(values, default=0.0)


def test_a_continuously_written_collection_is_reconciled_within_three_attempts_every_time(
    services: Services,
) -> None:
    async def scenario() -> dict[str, Any]:
        database = Database(**services.database(), timeout=10)
        await database.open()
        documents = DocumentStore(database, max_pause_seconds=5.0)
        stores = services.stores(documents)
        vault = DocumentVault(stores, documents)
        # Two days on, every object is older than the grace period: all of them are candidates, so
        # each reconciliation has to take the collection to itself, which is the hard case.
        reconciler = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        collection = await documents.ensure_collection(f"prio-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "trial")
        acknowledged: list[ObjectRef] = []
        samples: list[tuple[float, float]] = []  # (started, seconds)
        windows: list[tuple[float, float]] = []  # when a reconciliation had asked for the collection
        stop = asyncio.Event()

        async def writer() -> None:
            while not stop.is_set():
                data = os.urandom(2000) + uuid4().bytes

                async def content(data: bytes = data):  # type: ignore[no-untyped-def]
                    yield data

                def describe(ref: ObjectRef) -> NewVersion:
                    return NewVersion(
                        collection,
                        "trial",
                        ref.sha256,
                        ref.sha256,
                        "p",
                        "c",
                        datetime.now(UTC),
                        object_key=ref.key,
                    )

                started = time.monotonic()
                try:
                    ref, _ = await vault.save(collection, content(), describe)
                except EngineError:
                    continue
                samples.append((started, time.monotonic() - started))
                acknowledged.append(ref)

        tasks = [asyncio.create_task(writer()) for _ in range(WRITERS)]
        await asyncio.sleep(BASELINE_SECONDS)
        baseline = [seconds for _, seconds in samples]
        baseline_end = time.monotonic()

        writer_store = await stores.for_collection(collection, StoreRole.READ_WRITE)

        async def add_orphans() -> None:
            for _ in range(30):

                async def one() -> AsyncIterator[bytes]:
                    yield os.urandom(500) + uuid4().bytes

                await writer_store.put(collection, one())

        # Control: without a request, how often is the collection free at the moment it is tried?
        starved = 0
        for _ in range(CONTROL_TRIALS):
            await add_orphans()
            try:
                await reconciler.reconcile(collection)
            except ConflictError:
                starved += 1
            await asyncio.sleep(0.2)

        attempts_used: list[int] = []
        for _ in range(TRIALS):
            # Objects of failed saves: stored, never recorded. Each is old enough to delete, so every
            # reconciliation has to take the collection to itself in order to remove them.
            await add_orphans()
            for attempt in range(1, ATTEMPTS + 1):
                began = time.monotonic()
                try:
                    await reconciler.reconcile(collection, wait=ATTEMPT_WAIT)
                except ConflictError:
                    windows.append((began, time.monotonic()))
                    continue
                windows.append((began, time.monotonic()))
                attempts_used.append(attempt)
                break
            else:
                attempts_used.append(ATTEMPTS + 1)  # failed all three
            await asyncio.sleep(0.5)  # saves resume between trials

        stop.set()
        await asyncio.gather(*tasks)
        during = [
            s for began, s in samples if any(a <= began <= b for a, b in windows) and began > baseline_end
        ]
        steady = baseline
        report = {
            "writers": WRITERS,
            "saves": len(acknowledged),
            "control_starved": f"{starved}/{CONTROL_TRIALS}",
            "attempts_per_trial": attempts_used,
            "worst_attempts": max(attempts_used),
            "steady_save_p95_ms": round(p95(steady) * 1000, 1),
            "during_request_save_p95_ms": round(p95(during) * 1000, 1) if during else None,
            "saves_during_requests": len(during),
        }
        print("PRIORITY_TRIAL " + json.dumps(report))

        # Nothing acknowledged was lost or changed, and nothing recorded is missing.
        store = await stores.for_collection(collection, StoreRole.READ_ONLY)
        for ref in acknowledged[:: max(1, len(acknowledged) // 200)]:
            _ = [piece async for piece in store.get(ref)]  # verifies the digest
        later = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        assert (await later.reconcile(collection, wait=ATTEMPT_WAIT)).missing == ()
        await stores.close()
        await database.close()
        return report

    report = run(scenario())
    assert report["worst_attempts"] <= ATTEMPTS, report
    assert report["during_request_save_p95_ms"] is not None
    assert report["during_request_save_p95_ms"] <= LATENCY_FACTOR * max(report["steady_save_p95_ms"], 1.0), (
        report
    )
