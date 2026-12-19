# ruff: noqa: E501
"""The search index on a real OpenSearch with its security on, kept equal to a real PostgreSQL.

Criteria, fixed before the first run:

* Security: no anonymous access; the indexing account writes and creates only `rag-chunks*` indexes; the search
  account reads them and cannot write, delete or read anything else.
* The index is created for one embedding model and one dimension, and an index of another model is refused.
* Writing is idempotent: the same chunks written again are the same documents.
* Every chunk carries its collection, document, version, page range, section path, title, licence flags, quote
  permission and `numbers_unverified`; a collection-scoped delete never reaches another collection.
* What is searchable is decided by PostgreSQL: only the active, ready version of a live document whose rights
  allow indexing and embedding, with a vector from the index's model. A new version replaces the old one's chunks,
  a withdrawn version, a deleted document, a collection removed and a narrowed right all leave the index at the
  next sync, and a second sync changes nothing.
* A rebuild fills a new generation while the alias serves the old one, and the alias moves in one call.
* An index lost entirely is rebuilt from PostgreSQL alone, to the same chunks.

Run with `make test-stack`.
"""

import asyncio
import os
import ssl
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from local_secrets import create
from rag_engine.adapters.opensearch import mapping
from rag_engine.adapters.opensearch.index import OpenSearchConfig, OpenSearchIndex
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.index_source import PostgresIndexSource
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.engine.core.chunking import FLAG_OCR_NUMBERS
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.embedding import EmbeddingModel
from rag_engine.engine.core.errors import DependencyFailedError
from rag_engine.engine.core.indexing import IndexedChunk
from rag_engine.engine.core.processing import ProcessedChunk
from rag_engine.engine.services.index_sync import IndexSync

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "rag-engine-index-test"
DATABASE_PORT, SEARCH_PORT = 35450, 39200
COMPOSE = (
    "docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml", "--profile=app",
)  # fmt: skip


class Words:
    def count(self, text: str) -> int:
        return len(text.split())


MODEL = EmbeddingModel("nomic-embed-text", "sha256:test", 4, 512, Words())
OTHER = EmbeddingModel("other-model", "sha256:test", 4, 512, Words())


class Rig:
    def __init__(self, directory: Path) -> None:
        self.secrets = directory
        self.environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(directory),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DATABASE_PORT),
            "RAG_OPENSEARCH_PUBLISHED_PORT": str(SEARCH_PORT),
        }

    def compose(self, *arguments: str) -> str:
        done = subprocess.run(
            [*COMPOSE, *arguments], cwd=ROOT, env=self.environment, capture_output=True, text=True,
            check=False, timeout=900,
        )  # fmt: skip
        assert done.returncode == 0, done.stderr[-1500:]
        return done.stdout

    def password(self, name: str) -> str:
        return (self.secrets / name).read_text().strip()

    def config(self, *, writer: bool = True, alias: str = mapping.ALIAS) -> OpenSearchConfig:
        user, secret = (
            ("rag-indexer", "rag_opensearch_indexer_password")
            if writer
            else ("rag-searcher", "rag_opensearch_searcher_password")
        )
        return OpenSearchConfig(
            f"https://localhost:{SEARCH_PORT}", user, self.password(secret),
            ca_file=str(self.secrets / "opensearch_ca"), alias=alias,
        )  # fmt: skip

    def index(self, **options: Any) -> OpenSearchIndex:
        return OpenSearchIndex(self.config(**options), MODEL)

    def admin(self) -> httpx.Client:
        return httpx.Client(
            base_url=f"https://localhost:{SEARCH_PORT}",
            auth=("admin", self.password("opensearch_admin_password")),
            verify=ssl.create_default_context(cafile=self.secrets / "opensearch_ca"),
        )


@pytest.fixture(scope="module")
def rig(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Rig]:
    secrets = tmp_path_factory.mktemp("search") / "secrets"
    create(secrets)
    rig = Rig(secrets)
    try:
        rig.compose("up", "--detach", "--build", "--wait", "--wait-timeout=300", "postgres", "opensearch")
        password = rig.password("rag_database_password")
        asyncio.run(
            migrate(host="127.0.0.1", port=DATABASE_PORT, database="rag", user="rag", password=password)
        )
        yield rig
    finally:
        rig.compose("down", "--volumes", "--timeout=30")


def run(rig: Rig, scenario: Any) -> Any:
    async def main() -> Any:
        database = Database(
            host="127.0.0.1", port=DATABASE_PORT, database="rag", user="rag",
            password=rig.password("rag_database_password"), timeout=10,
        )  # fmt: skip
        await database.open()
        try:
            return await scenario(database, DocumentStore(database))
        finally:
            await database.close()

    return asyncio.run(main())


def permissions(
    *, index: bool = True, embed: bool = True, quote: bool = True, metadata: bool = True
) -> dict[str, Any]:
    def allowed(value: bool) -> dict[str, Any]:
        return {"allowed": value, "reasons": [], "conditions": []}

    return {
        "permissions": {"index": allowed(index), "embed": allowed(embed), "quote": allowed(quote)},
        "metadata": allowed(metadata),
        "retracted": False,
    }


async def rights(
    database: Database, name: str, decision: dict[str, Any], pending: list[str] | None = None
) -> None:
    async with database.transaction() as connection:
        await connection.execute(
            "INSERT INTO document_rights (source, external_id, revision, status, policy_version, fingerprint, "
            "verified_at, decision, pending_actions) VALUES ('test', $1, '', 'known', 'p', 'f', now(), $2::jsonb, $3) "
            "ON CONFLICT (source, external_id, revision) DO UPDATE SET decision = EXCLUDED.decision, "
            "pending_actions = EXCLUDED.pending_actions",
            name, decision, pending or [],
        )  # fmt: skip


async def paper(
    documents: DocumentStore,
    database: Database,
    collection: UUID,
    name: str,
    digit: str,
    texts: list[str],
    *,
    flags: tuple[str, ...] = (),
    model: EmbeddingModel = MODEL,
    decision: dict[str, Any] | None = None,
) -> tuple[UUID, UUID]:
    """A document with one processed, activated version, as the processing stage leaves it."""
    registered = await documents.register_version(
        NewVersion(collection, "test", name, digit * 64, "pending", "pending", datetime.now(UTC),
                   title=f"Title of {name}", object_key=f"{collection}/{digit * 64}", size_bytes=10)
    )  # fmt: skip
    chunks = [
        ProcessedChunk(i, text, "Methods > Dose" if i else "", 2 + i, 2 + i, (1.0, 0.0, 0.0, float(i)), flags if i == 0 else ())
        for i, text in enumerate(texts)
    ]  # fmt: skip
    ready, _ = await documents.save_processed(
        registered.version_id, chunks, model=model.identity, parser_version="p", chunker_version="chunker-2"
    )
    assert await documents.activate(registered.document_id, ready)
    await rights(database, name, decision or permissions())
    return registered.document_id, ready


async def held(rig: Rig, collection: UUID) -> list[str]:
    return sorted(await _ids(rig, collection))


async def _ids(rig: Rig, collection: UUID) -> list[str]:
    index = rig.index()
    try:
        return await index.chunk_ids(collection)
    finally:
        await index.aclose()


def test_the_server_is_closed_to_the_anonymous_and_each_account_has_only_its_own_powers(rig: Rig) -> None:
    base = f"https://localhost:{SEARCH_PORT}"
    verify = ssl.create_default_context(cafile=rig.secrets / "opensearch_ca")
    assert httpx.get(f"{base}/_cluster/health", verify=verify).status_code == 401
    assert (
        httpx.get(f"{base}/_cluster/health", verify=verify, auth=("rag-indexer", "wrong")).status_code == 401
    )
    indexer = httpx.Client(
        base_url=base, verify=verify, auth=("rag-indexer", rig.password("rag_opensearch_indexer_password"))
    )
    searcher = httpx.Client(
        base_url=base, verify=verify, auth=("rag-searcher", rig.password("rag_opensearch_searcher_password"))
    )
    assert indexer.put("/rag-chunks-probe", json={}).status_code == 200
    assert indexer.post("/rag-chunks-probe/_doc/1?refresh=true", json={"a": 1}).status_code == 201
    assert searcher.post("/rag-chunks-probe/_search", json={}).status_code == 200
    assert searcher.post("/rag-chunks-probe/_doc/2", json={"a": 2}).status_code == 403
    assert searcher.delete("/rag-chunks-probe").status_code == 403
    assert indexer.put("/other-index", json={}).status_code == 403  # only the chunk indexes
    assert (
        indexer.put("/_cluster/settings", json={"persistent": {"action.auto_create_index": True}}).status_code
        == 403
    )
    assert searcher.post("/.opendistro_security/_search", json={}).status_code == 403
    assert indexer.delete("/rag-chunks-probe").status_code == 200
    indexer.close()
    searcher.close()
    with rig.admin() as admin:
        plugins = admin.get("/_cat/plugins?format=json").json()
    assert {p["component"] for p in plugins} == {
        "opensearch-security",
        "opensearch-knn",
    }  # nothing else is installed


def test_an_index_is_made_for_one_model_and_an_index_of_another_model_is_refused(rig: Rig) -> None:
    async def scenario() -> None:
        index = rig.index()
        try:
            info = await index.ensure()
            assert (info.dimension, info.embedding_model, info.documents) == (4, MODEL.identity, 0)
            assert (await index.ensure()).physical_name == info.physical_name  # opening again changes nothing
        finally:
            await index.aclose()
        other = OpenSearchIndex(rig.config(), OTHER)
        try:
            with pytest.raises(DependencyFailedError, match="built for"):
                await other.ensure()
        finally:
            await other.aclose()
        searcher = OpenSearchIndex(rig.config(writer=False), MODEL)
        try:
            chunk = IndexedChunk(
                chunk_id="x", collection_id=uuid4(), document_id=uuid4(), version_id=uuid4(), source="t", external_id="e",
                ordinal=0, text="t", section_path=(), page_start=1, page_end=1, content_sha256="x", chunker_version="c",
                embedding_model=MODEL.identity, vector=(1.0, 0, 0, 0), quote_allowed=True,
            )  # fmt: skip
            result = await searcher.upsert([chunk])  # the read-only account cannot write
            assert result.written == 0 or result.failures
        except DependencyFailedError:
            pass
        finally:
            await searcher.aclose()

    asyncio.run(scenario())


def test_postgres_decides_what_is_searchable_and_the_index_follows_it(rig: Rig) -> None:
    async def scenario(database: Database, documents: DocumentStore) -> None:
        collection = await documents.ensure_collection(f"idx-{uuid4()}")
        other = await documents.ensure_collection(f"idx-{uuid4()}")
        source = PostgresIndexSource(database)
        index = rig.index()
        await index.ensure()
        sync = IndexSync(source, index, MODEL.identity)
        try:
            doc_a, version_a = await paper(
                documents,
                database,
                collection,
                "paper-a",
                "a",
                ["a zero", "a one", "a two"],
                flags=(FLAG_OCR_NUMBERS,),
            )
            doc_b, _ = await paper(documents, database, collection, "paper-b", "b", ["b zero", "b one"])
            await paper(documents, database, other, "paper-o", "c", ["o zero"])
            await paper(
                documents,
                database,
                collection,
                "no-index",
                "d",
                ["d zero"],
                decision=permissions(index=False),
            )
            await paper(
                documents,
                database,
                collection,
                "no-embed",
                "e",
                ["e zero"],
                decision=permissions(embed=False),
            )
            await paper(documents, database, collection, "other-model", "f", ["f zero"], model=OTHER)

            first = await sync.sync_collection(collection)
            assert (first.wanted, first.added, first.removed, first.complete) == (5, 5, 0, True)
            assert (await sync.sync_collection(collection)).added == 0  # again: nothing changes
            assert len(await held(rig, other)) == 0  # the other collection was not touched

            await sync.sync_collection(other)
            with rig.admin() as admin:
                hits = admin.post(
                    f"/{mapping.ALIAS}/_search",
                    json={"size": 20, "query": {"term": {"collection_id": str(collection)}}},
                ).json()["hits"]["hits"]
            by_text = {h["_source"]["text"]: h["_source"] for h in hits}
            assert set(by_text) == {"a zero", "a one", "a two", "b zero", "b one"}
            zero = by_text["a zero"]
            assert (zero["numbers_unverified"], zero["flags"]) == (
                True,
                [FLAG_OCR_NUMBERS],
            )  # carried from extraction
            assert by_text["a one"]["numbers_unverified"] is False
            assert (by_text["a one"]["page_start"], by_text["a one"]["section"]) == (
                3,
                "Methods > Dose",
            )  # citation provenance
            assert (zero["collection_id"], zero["document_id"], zero["version_id"]) == (
                str(collection),
                str(doc_a),
                str(version_a),
            )
            assert (zero["quote_allowed"], zero["title"], zero["embedding_model"]) == (
                True,
                "Title of paper-a",
                MODEL.identity,
            )
            assert len(zero["embedding"]) == 4

            # A new version replaces the old one's chunks, in one sync, with no duplicate in between.
            _, new_version = await paper(documents, database, collection, "paper-a", "9", ["a new zero"])
            report = await sync.sync_collection(collection)
            assert (report.added, report.removed) == (1, 3)
            texts = {h["text"] for h in await _texts(rig, collection)}
            assert texts == {"a new zero", "b zero", "b one"}

            # Rights narrowed: indexing no longer allowed, and a pending removal blocks it too.
            await rights(database, "paper-b", permissions(index=False))
            assert (await sync.sync_collection(collection)).removed == 2
            await rights(database, "paper-a", permissions(), pending=["remove-from-index"])
            assert (await sync.sync_collection(collection)).removed == 1
            assert await held(rig, collection) == []

            # Quotation is not allowed: the chunk stays searchable and says so.
            await rights(database, "paper-a", permissions(quote=False))
            await sync.sync_collection(collection)
            assert [h["quote_allowed"] for h in await _texts(rig, collection)] == [False]

            # Withdrawn, then a deleted document, leave the index.
            await documents.withdraw_version(new_version)
            assert (await sync.sync_collection(collection)).removed == 1
            await documents.delete(doc_b)
            await sync.sync_collection(collection)
            assert await held(rig, collection) == []
            assert len(await held(rig, other)) == 1  # the other collection kept its chunk throughout
        finally:
            await index.aclose()

    run(rig, scenario)


async def _texts(rig: Rig, collection: UUID) -> list[dict[str, Any]]:
    with rig.admin() as admin:
        admin.post(f"/{mapping.ALIAS}/_refresh")
        body = admin.post(
            f"/{mapping.ALIAS}/_search",
            json={"size": 50, "query": {"term": {"collection_id": str(collection)}}},
        ).json()
    return [h["_source"] for h in body["hits"]["hits"]]


def test_a_rebuild_fills_a_new_generation_and_an_index_lost_entirely_comes_back_from_postgres(
    rig: Rig,
) -> None:
    async def scenario(database: Database, documents: DocumentStore) -> None:
        collection = await documents.ensure_collection(f"rebuild-{uuid4()}")
        await paper(documents, database, collection, "r1", "1", ["r1 zero", "r1 one"])
        await paper(documents, database, collection, "r2", "2", ["r2 zero"])
        source = PostgresIndexSource(database)
        index = rig.index()
        await index.ensure()
        try:
            await IndexSync(source, index, MODEL.identity).sync_collection(collection)
            before = await held(rig, collection)
            assert len(before) == 3

            # A second generation is filled while the alias still serves the first.
            old, generation = await index.current(), await index.generation()
            name = await index.create_generation(generation + 1)
            builder = OpenSearchIndex(rig.config(), MODEL, target=name)
            try:
                await IndexSync(source, builder, MODEL.identity).sync_collection(collection)
            finally:
                await builder.aclose()
            assert await index.current() == old  # unchanged until the swap
            assert await index.count_of(name) == 3  # complete before it serves
            await index.swap(old, name)
            assert await index.current() == name
            await index.retire(old or "")
            assert await held(rig, collection) == before  # the same chunks, from the new generation

            # Everything lost: the index is deleted, then made again from PostgreSQL alone.
            with rig.admin() as admin:
                assert admin.request("DELETE", f"/{name}").status_code == 200
            assert await index.current() is None
            await index.ensure()
            assert await held(rig, collection) == []
            report = await IndexSync(source, index, MODEL.identity).sync_collection(collection)
            assert report.added == 3
            assert await held(rig, collection) == before
        finally:
            await index.aclose()

    run(rig, scenario)
