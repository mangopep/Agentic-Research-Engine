# ruff: noqa: E501
"""One run through the whole pipeline, on real documents with a real model, checking every stage's output.

    python scripts/live_pipeline.py [MAX_DOCUMENTS]      # default 24; make live-pipeline
    RAG_OLLAMA_URL=http://127.0.0.1:11434 RAG_EMBEDDING_MODEL=nomic-embed-text (the defaults)

Starts PostgreSQL and the object store in their own Compose project, then, with the production code:
discovery from the real PubMed Central dataset on AWS -> rights check -> download and storage under a
trust group -> extraction -> cleaning -> chunking -> embedding with a real Ollama server -> save. It then
checks what each stage produced, in the database and the object store, and runs the processing step a
second time to show that nothing is done twice. Prints one JSON result; exit status 0 only if every
check holds. Its volumes are removed.

What is checked, and what is not:

* storage: every stored object is read back and its digest matches;
* extraction and cleaning: an independent extraction of the stored article is compared with the saved chunks:
  every number it holds is in some chunk, no chunk holds TeX page set-up, replacement characters, glyph names
  or an empty text;
* chunking: no chunk is longer than the model accepts, ordinals are consecutive, almost all have a
  section name;
* embedding: one vector per chunk, from the model that was asked for (its digest is recorded), the recorded
  size, finite values and unit length;
* retrieval (a proxy for topical quality, not for answer quality): a paper's title finds the paper, and a
  sentence from the paper finds the paper through another of its chunks, among the best five chunks of all.
  Targets are those of the embedding evaluation (docs/adr/0017), 0.85, fixed before the first run;
* repeat: a second processing run changes nothing.
"""

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import live_ingest as li
from rag_engine.adapters.jats import JatsExtractor
from rag_engine.adapters.pmc.source import PmcConfig, PmcSource
from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.ingestion import IngestionStore
from rag_engine.adapters.postgres.metadata import MetadataStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.apps import process
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.embedding import EmbeddingLimits
from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.core.extraction import BlockKind, numeric_tokens
from rag_engine.engine.core.ingestion import INGEST_KIND
from rag_engine.engine.core.rights import RightsPolicy
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.embedder import Embedder
from rag_engine.engine.services.ingestion import DiscoveryRunner, IngestionHandler, process_one
from rag_engine.engine.services.rights import ContentRights
from rag_engine.engine.services.rights_sink import DocumentDeletionSink
from rag_engine.engine.services.vault import DocumentVault

RETRIEVAL_TARGET = 0.85
TOP_CHUNKS = 5
MAX_CHUNK_TOKENS_ESTIMATE = 512
SECTION_SHARE_TARGET = 0.9
BAD_TEXT = re.compile(
    r"\\documentclass|\\usepackage|\\begin\{document\}|�|/[a-z]+\.(?:tnum|lnum|onum|sups|subs)"
)


INTEGRITY = {
    "chunks_without_a_version": "SELECT count(*) FROM chunks c LEFT JOIN document_versions v ON v.id = c.version_id WHERE v.id IS NULL",
    "vectors_without_a_chunk": "SELECT count(*) FROM chunk_embeddings e LEFT JOIN chunks c ON c.id = e.chunk_id WHERE c.id IS NULL",
    "chunks_without_a_vector": "SELECT count(*) FROM chunks c LEFT JOIN chunk_embeddings e ON e.chunk_id = c.id WHERE e.chunk_id IS NULL",
    "ready_versions_without_chunks": "SELECT count(*) FROM document_versions v WHERE v.status = 'ready' AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.version_id = v.id)",
    "not_ready_versions_with_chunks": "SELECT count(*) FROM document_versions v WHERE v.status <> 'ready' AND EXISTS (SELECT 1 FROM chunks c WHERE c.version_id = v.id)",
    "active_version_not_ready": "SELECT count(*) FROM documents d JOIN document_versions v ON v.id = d.active_version_id WHERE v.status <> 'ready'",
    "active_version_of_another_document": "SELECT count(*) FROM documents d JOIN document_versions v ON v.id = d.active_version_id WHERE v.document_id <> d.id",
    "ready_documents_with_nothing_active": "SELECT count(*) FROM documents d WHERE d.active_version_id IS NULL AND EXISTS (SELECT 1 FROM document_versions v WHERE v.document_id = d.id AND v.status = 'ready')",
    "dead_jobs": "SELECT count(*) FROM jobs WHERE state = 'dead'",
    "unfinished_jobs": "SELECT count(*) FROM jobs WHERE state IN ('queued', 'running')",
}  # fmt: skip


async def integrity(database: Database) -> dict[str, int]:
    found: dict[str, int] = {}
    async with database.transaction() as connection:
        for name, sql in INTEGRITY.items():
            found[name] = await connection.fetchval(sql)
    return found


def unit_length(vector: Sequence[float]) -> float:
    return math.sqrt(sum(x * x for x in vector))


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True)) / (unit_length(a) * unit_length(b))


def first_sentence(text: str) -> str | None:
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if 10 <= len(sentence.split()) <= 40 and not re.search(r"\d{3}", sentence):
            return sentence
    return None


async def run(rig: li.Rig, limit: int, ollama_url: str, model: str) -> dict[str, Any]:
    password = (rig.directory / "rag_database_password").read_text()
    options: dict[str, Any] = {
        "host": "127.0.0.1", "port": li.DB_PORT, "database": "rag", "user": "rag", "password": password,
    }  # fmt: skip
    await migrate(**options)
    ca, endpoint = rig.directory / "objectstore_ca", f"https://127.0.0.1:{li.S3_PORT}"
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
        environment="test",
        s3_endpoint=endpoint,
        s3_ca_file=ca,
        s3_group_keys_dir=rig.directory / "groups",
        database_host="127.0.0.1",
        database_port=li.DB_PORT,
        database_password=password,
        ollama_url=ollama_url,
        embedding_model=model,
    )
    stores = GroupStores(settings, documents)
    name = f"pipeline-{uuid4()}"
    collection = await documents.ensure_collection(name)
    await documents.assign_trust_group(collection, "live", "live-pipeline")

    # 1. discovery, rights, download, storage
    source = PmcSource(
        PmcConfig(max_documents=limit, max_scan_keys=max(limit * 4, 200), overlap=timedelta(0))
    )
    rights = ContentRights(RightsPolicy(), RightsStore(database), DocumentDeletionSink(documents, stores))
    handler = IngestionHandler(source, rights, DocumentVault(stores, documents), MetadataStore(database))
    queue, ingestion = JobQueue(database), IngestionStore(database)
    stage: dict[str, float] = {}
    started = time.monotonic()
    discovered = await DiscoveryRunner(source, ingestion, collection).run()
    stage["discovery_seconds"] = round(time.monotonic() - started, 1)

    async def worker() -> Counter[str]:
        seen: Counter[str] = Counter()
        while (outcome := await process_one(queue, handler, [INGEST_KIND], 120)) is not None:
            seen[outcome] += 1
        return seen

    started = time.monotonic()
    ingest: Counter[str] = Counter()
    for counted in await asyncio.gather(*(worker() for _ in range(li.WORKERS))):
        ingest += counted
    stage["ingest_seconds"] = round(time.monotonic() - started, 1)
    await source.close()

    async def rows(sql: str, *args: Any) -> list[Any]:
        async with database.transaction() as connection:
            return list(await connection.fetch(sql, *args))

    stored = await rows(
        "SELECT d.external_id, v.id AS version_id, v.content_hash, v.status FROM document_versions v "
        "JOIN documents d ON d.id = v.document_id WHERE d.collection_id = $1",
        collection,
    )
    reader = await stores.for_collection(collection, StoreRole.READ_ONLY)
    articles: dict[str, bytes] = {}
    intact = 0
    for row in stored:
        data = b"".join([p async for p in reader.get(ObjectRef(collection, row["content_hash"]))])
        articles[str(row["version_id"])] = data
        intact += hashlib.sha256(data).hexdigest() == row["content_hash"]

    # 2. processing with the production command code and a real model
    services = await process.build(settings)
    if services is None:
        raise RuntimeError("the processing services could not be built (is the Ollama server up?)")
    arguments = argparse.Namespace(collection=name, seconds=3600.0, max_versions=100000, lease_seconds=900.0)
    started = time.monotonic()
    first_exit = await process.run(services, arguments)
    stage["process_seconds"] = round(time.monotonic() - started, 1)
    model_identity = services.provider.model.identity
    process_jobs = Counter(
        r["state"]
        for r in await rows(
            "SELECT state FROM jobs WHERE kind = 'process' AND payload->>'collection_id' = $1",
            str(collection),
        )
    )  # fmt: skip

    # 3. what each stage produced
    versions = await rows(
        "SELECT v.id, v.status, v.failure, d.external_id FROM document_versions v "
        "JOIN documents d ON d.id = v.document_id WHERE d.collection_id = $1 AND v.object_key IS NOT NULL",
        collection,
    )
    ready = [v for v in versions if v["status"] == "ready"]
    failed = [(v["external_id"], (v["failure"] or "")[:160]) for v in versions if v["status"] == "failed"]
    chunk_rows = await rows(
        "SELECT c.id, c.version_id, c.ordinal, c.content, c.section, e.model, e.dimension, e.vector "
        "FROM chunks c LEFT JOIN chunk_embeddings e ON e.chunk_id = c.id "
        "WHERE c.version_id IN (SELECT v.id FROM document_versions v "
        "JOIN documents d ON d.id = v.document_id "
        "WHERE d.collection_id = $1) ORDER BY c.version_id, c.ordinal",
        collection,
    )
    by_version: dict[str, list[Any]] = {}
    for chunk in chunk_rows:
        by_version.setdefault(str(chunk["version_id"]), []).append(chunk)

    bad_text = sum(bool(BAD_TEXT.search(c["content"])) or not c["content"].strip() for c in chunk_rows)
    too_long = sum(len(c["content"]) / 3 > MAX_CHUNK_TOKENS_ESTIMATE * 1.25 for c in chunk_rows)
    with_section = sum(bool(c["section"]) for c in chunk_rows)
    missing_vectors = sum(c["vector"] is None for c in chunk_rows)
    wrong_model = sum(c["vector"] is not None and c["model"] != model_identity for c in chunk_rows)
    wrong_size = sum(c["vector"] is not None and len(c["vector"]) != c["dimension"] for c in chunk_rows)
    not_finite = sum(
        c["vector"] is not None and not all(math.isfinite(x) for x in c["vector"]) for c in chunk_rows
    )
    off_length = sum(
        c["vector"] is not None and abs(unit_length(c["vector"]) - 1.0) > 0.02 for c in chunk_rows
    )
    gaps = sum([c["ordinal"] for c in chunks] != list(range(len(chunks))) for chunks in by_version.values())

    numbers_lost = 0
    lost_examples: list[str] = []
    bodyless = 0  # quarantined for having no body text, and really having none
    titles: dict[str, str] = {}
    sentences: dict[str, tuple[str, str]] = {}  # version -> (sentence, chunk id that holds it)
    for version in versions:
        key = str(version["id"])
        extracted = JatsExtractor().extract(articles[key], "application/xml")
        if version["status"] == "failed":
            has_text = any(b.kind is BlockKind.PARAGRAPH for b in extracted.blocks)
            bodyless += "no body text" in (version["failure"] or "") and not has_text
            continue
        chunks = by_version.get(key, [])
        have: Counter[str] = Counter()
        for c in chunks:  # a heading is not chunk text; it is the chunk's section name
            have.update(numeric_tokens(c["content"] + " " + c["section"]).keys())
        wanted: Counter[str] = Counter()
        for block in extracted.blocks:
            if block.kind in {BlockKind.PARAGRAPH, BlockKind.HEADING, BlockKind.LIST_ITEM, BlockKind.TITLE}:
                for token in numeric_tokens(block.text):
                    wanted[token] += 1
                    if token not in have and len(lost_examples) < 8:
                        where = f"{version['external_id']} {block.kind.value}"
                        lost_examples.append(f"{where}: {token!r} in {block.text[:80]!r}")
        numbers_lost += sum(1 for token in wanted if token not in have)
        title = next((b.text for b in extracted.blocks if b.kind is BlockKind.TITLE), "")
        if title:
            titles[key] = title
        for block in extracted.blocks:
            if block.kind is BlockKind.PARAGRAPH and (sentence := first_sentence(block.text)):
                holder = next((c["id"] for c in chunks if sentence in c["content"]), None)
                if holder:
                    sentences[key] = (sentence, holder)
                    break

    # retrieval: a proxy, by cosine over every chunk of every paper
    vectors = [(c["id"], str(c["version_id"]), c["vector"]) for c in chunk_rows if c["vector"] is not None]
    embedder = Embedder(services.provider, EmbeddingLimits(max_items=16, max_tokens=8192))
    title_hits = 0
    for key, title in titles.items():
        query = (await embedder.embed_query(title)).vector
        best = sorted(vectors, key=lambda v: cosine(query, v[2]), reverse=True)[:TOP_CHUNKS]
        title_hits += any(v[1] == key for v in best)
    sentence_hits = 0
    for key, (sentence, holder) in sentences.items():
        query = (await embedder.embed_query(sentence)).vector
        best = sorted(
            (v for v in vectors if v[0] != holder), key=lambda v: cosine(query, v[2]), reverse=True
        )[:TOP_CHUNKS]
        sentence_hits += any(v[1] == key for v in best)

    # 4. a second run does nothing new
    before = (len(chunk_rows), sum(process_jobs.values()))
    started = time.monotonic()
    second_exit = await process.run(services, arguments)
    stage["second_process_seconds"] = round(time.monotonic() - started, 1)
    after_chunks = (await rows(
        "SELECT count(*) AS n FROM chunks WHERE version_id IN (SELECT v.id FROM document_versions v "
        "JOIN documents d ON d.id = v.document_id WHERE d.collection_id = $1)", collection,
    ))[0]["n"]  # fmt: skip
    after_jobs = (await rows(
        "SELECT count(*) AS n FROM jobs WHERE kind = 'process' AND payload->>'collection_id' = $1",
        str(collection),
    ))[0]["n"]  # fmt: skip

    first_integrity = await integrity(database)

    # 5. code that changed since these were processed: find the documents, redo them, lose nothing.
    # The earlier processing is made to look like the extractor before the formula fix (version 1).
    async with database.transaction() as connection:
        await connection.execute(
            "UPDATE document_versions SET parser_version = 'pypdf+jats/jats-1' WHERE status = 'ready' "
            "AND document_id IN (SELECT id FROM documents WHERE collection_id = $1)",
            collection,
        )
    old_texts = {
        str(r["document_id"]): sorted(c["content"] for c in chunk_rows if str(c["version_id"]) == str(r["id"]))
        for r in await rows(
            "SELECT v.id, v.document_id FROM document_versions v JOIN documents d ON d.id = v.document_id "
            "WHERE d.collection_id = $1 AND v.status = 'ready'",
            collection,
        )
    }  # fmt: skip
    old_active = {
        str(r["id"]): str(r["active_version_id"])
        for r in await rows(
            "SELECT id, active_version_id FROM documents WHERE collection_id = $1", collection
        )
    }
    dry = argparse.Namespace(**vars(arguments), dry_run=True)
    live = argparse.Namespace(**vars(arguments), dry_run=False)
    stale_before = len(await services.documents.stale_versions(
        collection, process.current_parsers(), services.chunker_version, 1000
    ))  # fmt: skip
    dry_exit = await process.reprocess(services, dry)
    still_active_after_dry = {
        str(r["id"]): str(r["active_version_id"])
        for r in await rows(
            "SELECT id, active_version_id FROM documents WHERE collection_id = $1", collection
        )
    }
    started = time.monotonic()
    redo_exit = await process.reprocess(services, live)
    stage["reprocess_seconds"] = round(time.monotonic() - started, 1)
    new_active = {
        str(r["id"]): str(r["active_version_id"])
        for r in await rows(
            "SELECT id, active_version_id FROM documents WHERE collection_id = $1", collection
        )
    }
    moved = [d for d, v in old_active.items() if v != "None" and new_active[d] != v]
    new_texts: dict[str, list[str]] = {}
    for row in await rows(
        "SELECT v.document_id, c.content FROM documents d JOIN document_versions v ON v.id = d.active_version_id "
        "JOIN chunks c ON c.version_id = v.id WHERE d.collection_id = $1",
        collection,
    ):
        new_texts.setdefault(str(row["document_id"]), []).append(row["content"])
    old_still_there = (await rows(
        "SELECT count(*) AS n FROM document_versions v JOIN documents d ON d.id = v.document_id "
        "WHERE d.collection_id = $1 AND v.parser_version = 'pypdf+jats/jats-1' AND v.status = 'ready' "
        "AND EXISTS (SELECT 1 FROM chunks c WHERE c.version_id = v.id)", collection,
    ))[0]["n"]  # fmt: skip
    stale_after = len(await services.documents.stale_versions(
        collection, process.current_parsers(), services.chunker_version, 1000
    ))  # fmt: skip
    second_redo = await process.reprocess(services, live)
    chunks_after_redo = (await rows(
        "SELECT count(*) AS n FROM chunks WHERE version_id IN (SELECT v.id FROM document_versions v "
        "JOIN documents d ON d.id = v.document_id WHERE d.collection_id = $1)", collection,
    ))[0]["n"]  # fmt: skip
    final_integrity = await integrity(database)
    same_text = all(sorted(new_texts.get(d, [])) == old_texts[d] for d in old_texts if old_texts[d])

    seconds = max(stage["process_seconds"], 0.001)
    result = {
        "model": model_identity,
        "documents_discovered": discovered.created,
        "ingest_outcomes": dict(ingest),
        "stored_versions": len(stored),
        "stored_intact": intact,
        "versions_ready": len(ready),
        "versions_failed": failed,
        "process_jobs": dict(process_jobs),
        "chunks": len(chunk_rows),
        "chunks_per_paper_median": sorted(len(c) for c in by_version.values())[len(by_version) // 2]
        if by_version
        else 0,
        "chunks_with_a_section_name": with_section,
        "chunks_with_bad_text": bad_text,
        "chunks_over_the_limit": too_long,
        "chunk_ordinal_gaps": gaps,
        "numbers_in_text_but_in_no_chunk": numbers_lost,
        "number_examples": lost_examples,
        "quarantined_for_no_body_text_and_truly_without": bodyless,
        "vectors_missing": missing_vectors,
        "vectors_from_another_model": wrong_model,
        "vectors_of_the_wrong_size": wrong_size,
        "vectors_not_finite": not_finite,
        "vectors_not_unit_length": off_length,
        "title_queries": len(titles),
        "title_found": title_hits,
        "sentence_queries": len(sentences),
        "sentence_found": sentence_hits,
        "seconds": stage,
        "chunks_per_second_end_to_end": round(len(chunk_rows) / seconds, 1),
        "second_run_exit": second_exit,
        "second_run_new_chunks": after_chunks - before[0],
        "second_run_new_jobs": after_jobs - before[1],
        "integrity_after_first_run": first_integrity,
        "reprocess": {
            "stale_found": stale_before,
            "dry_run_changed_what_is_shown": still_active_after_dry != old_active,
            "documents_moved_to_a_new_version": len(moved),
            "old_versions_kept_with_their_chunks": old_still_there,
            "stale_left": stale_after,
            "chunks_after_second_reprocess": chunks_after_redo,
            "same_chunk_text_as_before": same_text,
        },
        "integrity_after_reprocess": final_integrity,
    }
    checks = {
        "process_run_exited_0": first_exit == 0 and second_exit == 0,
        "something_was_stored": len(stored) > 0 and intact == len(stored),
        "every_stored_article_is_ready_or_truly_without_text": len(ready) + bodyless == len(stored)
        and len(failed) == bodyless,
        "something_was_made_ready": len(ready) > 0,
        "every_process_job_succeeded": set(process_jobs) == {"succeeded"},
        "no_bad_text_in_chunks": bad_text == 0,
        "no_chunk_over_the_limit": too_long == 0,
        "ordinals_consecutive": gaps == 0,
        "nearly_all_chunks_have_a_section": bool(chunk_rows)
        and with_section / len(chunk_rows) >= SECTION_SHARE_TARGET,
        "no_number_lost": numbers_lost == 0,
        "one_good_vector_per_chunk": not any(
            (missing_vectors, wrong_model, wrong_size, not_finite, off_length)
        ),
        "titles_find_their_paper": bool(titles) and title_hits / len(titles) >= RETRIEVAL_TARGET,
        "sentences_find_their_paper": bool(sentences) and sentence_hits / len(sentences) >= RETRIEVAL_TARGET,
        "no_orphans_or_dead_jobs": not any(first_integrity.values())
        and not any(final_integrity.values()),
        "stale_documents_found": stale_before == len(ready) > 0,
        "dry_run_changes_nothing": dry_exit == 0 and still_active_after_dry == old_active,
        "every_stale_document_moved_to_a_new_version": redo_exit == 0 and len(moved) == len(ready),
        "old_versions_kept_until_retired": old_still_there == len(ready),
        "nothing_stale_afterwards": stale_after == 0 and second_redo == 0,
        "reprocessing_twice_adds_nothing": chunks_after_redo == 2 * len(chunk_rows),
        "redone_text_is_the_same": same_text,
        "second_run_changes_nothing": not (result["second_run_new_chunks"] or result["second_run_new_jobs"]),
    }  # fmt: skip
    await services.close()
    await stores.close()
    await admin.close()
    await database.close()
    return {**result, "checks": checks, "ok": all(checks.values())}


def main(argv: list[str]) -> int:
    limit = int(argv[0]) if argv else 24
    url = os.environ.get("RAG_OLLAMA_URL", "http://127.0.0.1:11434")
    model = os.environ.get("RAG_EMBEDDING_MODEL", "nomic-embed-text")
    with tempfile.TemporaryDirectory() as directory:
        rig = li.Rig(Path(directory) / "secrets")
        if rig.compose("ps", "-aq").strip():
            print(f"project {li.PROJECT} already exists; not touching it", file=sys.stderr)
            return 1
        try:
            rig.compose(
                "up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres", "objectstore"
            )
            result = asyncio.run(run(rig, limit, url, model))
        finally:
            rig.compose("down", "--volumes", "--timeout=30")
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
