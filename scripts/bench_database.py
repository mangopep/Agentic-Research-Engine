"""Load the database layer and compare the results with targets set beforehand.

Starts PostgreSQL in its own Compose project with a disk volume, so commits pay for a real
flush. Refuses to run if that volume already exists, and removes only what it created.
Needs Docker. Run with `make bench-database`.
"""

import asyncio
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.engine.core.documents import Chunk, NewVersion, chunk_id

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "rag-engine-bench"
PORT = 45432
COMPOSE = ("docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml")

# Targets, for one laptop. Latencies are the 95th percentile in milliseconds.
JOBS, PROCESSES, WORKERS_EACH = 5000, 4, 8
TARGET_JOBS_PER_SECOND = 200
TARGET_CLAIM_AND_FINISH_MS = 100
DOCUMENTS, CHUNKS_EACH, WRITERS = 2000, 50, 10
TARGET_PUBLISH_MS = 250
READS, IDS_PER_READ, READERS = 2000, 20, 10
TARGET_READ_MS = 50
FINISHED_HISTORY = 100_000


def percentiles(samples: list[float]) -> dict[str, float]:
    cuts = statistics.quantiles(samples, n=100)
    return {name: round(cuts[i - 1] * 1000, 1) for name, i in (("p50", 50), ("p95", 95), ("p99", 99))}


async def timed(samples: list[float], work: Awaitable[Any]) -> Any:
    started = time.perf_counter()
    result = await work
    samples.append(time.perf_counter() - started)
    return result


async def drain(count: int, concurrency: int, work: Callable[[int], Awaitable[None]]) -> float:
    """Run work(0..count-1) with bounded concurrency. Return the seconds taken."""
    pending = iter(range(count))

    async def runner() -> None:
        for number in pending:
            await work(number)

    started = time.perf_counter()
    await asyncio.gather(*(runner() for _ in range(concurrency)))
    return time.perf_counter() - started


async def bench_jobs(databases: list[Database]) -> dict[str, Any]:
    queue = JobQueue(databases[0])

    async def add(number: int) -> None:
        await queue.enqueue("bench", f"bench:{number}", {"number": number})

    await drain(JOBS, 5, add)
    claimed: list[int] = []
    samples: list[float] = []

    async def worker(jobs: JobQueue) -> None:
        while True:
            started = time.perf_counter()
            job = await jobs.claim(["bench"], 60)
            if job is None:
                return
            await jobs.succeed(job)
            samples.append(time.perf_counter() - started)
            claimed.append(job.payload["number"])

    started = time.perf_counter()
    await asyncio.gather(*(worker(JobQueue(d)) for d in databases for _ in range(WORKERS_EACH)))
    seconds = time.perf_counter() - started
    return {
        "jobs": JOBS,
        "claimed": len(claimed),
        "duplicates": len(claimed) - len(set(claimed)),
        "lost": JOBS - len(set(claimed)),
        "per_second": round(JOBS / seconds),
        "claim_and_finish_ms": percentiles(samples),
    }


async def bench_documents(database: Database, collection: UUID) -> tuple[dict[str, Any], list[str]]:
    store = DocumentStore(database)
    publish: list[float] = []
    ids: list[str] = []
    text = "A sentence of ordinary length that stands in for a passage of a paper. " * 20

    async def one(number: int) -> None:
        reading = NewVersion(
            collection, "bench", str(number), f"{number:064x}", "parser-1", "chunker-1", datetime.now(UTC)
        )
        chunks = [Chunk(i, text) for i in range(CHUNKS_EACH)]

        async def write() -> None:
            registered = await store.register_version(reading)
            await store.save_chunks(registered.version_id, chunks)
            await store.activate(registered.document_id, registered.version_id)
            ids.append(chunk_id(registered.version_id, number % CHUNKS_EACH))

        await timed(publish, write())

    seconds = await drain(DOCUMENTS, WRITERS, one)
    from rag_engine.adapters.postgres.documents import _ACTIVE_CHUNKS

    async with database.transaction() as connection:
        rows = await connection.fetch(f"EXPLAIN (ANALYZE) {_ACTIVE_CHUNKS}", ids[:IDS_PER_READ], [collection])
        print("-- plan just after loading")
        print("\n".join(row[0][:150] for row in rows))
    reads: list[float] = []

    async def read(number: int) -> None:
        wanted = [ids[(number * 37 + i * 101) % len(ids)] for i in range(IDS_PER_READ)]
        found = await timed(reads, store.active_chunks(wanted, [collection]))
        if len(found) != len(wanted):
            raise RuntimeError("a current chunk was not returned")

    read_seconds = await drain(READS, READERS, read)
    return {
        "documents": DOCUMENTS,
        "chunks": DOCUMENTS * CHUNKS_EACH,
        "published_per_second": round(DOCUMENTS / seconds, 1),
        "publish_ms": percentiles(publish),
        "reads_per_second": round(READS / read_seconds),
        "read_ms": percentiles(reads),
    }, ids


async def plans(database: Database, ids: list[str], collection: UUID) -> dict[str, list[str]]:
    from rag_engine.adapters.postgres.documents import _ACTIVE_CHUNKS
    from rag_engine.adapters.postgres.jobs import _CLAIM

    async with database.transaction() as connection:
        await connection.execute(
            "INSERT INTO jobs (kind, idempotency_key, payload, max_attempts, state) "
            "SELECT 'bench', 'old:' || n, '{}', 3, 'succeeded' FROM generate_series(1, $1) n",
            FINISHED_HISTORY,
        )
        await connection.execute("ANALYZE")
        found: dict[str, list[str]] = {}
        for name, statement, values in (
            ("claim", _CLAIM, (["bench"], 60.0)),
            ("active_chunks", _ACTIVE_CHUNKS, (ids[:IDS_PER_READ], [collection])),
        ):
            rows = await connection.fetch(f"EXPLAIN (ANALYZE, BUFFERS) {statement}", *values)
            found[name] = [row[0] for row in rows]
    return found


async def run(password: str) -> dict[str, Any]:
    options: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": PORT,
        "database": "rag",
        "user": "rag",
        "password": password,
    }
    await migrate(**options)
    databases = [Database(**options, timeout=30) for _ in range(PROCESSES)]
    for database in databases:
        await database.open()
    peak = {"connections": 0}

    async def watch() -> None:
        while True:
            async with databases[0].transaction() as connection:
                count = await connection.fetchval(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = 'rag' AND backend_type = 'client backend'"
                )
            peak["connections"] = max(peak["connections"], count)
            await asyncio.sleep(0.2)

    watcher = asyncio.create_task(watch())
    try:
        jobs = await bench_jobs(databases)
        collection = await DocumentStore(databases[0]).ensure_collection("bench")
        documents, ids = await bench_documents(databases[0], collection)
        explained = await plans(databases[0], ids, collection)
    finally:
        watcher.cancel()
        for database in databases:
            await database.close()
    return {"jobs": jobs, "documents": documents, "peak_connections": peak["connections"], "plans": explained}


def judge(result: dict[str, Any]) -> dict[str, bool]:
    jobs, documents = result["jobs"], result["documents"]
    return {
        "every job claimed exactly once": jobs["duplicates"] == 0 and jobs["lost"] == 0,
        f"at least {TARGET_JOBS_PER_SECOND} jobs per second": jobs["per_second"] >= TARGET_JOBS_PER_SECOND,
        f"claim and finish p95 within {TARGET_CLAIM_AND_FINISH_MS} ms": jobs["claim_and_finish_ms"]["p95"]
        <= TARGET_CLAIM_AND_FINISH_MS,
        f"publish p95 within {TARGET_PUBLISH_MS} ms": documents["publish_ms"]["p95"] <= TARGET_PUBLISH_MS,
        f"read p95 within {TARGET_READ_MS} ms": documents["read_ms"]["p95"] <= TARGET_READ_MS,
        "connections within the pool limits": result["peak_connections"] <= PROCESSES * 5,
    }


def main() -> int:
    volume = f"{PROJECT}_pgdata"
    if subprocess.run(["docker", "volume", "inspect", volume], capture_output=True).returncode == 0:
        print(f"bench: volume {volume} already exists; remove it yourself if it is disposable")
        return 1
    with tempfile.TemporaryDirectory() as directory:
        secrets = Path(directory) / "secrets"
        create(secrets)
        environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(secrets),
            "RAG_POSTGRES_PUBLISHED_PORT": str(PORT),
        }

        def compose(*arguments: str) -> str:
            return subprocess.run(
                [*COMPOSE, *arguments], cwd=ROOT, env=environment, check=True, capture_output=True, text=True
            ).stdout

        sampler: subprocess.Popen[str] | None = None
        try:
            compose("up", "--detach", "--build", "--wait", "postgres")
            container = compose("ps", "--quiet", "postgres").strip()
            sampler = subprocess.Popen(
                ["docker", "stats", "--format", "{{.CPUPerc}} {{.MemUsage}}", container],
                stdout=subprocess.PIPE,
                text=True,
            )
            result = asyncio.run(run((secrets / "rag_database_password").read_text()))
        finally:
            if sampler is not None:
                sampler.terminate()
                output = sampler.communicate()[0]
            compose("down", "--volumes", "--timeout=20")  # this project's volume, created above
    cpu, memory = [], []
    for line in output.splitlines():
        parts = line.split("%")
        if len(parts) == 2 and "iB" in parts[1]:
            cpu.append(float(parts[0].split()[-1].lstrip("\x1b[HJ2K")))
            used = parts[1].split("/")[0].strip()
            memory.append(float(used[:-3]) * (1024 if used.endswith("GiB") else 1))
    result["server"] = {"peak_cpu_percent": max(cpu, default=0), "peak_memory_mib": max(memory, default=0)}
    verdicts = judge(result)
    explained = result.pop("plans")
    print(json.dumps(result, indent=2))
    for name, lines in explained.items():
        print(f"\n-- plan: {name}\n" + "\n".join(lines))
    print()
    for target, met in verdicts.items():
        print(f"{'PASS' if met else 'FAIL'}  {target}")
    return 0 if all(verdicts.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
