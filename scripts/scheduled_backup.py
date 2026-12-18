"""Take a backup on a schedule, check it, keep the newest few and record the outcome in the database.

    python scripts/scheduled_backup.py ROOT [--keep 7]

Run it from cron or launchd once a day. Each run makes `ROOT/backup-<UTC time>` with
`scripts/backup.py`, checks the result against its manifest, and only then removes the oldest backups
beyond `--keep`. A failed run leaves the older backups alone and removes its own partial directory.

The outcome goes to the `backup_runs` table of the stack's database (a row is written when the run
starts and kept fresh while it works, so a killed run is found and recorded as interrupted by the next
one). The worker exports it as metrics and Prometheus alerts on a failed, interrupted, stalled, unverified
or overdue backup. Nothing has to be running when the backup does, and a restart of any process loses
nothing. The outcome is also written to `ROOT/status.json`.

If the database cannot be reached the backup cannot be taken either; the run fails, `status.json` says
why, and the overdue alert fires when no backup has succeeded for 26 hours.

Exit status: 0 backed up, 1 failed, 3 another run is still going.
"""

import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID

from backup import DUMP, MANIFEST, OBJECTS, ROOT, BackupError, Stack, backup
from rag_engine.adapters.postgres import Database
from rag_engine.adapters.postgres.backup_runs import BackupRuns, Kind

NAME = re.compile(r"^backup-\d{8}T\d{6}Z$")
MINIMUM_KEEP = 2  # one good backup must always survive the one being written
STATUS, LOCK = "status.json", ".lock"
HEARTBEAT_SECONDS = 60


class BusyError(Exception):
    pass


def verify(directory: Path) -> dict[str, object]:
    """Check what is on disk against the manifest. Does not restore; see the restore drill."""
    try:
        manifest = json.loads((directory / MANIFEST).read_text())
    except (OSError, ValueError) as error:
        raise BackupError(f"no readable manifest: {error}") from error
    digest = hashlib.sha256()
    with (directory / DUMP).open("rb") as dump:
        while piece := dump.read(1 << 20):
            digest.update(piece)
    if digest.hexdigest() != manifest.get("database_sha256"):
        raise BackupError("the database dump does not match its manifest")
    files = [path for path in (directory / OBJECTS).glob("*/*") if not path.name.startswith(".")]
    if len(files) != manifest.get("objects"):
        raise BackupError(f"manifest lists {manifest.get('objects')} objects, found {len(files)}")
    if sum(path.stat().st_size for path in files) != manifest.get("object_bytes"):
        raise BackupError("the objects' total size does not match the manifest")
    return dict(manifest)


def complete_backups(root: Path) -> list[Path]:
    """Directories made by this tool and finished (they have a manifest), oldest first."""
    return sorted(path for path in root.iterdir() if NAME.match(path.name) and (path / MANIFEST).is_file())


def remove_interrupted(root: Path) -> list[str]:
    """Delete what an earlier run left half-written because it was killed: a directory this tool names
    with no manifest. Called only while holding the lock, so no run is writing one now."""
    removed = []
    for path in sorted(root.iterdir()):
        if NAME.match(path.name) and path.is_dir() and not (path / MANIFEST).is_file():
            shutil.rmtree(path)
            removed.append(path.name)
    return removed


def prune(root: Path, keep: int) -> list[str]:
    """Remove the oldest complete backups beyond `keep`. Touches nothing else under `root`."""
    removed = []
    for path in complete_backups(root)[:-keep]:
        shutil.rmtree(path)
        removed.append(path.name)
    return removed


class Ledger(Protocol):
    """Where outcomes are recorded. Every call may raise; a run does not fail because of it."""

    def start(self, kind: Kind, name: str) -> UUID: ...
    def heartbeat(self, run_id: UUID) -> None: ...
    def finish(
        self,
        run_id: UUID,
        *,
        ok: bool,
        objects: int = 0,
        object_bytes: int = 0,
        dump_bytes: int = 0,
        verified: bool = False,
        error: str = "",
    ) -> None: ...


class PostgresLedger:
    """The `backup_runs` table of the stack's database, reached on its published port. Each call opens a
    short connection, so none is held for the length of a backup."""

    def __init__(self, host: str = "127.0.0.1", port: int | None = None, secrets: Path | None = None) -> None:
        self._host = host
        self._port = port or int(os.environ.get("RAG_POSTGRES_PUBLISHED_PORT", "5432"))
        directory = secrets or Path(os.environ.get("COMPOSE_SECRETS_DIR", ROOT / ".secrets"))
        self._password = (directory / "rag_database_password").read_text()

    def _call(self, work: Callable[[BackupRuns], object]) -> object:
        async def go() -> object:
            database = Database(
                host=self._host,
                port=self._port,
                database="rag",
                user="rag",
                password=self._password,
                timeout=10,
            )
            await database.open()
            try:
                return await work(BackupRuns(database))  # type: ignore[misc]
            finally:
                await database.close()

        return asyncio.run(go())

    def start(self, kind: Kind, name: str) -> UUID:
        return self._call(lambda runs: runs.start(kind, name))  # type: ignore[return-value]

    def heartbeat(self, run_id: UUID) -> None:
        self._call(lambda runs: runs.heartbeat(run_id))

    def finish(self, run_id: UUID, **outcome: object) -> None:
        self._call(lambda runs: runs.finish(run_id, **outcome))  # type: ignore[arg-type]


class Heartbeat:
    """Keeps a run's heartbeat fresh while it works, so a run that died is told from one that is slow."""

    def __init__(self, ledger: Ledger | None, run_id: UUID | None, every: float = HEARTBEAT_SECONDS) -> None:
        self._ledger, self._run_id, self._every = ledger, run_id, every
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True)

    def _beat(self) -> None:
        while self._ledger and self._run_id and not self._stop.wait(self._every):
            with contextlib.suppress(Exception):  # a missed beat is not worth ending the backup for
                self._ledger.heartbeat(self._run_id)

    def __enter__(self) -> "Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def run(
    root: Path,
    keep: int,
    *,
    take: Callable[[Path], dict[str, object]],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ledger: Ledger | None = None,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
) -> dict[str, object]:
    """One scheduled run. Raises `BusyError` if another is going; returns the status it recorded."""
    if keep < MINIMUM_KEEP:
        raise ValueError(f"--keep must be at least {MINIMUM_KEEP}")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / LOCK).open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BusyError from error
        previous = _read_status(root)
        interrupted = remove_interrupted(root)
        started, clock = now(), time.monotonic()
        directory = root / f"backup-{started:%Y%m%dT%H%M%SZ}"
        ledger_errors: list[str] = []

        def record(work: Callable[[], object]) -> object:
            if ledger is None:
                return None
            try:
                return work()
            except Exception as error:  # the ledger is a report, not a part of the backup
                ledger_errors.append(f"{type(error).__name__}: {str(error)[:200]}")
                return None

        run_id = record(lambda: ledger.start("backup", directory.name) if ledger else None)
        error_text = None
        manifest: dict[str, object] = {}
        dump_bytes = 0
        created = False
        try:
            if directory.exists():  # never remove a backup this run did not make
                raise BackupError(f"{directory.name} already exists")
            created = True
            with Heartbeat(
                ledger if run_id else None, run_id if isinstance(run_id, UUID) else None, heartbeat_seconds
            ):
                take(directory)
                manifest = verify(directory)  # raises unless the dump and every object match the manifest
            dump_bytes = (directory / DUMP).stat().st_size
            prune(root, keep)  # only after this one is known to be good
        except (BackupError, OSError, ValueError) as error:
            error_text = str(error)[-500:]
            if created:
                shutil.rmtree(directory, ignore_errors=True)  # a partial backup is worse than none
        finished = now()
        ok = error_text is None
        status: dict[str, object] = {
            "last_run_ok": ok,
            "last_run_at": int(finished.timestamp()),
            "last_success_at": int(finished.timestamp()) if ok else previous.get("last_success_at", 0),
            "duration_seconds": round(time.monotonic() - clock, 3),
            "objects": manifest.get("objects", previous.get("objects", 0)),
            "object_bytes": manifest.get("object_bytes", previous.get("object_bytes", 0)),
            "retained": len(complete_backups(root)),
            "error": error_text,
            "removed_interrupted": interrupted,
        }
        if isinstance(run_id, UUID):
            record(
                lambda: ledger.finish(  # type: ignore[union-attr]
                    run_id,
                    ok=ok,
                    objects=int(manifest.get("objects", 0)),  # type: ignore[call-overload]
                    object_bytes=int(manifest.get("object_bytes", 0)),  # type: ignore[call-overload]
                    dump_bytes=dump_bytes,
                    verified=ok,
                    error=error_text or "",
                )
            )
        if ledger_errors:
            status["ledger_error"] = ledger_errors[-1]
        _write(root / STATUS, json.dumps(status, indent=2) + "\n")
        return status


def _read_status(root: Path) -> dict[str, object]:
    try:
        return json.loads((root / STATUS).read_text())  # type: ignore[no-any-return]
    except (OSError, ValueError):
        return {}


def _write(path: Path, text: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)  # readers never see half a file


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--keep", type=int, default=7)
    arguments = parser.parse_args(argv)
    try:
        ledger: Ledger | None = PostgresLedger()
    except OSError as error:  # no secrets file: the backup itself needs them, so this will fail below
        print(f"scheduled-backup: no ledger: {error}", file=sys.stderr)
        ledger = None
    try:
        status = run(
            arguments.root,
            arguments.keep,
            take=lambda directory: backup(Stack(), directory),
            ledger=ledger,
        )
    except BusyError:
        print("scheduled-backup: another run is still going", file=sys.stderr)
        return 3
    except ValueError as error:
        print(f"scheduled-backup: {error}", file=sys.stderr)
        return 1
    print(json.dumps(status, indent=2))
    return 0 if status["last_run_ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
