"""`python -m rag_engine.apps.backup export|import|verify DIRECTORY`: the object half of a backup.

`scripts/backup.py` takes the database dump first and then calls `export`, so every record in
the dump has its object, provided the run finishes within the reconciliation grace period.
Exported files are **not encrypted**; they are readable by their owner only. Every command is
safe to repeat. Export and verify use each group's read-only key, import its read-write key.

Exit status: 0 done, 1 failed, 2 a recorded document has no intact content.
"""

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

from rag_engine.adapters.postgres import DocumentStore
from rag_engine.apps import runtime
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.errors import IntegrityError, NotFoundError, StorageNotConfiguredError
from rag_engine.engine.core.storage import ObjectRef, StoreResolver, StoreRole

log = logging.getLogger("rag_engine.backup")
CHUNK = 1024 * 1024


async def export_objects(stores: StoreResolver, collections: list[UUID], directory: Path) -> int:
    """Copy every object to `directory/<collection>/<digest>`. A file appears only when whole."""
    count = 0
    await asyncio.to_thread(directory.mkdir, mode=0o700, parents=True, exist_ok=True)
    for collection_id in collections:
        try:
            store = await stores.for_collection(collection_id, StoreRole.READ_ONLY)
        except StorageNotConfiguredError:
            continue  # no group, so nothing was ever stored for it; verification reports otherwise
        target = directory / str(collection_id)
        target.mkdir(mode=0o700, exist_ok=True)
        async for stored in store.list(collection_id):
            final = target / stored.ref.sha256
            if not final.exists():
                partial = target / f".{stored.ref.sha256}.partial"
                with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
                    async for piece in store.get(stored.ref):  # verifies the digest
                        await asyncio.to_thread(file.write, piece)
                    file.flush()
                    await asyncio.to_thread(os.fsync, file.fileno())
                partial.replace(final)
            count += 1
    return count


async def _read(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as file:
        while piece := await asyncio.to_thread(file.read, CHUNK):
            yield piece


async def import_objects(stores: StoreResolver, directory: Path) -> int:
    """Store every exported file in its collection's group. A file that no longer matches its
    name stops the import, and so does a collection with no group: restore the database first."""
    count = 0
    for path in await asyncio.to_thread(lambda: sorted(directory.glob("*/*"))):
        if path.name.startswith("."):
            continue
        expected = ObjectRef(UUID(path.parent.name), path.name)
        store = await stores.for_collection(expected.collection_id, StoreRole.READ_WRITE)
        stored = await store.put(expected.collection_id, _read(path))
        if stored.ref != expected:
            raise IntegrityError(f"backup file {path.parent.name}/{path.name} is damaged")
        count += 1
    return count


async def damaged_references(
    stores: StoreResolver, documents: DocumentStore, role: StoreRole = StoreRole.READ_ONLY
) -> list[str]:
    """Read every object a live document refers to. Return the keys that are absent or damaged."""
    damaged = []
    for collection_id in await documents.collection_ids():
        keys = sorted(await documents.referenced_object_keys(collection_id))
        if not keys:
            continue
        store = await stores.for_collection(collection_id, role)  # no group: an error, not a pass
        for key in keys:
            try:
                async for _ in store.get(ObjectRef(collection_id, key.rsplit("/", 1)[1])):
                    pass
            except (NotFoundError, IntegrityError):
                damaged.append(key)
    return damaged


async def run(settings: Settings, command: str, directory: Path) -> int:
    database = runtime.database_from(settings)
    documents = DocumentStore(database)
    stores = GroupStores.from_settings(settings, documents)
    if stores is None:
        log.error("object storage is not configured")
        return 1
    await database.open()
    try:
        role = StoreRole.READ_WRITE if command == "import" else StoreRole.READ_ONLY
        if command == "export":
            count = await export_objects(stores, await documents.collection_ids(), directory)
            log.info("exported", extra={"objects": count})
        elif command == "import":
            log.info("imported", extra={"objects": await import_objects(stores, directory)})
        if damaged := await damaged_references(stores, documents, role):
            log.error("recorded content is missing or damaged", extra={"keys": damaged[:20]})
            return 2
        log.info("every referenced object is intact")
    finally:
        await database.close()
        await stores.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = runtime.argument_parser(__doc__ or "")
    parser.add_argument("command", choices=["export", "import", "verify"])
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args(argv)
    settings = runtime.start(arguments)
    try:
        return asyncio.run(run(settings, arguments.command, arguments.directory))
    except Exception:
        log.exception("backup command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
