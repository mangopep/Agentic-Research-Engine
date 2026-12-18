"""Restore the newest backup into a new, empty stack, check it, and record the result.

A backup nobody has restored is a hope.

    python scripts/restore_drill.py ROOT [--backup backup-20261201T020000Z]

Starts an isolated Compose project (its own volumes, ports and fresh secrets, so it can never reach the real
stack), restores the backup into it and checks:

* the backup still matches its manifest (the dump's digest, every object's count and size);
* the restore ends with every object a document refers to present and intact, read back with the
  read-only keys;
* the database is at the schema revision the manifest names;
* each counted table holds between the number of rows counted just before the dump and just after it,
  and no version is ready without chunks and no chunk lacks a vector;
* the store holds exactly the objects the manifest lists.

The result goes to the `backup_runs` table of the real stack's database as a `restore-drill`, which the
worker exports; Prometheus warns when none has succeeded for 35 days or the latest failed. The drill's own
volumes are removed at the end. Run it monthly, and after changing the backup or the storage layout.

Exit status: 0 restored and checked, 1 failed.
"""

import argparse
import asyncio
import contextlib
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import trust_groups
from backup import COUNTED, OBJECTS, BackupError, Stack, restore
from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.storage import StoreRole
from scheduled_backup import Ledger, PostgresLedger, complete_backups, verify

PROJECT = "rag-restore-drill"
DATABASE_PORT, S3_PORT = 35441, 38341
BUCKET = "rag-documents"
# Set beforehand: rebuilding a deployment of this size from its backup.
RESTORE_LIMIT_SECONDS = 600


def choose(root: Path, name: str | None) -> Path:
    backups = complete_backups(root)
    if name:
        for path in backups:
            if path.name == name:
                return path
        raise BackupError(f"{name} is not a complete backup under {root}")
    if not backups:
        raise BackupError(f"there is no complete backup under {root}")
    return backups[-1]


async def inspect(secrets: Path, manifest: dict[str, Any]) -> dict[str, object]:
    database = Database(
        host="127.0.0.1", port=DATABASE_PORT, database="rag", user="rag",
        password=(secrets / "rag_database_password").read_text(), timeout=10,
    )  # fmt: skip
    documents = DocumentStore(database)
    stores = GroupStores(
        Settings(
            environment="test", s3_endpoint=f"https://127.0.0.1:{S3_PORT}", s3_bucket=BUCKET,
            s3_ca_file=secrets / "objectstore_ca", s3_group_keys_dir=secrets / "groups",
        ),
        documents,
    )  # fmt: skip
    await database.open()
    try:
        async with database.transaction() as connection:
            revision = await connection.fetchval("SELECT version_num FROM alembic_version")
            counts = {name: await connection.fetchval(f"SELECT count(*) FROM {name}") for name in COUNTED}  # noqa: S608
            no_chunks = await connection.fetchval(
                "SELECT count(*) FROM document_versions v WHERE v.status = 'ready' "
                "AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.version_id = v.id)"
            )
            no_vector = await connection.fetchval(
                "SELECT count(*) FROM chunks c LEFT JOIN chunk_embeddings e ON e.chunk_id = c.id "
                "WHERE e.chunk_id IS NULL"
            )
        stored = 0
        for collection in await documents.collection_ids():
            with contextlib.suppress(Exception):  # a collection with no group holds nothing
                store = await stores.for_collection(collection, StoreRole.READ_ONLY)
                stored += sum([1 async for _ in store.list(collection)])
    finally:
        await database.close()
        await stores.close()
    before, after = manifest.get("rows_before", {}), manifest.get("rows_after", {})
    outside = {
        name: (before.get(name), counts[name], after.get(name))
        for name in COUNTED
        if name in before and not before[name] <= counts[name] <= after[name]
    }
    return {
        "schema_revision": revision,
        "schema_matches": revision == manifest.get("schema_revision", revision),
        "rows": counts,
        "rows_outside_the_manifest_range": outside,
        "ready_versions_without_chunks": no_chunks,
        "chunks_without_a_vector": no_vector,
        "objects_in_the_store": stored,
        "objects_match_the_manifest": stored == manifest["objects"],
    }


def drill(directory: Path) -> dict[str, object]:
    manifest = verify(directory)  # the backup on disk still matches what was written
    with tempfile.TemporaryDirectory() as temporary:
        secrets = Path(temporary) / "secrets"
        create(secrets)
        for group in manifest.get("trust_groups", []):  # type: ignore[attr-defined]
            trust_groups.add(secrets, str(group))
        stack = Stack(
            ("docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
             "--file=tests/integration/compose.backup.yaml", "--profile=app")
        )  # fmt: skip
        stack.environment |= {
            "COMPOSE_SECRETS_DIR": str(secrets),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DATABASE_PORT),
            "RAG_S3_PUBLISHED_PORT": str(S3_PORT),
        }
        if stack.run("ps", "-aq", stdout=-1).stdout.strip():
            raise BackupError(f"project {PROJECT} already exists; not touching it")
        started = time.monotonic()
        try:
            stack.run("up", "--detach", "--build", "--wait", "--wait-timeout=300", "postgres", "objectstore")
            stack.run("run", "--rm", "migrate")
            restore(stack, directory)  # refuses a damaged dump or a database that is not empty
            seconds = time.monotonic() - started
            stack.objects("verify", directory / OBJECTS)  # every referenced object, with the read-only keys
            found = asyncio.run(inspect(secrets, manifest))
        finally:
            stack.run("down", "--volumes", "--timeout=30")
    problems = []
    if not found["schema_matches"]:
        problems.append("the restored schema is not the manifest's")
    if found["rows_outside_the_manifest_range"]:
        problems.append("a table's row count is outside what the manifest counted")
    if found["ready_versions_without_chunks"] or found["chunks_without_a_vector"]:
        problems.append("restored versions or chunks are inconsistent")
    if not found["objects_match_the_manifest"]:
        problems.append("the store does not hold exactly the objects the manifest lists")
    if seconds > RESTORE_LIMIT_SECONDS:
        problems.append(f"the restore took {seconds:.0f} s, over {RESTORE_LIMIT_SECONDS}")
    return {
        "backup": directory.name,
        "restore_seconds": round(seconds, 1),
        "objects": manifest["objects"],
        "object_bytes": manifest["object_bytes"],
        "dump_bytes": manifest.get("dump_bytes", 0),
        "checks": found,
        "problems": problems,
        "ok": not problems,
    }


def run(root: Path, name: str | None, ledger: Ledger | None) -> dict[str, object]:
    directory = choose(root, name)
    run_id = None
    if ledger:
        try:
            run_id = ledger.start("restore-drill", directory.name)
        except Exception as error:  # the ledger is a report, not a part of the drill
            print(f"restore-drill: no ledger: {error}", file=sys.stderr)
    try:
        result = drill(directory)
        reasons = "; ".join(map(str, result["problems"]))  # type: ignore[call-overload]
    except (BackupError, OSError, ValueError) as failure:
        result = {"backup": directory.name, "ok": False, "problems": [str(failure)[-400:]]}
        reasons = str(failure)[-400:]
    if ledger and run_id:
        try:
            ledger.finish(
                run_id,
                ok=bool(result["ok"]),
                objects=int(result.get("objects", 0)),  # type: ignore[call-overload]
                object_bytes=int(result.get("object_bytes", 0)),  # type: ignore[call-overload]
                dump_bytes=int(result.get("dump_bytes", 0)),  # type: ignore[call-overload]
                verified=bool(result["ok"]),
                error=reasons,
            )
        except Exception as failure:
            result["ledger_error"] = str(failure)[:200]
    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--backup")
    parser.add_argument("--no-ledger", action="store_true", help="do not record the result in the database")
    arguments = parser.parse_args(argv)
    ledger: Ledger | None = None
    if not arguments.no_ledger:
        try:
            ledger = PostgresLedger()
        except OSError as error:
            print(f"restore-drill: no ledger: {error}", file=sys.stderr)
    try:
        result = run(arguments.root, arguments.backup, ledger)
    except BackupError as error:
        print(f"restore-drill: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
