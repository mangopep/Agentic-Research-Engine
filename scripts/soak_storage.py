"""Soak the storage path against a real SeaweedFS and PostgreSQL.

    python scripts/soak_storage.py [MINUTES]      # default 30; make soak-storage

Mixed saves and verified reads in two trust groups, a reconciliation pass every few minutes, and
a fault every few minutes (unclean store restart, database pause). At the end every acknowledged
object is read back and checked, reconciliation must report nothing missing, and memory growth
of this process and of the store is reported. Prints one JSON result; exit status 0 only if no
acknowledged object was lost or damaged and nothing was left unreconciled.
Own Compose project and ports; its volumes are removed afterwards.
"""

import asyncio
import json
import os
import random
import resource
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import trust_groups
from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import ConflictError, EngineError
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.vault import DocumentVault

ROOT = Path(__file__).resolve().parent.parent
PROJECT, S3_PORT, DB_PORT = "rag-engine-soak-storage", 38353, 35453
COMPOSE = (
    "docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml", "--profile=app",
)  # fmt: skip
GROUPS = ("soaka", "soakb")
WRITERS, READERS = 4, 4
SIZES = (0, 100, 10_000, 100_000, 300_000, 1_000_000, 9_000_000)
WEIGHTS = (1, 1, 2, 6, 6, 4, 0.5)
FAULT_EVERY, RECONCILE_EVERY = 240.0, 150.0


class Rig:
    def __init__(self, directory: Path) -> None:
        create(directory)
        for group in GROUPS:
            trust_groups.add(directory, group)
        self.directory = directory
        self.environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(directory),
            "RAG_S3_PUBLISHED_PORT": str(S3_PORT),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DB_PORT),
        }

    def compose(self, *arguments: str) -> str:
        done = subprocess.run(  # noqa: S603  fixed commands
            [*COMPOSE, *arguments],
            cwd=ROOT,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if done.returncode:
            raise RuntimeError(done.stderr)
        return done.stdout

    def store_memory_mib(self) -> float:
        container = self.compose("ps", "-q", "objectstore").strip()
        used = subprocess.run(  # noqa: S603
            ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()[0]
        number = float(used.rstrip("KMGiB"))
        return number * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[used.lstrip("0123456789.")]


def rss_mib() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024 if sys.platform == "darwin" else 1024)


async def pieces(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def soak(rig: Rig, minutes: float) -> dict[str, object]:
    settings = Settings(
        environment="test", s3_endpoint=f"https://127.0.0.1:{S3_PORT}",
        s3_ca_file=rig.directory / "objectstore_ca", s3_group_keys_dir=rig.directory / "groups",
    )  # fmt: skip
    password = (rig.directory / "rag_database_password").read_text()
    await migrate(host="127.0.0.1", port=DB_PORT, database="rag", user="rag", password=password)
    admin = S3ObjectStore(
        endpoint=f"https://127.0.0.1:{S3_PORT}", bucket="rag-documents", access_key="rag-admin",
        secret_key=(rig.directory / "rag_s3_admin_secret_key").read_text(),
        ca_file=rig.directory / "objectstore_ca",
    )  # fmt: skip
    for _ in range(60):
        try:
            await admin.create_bucket()
            break
        except EngineError:
            await asyncio.sleep(1)
    database = Database(
        host="127.0.0.1", port=DB_PORT, database="rag", user="rag", password=password, timeout=10
    )
    await database.open()
    documents = DocumentStore(database)
    stores = GroupStores(settings, documents)
    vault = DocumentVault(stores, documents)
    collections = []
    for group in GROUPS:
        collection = await documents.ensure_collection(f"soak-{group}")
        await documents.assign_trust_group(collection, group, "soak")
        collections.append(collection)

    acknowledged: dict[tuple[UUID, str], bytes] = {}
    counts = {"saves": 0, "save_refused": 0, "reads": 0, "read_refused": 0, "reads_damaged": 0,
              "reconciles": 0, "reconcile_busy": 0, "reconcile_failed": 0, "bytes": 0,
              "faults": 0}  # fmt: skip
    latencies: list[float] = []
    reasons: Counter[str] = Counter()  # why work was refused, and whether a fault was recent
    fault_until = 0.0

    def why(operation: str, error: EngineError) -> str:
        phase = "during-fault" if time.monotonic() < fault_until else "steady"
        return f"{operation}|{phase}|{type(error).__name__}: {error.detail}"

    stop = asyncio.Event()
    rng = random.Random(7)  # noqa: S311  the shape of the load, not security

    async def writer() -> None:
        while not stop.is_set():
            collection = rng.choice(collections)
            # Mostly small, sometimes multipart; about 0.5 MB on average, so a run stays below the
            # store's 20 GB capacity, which is a limit to report and not a fault to survive.
            size = rng.choices(SIZES, WEIGHTS)[0]
            data = os.urandom(size) + uuid4().bytes

            def describe(ref: ObjectRef, collection: UUID = collection) -> NewVersion:
                return NewVersion(
                    collection,
                    "soak",
                    ref.sha256,
                    ref.sha256,
                    "p",
                    "c",
                    datetime.now(UTC),
                    object_key=ref.key,
                )

            started = time.perf_counter()
            try:
                ref, _ = await vault.save(collection, pieces(data), describe)
            except EngineError as error:
                reasons[why("save", error)] += 1
                counts["save_refused"] += 1
                await asyncio.sleep(0.5)
            else:
                latencies.append(time.perf_counter() - started)
                counts["saves"] += 1
                counts["bytes"] += size
                await asyncio.sleep(0.2)  # a steady rate, not a flood
                acknowledged[(collection, ref.sha256)] = (
                    data if size < 1_000_001 else b""
                )  # large: digest only

    async def reader() -> None:
        while not stop.is_set():
            if not acknowledged:
                await asyncio.sleep(0.5)
                continue
            (collection, sha), data = rng.choice(list(acknowledged.items()))
            try:
                store = await stores.for_collection(collection, StoreRole.READ_ONLY)
                body = b"".join([p async for p in store.get(ObjectRef(collection, sha))])
            except EngineError as error:
                reasons[why("read", error)] += 1
                counts["read_refused"] += 1
                await asyncio.sleep(0.5)
                continue
            counts["reads"] += 1
            if data and body != data:
                counts["reads_damaged"] += 1

    async def maintenance() -> None:
        last_fault = last_reconcile = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(5)
            now = time.monotonic()
            if now - last_reconcile > RECONCILE_EVERY:
                last_reconcile = now
                for collection in collections:
                    try:
                        await vault.reconcile(collection)
                        counts["reconciles"] += 1
                    except ConflictError:
                        counts["reconcile_busy"] += 1  # in use: skipped by design, checked next time
                    except EngineError as error:
                        reasons[why("reconcile", error)] += 1
                        counts["reconcile_failed"] += 1
            if now - last_fault > FAULT_EVERY:
                last_fault = now
                counts["faults"] += 1
                nonlocal fault_until
                fault_until = time.monotonic() + 90
                if counts["faults"] % 2:
                    await asyncio.to_thread(rig.compose, "restart", "--timeout=1", "objectstore")
                else:
                    await asyncio.to_thread(rig.compose, "pause", "postgres")
                    await asyncio.sleep(10)
                    await asyncio.to_thread(rig.compose, "unpause", "postgres")

    store_before, client_before, started = rig.store_memory_mib(), rss_mib(), time.monotonic()
    tasks = [asyncio.create_task(writer()) for _ in range(WRITERS)]
    tasks += [asyncio.create_task(reader()) for _ in range(READERS)] + [asyncio.create_task(maintenance())]
    await asyncio.sleep(minutes * 60)
    stop.set()
    await asyncio.gather(*tasks)
    elapsed = time.monotonic() - started

    for _ in range(60):  # let the last fault clear
        try:
            await database.check()
            await (await stores.for_group(GROUPS[0], StoreRole.READ_WRITE)).check()
            break
        except EngineError:
            await asyncio.sleep(2)
    lost = damaged = 0
    for (collection, sha), data in acknowledged.items():
        store = await stores.for_collection(collection, StoreRole.READ_ONLY)
        try:
            body = b"".join([p async for p in store.get(ObjectRef(collection, sha))])  # verifies its digest
        except EngineError:
            lost += 1
            continue
        damaged += int(bool(data) and body != data)
    later = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
    missing = 0
    for c in collections:
        missing += len((await later.reconcile(c)).missing)
    ordered = sorted(latencies)
    result: dict[str, object] = {
        "minutes": round(elapsed / 60, 1), **counts, "acknowledged_objects": len(acknowledged),
        "refusals": dict(reasons.most_common()),
        "lost": lost, "damaged": damaged, "missing_after_reconcile": missing,
        "save_p50_ms": round(ordered[len(ordered) // 2] * 1000, 1) if ordered else None,
        "save_p95_ms": round(ordered[int(len(ordered) * 0.95)] * 1000, 1) if ordered else None,
        "client_peak_rss_mib": [round(client_before, 1), round(rss_mib(), 1)],
        "store_memory_mib": [round(store_before, 1), round(rig.store_memory_mib(), 1)],
    }  # fmt: skip
    await stores.close()
    await database.close()
    await admin.close()
    result["ok"] = not (lost or damaged or missing or counts["reads_damaged"])
    return result


def main(argv: list[str]) -> int:
    minutes = float(argv[0]) if argv else 30.0
    with tempfile.TemporaryDirectory() as directory:
        rig = Rig(Path(directory) / "secrets")
        if rig.compose("ps", "-aq").strip():
            print(f"project {PROJECT} already exists; not touching it", file=sys.stderr)
            return 1
        try:
            rig.compose(
                "up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres", "objectstore"
            )
            result = asyncio.run(soak(rig, minutes))
        finally:
            rig.compose("down", "--volumes", "--timeout=30")
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
