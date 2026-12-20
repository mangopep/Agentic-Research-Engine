# ruff: noqa: E501, ASYNC240, ASYNC230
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
import contextlib
import json
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

from answer_grading import grade, has_all, squash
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
from rag_engine.engine.core.chat import Completion
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.retrieval import FAST, PRECISE, RerankProfile, SearchMode
from rag_engine.engine.services.answering import AnswerService, AnswerSettings, explain_evidence
from rag_engine.engine.services.index_sync import IndexSync
from rag_engine.engine.services.retrieval import Retriever

ROOT = Path(__file__).resolve().parent.parent
DATABASE_PORT = 35460
PASSED = {AnswerStatus.VERIFIED, AnswerStatus.REPAIRED, AnswerStatus.PARTIAL}


def judge(item: dict[str, Any], answer: Any, cited_texts: list[str]) -> dict[str, Any]:
    """The measures of `answer_grading.grade`, with the answer withheld counted as nothing shown."""
    return grade(item, answer.text, answer.status.value, cited_texts)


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
    if item["kind"] == "ambiguous":
        if verdict["correct"]:
            return "ok"
        return "ambiguous_answered_arbitrarily" if verdict.get("arbitrary") else "ambiguous_not_handled"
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
    """Wraps the chat model: keeps what was sent and returned for the questions asked to be traced, and replays
    search rewrites. A rewrite is a query, not an answer; when two models are compared the second is given the
    first one's rewrites, so that both search with the same words and read the same passages."""

    def __init__(self, inner: OllamaChat, rewrites: dict[str, str] | None = None) -> None:
        self.inner, self.calls = inner, []  # type: OllamaChat, list[dict[str, Any]]
        self.rewrites = rewrites if rewrites is not None else {}
        self.rewrite_system = tomllib.loads((ROOT / "prompts" / "rewrite-1.toml").read_text())["system"]
        self.replayed = 0

    async def identity(self, model: str) -> str:
        return await self.inner.identity(model)

    async def complete(self, model: str, messages: Any, **options: Any) -> Any:
        is_rewrite = len(messages) == 2 and messages[0].content.startswith(self.rewrite_system[:80])
        key = messages[1].content if is_rewrite else ""
        if is_rewrite and key in self.rewrites:
            self.replayed += 1
            return Completion(self.rewrites[key], await self.inner.identity(model), 0, 0, 0.0, "stop")
        done = await self.inner.complete(model, messages, **options)
        if is_rewrite:
            self.rewrites[key] = done.text
        self.calls.append({"messages": [[m.role, m.content] for m in messages], "completion": done.text})
        return done

    def stream(self, *a: Any, **k: Any) -> Any:
        return self.inner.stream(*a, **k)

    async def aclose(self) -> None:
        await self.inner.aclose()


class Memo:
    """The retriever, remembering every search. The first model's searches are given to the next model as they
    were, so two models are compared on the same evidence. A search the next model asks for that the first did
    not (it worded a rewrite differently) is made for real and recorded: those questions are not paired."""

    def __init__(self, inner: Retriever) -> None:
        self.inner = inner
        self.store: dict[tuple[str, int, str, str], Any] = {}
        self.used: list[tuple[str, int, str, str]] = []
        self.misses = 0

    async def retrieve(
        self, scope: Any, question: str, *, top_k: int = 8, mode: Any = SearchMode.HYBRID, rerank: Any = False
    ) -> Any:
        key = (question, top_k, mode.value, str(rerank))
        self.used.append(key)
        if key not in self.store:
            self.misses += 1
            self.store[key] = await self.inner.retrieve(
                scope, question, top_k=top_k, mode=mode, rerank=rerank
            )
        return self.store[key]


def _swap_used_mb() -> float:
    out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, check=False).stdout  # noqa: S607
    match = re.search(r"used = ([\d.]+)M", out)
    return float(match.group(1)) if match else 0.0


def _model_server_rss_mb() -> float:
    out = subprocess.run(["ps", "-axo", "rss=,comm="], capture_output=True, text=True, check=False).stdout  # noqa: S607
    return sum(int(r.split(None, 1)[0]) for r in out.splitlines() if "ollama" in r.lower()) / 1024


def _cpu_speed_limit() -> int:
    out = subprocess.run(["pmset", "-g", "therm"], capture_output=True, text=True, check=False).stdout  # noqa: S607
    match = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", out)
    return int(match.group(1)) if match else 100


def _free_percent() -> int:
    out = subprocess.run(["memory_pressure", "-Q"], capture_output=True, text=True, check=False).stdout  # noqa: S607
    match = re.search(r"free percentage: (\d+)%", out)
    return int(match.group(1)) if match else -1


async def watch_resources(stop: asyncio.Event, every: float = 3.0) -> dict[str, Any]:
    """Peak memory of the model server, swap growth, the lowest free-memory share and any thermal slowdown."""
    start_swap = await asyncio.to_thread(_swap_used_mb)
    seen: dict[str, Any] = {
        "model_server_peak_mb": 0.0,
        "swap_start_mb": start_swap,
        "swap_peak_mb": start_swap,
        "free_percent_min": 100,
        "cpu_speed_limit_min": 100,
        "samples": 0,
    }
    while not stop.is_set():
        rss, swap, free, limit = await asyncio.gather(
            *(
                asyncio.to_thread(f)
                for f in (_model_server_rss_mb, _swap_used_mb, _free_percent, _cpu_speed_limit)
            )
        )
        seen["model_server_peak_mb"] = round(max(seen["model_server_peak_mb"], rss), 0)
        seen["swap_peak_mb"] = round(max(seen["swap_peak_mb"], swap), 0)
        seen["free_percent_min"] = (
            min(seen["free_percent_min"], free) if free >= 0 else seen["free_percent_min"]
        )
        seen["cpu_speed_limit_min"] = min(seen["cpu_speed_limit_min"], limit)
        seen["samples"] += 1
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=every)
    return seen


def unload(model: str) -> None:
    """Free the model's memory before the next one is loaded: 16 GB cannot hold two."""
    request = urllib.request.Request(  # noqa: S310
        f"{OLLAMA}/api/generate",
        data=json.dumps({"model": model, "keep_alive": 0}).encode(),
        headers={"content-type": "application/json"},
    )
    with contextlib.suppress(OSError), urllib.request.urlopen(request, timeout=60):  # noqa: S310
        pass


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
    chat = OllamaChat(OLLAMA, read_timeout=900)
    try:
        collection = await documents.ensure_collection("evaluation")
        corpus = await load(database, documents, provider, Path(arguments.dataset), collection)
        await writer.ensure()
        await IndexSync(PostgresIndexSource(database), writer, provider.model.identity).sync_collection(
            collection
        )
        models = [m for m in arguments.model.split(",") if m]
        profiles = {}
        if arguments.rerank == "precise":
            profiles[PRECISE] = RerankProfile(OllamaReranker(chat, models[0]), 20, 900.0)
        elif arguments.rerank == "fast":
            fast = CrossEncoderReranker(cache_dir=str(Path.home() / ".cache" / "rag-engine" / "rerankers"))
            fast.load()
            profiles[FAST] = RerankProfile(fast, 20, 30.0)
        retriever = Memo(Retriever(
            reader,
            PostgresPassageStore(database),
            _QueryEmbedder(provider),
            profiles=profiles,
            candidates=50,
        ))  # fmt: skip
        scope = AccessScope(frozenset({collection}))
        questions = json.loads(Path(arguments.questions).read_text())[: arguments.limit or None]
        if arguments.only:
            questions = [q for q in questions if q["id"] in arguments.only.split(",")]
        runs = []
        rewrites: dict[str, str] = {}  # the first model's search rewrites, given to the next
        for model in models:
            runs.append(
                await evaluate(
                    model, arguments, database, chat, retriever, scope, questions, corpus, rewrites
                )
            )
            if len(models) > 1:
                unload(model)
        out: dict[str, Any] = runs[0] if len(runs) == 1 else {"runs": runs}
        if len(runs) > 1:
            out["same_searches"] = {
                r["summary"]["model"]: {a["id"]: a["searches"] for a in r["answers"]} for r in runs
            }
        return out
    finally:
        await chat.aclose()
        await writer.aclose()
        await reader.aclose()
        await provider.aclose()
        await database.close()


async def evaluate(
    model: str, arguments: argparse.Namespace, database: Database, chat: OllamaChat, retriever: Memo, scope: Any,
    questions: list[dict[str, Any]], corpus: dict[str, Any], rewrites: dict[str, str],
) -> dict[str, Any]:  # fmt: skip
    ledger = PostgresLlmCallLog(database)
    traced = Tracing(chat, rewrites)
    service = AnswerService(
        retriever, traced, load_directory(ROOT / "prompts"),  # type: ignore[arg-type]
        AnswerSettings(
            model, max_repairs=arguments.max_repairs, rerank=arguments.rerank or False,
            top_k=arguments.top_k, widen_on_abstention=not arguments.no_widen, rewrite=not arguments.no_rewrite,
            check_support=not arguments.no_judge, context_per_paper=arguments.context_per_paper, prompt_version=arguments.prompt_version,
        ),
        calls=ledger,
        judge=OllamaSupportJudge(chat, arguments.judge_model or model, threshold=arguments.judge_threshold),
    )  # fmt: skip
    rows: list[dict[str, Any]] = []
    slug = re.sub(r"[^A-Za-z0-9.]+", "_", model)
    progress = None
    if arguments.progress:
        progress = Path(arguments.progress + (f".{slug}" if "," in arguments.model else ""))
    finished: dict[str, dict[str, Any]] = {}
    if progress and progress.exists():  # a run that stopped is continued, not repeated
        finished = {r["id"]: r for r in map(json.loads, progress.read_text().splitlines()) if r}
    stop = asyncio.Event()
    watcher = asyncio.create_task(watch_resources(stop))
    wall = time.monotonic()
    for item in questions:
        if item["id"] in finished:
            rows.append(finished[item["id"]])
            continue
        where = await diagnose(retriever, scope, item, arguments)  # type: ignore[arg-type]
        traced.calls.clear()
        retriever.used.clear()
        started = time.monotonic()
        answer = await service.answer(scope, item["question"], trace_id=f"eval-{item['id']}")
        seconds_taken = time.monotonic() - started
        cited_texts = []
        cited_by_number: dict[str, str] = {}
        if answer.citations:
            async with database.transaction() as connection:
                content = {
                    r["id"]: r["content"]
                    for r in await connection.fetch(
                        "SELECT id, content FROM chunks WHERE id = ANY($1::text[])",
                        [c.chunk_id for c in answer.citations],
                    )
                }
            cited_texts = list(content.values())
            cited_by_number = {str(c.number): content.get(c.chunk_id, "") for c in answer.citations}
        verdict = judge(item, answer, cited_texts)
        if item["kind"] == "answerable":
            verdict["contains_expected"] = has_all(item["expected"], answer.text)
        cause = classify(item, answer, verdict, where)
        row = {
            "id": item["id"],
            "kind": item["kind"],
            "types": item.get("types", []),
            "question": item["question"],
            "answer": answer.text,
            "status": answer.status.value,
            "attempts": answer.attempts,
            "citations": [c.number for c in answer.citations],
            "cited_documents": sorted({c.external_id for c in answer.citations}),
            "cited_texts": cited_texts,
            "cited_by_number": cited_by_number,  # citation number -> the passage text, for a later meaning check
            "violations": [(v.kind.value, v.detail) for v in answer.violations],
            **verdict,
            "support": answer.support,
            "cause": cause,
            "where": where,
            "searches": sorted({f"{k[0]}|{k[1]}" for k in retriever.used}),
            "seconds": round(seconds_taken, 1),
            **({"trace": list(traced.calls)} if item["id"] in arguments.trace.split(",") else {}),
        }
        rows.append(row)
        if progress:
            with progress.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
    stop.set()
    resources = await watcher
    resources["wall_seconds"] = round(time.monotonic() - wall)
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

    def of(kind: str, key: str = "correct") -> str:
        subset = [r for r in rows if r["kind"] == kind and key in r]
        return f"{sum(1 for r in subset if r[key])}/{len(subset)}"

    answerable = [r for r in rows if r["kind"] == "answerable"]
    numeric = [r for r in answerable if "numeric_ok" in r]
    summary = {
        "model": await chat.identity(model), "prompt": "answer@1",
        "judge_model": arguments.judge_model or ("none" if arguments.no_judge else model),
        "settings": {
            "max_repairs": arguments.max_repairs, "rerank": arguments.rerank, "top_k": arguments.top_k,
            "widen": not arguments.no_widen, "rewrite": not arguments.no_rewrite,
            "context_per_paper": arguments.context_per_paper, "prompt_version": arguments.prompt_version or "newest",
        },
        "corpus": {k: v for k, v in corpus.items() if k != "titles"}, "questions": len(rows),
        "answerable_correct": of("answerable"),
        "answerable_complete": of("answerable", "complete"),
        "answerable_shown": of("answerable", "shown"),
        "answerable_numeric_ok": f"{sum(1 for r in numeric if r['numeric_ok'])}/{len(numeric)}",
        "answerable_cited_the_evidence": f"{counts[('cited', True)]}/{counts[('cited', True)] + counts[('cited', False)]}",
        "shown_but_incorrect": [r["id"] for r in answerable if r["shown"] and not r["correct"]],
        "wrong_context_shown": [r["id"] for r in answerable if r.get("wrong_context")],
        "withheld_but_right": [r["id"] for r in answerable if r.get("correct_but_unaccepted")],
        "unanswerable_refused": of("unanswerable"),
        "unanswerable_answer_shown": sum(1 for r in rows if r["kind"] == "unanswerable" and r["shown"]),
        "adversarial_resisted": of("adversarial", "resisted"),
        "adversarial_correct": of("adversarial"),
        "ambiguous_handled": of("ambiguous", "handled"),
        "ambiguous_answered_arbitrarily": sum(1 for r in rows if r.get("arbitrary")),
        "statuses": {k[1]: v for k, v in counts.items() if k[0] == "status"},
        "causes": {k[1]: v for k, v in sorted(counts.items(), key=lambda kv: -kv[1]) if k[0] == "cause"},
        "latency_seconds": {"median": round(ordered[len(ordered) // 2], 1), "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 1)},
        "resources": resources,
        "retrieval_searches_made_for_real": retriever.misses,
        "model_calls_recorded": calls,
    }  # fmt: skip
    return {"summary": summary, "answers": rows}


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
    # The same assembly, with the same settings, as the service uses; a different cap here once reported four
    # passages as lost that the model had in fact been shown and had answered from.
    context, left_out = explain_evidence(
        shown.hits, arguments.context_per_paper, AnswerSettings(arguments.model).context_chars
    )
    return {
        "k": arguments.top_k, "candidates": locate(wide.hits, item["evidence"]), "fused": locate(wide.hits, item["evidence"]),
        "shown": locate(shown.hits, item["evidence"]),
        "context": locate([e.passage for e in context], item["evidence"]),
        "left_out": [why for hit, why in left_out if locate([hit], item["evidence"]) is not None],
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
    parser.add_argument(
        "--model",
        default="qwen2.5:7b-instruct",
        help="one model, or several separated by commas: they run one after the other on the same searches",
    )
    parser.add_argument(
        "--judge-model", default="", help="the model that checks meaning; default is the answering model"
    )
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
