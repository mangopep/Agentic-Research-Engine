"""What the object store does as it fills: real SeaweedFS, real PostgreSQL, the application's own wiring.

The store's capacity here is twenty volumes of 2 MB (40 MB); it adds volumes seven at a time.
The order matters, so the tests run top to bottom against one store: within capacity, approaching
the limit, refusal at the limit, classification, alerts, consistency while full, then recovery.

The workload is not reduced to hide a failure. A small limit is how the limit is reached in a test;
the same code path ran against the 16 GiB limit in the memory profile (see the storage design page).
"""

import asyncio
import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import test_storage as support

from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.store_capacity import read_capacity
from rag_engine.apps.config import Settings
from rag_engine.apps.problems import problem_details
from rag_engine.engine.core import errors
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.storage import Capacity, ObjectRef, StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack

PROJECT = "rag-engine-capacity-test"
S3, DB, METRICS = 38353, 35453, 39327
METRICS_URL = f"http://127.0.0.1:{METRICS}/metrics"
OBJECT = support.MIB  # each object is 1 MiB; a volume holds a few of them
pieces, read, wait_until = support.pieces, support.read, support.wait_until


class Store(support.Services):
    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        self.environment = self.environment | {
            "RAG_S3_PUBLISHED_PORT": str(S3),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DB),
            "RAG_METRICS_PUBLISHED_PORT": str(METRICS),
        }

    def compose(self, *arguments: str, expect: tuple[int, ...] = (0,)) -> str:
        done = subprocess.run(
            [
                "docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
                "--file=tests/integration/compose.capacity.yaml", "--profile=app",
                "--profile=observability", *arguments,
            ],
            cwd=support.ROOT, env=self.environment, capture_output=True, text=True, timeout=600,
        )  # fmt: skip
        assert done.returncode in expect, done.stderr
        return done.stdout

    def settings(self) -> Settings:
        return Settings(
            environment="test",
            s3_endpoint=f"https://127.0.0.1:{S3}",
            s3_bucket=support.BUCKET,
            s3_ca_file=self.directory / "objectstore_ca",
            s3_group_keys_dir=self.directory / "groups",
            s3_capacity_url=METRICS_URL,
        )

    def store(self, **changes: Any) -> Any:
        return super().store(**({"endpoint": f"https://127.0.0.1:{S3}"} | changes))

    def database(self) -> dict[str, Any]:
        return super().database() | {"port": DB}


@dataclass
class Run:
    """What the ordered tests build up: everything acknowledged, and the application's wiring."""

    store: Store
    database: Database
    documents: DocumentStore
    stores: Any
    vault: DocumentVault
    collection: UUID
    loop: asyncio.AbstractEventLoop
    readings: list[Capacity] = field(default_factory=list)
    acknowledged: dict[str, bytes] = field(default_factory=dict)
    refusals: list[errors.EngineError] = field(default_factory=list)

    def go(self, scenario: Any) -> Any:
        return self.loop.run_until_complete(scenario)

    async def save(self, data: bytes) -> ObjectRef:
        def describe(ref: ObjectRef) -> NewVersion:
            return NewVersion(
                self.collection,
                "test",
                ref.sha256,
                ref.sha256,
                "p",
                "c",
                datetime.now(UTC),
                object_key=ref.key,
            )

        ref, _ = await self.vault.save(self.collection, pieces(data), describe)
        self.acknowledged[ref.sha256] = data
        return ref

    async def written(self) -> int:
        return len(self.acknowledged)

    async def fill(self, count: int, *, workers: int = 4) -> None:
        """Save `count` new objects, a few at a time. Raises the first refusal."""
        pending = list(range(count))

        async def worker() -> None:
            while pending:
                pending.pop()
                await self.save(os.urandom(OBJECT) + uuid4().bytes)

        async with asyncio.TaskGroup() as group:
            for _ in range(workers):
                group.create_task(worker())

    async def capacity(self) -> Capacity:
        reading = await read_capacity(METRICS_URL)
        assert reading is not None, "the store's metrics could not be read"
        return reading

    async def verify_all(self) -> None:
        reader = await self.stores.for_collection(self.collection, StoreRole.READ_ONLY)
        for sha, data in self.acknowledged.items():
            assert await read(reader, ObjectRef(self.collection, sha)) == data


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Run]:
    store = Store(tmp_path_factory.mktemp("capacity") / "secrets")
    loop = asyncio.new_event_loop()
    try:
        store.compose("up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres", "objectstore")
        loop.run_until_complete(migrate(**store.database()))
        wait_until(lambda: asyncio.run(store.admin().create_bucket()))
        database = Database(**store.database(), timeout=5)
        loop.run_until_complete(database.open())
        documents = DocumentStore(database)
        stores = store.stores(documents, on_capacity=lambda reading: None)
        collection = loop.run_until_complete(documents.ensure_collection(f"capacity-{uuid4()}"))
        loop.run_until_complete(documents.assign_trust_group(collection, "red", "test"))
        yield Run(store, database, documents, stores, DocumentVault(stores, documents), collection, loop)
        loop.run_until_complete(stores.close())
        loop.run_until_complete(database.close())
    finally:
        loop.close()
        store.compose("down", "--volumes", "--timeout=30")


def test_1_sustained_operation_within_capacity(run: Run) -> None:
    async def scenario() -> None:
        await run.fill(12)  # 12 MiB of 40 MiB, written four at a time
        reading = await run.capacity()
        # The store adds volumes seven at a time, and four writers starting together can start the first
        # batch twice, so 12 MiB leaves 7 or 14 of 20 volumes (measured: 3 runs of each in 6). A ratio
        # below 0.7 was never promised. What is promised: whole batches, and room left to add volumes.
        assert reading.volumes in (7, 14), reading
        assert not reading.at_limit, reading
        await run.verify_all()
        assert (await run.documents.referenced_object_keys(run.collection)) == {
            f"{run.collection}/{sha}" for sha in run.acknowledged
        }

    run.go(scenario())


def test_2_operation_approaching_the_maximum_still_succeeds_and_is_visible(run: Run) -> None:
    async def scenario() -> None:
        # Every save here must succeed: nothing is refused while the volumes have room, even after
        # the store can no longer add a volume.
        warned = at_limit = False
        for _ in range(40):
            await run.save(os.urandom(OBJECT) + uuid4().bytes)
            reading = await run.capacity()
            warned = warned or reading.ratio >= 0.7
            if reading.at_limit:
                at_limit = True
                break
        assert warned, "the early warning level was never reached before the limit"
        assert at_limit, "the store never reached its volume limit"
        # The health check hands the application's gauge the reading the alerts are built on.
        seen: list[Capacity] = []
        run.stores._on_capacity = seen.append
        await run.stores.check()
        assert seen
        assert seen[-1].at_limit
        await run.verify_all()

    run.go(scenario())


def test_3_rejection_at_capacity_is_predictable_and_bounded(run: Run) -> None:
    async def scenario() -> None:
        first: errors.EngineError | None = None
        started = time.monotonic()
        for _ in range(80):
            try:
                await run.save(os.urandom(OBJECT) + uuid4().bytes)
            except errors.EngineError as error:
                first = error
                break
        assert first is not None, "the store never filled"
        assert time.monotonic() - started < 120
        assert isinstance(first, errors.StorageCapacityError), type(first).__name__
        run.refusals.append(first)
        # The same request is refused the same way each time, and quickly.
        for _ in range(3):
            begun = time.monotonic()
            with pytest.raises(errors.StorageCapacityError):
                await run.save(os.urandom(OBJECT) + uuid4().bytes)
            assert time.monotonic() - begun < 30
        reading = await run.capacity()
        assert reading.at_limit
        assert reading.volumes == reading.max_volumes == 20

    run.go(scenario())


def test_4_a_full_store_is_not_retried_but_an_outage_is(run: Run) -> None:
    refusal = run.refusals[0]
    assert refusal.retryable is False
    status, body = problem_details(refusal)
    assert status == 507
    assert body["retryable"] is False
    assert body["type"].endswith("storage-capacity")

    async def scenario() -> None:
        # The same refusal while the metrics show room is a temporary failure, as before.
        async def room() -> Capacity:
            return Capacity(14, 20)

        store = run.store.store(capacity=room, max_attempts=1)
        with pytest.raises(errors.DependencyUnavailableError) as outage:
            await store.put(run.collection, pieces(os.urandom(OBJECT)))
        assert outage.value.retryable is True
        status, body = problem_details(outage.value)
        assert status == 503
        assert body["retryable"] is True

        # And if the metrics cannot be read, a failed write stays what it looked like.
        async def unreadable() -> Capacity | None:
            return None

        blind = run.store.store(capacity=unreadable, max_attempts=1)
        with pytest.raises(errors.DependencyUnavailableError):
            await blind.put(run.collection, pieces(os.urandom(OBJECT)))
        await store.close()
        await blind.close()

    run.go(scenario())


def test_5_capacity_alerts_fire_at_70_percent_at_the_limit_and_when_full_by_the_real_rules(run: Run) -> None:
    mounts = [
        "--volume", f"{support.ROOT / 'deploy/observability/alerts.yaml'}:/t/alerts.yaml:ro",
        "--volume", f"{support.ROOT / 'tests/integration/alerts_capacity.test.yaml'}:/t/test.yaml:ro",
    ]  # fmt: skip
    output = run.store.compose(
        "run",
        "--rm",
        "--no-deps",
        *mounts,
        "--entrypoint",
        "promtool",
        "prometheus",
        "test",
        "rules",
        "/t/test.yaml",
    )
    assert "SUCCESS" in output, output
    # The gauges those alerts read carry the real reading.
    seen: list[Capacity] = []
    run.stores._on_capacity = seen.append
    run.go(run.stores.check())
    assert seen[-1].at_limit
    assert seen[-1].ratio == 1.0


def test_6_nothing_is_lost_or_left_inconsistent_while_full(run: Run) -> None:
    async def scenario() -> None:
        before = dict(run.acknowledged)
        recorded = await run.documents.referenced_object_keys(run.collection)
        with pytest.raises(errors.StorageCapacityError):
            await run.save(b"refused while full " + os.urandom(16))
        # No record was written for the refused save, and every acknowledged one is intact.
        assert run.acknowledged == before
        assert await run.documents.referenced_object_keys(run.collection) == recorded
        assert recorded == {f"{run.collection}/{sha}" for sha in before}
        await run.verify_all()
        later = DocumentVault(run.stores, run.documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        result = await later.reconcile(run.collection)
        assert result.missing == ()
        await run.verify_all()
        reader = await run.stores.for_collection(run.collection, StoreRole.READ_ONLY)
        listed = {item.ref.sha256 async for item in reader.list(run.collection)}
        assert listed == set(before)  # nothing half-written is listed

    run.go(scenario())


def test_7_writing_resumes_when_capacity_is_added_and_nothing_is_lost(run: Run) -> None:
    run.store.environment = run.store.environment | {"RAG_VOLUME_MAX": "40"}
    run.store.compose("up", "--detach", "--wait", "--wait-timeout=180", "objectstore")

    async def scenario() -> None:
        deadline = time.monotonic() + 90
        while True:
            try:
                await run.save(b"after capacity was added " + os.urandom(16))
                break
            except errors.EngineError:
                assert time.monotonic() < deadline, "writing did not resume after capacity was added"
                await asyncio.sleep(2)
        reading = await run.capacity()
        assert not reading.at_limit
        assert reading.max_volumes == 40
        await run.verify_all()  # everything acknowledged before the store filled is still there
        await run.fill(10)
        await run.verify_all()
        assert (await run.documents.referenced_object_keys(run.collection)) == {
            f"{run.collection}/{sha}" for sha in run.acknowledged
        }

    run.go(scenario())
