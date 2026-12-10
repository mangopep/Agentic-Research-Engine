"""Measure how the object store's memory behaves under a repeating load.

    python scripts/memory_trend_storage.py [PHASES] [WRITE_MINUTES] [IDLE_MINUTES]   # make memory-storage

Criteria version 1 (the first run, kept on record, which it failed) judged total container memory.
Version 2 replaces that judgement with one that separates what a leak is from what the kernel does:
page cache fills any cgroup limit by design and is reclaimed under pressure, so it cannot tell a
leak from normal caching. Version 2 was written from that reasoning, not from the numbers of run 1.

Each phase writes at a steady rate, then goes idle. Memory is read from the container's cgroup, so
reclaimable page cache ("file") is told apart from memory the process itself holds ("anon"):

* PEAK (v2): the process's own memory ("anon") never exceeds 80 percent of the container limit.
  Total memory is reported (v1 judged it) but page cache is not memory the process needs.
* NO GROWTH (v2): after each idle period, own memory is no more than 10 percent above the same
  measure after the first phase. Lower is fine: returning memory is what should happen. A rise
  phase after phase is a leak, whatever it is called.
* NO KILL: the container is never killed for memory.
* NO COST (when run with a heap limit): objects written is within 10 percent of run 1 and no write
  is refused; CPU seconds per 1000 objects is reported so the collector's overhead is visible.

Prints one JSON result and exits 0 only if every limit holds. Own Compose project and ports.
"""

import asyncio
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import trust_groups
from local_secrets import create
from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.core.storage import ObjectRef

ROOT = Path(__file__).resolve().parent.parent
PROJECT, PORT = "rag-engine-memory-storage", 38363
COMPOSE: tuple[str, ...] = (
    "docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml", "--file=tests/integration/compose.memory-capacity.yaml",
    "--profile=app",
)  # fmt: skip
if os.environ.get("RAG_GOMEMLIMIT"):  # the heap limit under test, only when asked for
    COMPOSE = (*COMPOSE[:-1], "--file=tests/integration/compose.gomemlimit.yaml", COMPOSE[-1])
PROFILE = bool(os.environ.get("RAG_PROFILE"))  # take a heap profile at the end of every idle period
if PROFILE:
    COMPOSE = (*COMPOSE[:-1], "--file=tests/integration/compose.profile.yaml", COMPOSE[-1])
PPROF = "http://127.0.0.1:6060/debug/pprof/"
LIMIT_BYTES = 1024 * 1024 * 1024  # compose.yaml: mem_limit of the object store
PEAK_FRACTION, SETTLE_FRACTION = 0.80, 0.10
BASELINE_OBJECTS = 18_492  # run 1, without a heap limit, same load and duration
WRITERS, READERS, SAMPLE_SECONDS = 4, 2, 10.0
MIB = 1024 * 1024
SIZES = (10_000, 100_000, 300_000, 1_000_000, 9_000_000)
WEIGHTS = (2, 6, 6, 4, 0.5)


def first_internal_error_context(rig: "Rig", objects: int, bytes_written: int) -> dict[str, object]:
    """Capture what the store reports when it first refuses a write: disk use and error lines only."""
    context: dict[str, object] = {"objects_before": objects, "mib_before": round(bytes_written / MIB, 1)}
    for name, arguments in (
        ("df", ("exec", "-T", "objectstore", "df", "-k")),
        ("log", ("logs", "--tail=300", "objectstore")),
    ):
        try:
            output = rig.compose(*arguments)
        except Exception as error:
            context[name] = f"unavailable:{type(error).__name__}"
            continue
        lines = output.splitlines()
        if name == "log":
            lines = [line for line in lines if re.search(r"error|full|no space|fail|limit|max", line, re.I)][
                -15:
            ]
        context[name] = [line[:200] for line in lines[:15]]
    return context


def write_refusal_category(error: EngineError) -> str:
    """Return a safe, low-cardinality explanation without exposing exception messages."""
    cause = error.__cause__
    category = f"{error.code}:{type(cause).__name__ if cause else 'no-cause'}"
    response = getattr(cause, "response", None)
    if isinstance(response, dict):
        error_info = response.get("Error")
        metadata = response.get("ResponseMetadata")
        cause_code = error_info.get("Code") if isinstance(error_info, dict) else None
        status = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
        category += f":{cause_code or status or 'unknown'}"
    return category


class Rig:
    def __init__(self, directory: Path) -> None:
        create(directory)
        trust_groups.add(directory, "memory")
        self.directory = directory
        self.environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(directory),
            "RAG_S3_PUBLISHED_PORT": str(PORT),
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

    def container(self) -> str:
        return self.compose("ps", "-q", "objectstore").strip()

    def heap(self) -> dict[str, Any]:
        """The Go runtime's own account of its heap, after a forced collection, and the sites that
        hold the most. In use is live data; idle and released are memory the runtime holds or gave back."""
        text = self.compose("exec", "-T", "objectstore", "wget", "-qO-", f"{PPROF}heap?gc=1&debug=1")
        stats = {m[1]: int(m[2]) for m in re.finditer(r"^# (\w+) = (\d+)$", text, re.M)}
        sites: list[tuple[int, str]] = []
        for block in re.split(r"\n(?=\d+: \d+ \[)", text):
            head = re.match(r"(\d+): (\d+) \[\d+: \d+\] @", block)
            if not head:
                continue
            frames = re.findall(r"^#\t0x[0-9a-f]+\t(\S+)", block, re.M)
            interesting = [f for f in frames if not f.startswith(("runtime.", "reflect."))][:3]
            sites.append((int(head[2]), " < ".join(interesting) or (frames[0] if frames else "?")))
        top = sorted(sites, reverse=True)[:8]
        keys = ("HeapAlloc", "HeapSys", "HeapIdle", "HeapInuse", "HeapReleased", "NumGC", "Sys")
        goroutines = self.compose("exec", "-T", "objectstore", "wget", "-qO-", f"{PPROF}goroutine?debug=1")
        count = re.search(r"goroutine profile: total (\d+)", goroutines)
        return {
            **{k: round(stats.get(k, 0) / MIB, 1) if k != "NumGC" else stats.get(k, 0) for k in keys},
            "goroutines": int(count[1]) if count else None,
            "top_sites_mib": [{"mib": round(b / MIB, 2), "site": site} for b, site in top],
        }

    def memory(self) -> dict[str, float]:
        """Total, process-owned ("anon") and page-cache ("file") memory in MiB, and OOM kills."""
        out = self.compose(
            "exec",
            "-T",
            "objectstore",
            "sh",
            "-c",
            "cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.stat /sys/fs/cgroup/memory.events"
            " /sys/fs/cgroup/cpu.stat",
        )
        lines = out.splitlines()
        stat = {k: int(v) for k, v in (line.split() for line in lines[1:] if re.fullmatch(r"\w+ \d+", line))}
        return {
            "total": int(lines[0]) / MIB,
            "anon": stat.get("anon", 0) / MIB,
            "file": stat.get("file", 0) / MIB,
            "oom_kill": float(stat.get("oom_kill", 0)),
            "cpu_seconds": stat.get("usage_usec", 0) / 1_000_000,
        }


async def run(rig: Rig, phases: int, write_minutes: float, idle_minutes: float) -> dict[str, object]:
    import random

    rng = random.Random(11)  # noqa: S311  the shape of the load, not security
    secret = (rig.directory / "groups" / "rw" / "memory").read_text()
    endpoint, ca = f"https://127.0.0.1:{PORT}", rig.directory / "objectstore_ca"
    store = S3ObjectStore(
        endpoint=endpoint, bucket="rag-documents", access_key="memory-rw", secret_key=secret, ca_file=ca,
        group="memory", max_bytes=64 * MIB, timeout=20, concurrency=WRITERS + READERS,
    )  # fmt: skip
    admin_key = (rig.directory / "rag_s3_admin_secret_key").read_text()
    admin = S3ObjectStore(
        endpoint=endpoint, bucket="rag-documents", access_key="rag-admin", secret_key=admin_key, ca_file=ca
    )
    for _ in range(60):
        try:
            await admin.create_bucket()
            await store.check()
            break
        except EngineError:
            await asyncio.sleep(1)
    collection = uuid4()
    written: list[ObjectRef] = []  # references to read back
    samples: list[dict[str, float]] = []
    writing = asyncio.Event()
    stop = asyncio.Event()
    refused = 0
    phase = 0
    refused_by_phase = [0] * phases
    refused_categories: dict[str, int] = {}
    bytes_written = 0
    diagnostics: dict[str, object] = {}

    async def writer() -> None:
        nonlocal refused, bytes_written
        while not stop.is_set():
            if not writing.is_set():
                await asyncio.sleep(0.5)
                continue
            data = os.urandom(rng.choices(SIZES, WEIGHTS)[0]) + uuid4().bytes

            async def content(data: bytes = data):  # type: ignore[no-untyped-def]
                yield data

            write_phase = phase
            try:
                written.append((await store.put(collection, content())).ref)
                bytes_written += len(data)
            except EngineError as error:
                refused += 1
                refused_by_phase[write_phase] += 1
                category = write_refusal_category(error)
                refused_categories[category] = refused_categories.get(category, 0) + 1
                if "InternalError" in category and not diagnostics:
                    diagnostics.update(first_internal_error_context(rig, len(written), bytes_written))
            await asyncio.sleep(0.2)

    async def reader() -> None:
        while not stop.is_set():
            if not writing.is_set() or not written:
                await asyncio.sleep(0.5)
                continue
            try:
                async for _ in store.get(rng.choice(written)):
                    pass
            except EngineError:
                pass

    async def sampler() -> None:
        started = time.monotonic()
        while not stop.is_set():
            reading = await asyncio.to_thread(rig.memory)
            samples.append(
                {"t": round(time.monotonic() - started), "writing": float(writing.is_set()), **reading}
            )
            await asyncio.sleep(SAMPLE_SECONDS)

    tasks = [asyncio.create_task(writer()) for _ in range(WRITERS)]
    tasks += [asyncio.create_task(reader()) for _ in range(READERS)] + [asyncio.create_task(sampler())]
    settled: list[float] = []
    profiles: list[dict[str, Any]] = []
    for phase_index in range(phases):
        phase = phase_index
        writing.set()
        await asyncio.sleep(write_minutes * 60)
        writing.clear()
        await asyncio.sleep(idle_minutes * 60)
        tail = [s["anon"] for s in samples[-max(3, int(idle_minutes * 60 / SAMPLE_SECONDS) // 2) :]]
        settled.append(statistics.median(tail))
        if PROFILE:
            profiles.append({"phase": len(settled), **await asyncio.to_thread(rig.heap)})
    stop.set()
    await asyncio.gather(*tasks)
    rig.compose("restart", "--timeout=10", "objectstore")
    await asyncio.sleep(30)
    after_restart = rig.memory()
    peak = max(s["total"] for s in samples)
    kills = max(s["oom_kill"] for s in samples)
    drift = [round(value / settled[0] - 1, 3) for value in settled]
    own_peak = max(s["anon"] for s in samples)
    checks = {
        "own_memory_peak_below_80_percent_of_limit": own_peak < PEAK_FRACTION * LIMIT_BYTES / MIB,
        "own_memory_does_not_grow_phase_after_phase": all(d <= SETTLE_FRACTION for d in drift),
        "no_memory_kill": kills == 0,
    }
    if os.environ.get("RAG_GOMEMLIMIT"):
        checks["throughput_within_10_percent_of_run_1"] = len(written) >= 0.9 * BASELINE_OBJECTS
        checks["no_write_refused"] = refused == 0
    cpu = samples[-1]["cpu_seconds"] - samples[0]["cpu_seconds"]
    await store.close()
    await admin.close()
    return {
        "phases": phases, "write_minutes": write_minutes, "idle_minutes": idle_minutes,
        "objects_written": len(written), "writes_refused": refused,
        "writes_refused_by_phase": refused_by_phase,
        "write_refusal_categories": refused_categories,
        "bytes_written_mib": round(bytes_written / MIB, 1),
        "first_internal_error_context": diagnostics,
        "criteria_version": 2, "heap_after_each_idle": profiles,
        "gomemlimit": os.environ.get("RAG_GOMEMLIMIT"),
        "cpu_seconds_per_1000_objects": round(cpu / max(len(written), 1) * 1000, 2),
        "limit_mib": LIMIT_BYTES / MIB, "peak_total_mib": round(peak, 1),
        "peak_own_mib": round(max(s["anon"] for s in samples), 1),
        "peak_cache_mib": round(max(s["file"] for s in samples), 1),
        "own_memory_after_each_idle_mib": [round(v, 1) for v in settled], "drift_from_first": drift,
        "after_restart": {k: round(v, 1) for k, v in after_restart.items()},
        "checks": checks, "ok": all(checks.values()),
        "samples": samples[:: max(1, len(samples) // 60)],
    }  # fmt: skip


def main(argv: list[str]) -> int:
    phases = int(argv[0]) if argv else 3
    write_minutes = float(argv[1]) if len(argv) > 1 else 6.0
    idle_minutes = float(argv[2]) if len(argv) > 2 else 3.0
    with tempfile.TemporaryDirectory() as directory:
        rig = Rig(Path(directory) / "secrets")
        if rig.compose("ps", "-aq").strip():
            print(f"project {PROJECT} already exists; not touching it", file=sys.stderr)
            return 1
        try:
            rig.compose("up", "--detach", "--build", "--wait", "--wait-timeout=180", "objectstore")
            result = asyncio.run(run(rig, phases, write_minutes, idle_minutes))
        finally:
            rig.compose("down", "--volumes", "--timeout=30")
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
