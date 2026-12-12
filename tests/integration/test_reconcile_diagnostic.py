"""A bounded, reproducible diagnostic of reconciliation latency. It does NOT replace the acceptance trial.

`test_reconcile_priority.py` is the acceptance workload: five writers saving as fast as they can.
That grows the collection past 100,000 objects and makes the run last over an hour, which is fragile
(one run died of clock skew after 86 minutes). This diagnostic keeps what is being measured and
fixes what made it unbounded:

* the collection is first filled to a known size (30,000 objects) with unmeasured saves;
* the measured writers then save at a fixed rate (5 writers, at most one save per 100 ms each),
  so the collection stays between 30,000 and 50,000 objects;
* 6 reconciliation passes, each preceded by 30 objects that no record needs;
* the ceiling is the original one: p95 of saves during a pass at most twice the steady p95 (the lower of a
  measurement before and one after the passes), and at most 49 ms.

It also records, per phase, the object store's CPU, memory and disk I/O, PostgreSQL's lock waits,
how long each pass took, and the clock difference between host and container, checked before and
every minute during the run (the run stops if it exceeds 30 seconds, which is how a lagging Docker
VM clock shows up as RequestTimeTooSkewed hours later).
"""

import asyncio
import contextlib
import json
import os
import statistics
import subprocess
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from test_storage import Services, run
from test_storage import services as services

from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import ConflictError, EngineError
from rag_engine.engine.core.storage import StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = [pytest.mark.stack, pytest.mark.benchmark]  # long and sensitive to the host: not run in CI

PREFILL, FILL_WORKERS = 30_000, 8
WRITERS = 5
# 0.1: at most 50 saves a second (the bounded diagnostic). 0: unthrottled, as in the acceptance trial.
WRITER_INTERVAL = float(os.environ.get("RAG_DIAG_WRITER_INTERVAL", "0.1"))
SETTLE_SECONDS, BASELINE_SECONDS, PASSES, ORPHANS = 45, 30, 6, 30  # settle: unmeasured, after the prefill
LATENCY_FACTOR, CEILING_MS = 2.0, 49.0
MAX_SKEW_SECONDS = 30
SAMPLE_SECONDS = int(os.environ.get("RAG_DIAG_SAMPLE_SECONDS", "5"))  # 0 turns resource sampling off
PACE = timedelta(milliseconds=int(os.environ.get("RAG_DIAG_PACE_MS", "250")))  # 0: reconcile unpaced


def host_state() -> dict[str, float]:
    """One-minute load average, and swap in use (MiB, macOS only)."""
    swap = 0.0
    with contextlib.suppress(Exception):
        used = subprocess.run(
            ["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, check=False
        ).stdout
        swap = float(used.split("used =")[1].split("M")[0])
    return {
        "load_1m": round(os.getloadavg()[0], 1),
        "cpus": float(os.cpu_count() or 1),
        "swap_used_mib": swap,
    }


def p95(values: list[float]) -> float:
    return statistics.quantiles(values, n=100)[94] if len(values) >= 20 else max(values, default=0.0)


def container_clock_skew(services: Services) -> float:
    inside = int(services.compose("exec", "-T", "objectstore", "date", "+%s").strip())
    return abs(inside - time.time())


def cgroup(services: Services, service: str) -> dict[str, float]:
    out = services.compose(
        "exec", "-T", service, "sh", "-c",
        "cat /sys/fs/cgroup/memory.current; grep usage_usec /sys/fs/cgroup/cpu.stat; "
        "awk '{for(i=2;i<=NF;i++){split($i,a,\"=\"); "
        "if(a[1]==\"rbytes\")r+=a[2]; if(a[1]==\"wbytes\")w+=a[2]}} "
        "END{print \"io\", r+0, w+0}' /sys/fs/cgroup/io.stat",
    )  # fmt: skip
    lines = out.splitlines()
    io = lines[2].split() if len(lines) > 2 else ["io", "0", "0"]
    return {
        "memory_mib": int(lines[0]) / 2**20,
        "cpu_seconds": int(lines[1].split()[1]) / 1e6,
        "read_mib": int(io[1]) / 2**20,
        "write_mib": int(io[2]) / 2**20,
    }


def test_reconciliation_latency_on_a_bounded_collection(services: Services) -> None:
    before_host = host_state()
    if before_host["load_1m"] > before_host["cpus"]:
        pytest.skip(f"the host is busy, so latencies would not mean anything: {before_host}")
    assert container_clock_skew(services) < MAX_SKEW_SECONDS, (
        "host and container clocks differ before the run"
    )

    async def scenario() -> dict[str, Any]:
        database = Database(**services.database(), timeout=10)
        await database.open()
        documents = DocumentStore(database, max_pause_seconds=5.0)
        stores = services.stores(documents)
        vault = DocumentVault(stores, documents)
        reconciler = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        collection = await documents.ensure_collection(f"diag-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "diagnostic")

        async def save(data: bytes) -> None:
            async def content() -> Any:
                yield data

            def describe(ref: Any) -> NewVersion:
                return NewVersion(
                    collection,
                    "diag",
                    ref.sha256,
                    ref.sha256,
                    "p",
                    "c",
                    datetime.now(UTC),
                    object_key=ref.key,
                )

            await vault.save(collection, content(), describe)

        # 1. Fill to a known size, unmeasured.
        started = time.monotonic()
        remaining = PREFILL

        async def filler() -> None:
            nonlocal remaining
            while remaining > 0:
                remaining -= 1
                try:
                    await save(os.urandom(2000) + uuid4().bytes)
                except EngineError:
                    remaining += 1

        await asyncio.gather(*(filler() for _ in range(FILL_WORKERS)))
        fill_seconds = time.monotonic() - started

        # 2. Measured writers at a fixed rate, and a sampler of resources and clock.
        samples: list[tuple[float, float]] = []
        phases: list[tuple[str, float, float]] = []  # (name, start, end)
        stop = asyncio.Event()
        refused = 0

        async def writer() -> None:
            nonlocal refused
            while not stop.is_set():
                begun = time.monotonic()
                try:
                    await save(os.urandom(2000) + uuid4().bytes)
                    samples.append((begun, time.monotonic() - begun))
                except EngineError:
                    refused += 1
                await asyncio.sleep(max(0.0, WRITER_INTERVAL - (time.monotonic() - begun)))

        resource: list[dict[str, Any]] = []
        skew_max = 0.0

        async def sampler() -> None:
            nonlocal skew_max
            if not SAMPLE_SECONDS:
                return
            last_clock = 0.0
            previous = {s: await asyncio.to_thread(cgroup, services, s) for s in ("objectstore", "postgres")}
            while not stop.is_set():
                await asyncio.sleep(SAMPLE_SECONDS)
                now = time.monotonic()
                row: dict[str, Any] = {"at": now}
                for name in ("objectstore", "postgres"):
                    current = await asyncio.to_thread(cgroup, services, name)
                    delta = {
                        k: current[k] - previous[name][k] for k in ("cpu_seconds", "read_mib", "write_mib")
                    }
                    row[name] = {
                        "memory_mib": round(current["memory_mib"], 1),
                        "cpu_cores": round(delta["cpu_seconds"] / SAMPLE_SECONDS, 2),
                        "read_mib_s": round(delta["read_mib"] / SAMPLE_SECONDS, 2),
                        "write_mib_s": round(delta["write_mib"] / SAMPLE_SECONDS, 2),
                    }
                    previous[name] = current
                async with database.transaction() as connection:
                    row["lock_waits"] = await connection.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
                    )
                resource.append(row)
                if now - last_clock > 60:
                    last_clock = now
                    skew_max = max(skew_max, await asyncio.to_thread(container_clock_skew, services))
                    assert skew_max < MAX_SKEW_SECONDS, f"clock skew {skew_max:.0f} s during the run"

        tasks = [asyncio.create_task(writer()) for _ in range(WRITERS)]
        sampling = asyncio.create_task(sampler())
        # The store and PostgreSQL are still busy right after a large fill (new volumes, checkpoints),
        # so the writers run unmeasured for a while first, and the steady state is measured twice,
        # before the passes and after them. The stricter of the two is the reference.
        await asyncio.sleep(SETTLE_SECONDS)
        phase_start = time.monotonic()
        await asyncio.sleep(BASELINE_SECONDS)
        phases.append(("steady", phase_start, time.monotonic()))
        before = [seconds for began, seconds in samples if began >= phase_start]
        store = await stores.for_collection(collection, StoreRole.READ_WRITE)

        # 3. Passes. Each needs something to delete, as in the acceptance trial.
        passes: list[dict[str, Any]] = []
        for number in range(PASSES):
            for _ in range(ORPHANS):

                async def orphan() -> Any:
                    yield os.urandom(500) + uuid4().bytes

                await store.put(collection, orphan())
            began = time.monotonic()
            try:
                result = await reconciler.reconcile(collection, wait=timedelta(seconds=5), pace=PACE)
                outcome = {
                    "removed": len(result.removed),
                    "missing": len(result.missing),
                    "busy": result.busy,
                }
            except ConflictError:
                outcome = {"conflict": True}
            ended = time.monotonic()
            phases.append((f"pass{number}", began, ended))
            passes.append({"seconds": round(ended - began, 1)} | outcome)
            await asyncio.sleep(2)
        await asyncio.sleep(SETTLE_SECONDS)
        after_start = time.monotonic()
        await asyncio.sleep(BASELINE_SECONDS)
        phases.append(("steady-after", after_start, time.monotonic()))
        after = [seconds for began, seconds in samples if began >= after_start]
        stop.set()
        await asyncio.gather(*tasks, sampling)

        during = [
            s for began, s in samples if any(a <= began <= b for name, a, b in phases if name != "steady")
        ]
        # Nothing left behind: a last pass removes whatever the earlier ones skipped, and nothing is missing.
        last = await reconciler.reconcile(collection)
        listed = [o async for o in store.list(collection)]
        recorded = await documents.referenced_object_keys(collection)

        def average(name_filter: Any, key: str, service: str) -> float:
            rows = [
                r[service][key]
                for r in resource
                if any(name_filter(n) and a <= r["at"] <= b for n, a, b in phases)
            ]
            return round(statistics.mean(rows), 2) if rows else 0.0

        report = {
            "workload": "bounded-duration, "
            + ("unthrottled writers" if WRITER_INTERVAL == 0 else "fixed-rate writers"),
            "prefill_objects": PREFILL,
            "prefill_seconds": round(fill_seconds, 1),
            "writers": WRITERS,
            "writer_interval_s": WRITER_INTERVAL,
            "pace_ms": int(PACE.total_seconds() * 1000),
            "sample_seconds": SAMPLE_SECONDS,
            "objects_at_end": len(listed),
            "saves_measured": len(samples),
            "saves_per_second": round(len(samples) / (time.monotonic() - phase_start), 1),
            "saves_refused": refused,
            "steady_before_p95_ms": round(p95(before) * 1000, 1),
            "steady_after_p95_ms": round(p95(after) * 1000, 1),
            "steady_p95_ms": round(min(p95(before), p95(after)) * 1000, 1),
            "during_pass_p95_ms": round(p95(during) * 1000, 1),
            "saves_during_passes": len(during),
            "passes": passes,
            "final_pass_removed": len(last.removed),
            "missing_after": len(last.missing),
            "unreferenced_left": len({f"{o.ref.key}" for o in listed} - recorded),
            "clock_skew_max_s": round(skew_max, 1),
            "host_before": before_host,
            "host_after": host_state(),
            "resources": {
                service: {
                    key: {
                        "steady": average(lambda n: n.startswith("steady"), key, service),
                        "pass": average(lambda n: n.startswith("pass"), key, service),
                    }
                    for key in ("cpu_cores", "memory_mib", "read_mib_s", "write_mib_s")
                }
                for service in ("objectstore", "postgres")
            },
            "lock_waits_max": max((r["lock_waits"] for r in resource), default=0),
        }
        print("RECONCILE_DIAGNOSTIC " + json.dumps(report))
        await stores.close()
        await database.close()
        return report

    report = run(scenario())
    # A run during which the host became overloaded measured the host, not reconciliation.
    host_after = report["host_after"]
    if host_after["load_1m"] > 2 * host_after["cpus"] or report["steady_before_p95_ms"] > 10 * max(
        report["steady_after_p95_ms"], 1.0
    ):
        pytest.fail(
            "INVALID RUN, not a latency result: the host was overloaded "
            f"({report['host_before']} -> {host_after})"
        )
    # The same requirement as the acceptance trial, on the bounded workload.
    assert not any("conflict" in p for p in report["passes"]), "a pass was starved"
    assert report["missing_after"] == 0
    assert report["unreferenced_left"] == 0, "pacing left objects behind"
    steady = max(report["steady_p95_ms"], 1.0)
    assert report["during_pass_p95_ms"] <= LATENCY_FACTOR * steady, report
    assert report["during_pass_p95_ms"] <= CEILING_MS, report
