# ruff: noqa: E501
"""The OpenSearch adapter against a scripted server: what it sends, and how it classifies what comes back.

The real server is tested separately (tests/integration/test_search_index.py). Here every request is seen.
"""

import asyncio
import functools
import json
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from rag_engine.adapters.opensearch import mapping
from rag_engine.adapters.opensearch.index import OpenSearchConfig, OpenSearchIndex
from rag_engine.engine.core.chunking import FLAG_OCR_NUMBERS
from rag_engine.engine.core.embedding import EmbeddingModel
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    InvalidInputError,
)
from rag_engine.engine.core.indexing import SCHEMA_VERSION, AccessScope, IndexedChunk

COLLECTION = UUID(int=1)


def sync(test: Callable[[], Coroutine[Any, Any, None]]) -> Callable[[], None]:
    """These tests await; the project runs them with asyncio.run, as its other async tests do."""

    @functools.wraps(test)
    def run() -> None:
        asyncio.run(test())

    return run


class Count:
    def count(self, text: str) -> int:
        return len(text.split())


def model(dimension: int = 3) -> EmbeddingModel:
    return EmbeddingModel("nomic", "sha256:abc", dimension, 512, Count())


def chunk(
    n: int = 0, *, flags: tuple[str, ...] = (), dimension: int = 3, collection: UUID = COLLECTION
) -> IndexedChunk:
    return IndexedChunk(
        chunk_id=f"c{n}", collection_id=collection, document_id=UUID(int=2), version_id=UUID(int=3),
        source="pmc", external_id="PMC1", ordinal=n, text=f"text {n}", section_path=("Methods", "Dose"),
        page_start=2, page_end=3, content_sha256="x", chunker_version="chunker-2",
        embedding_model=model().identity, vector=tuple([0.5] * dimension), quote_allowed=True,
        title="A paper", flags=flags,
    )  # fmt: skip


class Server:
    """Records requests; answers from `handler`."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)


def index(server: Server, **options: Any) -> OpenSearchIndex:
    config = OpenSearchConfig("https://search:9200", "indexer", "secret", **options)
    client = httpx.AsyncClient(transport=httpx.MockTransport(server), base_url=config.origin)
    return OpenSearchIndex(config, model(), client=client)


def ok(body: dict[str, Any] | None = None, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body or {})


@sync
async def test_a_missing_index_is_created_with_the_models_dimension_and_an_alias() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and "/_alias/" in path:
            return ok(status=404)
        if request.method == "PUT":
            created = json.loads(request.content)
            assert created["mappings"]["dynamic"] == "strict"
            assert created["mappings"]["properties"]["embedding"]["dimension"] == 3
            assert created["mappings"]["_meta"] == {
                "schema_version": SCHEMA_VERSION, "embedding_model": model().identity, "dimension": 3,
            }  # fmt: skip
            return ok({"acknowledged": True})
        if path == "/_aliases":
            return ok({"acknowledged": True})
        if path.endswith("/_mapping"):
            name = mapping.physical_name(mapping.ALIAS, model().identity, 1)
            return ok({name: {"mappings": {"_meta": {
                "schema_version": SCHEMA_VERSION, "embedding_model": model().identity, "dimension": 3}}}})  # fmt: skip
        return ok({"count": 0})

    info = await index(Server(handler)).ensure()
    assert (info.schema_version, info.dimension, info.documents) == (SCHEMA_VERSION, 3, 0)


@sync
async def test_an_index_built_for_another_model_is_refused_not_adopted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/_alias/" in path:
            return ok({"rag-chunks-v1-old-g1": {}})
        if path.endswith("/_mapping"):
            return ok({"rag-chunks-v1-old-g1": {"mappings": {"_meta": {
                "schema_version": SCHEMA_VERSION, "embedding_model": "other@sha256:zzz/768", "dimension": 768}}}})  # fmt: skip
        return ok({"count": 5})

    with pytest.raises(DependencyFailedError, match="built for"):
        await index(Server(handler)).ensure()


@sync
async def test_chunks_are_written_in_bounded_batches_keyed_by_their_own_id() -> None:
    sent: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        lines = request.content.decode().strip().split("\n")
        actions = [json.loads(line) for line in lines[::2]]
        sent.append([a["index"]["_id"] for a in actions])
        return ok({"items": [{"index": {"_id": a["index"]["_id"], "status": 200}} for a in actions]})

    result = await index(Server(handler), bulk_max_docs=2).upsert([chunk(n) for n in range(5)])
    assert result.written == 5
    assert not result.failures
    assert sent == [["c0", "c1"], ["c2", "c3"], ["c4"]]


@sync
async def test_unverified_numbers_and_provenance_are_stored_with_the_chunk() -> None:
    stored: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        lines = request.content.decode().strip().split("\n")
        stored.append(json.loads(lines[1]))
        return ok({"items": [{"index": {"status": 201}}]})

    await index(Server(handler)).upsert([chunk(0, flags=(FLAG_OCR_NUMBERS,))])
    doc = stored[0]
    assert doc["numbers_unverified"] is True
    assert FLAG_OCR_NUMBERS in doc["flags"]
    assert (doc["page_start"], doc["page_end"], doc["section"]) == (2, 3, "Methods > Dose")
    assert (doc["collection_id"], doc["embedding_model"]) == (str(COLLECTION), model().identity)
    assert set(doc) <= set(
        mapping.index_body(model().identity, 3)["mappings"]["properties"]
    )  # nothing unmapped


@sync
async def test_a_chunk_the_index_cannot_take_is_reported_and_says_whether_to_try_again() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return ok({"items": [
            {"index": {"status": 429, "error": {"type": "es_rejected_execution_exception"}}},
            {"index": {"status": 400, "error": {"type": "mapper_parsing_exception"}}},
            {"index": {"status": 201}},
        ]})  # fmt: skip

    result = await index(Server(handler)).upsert([chunk(0), chunk(1), chunk(2)])
    assert result.written == 1
    assert {f.chunk_id: f.retryable for f in result.failures} == {"c0": True, "c1": False}
    assert result.retryable == ("c0",)


@sync
async def test_a_vector_of_the_wrong_size_or_model_is_refused_before_anything_is_sent() -> None:
    server = Server(lambda request: ok({"items": [{"index": {"status": 201}}]}))
    wrong_model = IndexedChunk(**{**chunk(1).__dict__, "embedding_model": "other@sha256:1/3"})
    result = await index(server).upsert([chunk(0, dimension=5), wrong_model])
    assert result.written == 0
    assert [f.retryable for f in result.failures] == [False, False]
    assert server.requests == []


@sync
async def test_a_dead_server_is_a_retryable_dependency_error_and_a_rejection_is_not() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(DependencyUnavailableError):
        await index(Server(down)).upsert([chunk(0)])
    with pytest.raises(DependencyUnavailableError):
        await index(Server(lambda r: ok(status=503))).upsert([chunk(0)])
    with pytest.raises(DependencyFailedError):
        await index(Server(lambda r: ok(status=403))).upsert([chunk(0)])


@sync
async def test_every_delete_is_limited_to_its_collection() -> None:
    server = Server(lambda r: ok({"deleted": 4}))
    store = index(server)
    other = uuid4()
    assert await store.delete_version(other, UUID(int=3)) == 4
    assert await store.delete_document(other, UUID(int=2)) == 4
    assert await store.delete_collection(other) == 4
    assert await store.delete_chunks(other, ["a", "b"]) == 4
    for request in server.requests:
        filters = json.loads(request.content)["query"]["bool"]["filter"]
        assert {"term": {"collection_id": str(other)}} in filters


@sync
async def test_chunk_ids_are_listed_page_by_page_for_one_collection() -> None:
    pages = [
        [{"fields": {"chunk_id": [f"c{i}"]}, "sort": [f"c{i}"]} for i in range(1000)],
        [{"fields": {"chunk_id": ["c1000"]}, "sort": ["c1000"]}],
    ]
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        return ok({"hits": {"hits": pages[len(seen) - 1]}})

    ids = await index(Server(handler)).chunk_ids(COLLECTION)
    assert len(ids) == 1001
    assert "search_after" not in seen[0]
    assert seen[1]["search_after"] == ["c999"]
    assert all({"term": {"collection_id": str(COLLECTION)}} in b["query"]["bool"]["filter"] for b in seen)


@sync
async def test_the_alias_moves_in_one_call_and_the_live_index_cannot_be_retired() -> None:
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (request.method, request.url.path, json.loads(request.content) if request.content else None)
        )
        if "/_alias/" in request.url.path:
            return ok({"live-index": {}})
        return ok({"acknowledged": True})

    store = index(Server(handler))
    await store.swap("old", "new")
    actions = next(body for _, path, body in calls if path == "/_aliases")["actions"]
    assert actions == [
        {"remove": {"index": "old", "alias": mapping.ALIAS}},
        {"add": {"index": "new", "alias": mapping.ALIAS}},
    ]
    with pytest.raises(InvalidInputError):
        await store.retire("live-index")


def test_the_address_and_credentials_are_checked() -> None:
    for bad in ("ftp://x", "https://user:pw@x", "https://x/path", "https://x?q=1", "https://"):
        with pytest.raises(InvalidInputError):
            OpenSearchConfig(bad)
    with pytest.raises(InvalidInputError):
        OpenSearchConfig(
            "http://search.example:9200", "u", "secret"
        )  # a password over plain HTTP to another host
    OpenSearchConfig("http://127.0.0.1:9200", "u", "secret")
    OpenSearchConfig("https://search:9200", "u", "secret")


@sync
async def test_an_answer_larger_than_allowed_is_refused() -> None:
    server = Server(lambda r: httpx.Response(200, content=b"{" + b" " * 2000 + b"}"))
    with pytest.raises(DependencyFailedError, match="larger"):
        await index(server, max_response_bytes=1000).upsert([chunk(0)])


@sync
async def test_keyword_and_vector_queries_always_carry_the_collection_filter_and_ask_for_no_vectors() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return ok({"hits": {"hits": [
            {"_score": 3.5, "fields": {"chunk_id": ["c1"]}},
            {"_score": 2.0, "fields": {"chunk_id": ["c2"]}},
        ]}})  # fmt: skip

    store = index(Server(handler))
    scope = AccessScope(frozenset({COLLECTION, UUID(int=9)}))
    keyword = await store.keyword(scope, "dose of drug", 10)
    vector = await store.vector(scope, (0.1, 0.2, 0.3), 10)
    assert [(c.chunk_id, c.rank, c.method) for c in keyword] == [("c1", 1, "keyword"), ("c2", 2, "keyword")]
    assert [(c.chunk_id, c.rank, c.method) for c in vector] == [("c1", 1, "vector"), ("c2", 2, "vector")]
    wanted = {"terms": {"collection_id": sorted([str(COLLECTION), str(UUID(int=9))])}}
    assert wanted in bodies[0]["query"]["bool"]["filter"]
    assert wanted in bodies[1]["query"]["knn"]["embedding"]["filter"]["bool"]["filter"]
    assert all(
        b["_source"] is False and b["docvalue_fields"] == ["chunk_id"] for b in bodies
    )  # never the vector


@sync
async def test_a_search_limited_to_chosen_documents_adds_that_filter_next_to_the_collection_filter() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return ok({"hits": {"hits": []}})

    store = index(Server(handler))
    documents = frozenset({UUID(int=5), UUID(int=4)})
    await store.keyword(AccessScope(frozenset({COLLECTION}), documents), "dose", 5)
    await store.vector(AccessScope(frozenset({COLLECTION}), documents), (0.1, 0.2, 0.3), 5)
    wanted = [
        {"terms": {"collection_id": [str(COLLECTION)]}},
        {"terms": {"document_id": [str(UUID(int=4)), str(UUID(int=5))]}},
    ]
    assert bodies[0]["query"]["bool"]["filter"] == wanted
    assert bodies[1]["query"]["knn"]["embedding"]["filter"]["bool"]["filter"] == wanted
    await store.keyword(AccessScope(frozenset({COLLECTION})), "dose", 5)
    assert len(bodies[2]["query"]["bool"]["filter"]) == 1  # no documents chosen: the whole collection


@sync
async def test_a_search_is_bounded_and_refuses_a_bad_question_or_vector() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return ok({"hits": {"hits": []}})

    store = index(Server(handler))
    scope = AccessScope(frozenset({COLLECTION}))
    await store.keyword(scope, "x" * 5000, 10_000)
    assert sent[0]["size"] == 200  # capped
    assert len(sent[0]["query"]["bool"]["must"][0]["multi_match"]["query"]) == 2000
    with pytest.raises(InvalidInputError):
        await store.keyword(scope, "   ", 5)
    with pytest.raises(InvalidInputError):
        await store.vector(scope, (0.1, 0.2), 5)  # the model has 3 dimensions
    with pytest.raises(InvalidInputError):
        await store.vector(scope, (0.1, 0.2, 0.3), 0)


@sync
async def test_readiness_asks_a_question_the_read_only_account_may_ask() -> None:
    """The health page said "unavailable" while answers were given: it looked up the alias, which the searcher's
    role (read, nothing more) refuses with a 403. Counting what the alias holds is a read."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if "_alias" in request.url.path:
            return httpx.Response(403, json={"error": "no permissions for [indices:admin/aliases/get]"})
        return ok({"count": 12})

    assert await index(Server(handler)).readable() is True
    assert not any("_alias" in path for path in seen), "readiness must not need alias metadata"

    def missing(request: httpx.Request) -> httpx.Response:
        return ok(status=404)

    assert await index(Server(missing)).readable() is False  # no index yet: not ready, and not an error
