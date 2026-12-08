"""Ingest real PMC articles into the real stack, end to end.

    python scripts/live_ingest.py [MAX_DOCUMENTS]      # default 30; make live-ingest

Starts PostgreSQL and the object store in their own Compose project, then runs the production
pipeline against the real PMC Article Datasets on AWS: discovery with a checkpoint, durable jobs
claimed by four workers, rights checked from each version's own record before any content is
requested, content stored under a trust group with scoped credentials and checked against the
MD5 in its record. It then repeats discovery from the checkpoint, reconciles, and reads every
stored object back. Prints one JSON result; exit status 0 only if every check holds.
Makes anonymous read requests to a public bucket, at most a few per document. Its volumes are removed.
"""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import trust_groups
from local_secrets import create
from rag_engine.adapters.pmc.source import PmcConfig, PmcSource
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.ingestion import IngestionStore
from rag_engine.adapters.postgres.metadata import MetadataStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.core.ingestion import INGEST_KIND
from rag_engine.engine.core.rights import RightsPolicy
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.ingestion import DiscoveryRunner, IngestionHandler, process_one
from rag_engine.engine.services.rights import ContentRights
from rag_engine.engine.services.rights_sink import DocumentDeletionSink
from rag_engine.engine.services.vault import DocumentVault

ROOT = Path(__file__).resolve().parent.parent
PROJECT, S3_PORT, DB_PORT = "rag-engine-live-ingest", 38373, 35473
COMPOSE = (
    "docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml", "--profile=app",
)  # fmt: skip
WORKERS = 4


class Rig:
    def __init__(self, directory: Path) -> None:
        create(directory)
        trust_groups.add(directory, "live")
        self.directory = directory
        self.environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(directory),
            "RAG_S3_PUBLISHED_PORT": str(S3_PORT),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DB_PORT),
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


async def run(rig: Rig, limit: int) -> dict[str, Any]:
    password = (rig.directory / "rag_database_password").read_text()
    options: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": DB_PORT,
        "database": "rag",
        "user": "rag",
        "password": password,
    }
    await migrate(**options)
    ca, endpoint = rig.directory / "objectstore_ca", f"https://127.0.0.1:{S3_PORT}"
    admin = S3ObjectStore(
        endpoint=endpoint, bucket="rag-documents", access_key="rag-admin", ca_file=ca,
        secret_key=(rig.directory / "rag_s3_admin_secret_key").read_text(),
    )  # fmt: skip
    for _ in range(60):
        try:
            await admin.create_bucket()
            break
        except EngineError:
            await asyncio.sleep(1)
    database = Database(**options, timeout=10)
    await database.open()
    documents = DocumentStore(database)
    settings = Settings(
        environment="test", s3_endpoint=endpoint, s3_ca_file=ca, s3_group_keys_dir=rig.directory / "groups"
    )  # fmt: skip
    stores = GroupStores(settings, documents)
    collection = await documents.ensure_collection(f"live-{uuid4()}")
    await documents.assign_trust_group(collection, "live", "live-ingest")

    source = PmcSource(
        PmcConfig(max_documents=limit, max_scan_keys=max(limit * 4, 200), overlap=timedelta(0))
    )
    sink = DocumentDeletionSink(documents, stores)
    rights = ContentRights(RightsPolicy(), RightsStore(database), sink)
    handler = IngestionHandler(source, rights, DocumentVault(stores, documents), MetadataStore(database))
    queue, ingestion = JobQueue(database), IngestionStore(database)

    started = time.monotonic()
    discovered = await DiscoveryRunner(source, ingestion, collection).run()
    discovery_seconds = time.monotonic() - started

    async def worker() -> Counter[str]:
        seen: Counter[str] = Counter()
        while (outcome := await process_one(queue, handler, [INGEST_KIND], 120)) is not None:
            seen[outcome] += 1
        return seen

    started = time.monotonic()
    totals: Counter[str] = Counter()
    for counted in await asyncio.gather(*(worker() for _ in range(WORKERS))):
        totals += counted
    ingest_seconds = time.monotonic() - started

    async def rows(sql: str, *args: Any) -> list[Any]:
        async with database.transaction() as connection:
            return list(await connection.fetch(sql, *args))

    versions = await rows(
        "SELECT d.external_id, v.source_revision, v.object_key, v.content_hash, v.status "
        "FROM document_versions v JOIN documents d ON d.id = v.document_id WHERE d.collection_id = $1",
        collection,
    )
    reader = await stores.for_collection(collection, StoreRole.READ_ONLY)
    stored_bytes = 0
    intact = 0
    for row in versions:
        data = b"".join([p async for p in reader.get(ObjectRef(collection, row["content_hash"]))])
        stored_bytes += len(data)
        intact += hashlib.sha256(data).hexdigest() == row["content_hash"] and data.lstrip().startswith(
            (b"<?xml", b"<!DOC", b"<article")
        )
    licences = Counter(
        r["status"] + ":" + str(r["licence_uri"] or "none")
        for r in await rows("SELECT status, licence_uri FROM document_rights WHERE source = 'pmc'")
    )
    metadata_only = await rows(
        "SELECT count(*) AS n FROM document_metadata WHERE collection_id = $1", collection
    )

    jobs = Counter(r["state"] for r in await rows(
        "SELECT state FROM jobs WHERE payload->>'collection_id' = $1", str(collection)
    ))  # fmt: skip
    # A second discovery continues the key-ordered scan from the checkpoint: it finds the next
    # documents, and none of the first ones again.
    again = await DiscoveryRunner(source, ingestion, collection).run()
    later = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
    reconciled = await later.reconcile(collection)
    distinct = (
        await rows(
            "SELECT count(DISTINCT idempotency_key) AS n FROM jobs WHERE payload->>'collection_id' = $1",
            str(collection),
        )
    )[0]["n"]

    result = {
        "documents_discovered": discovered.created,
        "discovery_seconds": round(discovery_seconds, 1),
        "outcomes": dict(totals),
        "ingest_seconds": round(ingest_seconds, 1),
        "stored_versions": len(versions),
        "stored_bytes": stored_bytes,
        "intact_after_read_back": intact,
        "metadata_only": metadata_only[0]["n"],
        "licences": dict(licences),
        "jobs": dict(jobs),
        "second_discovery_new_jobs": again.created,
        "distinct_jobs_after_second_discovery": distinct,
        "reconcile_missing": len(reconciled.missing),
        "checkpoint": (await ingestion.checkpoint("pmc", collection)).value[:120],  # type: ignore[union-attr]
    }
    checks = {
        "first_batch_all_succeeded": set(jobs) == {"succeeded"},
        "every_stored_object_intact": intact == len(versions),
        "second_discovery_continues_without_repeats": again.created > 0
        and distinct == discovered.created + again.created,
        "nothing_missing": not reconciled.missing,
        "something_was_stored": len(versions) > 0,
    }
    await source.close()
    await stores.close()
    await admin.close()
    await database.close()
    return {**result, "checks": checks, "ok": all(checks.values())}


def main(argv: list[str]) -> int:
    limit = int(argv[0]) if argv else 30
    with tempfile.TemporaryDirectory() as directory:
        rig = Rig(Path(directory) / "secrets")
        if rig.compose("ps", "-aq").strip():
            print(f"project {PROJECT} already exists; not touching it", file=sys.stderr)
            return 1
        try:
            rig.compose(
                "up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres", "objectstore"
            )
            result = asyncio.run(run(rig, limit))
        finally:
            rig.compose("down", "--volumes", "--timeout=30")
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
