"""The question-answering routes against the real application with stand-in services."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from rag_engine.adapters.postgres.catalog import CollectionInfo, DocumentInfo
from rag_engine.apps.api import create_app
from rag_engine.apps.config import Settings
from rag_engine.engine.core.answering import Answer, AnswerStatus, Citation
from rag_engine.engine.core.errors import DependencyUnavailableError, NotFoundError, OverloadedError
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.observe import NullObserver
from rag_engine.engine.core.retrieval import Passage, RetrievalResult, Retrieved, SearchMode

TOKEN = "t" * 40
AUTH = {"authorization": f"Bearer {TOKEN}"}
COLLECTION = UUID(int=1)
NOW = datetime(2026, 12, 19, tzinfo=UTC)


def passage(n: int, *, quote: bool = True, unverified: bool = False) -> Passage:
    return Passage(
        f"c{n}", COLLECTION, UUID(int=2), UUID(int=3), "pmc", "PMC1", "A paper", f"text {n}", ("Results",),
        4, 4, quote, unverified, licence="https://creativecommons.org/licenses/by/4.0/", attribution="PMC",
    )  # fmt: skip


class FakeCatalog:
    async def collections(self) -> list[CollectionInfo]:
        return [CollectionInfo(COLLECTION, "papers", 3, 2, 120)]

    async def documents(self, collection_id: UUID, limit: int, after: str | None) -> list[DocumentInfo]:
        if after == "bad":
            raise ValueError("bad cursor")
        return [DocumentInfo(UUID(int=2), "pmc", "PMC1", "A paper", "searchable", "", 40, 1, NOW, NOW)]

    async def recent_feedback(self, limit: int) -> list[dict[str, Any]]:
        return [{"trace_id": "t1", "rating": "wrong", "note": "off by one", "created_at": NOW}][:limit]

    async def add_feedback(self, trace_id: str, rating: str, note: str) -> UUID:
        self.last = (trace_id, rating, note)
        return UUID(int=77)


class FakeRetriever:
    async def retrieve(self, scope: AccessScope, question: str, **options: Any) -> RetrievalResult:
        self.scope = scope
        hits = (
            Retrieved(passage(1), 0.5, (("keyword", 1),)),
            Retrieved(passage(2, quote=False, unverified=True), 0.4),
        )
        return RetrievalResult(question, SearchMode(options["mode"]), hits, 2, 0, degraded="keyword only")


class FakeAnswers:
    def __init__(self) -> None:
        self.fail = False
        self.cancelled = False
        self.reranks: list[Any] = []

    async def answer(
        self, scope: AccessScope, question: str, *, trace_id: str, progress: Any = None, rerank: Any = None
    ) -> Answer:
        self.reranks.append(rerank)
        if progress:
            await progress("retrieving")
            await progress("generating")
        if self.fail:
            raise DependencyUnavailableError("model server down")
        citation = Citation(1, "c1", str(UUID(int=2)), "PMC1", "A paper", "Results", 4, 4, False, True)
        return Answer(
            question, AnswerStatus.VERIFIED, "First claim [1]. Second claim [1].", (citation,),
            trace_id=trace_id, model="qwen@sha256:x", prompt="answer@1", retrieved=2,
        )  # fmt: skip

    async def compare(
        self, scope: AccessScope, question: str, *, trace_id: str, progress: Any = None, rerank: Any = None
    ) -> Answer:
        self.compared = scope
        return await self.answer(scope, question, trace_id=trace_id, progress=progress, rerank=rerank)


@dataclass
class FakeResearch:
    catalog: FakeCatalog
    retriever: FakeRetriever
    answers: FakeAnswers
    available: bool = True
    missing: tuple[str, ...] = ()
    model_identity: str = "nomic@sha256:abc/768"
    chat_identity: str = "qwen@sha256:x"
    full: bool = False
    observer: Any = field(default_factory=NullObserver)

    async def open(self) -> None: ...
    async def close(self) -> None: ...

    def check_capacity(self) -> None:
        if self.full:
            raise OverloadedError("too many questions are waiting", retry_after_seconds=30)

    @asynccontextmanager
    async def model_slot(self) -> AsyncIterator[None]:
        self.check_capacity()
        yield

    async def check(self) -> None:
        if not self.available:
            raise DependencyUnavailableError("the model server did not answer")

    def require(self) -> tuple[Any, Any, Any]:
        if not self.available:
            raise DependencyUnavailableError("questions cannot be answered now")
        return self.retriever, self.answers, None

    async def scope(self, collection: str | None, documents: list[UUID] | None = None) -> AccessScope:
        if collection not in (None, "papers"):
            raise NotFoundError("there is no such collection")
        return AccessScope(frozenset({COLLECTION}), frozenset(documents or ()))

    async def passage(self, chunk_id: str) -> Passage:
        if chunk_id != "c1":
            raise NotFoundError("no such passage")
        return passage(1)


def build(**changes: Any) -> tuple[FastAPI, FakeResearch]:
    research = FakeResearch(FakeCatalog(), FakeRetriever(), FakeAnswers(), **changes)
    settings = Settings(api_token=SecretStr(TOKEN))
    return create_app(settings, [], research=research), research  # type: ignore[arg-type]


def call(app: FastAPI, scenario: Callable[[httpx.AsyncClient], Awaitable[Any]]) -> Any:
    async def run() -> Any:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=AUTH) as client:
            return await scenario(client)

    return asyncio.run(run())


def test_every_route_needs_the_token() -> None:
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> int:
        return (await client.get("/v1/collections", headers={"authorization": ""})).status_code

    assert call(app, scenario) == 401


def test_collections_and_documents_are_listed_with_state_and_a_cursor() -> None:
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> tuple[Any, Any, int]:
        collections = (await client.get("/v1/collections")).json()
        documents = (await client.get(f"/v1/collections/{COLLECTION}/documents", params={"limit": 1})).json()
        bad = await client.get(f"/v1/collections/{COLLECTION}/documents", params={"after": "bad"})
        return collections, documents, bad.status_code

    collections, documents, bad = call(app, scenario)
    assert collections["collections"][0]["searchable"] == 2
    assert documents["documents"][0]["state"] == "searchable"
    assert documents["next"] is not None  # a full page may have another
    assert bad == 422


def test_search_returns_text_only_where_quoting_is_allowed_and_marks_unverified_numbers() -> None:
    app, research = build()

    async def scenario(client: httpx.AsyncClient) -> Any:
        return (
            await client.post("/v1/search", json={"question": "dose?", "documents": [str(UUID(int=2))]})
        ).json()

    body = call(app, scenario)
    first, second = body["results"]
    assert (first["text"], first["text_withheld"], first["numbers_unverified"]) == ("text 1", False, False)
    assert (second["text"], second["text_withheld"], second["numbers_unverified"]) == (None, True, True)
    assert body["degraded"] == "keyword only"  # a degraded result says so
    assert research.retriever.scope.document_ids == {UUID(int=2)}


def test_unknown_fields_and_empty_questions_are_refused() -> None:
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> list[int]:
        return [
            (await client.post("/v1/answers", json={"question": "x", "surprise": 1})).status_code,
            (await client.post("/v1/answers", json={"question": ""})).status_code,
            (await client.post("/v1/search", json={"question": "x", "top_k": 500})).status_code,
        ]

    assert call(app, scenario) == [422, 422, 422]


def test_an_answer_has_claims_citations_and_a_trace_the_feedback_can_use() -> None:
    app, research = build()

    async def scenario(client: httpx.AsyncClient) -> tuple[Any, str, Any]:
        response = await client.post("/v1/answers", json={"question": "what?"})
        trace = response.headers["x-trace-id"]
        feedback = await client.post(
            f"/v1/answers/{trace}/feedback", json={"rating": "wrong", "note": "number off"}
        )
        return response.json(), trace, feedback

    body, trace, feedback = call(app, scenario)
    assert body["status"] == "verified"
    assert body["trace_id"] == trace
    assert [c["citations"] for c in body["claims"]] == [[1], [1]]
    assert body["citations"][0]["chunk_id"] == "c1"
    assert body["numbers_caution"] is False
    assert feedback.status_code == 201
    assert research.catalog.last == (trace, "wrong", "number off")


def test_a_rating_must_be_one_of_the_known_ones() -> None:
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> int:
        return (await client.post("/v1/answers/t1/feedback", json={"rating": "great"})).status_code

    assert call(app, scenario) == 422


def test_when_the_model_stack_is_down_a_question_gets_503_and_the_listing_still_works() -> None:
    app, _ = build(available=False, missing=("the model server",))

    async def scenario(client: httpx.AsyncClient) -> tuple[int, int, Any]:
        question = await client.post("/v1/answers", json={"question": "what?"})
        listing = await client.get("/v1/collections")
        status = await client.get("/v1/system/status")
        return question.status_code, listing.status_code, status.json()

    question, listing, status = call(app, scenario)
    assert (question, listing) == (503, 200)
    assert status["answering"] == "unavailable"


def test_a_streamed_answer_reports_its_stages_then_each_claim_then_done() -> None:
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> list[tuple[str, Any]]:
        async with client.stream(
            "POST", "/v1/answers", json={"question": "what?", "stream": True}
        ) as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            text = "".join([piece async for piece in response.aiter_text()])
        events = []
        for block in text.strip().split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line)
            if "event" in lines:
                events.append((lines["event"], json.loads(lines["data"])))
        return events

    events = call(app, scenario)
    names = [name for name, _ in events]
    assert names == ["start", "status", "status", "status", "sources", "claim", "claim", "done"]
    assert [d["stage"] for n, d in events if n == "status"] == ["waiting", "retrieving", "generating"]
    assert events[-1][1]["status"] == "verified"


def test_a_stream_that_fails_ends_with_an_error_event_and_never_with_done() -> None:
    app, research = build()
    research.answers.fail = True

    async def scenario(client: httpx.AsyncClient) -> str:
        async with client.stream(
            "POST", "/v1/answers", json={"question": "what?", "stream": True}
        ) as response:
            return "".join([piece async for piece in response.aiter_text()])

    text = call(app, scenario)
    assert "event: error" in text
    assert "event: done" not in text
    assert "model server down" in text


def test_a_comparison_needs_two_to_six_documents_and_runs_on_exactly_those() -> None:
    app, research = build()
    ids = [str(UUID(int=n)) for n in (10, 11)]

    async def scenario(client: httpx.AsyncClient) -> list[Any]:
        one = await client.post("/v1/compare", json={"question": "x", "documents": ids[:1]})
        seven = await client.post(
            "/v1/compare", json={"question": "x", "documents": [str(UUID(int=n)) for n in range(20, 27)]}
        )
        two = await client.post("/v1/compare", json={"question": "x", "documents": ids})
        return [one.status_code, seven.status_code, two.status_code, two.json()["status"]]

    assert call(app, scenario) == [422, 422, 200, "verified"]
    assert research.answers.compared.document_ids == {UUID(int=10), UUID(int=11)}


UI = __import__("pathlib").Path(__file__).resolve().parents[2] / "src" / "rag_engine" / "apps" / "ui"


def test_the_interface_is_served_without_a_token_under_a_strict_policy_and_the_data_is_not() -> None:
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> list[httpx.Response]:
        bare = {"authorization": ""}
        return [
            await client.get("/ui/", headers=bare),
            await client.get("/ui/app.js", headers=bare),
            await client.get("/", headers=bare, follow_redirects=False),
            await client.get("/v1/collections", headers=bare),
        ]

    page, script, home, data = call(app, scenario)
    assert [page.status_code, script.status_code, home.status_code, data.status_code] == [200, 200, 307, 401]
    assert home.headers["location"] == "/ui/"
    policy = page.headers["content-security-policy"]
    assert "script-src 'self'" in policy
    assert "default-src 'none'" in policy
    assert "unsafe-inline" not in policy
    assert "unsafe-eval" not in policy
    assert page.headers["x-content-type-options"] == "nosniff"
    assert "Research Engine" in page.text


def test_the_interface_has_no_inline_code_no_outside_hosts_and_never_writes_markup() -> None:
    html = (UI / "index.html").read_text()
    assert "<script>" not in html
    assert " onclick=" not in html
    assert " style=" not in html
    files = [p for p in UI.rglob("*") if p.suffix in {".js", ".css", ".html"}]
    assert len(files) > 10  # the modules and style sheets are all read, not just the entry point
    for path in files:
        text = path.read_text().replace(
            "http://www.w3.org/2000/svg", ""
        )  # an XML namespace name, never fetched
        assert "http://" not in text, path  # no outside host
        assert "https://" not in text, path
        if path.suffix == ".js":
            assert "innerHTML" not in text, path
            assert "insertAdjacentHTML" not in text, path
            assert "eval(" not in text, path
            assert "document.write" not in text, path
            assert 'setAttribute("style"' not in text, (
                path
            )  # a style attribute would be refused by the policy


def test_when_too_many_questions_wait_the_next_is_refused_at_once_with_a_time_to_come_back() -> None:
    app, _ = build(full=True)

    async def scenario(client: httpx.AsyncClient) -> list[httpx.Response]:
        return [
            await client.post("/v1/answers", json={"question": "x"}),
            await client.post("/v1/answers", json={"question": "x", "stream": True}),
        ]

    for response in call(app, scenario):
        assert response.status_code == 429
        assert response.headers["retry-after"] == "30"


def test_the_requested_passage_check_reaches_the_answer_service_and_an_unknown_one_is_refused() -> None:
    app, research = build()

    async def scenario(client: httpx.AsyncClient) -> int:
        for choice in ("fast", "precise", True, False):
            await client.post("/v1/answers", json={"question": "what?", "rerank": choice})
        await client.post("/v1/answers", json={"question": "what?"})
        bad = await client.post("/v1/answers", json={"question": "what?", "rerank": "turbo"})
        return bad.status_code

    assert call(app, scenario) == 422
    assert research.answers.reranks == ["fast", "precise", True, False, False]


def test_reviewers_can_list_feedback_and_every_response_forbids_browser_features_and_caching() -> None:
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> tuple[Any, httpx.Response, httpx.Response]:
        listed = await client.get("/v1/feedback?limit=5")
        passage = await client.get("/v1/passages/c1")
        ui = await client.get("/ui/", headers={"authorization": ""})
        return listed.json(), passage, ui

    listed, passage, ui = call(app, scenario)
    assert listed["feedback"][0]["rating"] == "wrong"
    assert listed["feedback"][0]["created_at"].startswith("20")
    assert passage.json()["version_id"] == str(UUID(int=3))  # which stored version the citation points at
    assert passage.headers["cache-control"] == "no-store"  # a private answer is never kept by a shared cache
    for response in (passage, ui):
        assert "camera=()" in response.headers["permissions-policy"]
    assert ui.headers["cross-origin-opener-policy"] == "same-origin"
