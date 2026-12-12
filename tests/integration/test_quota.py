"""Byte quotas on real PostgreSQL and a real object store (REQ-83).

Criteria, fixed before the first run:

* A collection with a quota accepts content until the bytes stored reach it, refuses the rest with
  `StorageQuotaError`, and never goes over, even with several saves at once.
* A refused save leaves no record and no object, and everything accepted before stays readable.
* The same content is counted once. Deleting a document gives its bytes back; raising the quota
  allows new saves; lowering it below current use removes nothing and refuses new content.
* A version recorded without a size gets its real size from reconciliation.
* Setting a quota is recorded in the storage audit, and the alert rules fire on the real metrics names.

Run with `make test-stack`.
"""

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from test_storage import Services, run
from test_storage import services as services

from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import StorageQuotaError
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack

KIB = 1024


async def one(data: bytes) -> AsyncIterator[bytes]:
    yield data


def describe_for(collection: UUID, name: str, *, size: int = 0):  # type: ignore[no-untyped-def]
    def describe(ref: ObjectRef) -> NewVersion:
        return NewVersion(
            collection,
            "quota",
            name,
            ref.sha256,
            "p",
            "c",
            datetime.now(UTC),
            object_key=ref.key,
            size_bytes=size,
        )

    return describe


def content(size: int) -> bytes:
    return os.urandom(size - 16) + uuid4().bytes


def test_a_collection_never_goes_over_its_quota_and_gives_bytes_back_when_documents_go(
    services: Services,
) -> None:
    async def scenario() -> None:
        database = Database(**services.database(), timeout=10)
        await database.open()
        documents = DocumentStore(database, max_pause_seconds=5.0)
        stores = services.stores(documents)
        refused: list[int] = []
        vault = DocumentVault(stores, documents, quota_refused=lambda: refused.append(1))
        collection = await documents.ensure_collection(f"quota-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "quota-test")
        store = await stores.for_collection(collection, StoreRole.READ_WRITE)

        async def save(name: str, data: bytes) -> tuple[ObjectRef, UUID]:
            ref, registered = await vault.save(collection, one(data), describe_for(collection, name))
            return ref, registered.document_id

        async def usage() -> int:
            return (await documents.storage_usage(collection)).used_bytes

        # No quota: nothing is refused and sizes are recorded.
        first = content(4 * KIB)
        ref1, doc1 = await save("a", first)
        assert await usage() == 4 * KIB
        assert (await documents.storage_usage(collection)).max_bytes is None

        # A quota of 10 KiB: a second 4 KiB fits, a third does not.
        await documents.set_quota(collection, 10 * KIB, "quota-test")
        ref2, _ = await save("b", content(4 * KIB))
        assert await usage() == 8 * KIB
        third = content(4 * KIB)
        with pytest.raises(StorageQuotaError):
            await save("c", third)
        assert refused == [1]
        assert (
            await store.stat(ObjectRef(collection, hashlib.sha256(third).hexdigest())) is None
        )  # no object left
        assert await usage() == 8 * KIB  # no record
        for ref, data in ((ref1, first),):
            assert b"".join([piece async for piece in store.get(ref)]) == data  # earlier content intact

        # The same bytes again are counted once, even at the edge.
        await save("a-again", first)
        assert await usage() == 8 * KIB

        # Several saves at once cannot pass the limit together: 2 KiB left, five 1 KiB saves, at most 2 fit.
        results = await asyncio.gather(
            *(save(f"p{i}", content(KIB)) for i in range(5)), return_exceptions=True
        )
        accepted = [r for r in results if not isinstance(r, BaseException)]
        assert len(accepted) == 2, results
        assert all(isinstance(r, StorageQuotaError) for r in results if isinstance(r, BaseException))
        assert await usage() == 10 * KIB  # exactly at the quota, never over

        # At the quota nothing new is accepted, and the refusal comes before anything is written.
        before = len(refused)
        with pytest.raises(StorageQuotaError):
            await save("d", content(KIB))
        assert len(refused) == before + 1

        # Recovery by deletion: delete a document, its bytes are free at once.
        await documents.delete(doc1)
        assert await usage() == 6 * KIB
        await save("e", content(4 * KIB))
        assert await usage() == 10 * KIB

        # Raising the quota allows more; lowering it below use removes nothing and refuses new content.
        await documents.set_quota(collection, 100 * KIB, "quota-test")
        await save("f", content(4 * KIB))
        await documents.set_quota(collection, 1 * KIB, "quota-test")
        with pytest.raises(StorageQuotaError):
            await save("g", content(KIB))
        assert await usage() == 14 * KIB  # nothing was removed
        _ = [piece async for piece in store.get(ref2)]
        await documents.set_quota(collection, None, "quota-test")
        await save("h", content(4 * KIB))  # no limit again

        # Every change was audited.
        async with database.transaction() as connection:
            actions = [
                r["action"]
                for r in await connection.fetch(
                    "SELECT action FROM storage_audit "
                    "WHERE collection_id = $1 AND action LIKE 'quota=%' ORDER BY id",
                    collection,
                )
            ]
        assert actions == [f"quota={10 * KIB}", f"quota={100 * KIB}", f"quota={KIB}", "quota=none"]

        # Nothing is lost or dangling after all of it.
        later = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        assert (await later.reconcile(collection)).missing == ()
        await stores.close()
        await database.close()

    run(scenario())


def test_a_version_recorded_without_a_size_gets_it_from_reconciliation(services: Services) -> None:
    async def scenario() -> None:
        database = Database(**services.database(), timeout=10)
        await database.open()
        documents = DocumentStore(database, max_pause_seconds=5.0)
        stores = services.stores(documents)
        collection = await documents.ensure_collection(f"quota-size-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "quota-test")
        store = await stores.for_collection(collection, StoreRole.READ_WRITE)
        data = content(3 * KIB)
        stored = await store.put(collection, one(data))
        # As a version recorded before sizes were kept: object_key set, size 0.
        await documents.register_version(
            NewVersion(
                collection,
                "quota",
                "legacy",
                stored.ref.sha256,
                "p",
                "c",
                datetime.now(UTC),
                object_key=stored.ref.key,
            )
        )
        assert (await documents.storage_usage(collection)).used_bytes == 0
        await DocumentVault(stores, documents).reconcile(collection)
        assert (await documents.storage_usage(collection)).used_bytes == 3 * KIB
        await stores.close()
        await database.close()

    run(scenario())


def test_the_alert_rules_fire_on_the_metrics_the_application_emits(services: Services) -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    output = services.compose(
        "run", "--rm", "--no-deps", "--entrypoint", "promtool",
        "-v", f"{root / 'deploy/observability/alerts.yaml'}:/t/alerts.yaml:ro",
        "-v", f"{root / 'tests/integration/alerts_quota.test.yaml'}:/t/test.yaml:ro",
        "prometheus", "test", "rules", "/t/test.yaml",
    )  # fmt: skip
    assert "SUCCESS" in output, output
