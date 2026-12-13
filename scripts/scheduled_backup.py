"""Take a backup on a schedule, check it, keep the newest few and report the outcome.

    python scripts/scheduled_backup.py ROOT [--keep 7] [--pushgateway http://localhost:9091]

Run it from cron or launchd once a day. Each run makes `ROOT/backup-<UTC time>` with
`scripts/backup.py`, checks the result, and only then removes the oldest backups beyond `--keep`.
A failed run leaves the older backups alone and removes its own partial directory. The outcome is
written to `ROOT/status.json` and `ROOT/backup.prom` and, when asked, pushed to a Pushgateway, so
Prometheus can alert when a backup failed or none has succeeded for 26 hours.

Exit status: 0 backed up, 1 failed, 3 another run is still going.
"""

import argparse
import fcntl
import hashlib
import json
import re
import shutil
import sys
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from backup import DUMP, MANIFEST, OBJECTS, BackupError, Stack, backup

NAME = re.compile(r"^backup-\d{8}T\d{6}Z$")
MINIMUM_KEEP = 2  # one good backup must always survive the one being written
STATUS, METRICS, LOCK = "status.json", "backup.prom", ".lock"
JOB = "rag_backup"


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


def metrics_text(status: dict[str, object]) -> str:
    lines = [
        ("rag_backup_last_run_success", "1 if the latest backup run succeeded, else 0",
         1 if status["last_run_ok"] else 0),
        ("rag_backup_last_run_timestamp_seconds", "When the latest run finished",
         status["last_run_at"]),
        ("rag_backup_last_success_timestamp_seconds", "When a backup last succeeded",
         status["last_success_at"]),
        ("rag_backup_duration_seconds", "How long the latest run took", status["duration_seconds"]),
        ("rag_backup_objects", "Objects in the newest good backup", status["objects"]),
        ("rag_backup_bytes", "Object bytes in the newest good backup", status["object_bytes"]),
        ("rag_backup_retained", "Complete backups kept", status["retained"]),
    ]  # fmt: skip
    out = []
    for name, help_text, value in lines:
        out += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge", f"{name} {value}"]
    return "\n".join(out) + "\n"


def push(url: str, body: str) -> None:
    request = urllib.request.Request(  # noqa: S310  an address the operator chose
        f"{url.rstrip('/')}/metrics/job/{JOB}", data=body.encode(), method="PUT"
    )
    urllib.request.urlopen(request, timeout=10).close()  # noqa: S310


def run(
    root: Path,
    keep: int,
    *,
    take: Callable[[Path], dict[str, object]],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    pushgateway: str | None = None,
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
        error_text = None
        manifest: dict[str, object] = {}
        created = False
        try:
            if directory.exists():  # never remove a backup this run did not make
                raise BackupError(f"{directory.name} already exists")
            created = True
            take(directory)
            manifest = verify(directory)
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
        _write(root / STATUS, json.dumps(status, indent=2) + "\n")
        _write(root / METRICS, metrics_text(status))
        if pushgateway:
            try:
                push(pushgateway, metrics_text(status))
            except OSError as error:  # the files above still tell the story
                status["push_error"] = str(error)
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
    parser.add_argument("--pushgateway")
    arguments = parser.parse_args(argv)
    try:
        status = run(
            arguments.root,
            arguments.keep,
            take=lambda directory: backup(Stack(), directory),
            pushgateway=arguments.pushgateway,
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
