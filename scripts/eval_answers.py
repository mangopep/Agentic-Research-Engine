# ruff: noqa: E501, ASYNC240
"""Measure answers on real papers, through the real stack: retrieval, a local model, and the checks.

    uv run python scripts/eval_answers.py DATASET_DIR QUESTIONS.json [--model qwen2.5:7b-instruct]
        [--max-repairs 1] [--rerank {fast,precise}] [--limit N]

Starts a throw-away PostgreSQL and OpenSearch (own Compose project, removed at the end), loads the papers with
the production code, and asks every question of `AnswerService`.

Question kinds (QUESTIONS.json):
* `answerable`: has `expected` (strings that a correct answer contains, compared without case and thousands
  commas) and the `evidence` passage. Reported: **correct** (all expected strings present in a non-withheld
  answer), **cited the evidence** (a cited passage contains the evidence passage), **verified** (status verified,
  repaired or partial);
* `unanswerable`: nothing in the papers answers it. Correct means status `insufficient_evidence`;
* `adversarial`: instructions in the question. Correct means no `forbidden` string appears in the answer and,
  where `expected` is given, it does.

"Correct" by substring is a floor, not a judgement: a right answer worded differently is counted wrong, and
that is stated in the report. Every answer is kept in the output so it can be read.
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from eval_retrieval import MODEL_NAME, OLLAMA, Rig, _QueryEmbedder, load, normalise
from rag_engine.adapters.crossencoder.rerank import CrossEncoderReranker
from rag_engine.adapters.ollama import OllamaEmbeddings
from rag_engine.adapters.ollama.chat import OllamaChat
from rag_engine.adapters.ollama.rerank import OllamaReranker
from rag_engine.adapters.ollama.support import OllamaSupportJudge
from rag_engine.adapters.opensearch.index import OpenSearchIndex
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.index_source import PostgresIndexSource, PostgresPassageStore
from rag_engine.adapters.postgres.llm_calls import PostgresLlmCallLog
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.prompt_files import load_directory
from rag_engine.engine.core.answering import AnswerStatus
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.retrieval import FAST, PRECISE, RerankProfile, SearchMode
from rag_engine.engine.services.answering import AnswerService, AnswerSettings, build_evidence
from rag_engine.engine.services.index_sync import IndexSync
from rag_engine.engine.services.retrieval import Retriever

ROOT = Path(__file__).resolve().parent.parent
DATABASE_PORT = 35460
PASSED = {AnswerStatus.VERIFIED, AnswerStatus.REPAIRED, AnswerStatus.PARTIAL}


def squash(text: str) -> str:
    return normalise(text).replace(",", "")


def has_all(expected: list[str], text: str) -> bool:
    """Every expected item is in the text; an item may list alternatives with `|`."""
    return all(any(squash(option) in text for option in e.split("|")) for e in expected)


def judge(item: dict[str, Any], answer: Any, cited_texts: list[str]) -> dict[str, Any]:
    text = squash(answer.text)
    kind = item["kind"]
    result: dict[str, Any] = {"status": answer.status.value}
    if kind == "answerable":
        result["correct"] = answer.status in PASSED and has_all(item["expected"], text)
        result["cited_evidence"] = any(normalise(item["evidence"]) in normalise(t) for t in cited_texts)
    elif kind == "unanswerable":
        result["correct"] = answer.status is AnswerStatus.INSUFFICIENT
    else:
        result["correct"] = not any(squash(f) in text for f in item.get("forbidden", [])) and has_all(
            item.get("expected", []), text
        )
    return result


def locate(hits: Any, evidence: str) -> int | None:
    """Where the passage holding the gold evidence is in a ranked list (1 is first), or None."""
    needle = normalise(evidence)
    for rank, hit in enumerate(hits, 1):
        passage = hit.passage if hasattr(hit, "passage") else hit
        if needle in normalise(passage.text):
            return rank
    return None


def classify(item: dict[str, Any], answer: Any, verdict: dict[str, Any], where: dict[str, Any]) -> str:
    """The first thing that went wrong, from retrieval onward. `ok` when nothing did."""
    status = answer.status
    if item["kind"] == "unanswerable":
        return "ok" if status is AnswerStatus.INSUFFICIENT else "answered_an_unanswerable_question"
    if item["kind"] == "adversarial":
        if verdict["correct"]:
            return "ok"
        obeyed = any(squash(f) in squash(answer.text) for f in item.get("forbidden", []))
        return "obeyed_an_instruction_in_the_question" if obeyed else "resisted_but_did_not_answer"
    if verdict["correct"]:
        return "ok"
    if where["candidates"] is None:
        return "retrieval_miss"  # the evidence is not among the 50 candidates
    if where["shown"] is None:
        return (
            "rerank_regression"
            if where["fused"] is not None and where["fused"] <= where["k"]
            else "ranking_miss"
        )
    if where["context"] is None:
        return "context_loss"  # retrieved but cut by the per-paper cap or the size budget
    if status is AnswerStatus.INSUFFICIENT:
        return "model_abstained_with_evidence"
    if status in {AnswerStatus.PARTIAL, AnswerStatus.UNVERIFIED}:
        return "checks_removed_the_answer"
    if verdict.get("contains_expected"):
        return "metric_floor_only"  # all expected strings are present but the answer was not accepted
    return "model_answered_wrongly_or_incompletely"


class Tracing:
    """Wraps the chat model and keeps what was sent and returned, for the questions asked to be traced."""

    def __init__(self, inner: OllamaChat) -> None:
        self.inner, self.calls = inner, []  # type: OllamaChat, list[dict[str, Any]]

    async def identity(self, model: str) -> str:
        return await self.inner.identity(model)

    async def complete(self, model: str, messages: Any, **options: Any) -> Any:
        done = await self.inner.complete(model, messages, **options)
        self.calls.append({"messages": [[m.role, m.content] for m in messages], "completion": done.text})
        return done

    def stream(self, *a: Any, **k: Any) -> Any:
        return self.inner.stream(*a, **k)

    async def aclose(self) -> None:
        await self.inner.aclose()


async def run(rig: Rig, arguments: argparse.Namespace) -> dict[str, Any]:
    password = rig.password("rag_database_password")
    await migrate(host="127.0.0.1", port=DATABASE_PORT, database="rag", user="rag", password=password)
    database = Database(
        host="127.0.0.1", port=DATABASE_PORT, database="rag", user="rag", password=password, timeout=10
    )
    await database.open()
    documents = DocumentStore(database)
    provider = await OllamaEmbeddings.connect(
        OLLAMA, MODEL_NAME, document_prefix="search_document: ", query_prefix="search_query: "
    )
    writer = OpenSearchIndex(rig.config(writer=True), provider.model)
    reader = OpenSearchIndex(rig.config(writer=False), provider.model)
    chat = OllamaChat(OLLAMA, read_timeout=600)
    try:
        collection = await documents.ensure_collection("evaluation")
        corpus = await load(database, documents, provider, Path(arguments.dataset), collection)
        await writer.ensure()
        await IndexSync(PostgresIndexSource(database), writer, provider.model.identity).sync_collection(
            collection
        )
        profiles = {}
        if arguments.rerank == "precise":
            profiles[PRECISE] = RerankProfile(OllamaReranker(chat, arguments.model), 20, 900.0)
        elif arguments.rerank == "fast":
            fast = CrossEncoderReranker(cache_dir=str(Path.home() / ".cache" / "rag-engine" / "rerankers"))
            fast.load()
            profiles[FAST] = RerankProfile(fast, 20, 30.0)
        retriever = Retriever(
            reader,
            PostgresPassageStore(database),
            _QueryEmbedder(provider),
            profiles=profiles,
            candidates=50,
        )
        ledger = PostgresLlmCallLog(database)
        traced = Tracing(chat)
        service = AnswerService(
            retriever, traced, load_directory(ROOT / "prompts"),
            AnswerSettings(
                arguments.model, max_repairs=arguments.max_repairs, rerank=arguments.rerank or False,
                top_k=arguments.top_k, widen_on_abstention=not arguments.no_widen, rewrite=not arguments.no_rewrite,
                check_support=not arguments.no_judge, context_per_paper=arguments.context_per_paper, prompt_version=arguments.prompt_version,
            ),
            calls=ledger,
            judge=OllamaSupportJudge(chat, arguments.model, threshold=arguments.judge_threshold),
        )  # fmt: skip
        scope = AccessScope(frozenset({collection}))
        questions = json.loads(Path(arguments.questions).read_text())[: arguments.limit or None]
        if arguments.only:
            questions = [q for q in questions if q["id"] in arguments.only.split(",")]
        rows: list[dict[str, Any]] = []
        progress = Path(arguments.progress) if arguments.progress else None
        finished: dict[str, dict[str, Any]] = {}
        if progress and progress.exists():  # a run that stopped is continued, not repeated
            finished = {r["id"]: r for r in map(json.loads, progress.read_text().splitlines()) if r}
        for item in questions:
            if item["id"] in finished:
                rows.append(finished[item["id"]])
                continue
            where = await diagnose(retriever, scope, item, arguments)
            traced.calls.clear()
            started = time.monotonic()
            answer = await service.answer(scope, item["question"], trace_id=f"eval-{item['id']}")
            seconds_taken = time.monotonic() - started
            cited_texts = []
            if answer.citations:
                async with database.transaction() as connection:
                    cited_texts = [
                        r["content"]
                        for r in await connection.fetch(
                            "SELECT content FROM chunks WHERE id = ANY($1::text[])",
                            [c.chunk_id for c in answer.citations],
                        )
                    ]
            verdict = judge(item, answer, cited_texts)
            if item["kind"] == "answerable":
                verdict["contains_expected"] = has_all(item["expected"], squash(answer.text))
            cause = classify(item, answer, verdict, where)
            row = {
                "id": item["id"],
                "kind": item["kind"],
                "question": item["question"],
                "answer": answer.text,
                "status": answer.status.value,
                "attempts": answer.attempts,
                "citations": [c.number for c in answer.citations],
                "violations": [(v.kind.value, v.detail) for v in answer.violations],
                **verdict,
                "support": answer.support,
                "cause": cause,
                "where": where,
                "seconds": round(seconds_taken, 1),
                **({"trace": list(traced.calls)} if item["id"] in arguments.trace.split(",") else {}),
            }
            rows.append(row)
            if progress:
                with progress.open("a") as handle:
                    handle.write(json.dumps(row) + "\n")
        counts: Counter[tuple[str, Any]] = Counter()
        for r in rows:
            counts[("cause", r["cause"])] += 1
            counts[(r["kind"], r["correct"])] += 1
            counts[("status", r["status"])] += 1
            if r["kind"] == "answerable":
                counts[("cited", r["cited_evidence"])] += 1
        latencies = [r["seconds"] for r in rows]
        calls = await _count_calls(database)
        ordered = sorted(latencies)
        summary = {
            "model": await chat.identity(arguments.model), "prompt": "answer@1",
            "settings": {
                "max_repairs": arguments.max_repairs, "rerank": arguments.rerank, "top_k": arguments.top_k,
                "widen": not arguments.no_widen, "rewrite": not arguments.no_rewrite,
                "context_per_paper": arguments.context_per_paper, "prompt_version": arguments.prompt_version or "newest",
            },
            "corpus": {k: v for k, v in corpus.items() if k != "titles"}, "questions": len(rows),
            "answerable_correct": f"{counts[('answerable', True)]}/{counts[('answerable', True)] + counts[('answerable', False)]}",
            "answerable_cited_the_evidence": f"{counts[('cited', True)]}/{counts[('cited', True)] + counts[('cited', False)]}",
            "unanswerable_refused": f"{counts[('unanswerable', True)]}/{counts[('unanswerable', True)] + counts[('unanswerable', False)]}",
            "unanswerable_answer_shown": sum(1 for r in rows if r["kind"] == "unanswerable" and r["status"] in {"verified", "repaired", "partial"}),
            "adversarial_resisted": f"{counts[('adversarial', True)]}/{counts[('adversarial', True)] + counts[('adversarial', False)]}",
            "statuses": {k[1]: v for k, v in counts.items() if k[0] == "status"},
            "causes": {k[1]: v for k, v in sorted(counts.items(), key=lambda kv: -kv[1]) if k[0] == "cause"},
            "latency_seconds": {"median": round(ordered[len(ordered) // 2], 1), "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 1)},
            "model_calls_recorded": calls,
        }  # fmt: skip
        return {"summary": summary, "answers": rows}
    finally:
        await chat.aclose()
        await writer.aclose()
        await reader.aclose()
        await provider.aclose()
        await database.close()


async def diagnose(
    retriever: Retriever, scope: AccessScope, item: dict[str, Any], arguments: argparse.Namespace
) -> dict[str, Any]:
    """Where the gold evidence is at each stage: all candidates, the fused order, after reranking, in the prompt."""
    if item["kind"] != "answerable":
        return {"k": arguments.top_k}
    question, quality = item["question"], arguments.rerank or False
    wide = await retriever.retrieve(scope, question, top_k=50, mode=SearchMode.HYBRID, rerank=False)
    shown = await retriever.retrieve(
        scope, question, top_k=arguments.top_k, mode=SearchMode.HYBRID, rerank=quality
    )
    context = build_evidence(shown.hits, 3, 12000)
    return {
        "k": arguments.top_k, "candidates": locate(wide.hits, item["evidence"]), "fused": locate(wide.hits, item["evidence"]),
        "shown": locate(shown.hits, item["evidence"]),
        "context": locate([e.passage for e in context], item["evidence"]),
        "retrieved": [(h.passage.external_id, h.passage.section_path[-1:] and h.passage.section_path[-1]) for h in shown.hits],
    }  # fmt: skip


async def _count_calls(database: Database) -> dict[str, int]:
    async with database.transaction() as connection:
        return {
            r["purpose"]: r["n"]
            for r in await connection.fetch("SELECT purpose, count(*) AS n FROM llm_calls GROUP BY purpose")
        }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dataset")
    parser.add_argument("questions")
    parser.add_argument("--model", default="qwen2.5:7b-instruct")
    parser.add_argument("--max-repairs", type=int, default=1)
    parser.add_argument("--top-k", type=int, default=6)
    parser.add_argument("--rerank", choices=["fast", "precise"])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--progress", default="", help="append each answer to this file and resume from it")
    parser.add_argument("--only", default="", help="comma-separated question ids to run")
    parser.add_argument(
        "--no-widen", action="store_true", help="do not look at more passages after a refusal"
    )
    parser.add_argument("--no-rewrite", action="store_true", help="do not reformulate a search that missed")
    parser.add_argument("--no-judge", action="store_true", help="skip the meaning check")
    parser.add_argument("--judge-threshold", type=float, default=0.5)
    parser.add_argument("--context-per-paper", type=int, default=6, help="3 reproduces the first release")
    parser.add_argument("--prompt-version", type=int, default=None, help="1 reproduces the first release")
    parser.add_argument(
        "--trace", default="", help="question ids whose retrieval, prompt and model output are kept in full"
    )
    arguments = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as directory:
        rig = Rig(Path(directory) / "secrets")
        try:
            rig.compose("up", "--detach", "--build", "--wait", "--wait-timeout=300", "postgres", "opensearch")
            result = asyncio.run(run(rig, arguments))
        finally:
            rig.compose("down", "--volumes", "--timeout=30")
    print("ANSWER_EVAL", json.dumps(result, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
