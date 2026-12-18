# ruff: noqa: E501, ASYNC240, S607
"""Acceptance of scheduled backups on a real stack with real papers: schedule, retention, failure, restart, drill.

    python scripts/backup_acceptance.py DATASET_DIR [--papers 12]

DATASET_DIR holds real papers (NAME.pdf and NAME.xml, see scripts/eval_pdf_extractors.py). Starts its own Compose
project (PostgreSQL, the object store, the worker, the OpenTelemetry collector and Prometheus, with real volumes
it alone creates and removes), stores the papers, and then runs `scripts/scheduled_backup.py` as an operator
would, reading what Prometheus reports about it:

1. nothing has run: no success is reported;
2. a backup: reported with its time, size, object count and as verified; the files check out;
3. retention: with `--keep 2`, five runs leave two complete backups;
4. a failure (the object store stopped): the run is `failed`, the older backups survive, the failure is
   reported as the latest state and the last success is unchanged; after the store is back the next run succeeds;
5. a run killed in the middle: found as `interrupted` by the next run, which succeeds, and no half-written
   backup is left;
6. restarts: after the worker and Prometheus are restarted the same figures are reported;
7. the alert rules are loaded and healthy in Prometheus, and the overdue rule's expression evaluates;
8. a restore drill of the newest backup, in its own stack, and its result is reported.

Prints one JSON result; exit status 0 only if every check holds. The overdue and never-succeeded alerts depend on
hours passing and are covered by promtool unit tests against the same rules file, not by this run.
"""

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import trust_groups
from backup import ROOT, BackupError, Stack
from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.storage import ObjectRef
from rag_engine.engine.services.vault import DocumentVault

PROJECT = "rag-backup-acceptance"
DATABASE_PORT, S3_PORT, PROMETHEUS_PORT = 35442, 38342, 39092
BUCKET = "rag-documents"
SERVICES = ("postgres", "objectstore", "worker", "otel-collector", "prometheus")


def query(expression: str) -> dict[tuple[tuple[str, str], ...], float]:
    url = f"http://127.0.0.1:{PROMETHEUS_PORT}/api/v1/query?" + urllib.parse.urlencode({"query": expression})
    with urllib.request.urlopen(url, timeout=10) as response:
        data = json.load(response)["data"]["result"]
    return {tuple(sorted(r["metric"].items())): float(r["value"][1]) for r in data}


def value(expression: str) -> float | None:
    found = query(expression)
    return next(iter(found.values())) if found else None


def eventually(check: Any, seconds: float = 120, what: str = "") -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(2)
    raise AssertionError(f"timed out waiting for {what}")


class Rig:
    def __init__(self, directory: Path) -> None:
        self.secrets = directory / "secrets"
        create(self.secrets)
        trust_groups.add(self.secrets, "acceptance")
        self.backups = directory / "backups"
        self.environment = os.environ | {
            "COMPOSE_PROJECT_NAME": PROJECT,
            "COMPOSE_FILE": "compose.yaml:tests/integration/compose.backup.yaml",
            "COMPOSE_PROFILES": "app,observability",
            "COMPOSE_SECRETS_DIR": str(self.secrets),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DATABASE_PORT),
            "RAG_S3_PUBLISHED_PORT": str(S3_PORT),
            "RAG_PROMETHEUS_PUBLISHED_PORT": str(PROMETHEUS_PORT),
            "RAG_OTLP_ENDPOINT": "http://otel-collector:4318",
        }
        self.stack = Stack(("docker", "compose"))
        self.stack.environment = dict(self.environment)

    def scheduled(self, keep: int = 7, **options: Any) -> subprocess.Popen[str]:
        return subprocess.Popen(  # noqa: S603  fixed command
            [sys.executable, str(ROOT / "scripts" / "scheduled_backup.py"), str(self.backups), f"--keep={keep}"],
            cwd=ROOT, env=self.environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options,
        )  # fmt: skip

    def run_scheduled(self, keep: int = 7) -> tuple[int, dict[str, Any]]:
        process = self.scheduled(keep)
        out, err = process.communicate(timeout=900)
        try:
            return process.returncode, json.loads(out)
        except ValueError:
            return process.returncode, {"stdout": out[-500:], "stderr": err[-800:]}

    def sql(self, statement: str) -> str:
        return self.stack.query(statement)

    def complete(self) -> list[str]:
        return sorted(p.name for p in self.backups.glob("backup-*") if (p / "manifest.json").is_file())

    def partial(self) -> list[str]:
        return sorted(p.name for p in self.backups.glob("backup-*") if not (p / "manifest.json").is_file())


async def store_papers(rig: Rig, dataset: Path, papers: int) -> int:
    password = (rig.secrets / "rag_database_password").read_text()
    await migrate(host="127.0.0.1", port=DATABASE_PORT, database="rag", user="rag", password=password)
    database = Database(
        host="127.0.0.1", port=DATABASE_PORT, database="rag", user="rag", password=password, timeout=10
    )
    await database.open()
    documents = DocumentStore(database)
    stores = GroupStores(
        Settings(
            environment="test", s3_endpoint=f"https://127.0.0.1:{S3_PORT}", s3_bucket=BUCKET,
            s3_ca_file=rig.secrets / "objectstore_ca", s3_group_keys_dir=rig.secrets / "groups",
        ),
        documents,
    )  # fmt: skip
    try:
        collection = await documents.ensure_collection(f"acceptance-{uuid4()}")
        await documents.assign_trust_group(collection, "acceptance", "backup acceptance")
        vault = DocumentVault(stores, documents)
        stored = 0
        for path in sorted(dataset.glob("*.pdf"))[:papers] + sorted(dataset.glob("*.xml"))[:papers]:
            data = path.read_bytes()

            async def pieces(data: bytes = data) -> Any:
                for start in range(0, len(data), 65536):
                    yield data[start : start + 65536]

            def describe(ref: ObjectRef, path: Path = path) -> NewVersion:
                return NewVersion(
                    collection, "acceptance", path.name, ref.sha256, "pending", "pending", datetime.now(UTC),
                    title=path.stem, object_key=ref.key,
                )  # fmt: skip

            await vault.save(collection, pieces(), describe)
            stored += 1
        return stored
    finally:
        await database.close()
        await stores.close()


def run(rig: Rig, dataset: Path, papers: int, progress: dict[str, Any]) -> dict[str, Any]:
    log: dict[str, Any] = progress.setdefault("log", {})
    checks: dict[str, bool] = progress.setdefault("checks", {})
    rig.stack.run("up", "--detach", "--build", "--wait", "--wait-timeout=300", *SERVICES)
    stored = asyncio.run(store_papers(rig, dataset, papers))
    log["objects_stored"] = stored
    success = 'rag_backup_last_success_timestamp_seconds{kind="backup"}'

    # 1. nothing has run
    eventually(lambda: value(success) is not None, 120, "the worker's first backup figures")
    checks["nothing_reported_before_a_run"] = value(success) == 0.0 and (
        value('rag_backup_last_run{kind="backup",state="none"}') == 1.0
    )

    # 2. one backup
    code, first = rig.run_scheduled(keep=2)
    log["first_backup"] = first
    manifest = json.loads((rig.backups / rig.complete()[-1] / "manifest.json").read_text())
    eventually(lambda: (value(success) or 0) > 0, 90, "the success time in Prometheus")
    checks["backup_succeeded"] = code == 0 and first.get("last_run_ok") is True
    checks["success_time_reported"] = abs((value(success) or 0) - first["last_success_at"]) < 5
    checks["verified_reported"] = value('rag_backup_last_verified{kind="backup"}') == 1.0
    checks["objects_and_size_reported"] = (
        value('rag_backup_last_objects{kind="backup"}') == manifest["objects"] == first["objects"]
        and value('rag_backup_last_size_bytes{kind="backup"}') == manifest["object_bytes"]
        and value('rag_backup_last_dump_size_bytes{kind="backup"}') == manifest["dump_bytes"]
        and (value('rag_backup_last_duration_seconds{kind="backup"}') or 0) > 0
    )
    checks["manifest_has_what_a_drill_needs"] = all(
        key in manifest for key in ("schema_revision", "trust_groups", "rows_before", "rows_after")
    ) and manifest["trust_groups"] == ["acceptance"]

    # 3. retention
    for _ in range(4):
        time.sleep(1.1)  # each backup is named by the second
        rig.run_scheduled(keep=2)
    checks["retention_keeps_two"] = len(rig.complete()) == 2 and not rig.partial()

    def last_success_in_the_ledger() -> float:
        return float(
            rig.sql(
                "SELECT EXTRACT(EPOCH FROM max(finished_at)) FROM backup_runs WHERE kind = 'backup' AND state = 'succeeded'"
            )
        )

    eventually(
        lambda: abs((value(success) or 0) - last_success_in_the_ledger()) < 0.01,
        90,
        "the latest success in Prometheus",
    )
    before_failure = value(success)

    # 4. a failure, then recovery
    rig.stack.run("stop", "objectstore")
    time.sleep(1.1)
    code, failed = rig.run_scheduled(keep=2)
    log["failed_run"] = {k: failed.get(k) for k in ("last_run_ok", "error", "retained")}
    eventually(lambda: value('rag_backup_last_run{kind="backup",state="failed"}') == 1.0, 90, "the failure")
    checks["failure_reported"] = code == 1 and failed["last_run_ok"] is False
    checks["failure_kept_older_backups_and_left_nothing_partial"] = (
        len(rig.complete()) == 2 and not rig.partial()
    )
    checks["failure_did_not_replace_the_last_success"] = value(success) == before_failure
    rig.stack.run("start", "objectstore")
    rig.stack.run("up", "--detach", "--wait", "--wait-timeout=120", "objectstore")
    time.sleep(1.1)
    code, again = rig.run_scheduled(keep=2)
    eventually(lambda: value('rag_backup_last_run{kind="backup",state="succeeded"}') == 1.0, 90, "recovery")
    checks["recovered_after_the_store_came_back"] = code == 0 and again["last_run_ok"] is True
    checks["success_moved_forward"] = (value(success) or 0) > (before_failure or 0)

    # 5. a run killed in the middle. The store is paused so that the export hangs and the run stays running.
    time.sleep(1.1)
    rig.stack.run("pause", "objectstore")
    process = rig.scheduled(keep=2)
    deadline = time.monotonic() + 60
    while rig.sql("SELECT count(*) FROM backup_runs WHERE state = 'running'") != "1":
        if time.monotonic() > deadline:
            raise AssertionError("no running row appeared")
        time.sleep(0.3)
    running_seen = eventually(
        lambda: value('rag_backup_last_run{kind="backup",state="running"}') == 1.0,
        90,
        "running in Prometheus",
    )
    # The directory exists from the start of the run, and the paused store keeps it from finishing: kill it now.
    deadline = time.monotonic() + 60
    while not rig.partial():
        if time.monotonic() > deadline:
            raise AssertionError("the run never made its directory")
        time.sleep(0.05)
    half_written = rig.partial()
    heartbeat_age = value('rag_backup_running_heartbeat_age_seconds{kind="backup"}')
    subprocess.run(["pkill", "-KILL", "-P", str(process.pid)], check=False)  # noqa: S603  its docker clients
    process.send_signal(signal.SIGKILL)
    process.communicate()
    stray = subprocess.run(  # noqa: S603  fixed command
        ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}",
         "--filter", "label=com.docker.compose.oneoff=True"],
        capture_output=True, text=True, check=False,
    ).stdout.split()  # fmt: skip
    for container in stray:  # the killed run's container, which nothing owns now
        subprocess.run(["docker", "rm", "-f", container], check=False, capture_output=True)  # noqa: S603
    rig.stack.run("unpause", "objectstore")
    time.sleep(1.1)
    checks["running_run_reported"] = bool(running_seen)
    checks["killed_run_left_a_half_written_directory"] = half_written != []
    checks["heartbeat_was_fresh_while_it_ran"] = heartbeat_age is not None and heartbeat_age < 130
    code, after_kill = rig.run_scheduled(keep=2)
    log["after_kill"] = {k: after_kill.get(k) for k in ("last_run_ok", "removed_interrupted")}
    interrupted = rig.sql("SELECT count(*) FROM backup_runs WHERE state = 'interrupted'")
    checks["killed_run_found_as_interrupted"] = code == 0 and int(interrupted) >= 1
    checks["half_written_directory_removed_by_the_next_run"] = bool(after_kill.get("removed_interrupted"))
    checks["no_partial_backup_remains"] = not rig.partial() and len(rig.complete()) == 2

    # 6. restarts. After a minute's freeze the store takes a while to register its volumes again.
    def store_healthy() -> bool:
        health = subprocess.run(  # noqa: S603  fixed command
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", f"{PROJECT}-objectstore-1"],
            capture_output=True, text=True, check=False,
        ).stdout.strip()  # fmt: skip
        return health == "healthy"

    started_waiting = time.monotonic()
    eventually(store_healthy, 180, "the store to be healthy again after the freeze")
    log["store_seconds_to_recover_after_the_freeze"] = round(time.monotonic() - started_waiting, 1)
    figures = {name: value(name) for name in (success, 'rag_backup_last_objects{kind="backup"}')}
    rig.stack.run("restart", "worker", "prometheus")
    rig.stack.run("up", "--detach", "--wait", "--wait-timeout=120", "worker", "prometheus")
    eventually(lambda: (value(success) or 0) > 0, 120, "figures after the restart")
    checks["figures_survive_restarts"] = {name: value(name) for name in figures} == figures

    # 7. the rules
    rules = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PROMETHEUS_PORT}/api/v1/rules", timeout=10))[
        "data"
    ]["groups"]
    backup_rules = [r for g in rules if g["name"] == "rag-backup" for r in g["rules"]]
    checks["backup_rules_loaded_and_healthy"] = len(backup_rules) == 7 and all(
        r["health"] == "ok" for r in backup_rules
    )
    age = value(f"time() - {success}")
    checks["overdue_expression_reads_a_recent_success"] = age is not None and 0 < age < 3600
    firing = [r["name"] for r in backup_rules if r.get("state") == "firing"]
    log["backup_alerts_firing_after_recovery"] = firing
    checks["nothing_fires_after_recovery"] = firing == []

    # 8. the restore drill
    drill = subprocess.run(  # noqa: S603  fixed command
        [sys.executable, str(ROOT / "scripts" / "restore_drill.py"), str(rig.backups)],
        cwd=ROOT, env=rig.environment, text=True, capture_output=True, timeout=1800, check=False,
    )  # fmt: skip
    try:
        log["restore_drill"] = json.loads(
            drill.stdout[drill.stdout.index('{\n  "backup"') :]
        )  # after the logs of the restore
    except ValueError:
        log["restore_drill"] = {"stdout": drill.stdout[-500:], "stderr": drill.stderr[-1500:]}
    checks["restore_drill_passed"] = drill.returncode == 0 and bool(log["restore_drill"].get("ok"))
    drill_success = 'rag_backup_last_success_timestamp_seconds{kind="restore-drill"}'
    eventually(lambda: (value(drill_success) or 0) > 0, 90, "the drill in Prometheus")
    checks["restore_drill_reported"] = value('rag_backup_last_verified{kind="restore-drill"}') == 1.0

    return {**log, "checks": checks, "ok": all(checks.values())}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--papers", type=int, default=12)
    arguments = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as directory:
        rig = Rig(Path(directory))
        progress: dict[str, Any] = {}
        try:
            result = run(rig, arguments.dataset, arguments.papers, progress)
        except (AssertionError, BackupError) as error:  # say how far it got, and what the last run reported
            result = {
                **progress["log"],
                "checks": progress["checks"],
                "ok": False,
                "stopped": str(error)[-1500:],
            }
            result["containers"] = subprocess.run(  # noqa: S603  fixed command
                ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={PROJECT}", "--format", "{{.Names}} {{.Status}}"],
                capture_output=True, text=True, check=False,
            ).stdout  # fmt: skip
            result["objectstore_log"] = subprocess.run(  # noqa: S603
                ["docker", "logs", "--tail", "25", f"{PROJECT}-objectstore-1"],
                capture_output=True,
                text=True,
                check=False,
            ).stderr[-2500:]
            result["status_json"] = (
                (rig.backups / "status.json").read_text() if (rig.backups / "status.json").exists() else None
            )
            result["backup_runs"] = rig.sql(
                "SELECT kind, state, backup_name, error FROM backup_runs ORDER BY started_at"
            )
        finally:
            rig.stack.run("down", "--volumes", "--timeout=30")
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
