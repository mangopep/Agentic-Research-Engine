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


def backup(stack: Stack, directory: Path) -> dict[str, object]:
    directory = directory.resolve()
    directory.mkdir(mode=0o700, parents=True)  # never into an existing backup
    started = datetime.now(UTC)
    with (directory / DUMP).open("wb") as dump:
        stack.run("exec", "-T", "postgres", "pg_dump", "-U", "rag", "-Fc", "rag", stdout=dump)
    (directory / OBJECTS).mkdir(mode=0o700)
    stack.objects("export", directory / OBJECTS)
    files = [path for path in (directory / OBJECTS).glob("*/*") if not path.name.startswith(".")]
    manifest = {
        "started_at": started.isoformat(),  # the point the database can be recovered to
        "finished_at": datetime.now(UTC).isoformat(),
        "database_sha256": hashlib.sha256((directory / DUMP).read_bytes()).hexdigest(),
        "objects": len(files),
        "object_bytes": sum(path.stat().st_size for path in files),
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
