"""Back up or restore the local stack's database and documents together.

    python scripts/backup.py backup DIRECTORY
    python scripts/backup.py restore DIRECTORY

Stop nothing to back up. Restore into a stack whose database is empty; it never overwrites.
The directory holds unencrypted documents: protect and encrypt it. The files in `.secrets/`
are not included; keep them separately.
"""

import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DUMP, MANIFEST, OBJECTS = "database.dump", "manifest.json", "objects"
# Tables whose rows are only ever added, so the number in a restored database lies between the number counted
# just before the dump and the number counted just after it.
COUNTED = (
    "collections", "documents", "document_versions", "chunks", "chunk_embeddings", "document_rights",
    "admin_audit", "backup_runs",
)  # fmt: skip


class BackupError(Exception):
    pass


class Stack:
    def __init__(self, compose: tuple[str, ...] = ("docker", "compose", "--profile=app")) -> None:
        self.compose = compose
        self.environment = dict(os.environ)

    def run(self, *arguments: str, **options: object) -> subprocess.CompletedProcess[bytes]:
        done: subprocess.CompletedProcess[bytes] = subprocess.run(  # noqa: S603  fixed commands
            [*self.compose, *arguments],
            cwd=ROOT,
            env=self.environment,
            check=False,
            stderr=subprocess.PIPE,
            **options,  # type: ignore[call-overload]
        )
        if done.returncode:
            raise BackupError(f"{arguments[0]} failed: {done.stderr.decode(errors='replace')[-2000:]}")
        return done

    def objects(self, command: str, directory: Path) -> None:
        # Run as this user, so the files belong to whoever takes the backup.
        self.run(
            "run", "--rm", "--no-deps", f"--user={os.getuid()}:{os.getgid()}",
            f"--volume={directory}:/backup", "restore" if command == "import" else "backup",
            "python", "-m", "rag_engine.apps.backup", "--secrets-dir", "/run/secrets", command, "/backup",
            stdout=subprocess.PIPE,
        )  # fmt: skip

    def query(self, sql: str) -> str:
        psql = ("exec", "-T", "postgres", "psql", "-U", "rag", "-d", "rag", "-tAc", sql)
        return self.run(*psql, stdout=subprocess.PIPE).stdout.decode().strip()


def row_counts(stack: Stack) -> dict[str, int]:
    # The names are the constants above, never input.
    union = " UNION ALL ".join(f"SELECT '{name}', count(*) FROM {name}" for name in COUNTED)  # noqa: S608
    counts = {}
    for line in stack.query(union).splitlines():
        name, _, number = line.partition("|")
        counts[name] = int(number)
    return counts


def backup(stack: Stack, directory: Path) -> dict[str, object]:
    directory = directory.resolve()
    directory.mkdir(mode=0o700, parents=True)  # never into an existing backup
    started = datetime.now(UTC)
    rows_before = row_counts(stack)
    groups = sorted(filter(None, stack.query("SELECT DISTINCT trust_group FROM collections").splitlines()))
    revision = stack.query("SELECT version_num FROM alembic_version")
    with (directory / DUMP).open("wb") as dump:
        stack.run("exec", "-T", "postgres", "pg_dump", "-U", "rag", "-Fc", "rag", stdout=dump)
    (directory / OBJECTS).mkdir(mode=0o700)
    stack.objects("export", directory / OBJECTS)
    files = [path for path in (directory / OBJECTS).glob("*/*") if not path.name.startswith(".")]
    rows_after = row_counts(stack)
    manifest = {
        "started_at": started.isoformat(),  # the point the database can be recovered to
        "finished_at": datetime.now(UTC).isoformat(),
        "database_sha256": hashlib.sha256((directory / DUMP).read_bytes()).hexdigest(),
        "objects": len(files),
        "object_bytes": sum(path.stat().st_size for path in files),
        "dump_bytes": (directory / DUMP).stat().st_size,
        "schema_revision": revision,
        "trust_groups": groups,  # a restore needs a key for each of them
        "rows_before": rows_before,
        "rows_after": rows_after,
    }
    (directory / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def restore(stack: Stack, directory: Path) -> None:
    directory = directory.resolve()
    if not (directory / MANIFEST).is_file():
        raise BackupError("no manifest: the backup is incomplete")
    manifest = json.loads((directory / MANIFEST).read_text())
    if hashlib.sha256((directory / DUMP).read_bytes()).hexdigest() != manifest["database_sha256"]:
        raise BackupError("the database dump is damaged")
    migrated = stack.query("SELECT count(*) FROM pg_tables WHERE tablename = 'collections'") != "0"
    if migrated and stack.query("SELECT count(*) FROM collections") != "0":
        raise BackupError("the database is not empty; restore never overwrites")
    with (directory / DUMP).open("rb") as dump:
        stack.run(
            "exec", "-T", "postgres", "pg_restore", "-U", "rag", "-d", "rag",
            "--clean", "--if-exists", "--exit-on-error", "--single-transaction", stdin=dump,
        )  # fmt: skip
    stack.objects("import", directory / OBJECTS)
    # A run that was going when the dump was taken is in the restored ledger as running, and is not alive.
    stack.query(
        "UPDATE backup_runs SET state = 'interrupted', finished_at = now(), "
        "error = 'it was running when the backup was taken' WHERE state = 'running'"
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in {"backup", "restore"}:
        print(__doc__, file=sys.stderr)
        return 1
    command, directory = argv[0], Path(argv[1])
    try:
        if command == "backup":
            print(json.dumps(backup(Stack(), directory), indent=2))
        else:
            restore(Stack(), directory)
            print("restored; every referenced object is intact")
    except (BackupError, OSError) as error:
        print(f"{command}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
