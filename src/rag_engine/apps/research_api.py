"""The `/v1` routes for asking questions and browsing what can be asked about.

The shape of every response is decided here, not by the services: a person sees a passage's text only when the
rights decision allows quoting it, an answer is either checked or withheld, and a result that is not what was
asked for says so (`degraded`).
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import asdict
from functools import partial
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from rag_engine.adapters.postgres.catalog import DocumentInfo, cursor_for
from rag_engine.apps.principals import LOCAL, Principal, Role
from rag_engine.apps.research import Research
from rag_engine.engine.core.answering import Answer, AnswerStatus, citations_in, split_sentences
from rag_engine.engine.core.errors import DependencyUnavailableError, InvalidInputError, NotFoundError
from rag_engine.engine.core.retrieval import Passage, SearchMode

log = logging.getLogger("rag_engine.research_api")

# A request that names no collection searches all of them. Page sizes are bounded.
MAX_QUESTION = 2000


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=MAX_QUESTION)
    collection: str | None = Field(default=None, max_length=200)
    documents: list[UUID] = Field(default_factory=list, max_length=50)


class SearchRequest(Question):
    mode: SearchMode = SearchMode.HYBRID
    top_k: int = Field(default=8, ge=1, le=30)
    rerank: bool | Literal["fast", "precise"] = False  # True means precise


class AnswerRequest(Question):
    stream: bool = False
    # "fast" unless the client says otherwise: unranked, the right passage is in the best 6 for 73% of unseen
    # questions, reranked for 93%. False still switches it off; True means precise.
    rerank: bool | Literal["fast", "precise"] = "fast"


class CompareRequest(AnswerRequest):
    documents: list[UUID] = Field(min_length=2, max_length=6)


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Literal["helpful", "not-helpful", "wrong", "unsupported"]
    note: str = Field(default="", max_length=2000)


UNSAFE_ID = re.compile(r"[\x00-\x1f\x7f]")


def safe_id(value: str) -> str:
    """An identifier from the address of a request, before it goes near the database. PostgreSQL cannot hold
    a NUL byte, and an identifier with a control character is nobody's. Found on the real stack, where a
    passage id of NUL bytes ended in a 500. It is "not found", like any other id that is not there."""
    if not value or len(value) > 200 or UNSAFE_ID.search(value):
        raise NotFoundError("there is no such item")
    return value


def passage_json(p: Passage, *, with_text: bool = True) -> dict[str, Any]:
    """Text only where the rights decision allows quoting; the locator and the warning always."""
    return {
        "chunk_id": p.chunk_id,
        "document_id": str(p.document_id),
        "version_id": str(p.version_id),
        "collection_id": str(p.collection_id),
        "source": p.source,
        "external_id": p.external_id,
        "title": p.title,
        "section": " > ".join(p.section_path),
        "page_start": p.page_start,
        "page_end": p.page_end,
        "quote_allowed": p.quote_allowed,
        "numbers_unverified": p.numbers_unverified,
        "licence": p.licence,
        "attribution": p.attribution,
        "text": p.text if (p.quote_allowed and with_text) else None,
        "text_withheld": not p.quote_allowed,
    }


def document_json(d: DocumentInfo) -> dict[str, Any]:
    return {
        "id": str(d.id), "source": d.source, "external_id": d.external_id, "title": d.title, "state": d.state,
        "failure": d.failure, "chunks": d.chunks, "numbers_unverified_chunks": d.numbers_unverified_chunks,
        "created_at": d.created_at.isoformat(), "updated_at": d.updated_at.isoformat(),
    }  # fmt: skip


def claims_of(answer: Answer) -> list[dict[str, Any]]:
    return [{"text": s, "citations": sorted(set(citations_in(s)))} for s in split_sentences(answer.text)]


def answer_json(answer: Answer) -> dict[str, Any]:
    return {
        "trace_id": answer.trace_id,
        "status": answer.status.value,
        "text": answer.text,
        "claims": claims_of(answer),
        "citations": [asdict(c) for c in answer.citations],
        "violations": [
            {"kind": v.kind.value, "sentence": v.sentence, "detail": v.detail} for v in answer.violations
        ],
        "attempts": answer.attempts,
        "model": answer.model,
        "prompt": answer.prompt,
        "retrieved": answer.retrieved,
        "unverified_sources": answer.unverified_sources,
        "note": answer.note,
        "degraded": answer.degraded or None,
        "support": answer.support,
        "seconds": answer.seconds,
        "numbers_caution": answer.unverified_sources > 0,
    }


def sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def principal_of(request: Request) -> Principal:
    """Who the request guard identified; `local` when this installation has no token at all."""
    found = request.scope.get("state", {}).get("principal")
    return found if isinstance(found, Principal) else LOCAL


Who = Annotated[Principal, Depends(principal_of)]


def router(research: Research) -> APIRouter:
    api = APIRouter(prefix="/v1")

    @api.get("/collections")
    async def collections(who: Who) -> dict[str, Any]:
        return {
            "collections": [
                {
                    "id": str(c.id),
                    "name": c.name,
                    "documents": c.documents,
                    "searchable": c.searchable,
                    "chunks": c.chunks,
                }
                for c in await research.catalog.collections()
                if who.can_use(c.name)
            ]
        }

    @api.get("/collections/{collection_id}/documents")
    async def documents(
        collection_id: UUID,
        who: Who,
        limit: int = Query(default=50, ge=1, le=200),
        after: str | None = Query(default=None, max_length=100),
    ) -> dict[str, Any]:
        if collection_id not in await _usable(research, who):
            raise NotFoundError("there is no such collection")  # one the caller may not use looks the same
        try:
            items = await research.catalog.documents(collection_id, limit, after)
        except ValueError:
            raise InvalidInputError("the cursor is not one this service gave") from None
        return {
            "documents": [document_json(d) for d in items],
            "next": cursor_for(items[-1]) if len(items) == limit else None,
        }

    @api.post("/collections/{collection_id}/documents", status_code=202)
    async def upload(
        collection_id: UUID,
        request: Request,
        who: Who,
        may_use: bool = Query(default=False),
        filename: str = Query(default="", max_length=300),
        note: str = Query(default="", max_length=300),
    ) -> dict[str, Any]:
        """The file is the request body (PDF or PubMed Central XML). `may_use=true` is the person's statement
        that they may use it for their own research; without it nothing is stored."""
        who.require(Role.EDITOR)
        if research.uploads is None:
            raise DependencyUnavailableError("uploads need the object store, which is not configured")
        if collection_id not in await _usable(research, who):
            raise NotFoundError("there is no such collection")
        saved = await research.uploads.accept(
            collection_id, filename, await request.body(), may_use=may_use, note=note
        )
        return {
            "external_id": saved.external_id,
            "title": saved.title,
            "media_type": saved.media_type,
            "size": saved.size,
            "state": "processing",
            "next": "the file is read, split and indexed in the background; see its state in the list",
        }

    @api.post("/search")
    async def search(body: SearchRequest, who: Who) -> dict[str, Any]:
        retriever, _, _ = research.require()
        scope = await research.scope(body.collection, body.documents, who.collections)
        result = await retriever.retrieve(
            scope, body.question, top_k=body.top_k, mode=body.mode, rerank=body.rerank
        )
        return {
            "mode": result.mode.value,
            "reranked": result.reranked,
            "degraded": result.degraded or None,
            "candidates": result.candidates,
            "dropped": result.dropped,
            "seconds": result.seconds,
            "results": [
                {"rank": i, "score": h.score, "ranks": dict(h.ranks), **passage_json(h.passage)}
                for i, h in enumerate(result.hits, 1)
            ],
        }

    @api.get("/passages/{chunk_id}")
    async def passage(chunk_id: str, who: Who) -> dict[str, Any]:
        return passage_json(await research.passage(safe_id(chunk_id), who.collections))

    @api.post("/answers", response_model=None)
    async def answers(body: AnswerRequest, request: Request, who: Who) -> Any:
        _, service, _ = research.require()
        scope = await research.scope(body.collection, body.documents, who.collections)
        trace = str(uuid4())
        await remember(research, trace, who, scope, "answer")
        if not body.stream:
            async with research.model_slot():
                answer = await service.answer(scope, body.question, trace_id=trace, rerank=body.rerank)
            return JSONResponse(answer_json(answer), headers={"X-Trace-ID": trace})
        research.check_capacity()  # refused here, with a status, not after the stream has begun
        return StreamingResponse(
            stream(
                request, research, partial(service.answer, rerank=body.rerank), scope, body.question, trace
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Trace-ID": trace},
        )

    @api.post("/compare", response_model=None)
    async def compare(body: CompareRequest, request: Request, who: Who) -> Any:
        _, service, _ = research.require()
        scope = await research.scope(body.collection, body.documents, who.collections)
        trace = str(uuid4())
        await remember(research, trace, who, scope, "compare")
        if not body.stream:
            async with research.model_slot():
                answer = await service.compare(scope, body.question, trace_id=trace, rerank=body.rerank)
            return JSONResponse(answer_json(answer), headers={"X-Trace-ID": trace})
        research.check_capacity()
        return StreamingResponse(
            stream(
                request, research, partial(service.compare, rerank=body.rerank), scope, body.question, trace
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Trace-ID": trace},
        )

    @api.post("/answers/{trace_id}/feedback", status_code=201)
    async def feedback(trace_id: str, body: FeedbackRequest, who: Who) -> dict[str, str]:
        """A rating, from the person the answer was made for and only while she may still use every collection
        it drew on. Anything else, an answer that does not exist, one made for someone else, one that used a
        collection she has lost, is the same "no such answer": nothing says which. An unguessable id is not
        the check; the recorded owner is."""
        if not trace_id or len(trace_id) > 100 or UNSAFE_ID.search(trace_id):
            raise NotFoundError("there is no such answer")
        trace = await research.catalog.trace_of(trace_id)
        if (
            trace is None
            or trace.principal != who.name
            or not trace.collection_ids <= await _usable(research, who)
        ):
            raise NotFoundError("there is no such answer")
        feedback_id = await research.catalog.add_feedback(trace_id, who.name, body.rating, body.note)
        research.observer.feedback_given(body.rating)
        return {"id": str(feedback_id)}

    @api.get("/feedback")
    async def recent_feedback(who: Who, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        who.require(Role.ADMIN)
        rows = await research.catalog.recent_feedback(limit)
        return {"feedback": [{**r, "created_at": r["created_at"].isoformat()} for r in rows]}

    @api.get("/system/status")
    async def status() -> dict[str, Any]:
        calls: dict[str, str] = {}
        try:
            await research.check()
            calls["research"] = "ok"
        except Exception as error:
            calls["research"] = f"unavailable: {str(getattr(error, 'detail', error))[:200]}"
        return {
            "answering": "ready" if calls["research"] == "ok" else "unavailable",
            "checks": calls,
            "embedding_model": research.model_identity or None,
            "chat_model": research.chat_identity or None,
            "missing": research.missing,
            "rerank": research.rerank_states() if hasattr(research, "rerank_states") else {},
        }

    return api


async def stream(
    request: Request, research: Research, produce: Any, scope: Any, question: str, trace: str
) -> AsyncIterator[bytes]:
    """Server-sent events: stages as they happen, then the checked claims, then `done`. A client that goes
    away cancels the work, so a closed page does not keep a model busy."""
    events: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
    begun = time.monotonic()

    async def progress(stage: str) -> None:
        await events.put(("status", {"stage": stage}))

    async def work() -> None:
        try:
            await events.put(("status", {"stage": "waiting"}))
            async with research.model_slot():
                answer = await produce(scope, question, trace_id=trace, progress=progress)
            await events.put(("sources", {"citations": [asdict(c) for c in answer.citations]}))
            if answer.status is AnswerStatus.UNVERIFIED:
                await events.put(("withheld", answer_json(answer)))
            else:
                for index, claim in enumerate(claims_of(answer)):
                    if index == 0:
                        research.observer.first_claim(time.monotonic() - begun)
                    await events.put(("claim", {"index": index, **claim}))
            await events.put(("done", answer_json(answer)))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.warning("a streamed answer failed", exc_info=True)
            await events.put(
                (
                    "error",
                    {
                        "title": type(error).__name__,
                        "retryable": True,
                        "detail": str(getattr(error, "detail", "the answer failed"))[:300],
                    },
                )
            )
        finally:
            await events.put(None)

    task = asyncio.create_task(work())
    try:
        yield sse("start", {"trace_id": trace})
        while True:
            try:
                item = await asyncio.wait_for(events.get(), timeout=15)
            except TimeoutError:
                if await request.is_disconnected():
                    return
                yield b": keep-alive\n\n"
                continue
            if item is None:
                return
            yield sse(*item)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def remember(research: Research, trace: str, who: Principal, scope: Any, kind: str) -> None:
    """Record who this answer is for. If that cannot be written, the answer is still given, and feedback on it
    will be refused, which is the safe side of the failure."""
    try:
        await research.catalog.record_trace(trace, who.name, sorted(scope.collection_ids), kind)
    except Exception:
        log.warning("the owner of an answer could not be recorded", exc_info=True)


async def _usable(research: Research, who: Principal) -> set[UUID]:
    """The collections this caller may see, by id."""
    return {c.id for c in await research.catalog.collections() if who.can_use(c.name)}
