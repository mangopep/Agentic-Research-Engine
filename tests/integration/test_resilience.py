"""Failure injection against a real SeaweedFS and PostgreSQL: a cut network, repeated unclean
restarts during writes, a full disk and a skewed clock. After each, acknowledged work is intact
and the system recovers without intervention beyond the failure being removed.

Run with `make test-stack`. Own Compose projects and ports; their volumes are removed afterwards.
"""

import asyncio
import contextlib
import hashlib
import os
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import botocore.auth
import pytest
import test_storage as support

# The same module-scoped stack as the storage tests, started by their fixture.
from test_storage import services  # noqa: F401

from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.engine.core import errors
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack

pieces, read, run, wait_until = support.pieces, support.read, support.run, support.wait_until


def test_a_cut_network_fails_in_bounded_time_and_recovers(services: support.Services) -> None:  # noqa: F811
    container = services.compose("ps", "-q", "objectstore").strip()
    network = f"{support.PROJECT}_storage"
    collection = uuid4()
    ref = run(services.store().put(collection, pieces(b"survives a cut"))).ref
    quick = services.store(timeout=1, max_attempts=2)
    subprocess.run(["docker", "network", "disconnect", network, container], check=True, capture_output=True)
    try:
        started = time.monotonic()
        with pytest.raises(errors.DependencyUnavailableError):
            run(quick.check())
        assert time.monotonic() - started < 15
        with pytest.raises(errors.DependencyUnavailableError):
            run(quick.put(collection, pieces(b"during the cut")))
    finally:
        subprocess.run(["docker", "network", "connect", network, container], check=True, capture_output=True)
    wait_until(lambda: run(services.store(timeout=2).check()))
    assert run(read(services.store(), ref)) == b"survives a cut"
    assert [i.ref for i in run(list_all(services.store(), collection))] == [
        ref
    ]  # the failed put left nothing


async def list_all(store: Any, collection: Any) -> list[Any]:
    return [item async for item in store.list(collection)]


def test_repeated_unclean_restarts_during_writes_lose_no_acknowledged_save(
    services: support.Services,  # noqa: F811
) -> None:
    async def scenario() -> None:
        database = Database(**services.database(), timeout=5)
        await database.open()
        documents = DocumentStore(database)
        stores = services.stores(documents)
        vault = DocumentVault(stores, documents)
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "test")
        acknowledged: dict[str, bytes] = {}
        refused = 0
        stop = asyncio.Event()

        async def writer(number: int) -> None:
            nonlocal refused
            counter = 0
            while not stop.is_set():
                counter += 1
                data = f"writer {number} object {counter} {os.urandom(8).hex()}".encode()

                def describe(ref: ObjectRef) -> NewVersion:
                    return NewVersion(
                        collection, "test", ref.sha256, ref.sha256, "p", "c", datetime.now(UTC),
                        object_key=ref.key,
                    )  # fmt: skip

                try:
                    ref, _ = await vault.save(collection, pieces(data), describe)
                except errors.EngineError:
                    refused += 1  # not acknowledged: nothing is promised for it
                    await asyncio.sleep(0.2)
                else:
                    acknowledged[ref.sha256] = data

        writers = [asyncio.create_task(writer(n)) for n in range(4)]
        for _ in range(4):
            await asyncio.sleep(6)
            await asyncio.to_thread(services.compose, "restart", "--timeout=1", "objectstore")
        await asyncio.sleep(3)
        await asyncio.to_thread(support.restart_store, services)  # the last restart, waited for
        await asyncio.sleep(3)
        stop.set()
        await asyncio.gather(*writers)
        assert len(acknowledged) > 10, f"only {len(acknowledged)} saves were acknowledged"
        assert refused > 0, "the restarts never disturbed a write: the test proves nothing"

        store = await stores.for_collection(collection, StoreRole.READ_ONLY)
        for sha, data in acknowledged.items():
            assert await read(store, ObjectRef(collection, sha)) == data
        recorded = await documents.referenced_object_keys(collection)
        assert recorded == {f"{collection}/{sha}" for sha in acknowledged}
        later = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        result = await later.reconcile(collection)
        assert result.missing == ()  # nothing acknowledged is missing; only orphans may be removed
        assert await read(store, ObjectRef(collection, next(iter(acknowledged)))) is not None
        await stores.close()
        await database.close()

    run(scenario())


def test_a_skewed_clock_is_refused_clearly_and_recovers(
    services: support.Services,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = botocore.auth.get_current_datetime
    store = services.store(timeout=2, max_attempts=1)
    run(store.check())  # fine with the right time
    monkeypatch.setattr(
        botocore.auth,
        "get_current_datetime",
        lambda remove_tzinfo=True: real(remove_tzinfo) + timedelta(hours=1),
    )
    with pytest.raises((errors.DependencyUnavailableError, errors.PermissionDeniedError)):
        run(store.check())
    with pytest.raises((errors.DependencyUnavailableError, errors.PermissionDeniedError)):
        run(store.put(uuid4(), pieces(b"from the future")))
    monkeypatch.undo()
    run(store.check())  # nothing was left behind or stuck


# --- A full disk ----------------------------------------------------------------------------

DISK_PROJECT = "rag-engine-smalldisk-test"
DISK_S3, DISK_DB = 38343, 35443


class SmallDisk(support.Services):
    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        self.environment = self.environment | {
            "RAG_S3_PUBLISHED_PORT": str(DISK_S3),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DISK_DB),
        }

    def compose(self, *arguments: str, expect: tuple[int, ...] = (0,)) -> str:
        done = subprocess.run(
            [
                "docker", "compose", f"--project-name={DISK_PROJECT}", "--file=compose.yaml",
                "--file=tests/integration/compose.smalldisk.yaml", "--profile=app", *arguments,
            ],
            cwd=support.ROOT, env=self.environment, capture_output=True, text=True, timeout=600,
        )  # fmt: skip
        assert done.returncode in expect, done.stderr
        return done.stdout

    def store(self, **changes: Any) -> Any:
        endpoint = f"https://127.0.0.1:{DISK_S3}"
        return super().store(**({"endpoint": endpoint} | changes))


@pytest.fixture(scope="module")
def small_disk(tmp_path_factory: pytest.TempPathFactory) -> Iterator[SmallDisk]:
    disk = SmallDisk(tmp_path_factory.mktemp("smalldisk") / "secrets")
    try:
        disk.compose("up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres", "objectstore")
        asyncio.run(migrate(**(disk.database() | {"port": DISK_DB})))
        wait_until(lambda: asyncio.run(disk.admin().create_bucket()))
        yield disk
    finally:
        disk.compose("down", "--volumes", "--timeout=30")


def test_a_full_disk_is_reported_not_hidden_and_writing_resumes_when_space_is_freed(
    small_disk: SmallDisk,
) -> None:
    store = small_disk.store(timeout=10, max_attempts=1, max_bytes=40 * support.MIB)

    async def scenario() -> None:
        collection = uuid4()
        kept: list[tuple[ObjectRef, bytes]] = []
        first_failure: errors.EngineError | None = None
        for number in range(200):
            data = os.urandom(support.MIB) + number.to_bytes(4, "big")
            try:
                stored = await store.put(collection, pieces(data))
            except errors.EngineError as error:
                first_failure = error
                break
            kept.append((stored.ref, data))
        assert first_failure is not None, "200 MiB fitted on a 48 MB disk"
        assert isinstance(first_failure, errors.DependencyUnavailableError | errors.DependencyFailedError)
        assert len(kept) >= 5
        # Everything acknowledged before the disk filled is intact, and nothing half-written is listed.
        for ref, data in kept:
            assert await read(store, ref) == data
        listed = {item.ref async for item in store.list(collection)}
        assert listed == {ref for ref, _ in kept}
        # Freeing space lets writing resume.
        for ref, _ in kept[: len(kept) // 2]:
            await store.delete(ref)
        deadline = time.monotonic() + 60
        while True:
            try:
                again = await store.put(collection, pieces(b"after space was freed"))
                break
            except errors.EngineError:
                assert time.monotonic() < deadline, "writing did not resume after space was freed"
                await asyncio.sleep(2)
        assert await read(store, again.ref) == b"after space was freed"
        for ref, data in kept[len(kept) // 2 :]:
            assert hashlib.sha256(data).hexdigest() == ref.sha256
            assert await read(store, ref) == data

    with contextlib.closing(asyncio.new_event_loop()) as loop:
        loop.run_until_complete(scenario())
