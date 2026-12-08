"""Load object storage and compare the results with targets set beforehand.

Starts SeaweedFS in its own Compose project and removes only what it created.
Needs Docker. Run with `make bench-storage`.
"""

import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from collections.abc import AsyncIterator, Awaitable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import trust_groups
from local_secrets import create
from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.core.storage import ObjectRef

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "rag-engine-bench-storage"
PORT = 48333
COMPOSE = (
    "docker",
    "compose",
    f"--project-name={PROJECT}",
    "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml",
    "--profile=app",
)
MIB = 1024 * 1024

# Targets for one laptop and one SeaweedFS node, fixed before the first measurement.
SMALL_OBJECTS, SMALL_BYTES, CONCURRENCY = 400, MIB, 8
LARGE_BYTES = 200 * MIB
TARGETS: dict[str, tuple[str, float]] = {
    "small_put_p95_ms": ("max", 500),
    "small_get_p95_ms": ("max", 250),
    "small_puts_per_second": ("min", 20),
    "large_put_mib_per_second": ("min", 50),
    "large_get_mib_per_second": ("min", 100),
    "client_peak_python_mib": ("max", 80),
    "server_peak_memory_mib": ("max", 1024),
    "restart_to_ready_seconds": ("max", 60),
    "disk_bytes_per_stored_byte": ("max", 1.2),
}


async def timed(samples: list[float], work: Awaitable[Any]) -> Any:
    started = time.perf_counter()
    result = await work
    samples.append(time.perf_counter() - started)
    return result


def p95(samples: list[float]) -> float:
    return round(statistics.quantiles(samples, n=100)[94] * 1000, 1)


async def blocks(block: bytes, count: int, first: bytes = b"") -> AsyncIterator[bytes]:
    yield first
    for _ in range(count):
        yield block


class Server:
    def __init__(self, directory: Path) -> None:
        create(directory)
        trust_groups.add(directory, "bench")
        self.directory = directory
        self.environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(directory),
            "RAG_S3_PUBLISHED_PORT": str(PORT),
        }
        self.peak_memory_mib = 0.0
        self.peak_cpu_percent = 0.0

    def run(self, *command: str) -> str:
        done = subprocess.run(  # noqa: S603  fixed commands
            command, cwd=ROOT, env=self.environment, capture_output=True, text=True
        )
        if done.returncode:
            raise RuntimeError(done.stderr)
        return done.stdout

    def compose(self, *arguments: str) -> str:
        return self.run(*COMPOSE, *arguments)

    def disk_bytes(self) -> int:
        return int(self.compose("exec", "-T", "objectstore", "du", "-sk", "/data").split()[0]) * 1024

    def store(self, name: str = "bench-rw", key_file: str = "groups/rw/bench") -> S3ObjectStore:
        """By default the benchmark group's read-write store, as the application would use."""
        return S3ObjectStore(
            group=None if name == "rag-admin" else "bench",
            endpoint=f"https://127.0.0.1:{PORT}",
            ca_file=self.directory / "objectstore_ca",
            bucket="rag-documents",
            access_key=name,
            secret_key=(self.directory / key_file).read_text(),
            max_bytes=LARGE_BYTES + MIB,
            timeout=30,
            concurrency=CONCURRENCY,
        )

    async def sample(self) -> None:
        container = self.compose("ps", "-q", "objectstore").strip()
        template = "{{.CPUPerc}} {{.MemUsage}}"
        while True:
            line = await asyncio.to_thread(
                self.run, "docker", "stats", "--no-stream", "--format", template, container
            )
            cpu, used = line.split()[:2]
            number = float(used.rstrip("KMGiB"))
            scale = {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024}[used.lstrip("0123456789.")]
            self.peak_memory_mib = max(self.peak_memory_mib, number * scale)
            self.peak_cpu_percent = max(self.peak_cpu_percent, float(cpu.rstrip("%")))

    async def ready(self, store: S3ObjectStore) -> None:
        while True:
            try:
                await store.check()
            except EngineError:
                await asyncio.sleep(0.5)
            else:
                return


async def measure(server: Server) -> dict[str, Any]:
    admin = server.store("rag-admin", "rag_s3_admin_secret_key")
    async with asyncio.timeout(60):
        while True:
            try:
                await admin.create_bucket()
                break
            except EngineError:
                await asyncio.sleep(0.5)
    store, collection = server.store(), uuid4()
    before = server.disk_bytes()
    sampler = asyncio.create_task(server.sample())
    puts: list[float] = []
    gets: list[float] = []
    refs: list[ObjectRef] = []
    slots = asyncio.Semaphore(CONCURRENCY)
    block = os.urandom(SMALL_BYTES - 8)

    async def put(number: int) -> None:
        async with slots:
            content = blocks(block, 1, number.to_bytes(8, "big"))
            refs.append((await timed(puts, store.put(collection, content))).ref)

    async def get(ref: ObjectRef) -> None:
        async def consume() -> None:
            async for _ in store.get(ref):
                pass

        async with slots:
            await timed(gets, consume())

    started = time.perf_counter()
    await asyncio.gather(*(put(number) for number in range(SMALL_OBJECTS)))
    write_seconds = time.perf_counter() - started
    started = time.perf_counter()
    await asyncio.gather(*(get(ref) for ref in refs))
    read_seconds = time.perf_counter() - started

    large = os.urandom(MIB)
    count = LARGE_BYTES // MIB
    started = time.perf_counter()
    stored = await store.put(collection, blocks(large, count))
    large_put = time.perf_counter() - started
    started = time.perf_counter()
    async for _ in store.get(stored.ref):
        pass
    large_get = time.perf_counter() - started
    logical = SMALL_OBJECTS * SMALL_BYTES + LARGE_BYTES
    growth = server.disk_bytes() - before

    # Memory is traced in a separate transfer: tracing slows everything it watches.
    tracemalloc.start()
    traced = await store.put(collection, blocks(large, count, b"memory"))
    async for _ in store.get(traced.ref):
        pass
    client_peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    sampler.cancel()

    server.compose("restart", "--timeout=10", "objectstore")
    started = time.perf_counter()
    async with asyncio.timeout(120):
        await server.ready(store)
        while True:
            try:
                async for _ in store.get(refs[0]):
                    pass
                break
            except EngineError:
                await asyncio.sleep(0.5)
    recovery = time.perf_counter() - started
    await store.close()
    await admin.close()
    return {
        "small_put_p95_ms": p95(puts),
        "small_get_p95_ms": p95(gets),
        "small_puts_per_second": round(SMALL_OBJECTS / write_seconds, 1),
        "small_gets_per_second": round(SMALL_OBJECTS / read_seconds, 1),
        "large_put_mib_per_second": round(count / large_put, 1),
        "large_get_mib_per_second": round(count / large_get, 1),
        "client_peak_python_mib": round(client_peak / MIB, 1),
        "server_peak_memory_mib": round(server.peak_memory_mib, 1),
        "server_peak_cpu_percent": round(server.peak_cpu_percent, 1),
        "restart_to_ready_seconds": round(recovery, 1),
        "disk_bytes_per_stored_byte": round(growth / logical, 3),
    }


def main() -> int:
    with tempfile.TemporaryDirectory() as directory:
        server = Server(Path(directory) / "secrets")
        if server.run("docker", "volume", "ls", "-q", f"--filter=name={PROJECT}_").strip():
            print(f"volumes of {PROJECT} already exist; not touching them", file=sys.stderr)
            return 1
        try:
            server.compose("up", "--detach", "--build", "--wait", "objectstore")
            results = asyncio.run(measure(server))
        finally:
            server.compose("down", "--volumes", "--timeout=30")
    missed = [
        name
        for name, (kind, limit) in TARGETS.items()
        if (results[name] > limit if kind == "max" else results[name] < limit)
    ]
    report = {
        "date": datetime.now(UTC).date().isoformat(),
        "machine": f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPUs",
        "workload": {
            "small_objects": SMALL_OBJECTS,
            "small_bytes": SMALL_BYTES,
            "large_bytes": LARGE_BYTES,
            "concurrency": CONCURRENCY,
        },
        "targets": TARGETS,
        "results": results,
        "missed": missed,
    }
    print(json.dumps(report, indent=2))
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
