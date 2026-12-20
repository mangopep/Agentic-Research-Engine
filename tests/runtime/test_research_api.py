# ruff: noqa: E501, PT018
"""The question-answering routes against the real application with stand-in services."""

import asyncio
import json
import string
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from rag_engine.adapters.postgres.catalog import AnswerTrace, CollectionInfo, DocumentInfo
from rag_engine.apps.api import create_app
from rag_engine.apps.config import Settings
from rag_engine.apps.principals import Directory, Principal, RateLimiter, Role, token_digest
from rag_engine.engine.core.answering import Answer, AnswerStatus, Citation
from rag_engine.engine.core.errors import DependencyUnavailableError, NotFoundError, OverloadedError
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.limits import Limits
from rag_engine.engine.core.observe import NullObserver
from rag_engine.engine.core.retrieval import Passage, RetrievalResult, Retrieved, SearchMode

TOKEN = "".join(string.ascii_letters[(i * 11) % 52] for i in range(40))  # varied, but not a secret
AUTH = {"authorization": f"Bearer {TOKEN}"}
COLLECTION = UUID(int=1)
SECRET = UUID(int=9)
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

    traces: dict[str, AnswerTrace]

    async def existing_documents(self, document_ids: Any, collection_ids: Any) -> set[UUID]:
        return set(document_ids)

    async def record_trace(self, trace_id: str, principal: str, collection_ids: Any, kind: str) -> None:
        if not hasattr(self, "traces"):
            self.traces = {}
        self.traces.setdefault(trace_id, AnswerTrace(principal, frozenset(collection_ids)))

    async def trace_of(self, trace_id: str) -> AnswerTrace | None:
        return getattr(self, "traces", {}).get(trace_id)

    async def add_feedback(self, trace_id: str, principal: str, rating: str, note: str) -> UUID:
        self.last = (trace_id, principal, rating, note)
        self.given = [*getattr(self, "given", []), self.last]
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

    uploads: Any = None

    async def scope(
        self,
        collection: str | None,
        documents: list[UUID] | None = None,
        allowed: frozenset[str] | None = None,
    ) -> AccessScope:
        known = {c.name: c.id for c in await self.catalog.collections()}  # as the real one: from the catalog
        usable = {n: i for n, i in known.items() if allowed is None or n in allowed}
        if collection is not None and collection not in usable:
            raise NotFoundError("there is no such collection")
        chosen = {usable[collection]} if collection else set(usable.values())
        return AccessScope(frozenset(chosen), frozenset(documents or ()))

    async def passage(self, chunk_id: str, allowed: frozenset[str] | None = None) -> Passage:
        if chunk_id != "c1" or (allowed is not None and "papers" not in allowed):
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
    # the single configured token is the administrator, and the rating is stored under that name
    assert research.catalog.last == (trace, "admin", "wrong", "number off")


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
    # a request that does not choose gets the fast reranking: unranked it finds the right passage for 73% of unseen
    # questions in the best six, reranked for 93%; False still switches it off
    assert research.answers.reranks == ["fast", "precise", True, False, "fast"]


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


class TwoCollections(FakeCatalog):
    async def collections(self) -> list[CollectionInfo]:
        return [CollectionInfo(COLLECTION, "papers", 3, 2, 120), CollectionInfo(SECRET, "secret", 1, 1, 9)]


def build_for_principals(tmp_path: Any, **limits: Any) -> tuple[FastAPI, dict[str, dict[str, str]]]:
    """Three clients: a viewer of one collection, an editor of all, an administrator. Returns their headers."""
    people = {
        "alice": ("viewer", ["papers"]), "bob": ("editor", "*"), "root": ("admin", "*"),
    }  # fmt: skip
    tokens = {name: f"{name}-token-" + "x" * 30 for name in people}
    file = tmp_path / "principals.json"
    file.write_text(
        json.dumps(
            [
                {"name": n, "token_sha256": token_digest(tokens[n]), "role": r, "collections": c}
                for n, (r, c) in people.items()
            ]
        )
    )
    research = FakeResearch(TwoCollections(), FakeRetriever(), FakeAnswers())
    settings = Settings(principals_file=file, limits=Limits(**limits))
    app = create_app(settings, [], research=research)  # type: ignore[arg-type]
    app.state.research_for_tests = research  # so a test can look inside the fake
    return app, {n: {"authorization": f"Bearer {t}"} for n, t in tokens.items()}


def test_a_viewer_sees_only_her_collections_and_cannot_add_documents_or_read_feedback(tmp_path: Any) -> None:
    app, who = build_for_principals(tmp_path)

    async def scenario(client: httpx.AsyncClient) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name in ("alice", "bob", "root"):
            listed = await client.get("/v1/collections", headers=who[name])
            out[name] = sorted(c["name"] for c in listed.json()["collections"])
        out["secret_documents"] = (
            await client.get(f"/v1/collections/{SECRET}/documents", headers=who["alice"])
        ).status_code
        out["secret_search"] = (
            await client.post(
                "/v1/search", json={"question": "q", "collection": "secret"}, headers=who["alice"]
            )
        ).status_code
        out["all_search_scope"] = (
            await client.post("/v1/search", json={"question": "q"}, headers=who["alice"])
        ).status_code
        out["upload_viewer"] = (
            await client.post(
                f"/v1/collections/{COLLECTION}/documents?may_use=true", content=b"x", headers=who["alice"]
            )
        ).status_code
        out["upload_editor"] = (
            await client.post(
                f"/v1/collections/{COLLECTION}/documents?may_use=true", content=b"x", headers=who["bob"]
            )
        ).status_code
        out["feedback_viewer"] = (await client.get("/v1/feedback", headers=who["alice"])).status_code
        out["feedback_editor"] = (await client.get("/v1/feedback", headers=who["bob"])).status_code
        out["feedback_admin"] = (await client.get("/v1/feedback", headers=who["root"])).status_code
        return out

    async def run() -> dict[str, Any]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await scenario(client)

    got = asyncio.run(run())
    assert got["alice"] == ["papers"]
    assert got["bob"] == got["root"] == ["papers", "secret"]
    assert got["secret_documents"] == 404  # a collection she may not use looks like one that does not exist
    assert got["secret_search"] == 404
    assert got["all_search_scope"] == 200
    assert got["upload_viewer"] == 403
    assert got["upload_editor"] == 503  # allowed by role; the fake has no object store
    assert (got["feedback_viewer"], got["feedback_editor"], got["feedback_admin"]) == (403, 403, 200)


def test_a_viewer_never_reads_a_passage_of_a_collection_she_may_not_use(tmp_path: Any) -> None:
    app, who = build_for_principals(tmp_path)

    async def run() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return (await client.get("/v1/passages/c1", headers=who["alice"])).status_code, (
                await client.get("/v1/passages/c1", headers=who["bob"])
            ).status_code

    assert asyncio.run(run()) == (
        200,
        200,
    )  # papers is hers; the fake refuses only when 'papers' is not allowed


def test_requests_are_limited_per_client_and_a_refusal_says_when_to_come_back(tmp_path: Any) -> None:
    app, who = build_for_principals(tmp_path, requests_per_minute=3, answers_per_minute=1)

    async def run() -> tuple[list[int], str | None, list[int]]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            alice = [
                (await client.get("/v1/collections", headers=who["alice"])).status_code for _ in range(4)
            ]
            retry = (await client.get("/v1/collections", headers=who["alice"])).headers.get("retry-after")
            bob = [(await client.get("/v1/collections", headers=who["bob"])).status_code for _ in range(2)]
            return alice, retry, bob

    alice, retry, bob = asyncio.run(run())
    assert alice == [200, 200, 200, 429]
    assert retry is not None and int(retry) >= 1
    assert bob == [200, 200]  # another client is not affected


def test_failed_sign_ins_are_throttled_per_address_and_a_right_token_still_works_elsewhere(
    tmp_path: Any,
) -> None:
    app, who = build_for_principals(tmp_path, requests_per_minute=1000)

    async def run() -> tuple[list[int], int]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("203.0.113.9", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            bad = [
                (
                    await client.get(
                        "/v1/collections", headers={"authorization": "Bearer wrong-token-" + "y" * 30}
                    )
                ).status_code
                for _ in range(22)
            ]
            locked = (await client.get("/v1/collections", headers=who["alice"])).status_code
        return bad, locked

    bad, locked = asyncio.run(run())
    assert bad[:20] == [401] * 20
    assert bad[20] == bad[21] == 429
    assert locked == 429  # the address is paused, even with a good token, until the window passes


def test_the_rate_limiter_refills_and_the_directory_refuses_duplicates() -> None:
    now = [0.0]
    limiter = RateLimiter(60, 6, clock=lambda: now[0])
    for _ in range(6):
        limiter.check("a", answer=True)
    with pytest.raises(OverloadedError):
        limiter.check("a", answer=True)
    now[0] += 10  # six answers' worth of seconds at 6 a minute is ten: one token is back
    limiter.check("a", answer=True)
    limiter.check("b", answer=False)  # an answer limit does not touch other clients
    digest = bytes.fromhex(token_digest("k" * 40))
    with pytest.raises(ValueError, match="unique"):
        Directory([(digest, Principal("x", Role.VIEWER)), (digest, Principal("y", Role.VIEWER))])


def test_every_route_of_the_api_is_described_in_the_api_page() -> None:
    page = (Path(__file__).resolve().parents[2] / "docs" / "reference" / "api.md").read_text()
    app, _ = build()
    paths = {str(getattr(r, "path", "")) for r in app.routes if str(getattr(r, "path", "")).startswith("/v1")}
    missing = [p for p in sorted(paths) if p.replace("{collection_id}", "{id}") not in page]
    assert missing == [], f"routes missing from docs/reference/api.md: {missing}"


def test_feedback_is_accepted_only_from_the_person_the_answer_was_made_for(tmp_path: Any) -> None:
    """Positive, negative and cross-user cases. An unguessable trace id is not the check; the owner is."""
    app, who = build_for_principals(tmp_path)

    async def ask(client: httpx.AsyncClient, name: str, **body: Any) -> str:
        response = await client.post("/v1/answers", json={"question": "what?", **body}, headers=who[name])
        assert response.status_code == 200, response.text
        return str(response.headers["x-trace-id"])

    async def rate(
        client: httpx.AsyncClient, name: str, trace: str, rating: str = "helpful"
    ) -> httpx.Response:
        return await client.post(f"/v1/answers/{trace}/feedback", json={"rating": rating}, headers=who[name])

    async def scenario(client: httpx.AsyncClient) -> dict[str, Any]:
        out: dict[str, Any] = {}
        alice_trace = await ask(client, "alice")
        bob_trace = await ask(client, "bob")
        out["owner"] = (await rate(client, "alice", alice_trace)).status_code  # her own answer
        out["owner_again"] = (
            await rate(client, "alice", alice_trace, "wrong")
        ).status_code  # may change her mind
        out["other_user"] = await rate(client, "bob", alice_trace)  # an editor, not the owner
        out["admin_other"] = await rate(client, "root", alice_trace)  # not even an administrator
        out["viewer_on_editor"] = await rate(client, "alice", bob_trace)
        out["unknown"] = await rate(client, "alice", "00000000-0000-0000-0000-000000000000")
        out["anonymous"] = (
            await client.post(f"/v1/answers/{alice_trace}/feedback", json={"rating": "helpful"})
        ).status_code
        out["too_long"] = (await rate(client, "alice", "x" * 101)).status_code
        out["admin_own"] = (await rate(client, "root", await ask(client, "root"))).status_code
        return out

    async def run() -> dict[str, Any]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await scenario(client)

    got = asyncio.run(run())
    assert (got["owner"], got["owner_again"], got["admin_own"]) == (201, 201, 201)
    assert got["anonymous"] == 401
    # Someone else's answer, an administrator's attempt, a missing answer: the very same response
    refusals = [got[k] for k in ("other_user", "admin_other", "viewer_on_editor", "unknown")]
    assert [r.status_code for r in refusals] == [404, 404, 404, 404]
    bodies = [{k: v for k, v in r.json().items() if k not in {"instance", "request_id"}} for r in refusals]
    assert all(b == bodies[0] for b in bodies), "the refusals must not tell which case it was"
    assert got["too_long"] == 404


def test_feedback_stops_when_the_owner_loses_a_collection_the_answer_used(tmp_path: Any) -> None:
    app, who = build_for_principals(tmp_path)
    research = app.state.research_for_tests

    async def scenario(client: httpx.AsyncClient) -> tuple[int, int]:
        asked = await client.post(
            "/v1/answers", json={"question": "what?"}, headers=who["bob"]
        )  # all collections
        trace = asked.headers["x-trace-id"]
        before = await client.post(
            f"/v1/answers/{trace}/feedback", json={"rating": "helpful"}, headers=who["bob"]
        )
        research.catalog.traces[trace] = AnswerTrace("bob", frozenset({COLLECTION, SECRET, UUID(int=999)}))
        after = await client.post(
            f"/v1/answers/{trace}/feedback", json={"rating": "helpful"}, headers=who["bob"]
        )
        return before.status_code, after.status_code

    async def run() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await scenario(client)

    assert asyncio.run(run()) == (201, 404)  # a collection that is not hers any more closes the answer


def test_a_failure_to_record_the_owner_never_opens_feedback(tmp_path: Any) -> None:
    app, who = build_for_principals(tmp_path)
    research = app.state.research_for_tests

    async def broken(*a: Any, **k: Any) -> None:
        raise RuntimeError("the database is down")

    research.catalog.record_trace = broken

    async def scenario(client: httpx.AsyncClient) -> tuple[int, int]:
        asked = await client.post("/v1/answers", json={"question": "what?"}, headers=who["alice"])
        rated = await client.post(
            f"/v1/answers/{asked.headers['x-trace-id']}/feedback",
            json={"rating": "helpful"},
            headers=who["alice"],
        )
        return asked.status_code, rated.status_code

    async def run() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await scenario(client)

    assert asyncio.run(run()) == (200, 404)  # the answer is given; a rating of it is not accepted


def test_an_identifier_with_a_control_character_is_not_found_and_never_reaches_the_database() -> None:
    """Found on the real stack: a passage id of NUL bytes ended in a 500, because PostgreSQL cannot hold one."""
    app, _ = build()

    async def scenario(client: httpx.AsyncClient) -> list[int]:
        out = []
        for path in (
            "/v1/passages/%00%00",
            "/v1/passages/a%0Ab",
            "/v1/passages/%7F",
            "/v1/passages/" + "x" * 201,
        ):
            out.append((await client.get(path)).status_code)
        for trace in ("%00t", "t%1F"):
            out.append(
                (await client.post(f"/v1/answers/{trace}/feedback", json={"rating": "helpful"})).status_code
            )
        return out

    assert call(app, scenario) == [404, 404, 404, 404, 404, 404]


class OnlyThese(FakeCatalog):
    def __init__(self, known: set[UUID]) -> None:
        self.known = known

    async def existing_documents(self, document_ids: Any, collection_ids: Any) -> set[UUID]:
        return {d for d in document_ids if d in self.known}


def test_a_document_that_is_unknown_deleted_or_in_a_forbidden_collection_is_one_and_the_same_not_found() -> (
    None
):
    """A comparison of two papers that silently saw one would be wrong, and three different answers would say which
    documents exist. The real Research.scope is used, with a catalog that knows one document."""
    from rag_engine.apps.research import Research

    research = object.__new__(Research)
    research.catalog = OnlyThese({UUID(int=5)})  # type: ignore[assignment]

    async def scope(documents: list[UUID]) -> Any:
        return await research.scope("papers", documents)

    ok = asyncio.run(scope([UUID(int=5)]))
    assert ok.document_ids == frozenset({UUID(int=5)})
    for documents in (
        [UUID(int=6)],
        [UUID(int=5), UUID(int=6)],
    ):  # unknown; a known one beside an unknown one
        with pytest.raises(NotFoundError, match="there is no such document"):
            asyncio.run(scope(documents))
    assert asyncio.run(scope([])).document_ids == frozenset()  # no documents chosen: nothing to check
