"""Lose a deployment and rebuild it from a backup.

Its own Compose project with real volumes, which only this test creates and removes.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import trust_groups
from backup import BackupError, Stack, backup, restore
from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack

PROJECT = "rag-engine-backup-test"
DATABASE_PORT, S3_PORT = 35439, 38339
BUCKET = "rag-documents"
MIB = 1024 * 1024
# Set beforehand: rebuilding this small deployment from its backup.
RESTORE_LIMIT_SECONDS = 180


async def pieces(data: bytes) -> AsyncIterator[bytes]:
    for start_at in range(0, len(data), 64 * 1024):
        yield data[start_at : start_at + 64 * 1024]


async def read(store: Any, ref: ObjectRef) -> bytes:
    return b"".join([piece async for piece in store.get(ref)])


@pytest.fixture(scope="module")
def deployment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Stack, Path]]:
    secrets = tmp_path_factory.mktemp("backup") / "secrets"
    create(secrets)
    trust_groups.add(secrets, "backup")
    stack = Stack(
        ("docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
         "--file=tests/integration/compose.backup.yaml", "--profile=app")
    )  # fmt: skip
    stack.environment |= {
        "COMPOSE_SECRETS_DIR": str(secrets),
        "RAG_POSTGRES_PUBLISHED_PORT": str(DATABASE_PORT),
        "RAG_S3_PUBLISHED_PORT": str(S3_PORT),
    }
    try:
        stack.run("build", "worker", "migrate", "postgres", "objectstore")
        yield stack, secrets
    finally:
        stack.run("down", "--volumes", "--timeout=30")


def start(stack: Stack) -> None:
    stack.run("up", "--detach", "--wait", "--wait-timeout=180", "postgres", "objectstore")
    stack.run("run", "--rm", "migrate")


async def with_services(secrets: Path, work: Any) -> Any:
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
        return await work(stores, documents)
    finally:
        await database.close()
        await stores.close()


def test_a_lost_deployment_is_rebuilt_from_its_backup(deployment: tuple[Stack, Path], tmp_path: Path) -> None:
    stack, secrets = deployment
    start(stack)
    contents = [b"", b"first version", b"second version", bytes(range(256)) * (20 * MIB // 256)]

    async def fill(store: Any, documents: DocumentStore) -> Any:
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        await documents.assign_trust_group(collection, "backup", "test")
        vault = DocumentVault(store, documents)
        saved = []
        for number, content in enumerate(contents):
            name = "paper" if number in (1, 2) else f"other-{number}"

            def describe(ref: ObjectRef, name: str = name) -> NewVersion:
                return NewVersion(
                    collection, "test", name, ref.sha256, "p", "c", datetime.now(UTC),
                    title=name, object_key=ref.key,
                )  # fmt: skip

            ref, registered = await vault.save(collection, pieces(content), describe)
            saved.append((ref, registered.document_id, registered.version_id))
        return collection, saved

    collection, saved = asyncio.run(with_services(secrets, fill))
    directory = tmp_path / "backup"
    manifest = backup(stack, directory)
    assert manifest["objects"] == len(contents)
    with pytest.raises(FileExistsError):
        backup(stack, directory)
    with pytest.raises(BackupError, match="not empty"):
        restore(stack, directory)

    stack.run("down", "--volumes", "--timeout=30")  # the disaster: this test's volumes only
    started = time.monotonic()
    start(stack)
    restore(stack, directory)
    seconds = time.monotonic() - started

    async def check(stores: Any, documents: DocumentStore) -> None:
        store = await stores.for_collection(collection, StoreRole.READ_ONLY)
        for content, (ref, _, _) in zip(contents, saved, strict=True):
            assert await read(store, ref) == content
        keys = await documents.referenced_object_keys(collection)
        assert keys == {ref.key for ref, _, _ in saved}
        assert saved[1][1] == saved[2][1]  # still two versions of one document
        assert saved[1][2] != saved[2][2]

    asyncio.run(with_services(secrets, check))
    assert stack.query("SELECT count(*) FROM document_versions") == str(len(contents))
    print(json.dumps({"restore_seconds": round(seconds, 1), **manifest}))
    assert seconds < RESTORE_LIMIT_SECONDS


def test_a_damaged_backup_is_refused(deployment: tuple[Stack, Path], tmp_path: Path) -> None:
    stack, _ = deployment
    directory = tmp_path / "damaged"
    directory.mkdir()
    with pytest.raises(BackupError, match="incomplete"):
        restore(stack, directory)
    (directory / "database.dump").write_bytes(b"not a dump")
    (directory / "manifest.json").write_text(json.dumps({"database_sha256": "0" * 64}))
    with pytest.raises(BackupError, match="damaged"):
        restore(stack, directory)
