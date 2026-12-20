# ruff: noqa: E501, ASYNC240
"""Measure retrieval on real papers: keyword, vector and hybrid search, with and without reranking.

    uv run python scripts/eval_retrieval.py DATASET_DIR QUESTIONS.json [--modes keyword,vector,hybrid]
        [--rerank [--rerank-model NAME]] [--top-k 10] [--dump-chunks FILE]

DATASET_DIR holds NAME.xml (PubMed Central JATS) files. They are read, chunked and embedded by the production
code with the real Ollama model, stored in a real PostgreSQL, indexed in a real OpenSearch (their own Compose
project and volumes, removed at the end), and then every question is asked of each search mode.

QUESTIONS.json is a list of {"id", "question", "document", "evidence", "kind"}: the paper's external ID, a passage
copied from the paper that answers the question, and "kind" (`paraphrase`, `keyword`, `numeric`, `table`,
`cross`...). A hit is **relevant** when its chunk contains the evidence passage; a **document hit** when it is a
chunk of the right paper. Reported per mode: recall@1/3/5/10 (is a relevant chunk in the first k), MRR, nDCG@10
(binary relevance) and document hit@k, overall and per kind, with latency.

What this does not show: how good answers are (that needs generation and judging), and anything about papers
that are not in the set. The relevance labels are the author's; a different set of questions may rank the modes
differently.
"""

import argparse
import asyncio
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from local_secrets import create
from rag_engine.adapters.crossencoder.rerank import CrossEncoderReranker
from rag_engine.adapters.jats import JatsExtractor
from rag_engine.adapters.ollama import OllamaEmbeddings
from rag_engine.adapters.ollama.chat import OllamaChat
from rag_engine.adapters.ollama.rerank import OllamaReranker
from rag_engine.adapters.opensearch.index import OpenSearchConfig, OpenSearchIndex
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.index_source import PostgresIndexSource, PostgresPassageStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.engine.core.chunking import ChunkingConfig
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.embedding import EmbeddingLimits
from rag_engine.engine.core.extraction import BlockKind
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.processing import ProcessedChunk
from rag_engine.engine.core.retrieval import PRECISE, RerankProfile, SearchMode
from rag_engine.engine.services.chunker import Chunker
from rag_engine.engine.services.embedder import Embedder
from rag_engine.engine.services.index_sync import IndexSync
from rag_engine.engine.services.retrieval import Retriever

PROJECT = "rag-engine-retrieval-eval"
CACHE = Path.home() / ".cache" / "rag-engine" / "rerankers"


def rss_mib() -> float:
    """This process's resident memory now, in MiB."""
    out = subprocess.run(  # noqa: S603
        ["/bin/ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True, check=True
    )
    return int(out.stdout.strip()) / 1024


DATABASE_PORT, SEARCH_PORT = 35460, 39210
ROOT = Path(__file__).resolve().parent.parent
COMPOSE = (
    "docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml", "--profile=app",
)  # fmt: skip
OLLAMA = os.environ.get("RAG_OLLAMA_URL", "http://127.0.0.1:11434")
MODEL_NAME = os.environ.get("RAG_EMBEDDING_MODEL", "nomic-embed-text")


def permissions() -> dict[str, Any]:
    allowed = {"allowed": True, "reasons": [], "conditions": []}
    return {
        "permissions": {"index": allowed, "embed": allowed, "quote": allowed},
        "metadata": allowed,
        "retracted": False,
        "licence_uri": "https://creativecommons.org/licenses/by/4.0/",
        "attribution": "PubMed Central open access subset (evaluation copy)",
    }


class Rig:
    def __init__(self, directory: Path) -> None:
        create(directory)
        self.secrets = directory
        self.environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(directory),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DATABASE_PORT),
            "RAG_OPENSEARCH_PUBLISHED_PORT": str(SEARCH_PORT),
        }

    def compose(self, *arguments: str) -> str:
        done = subprocess.run(  # noqa: S603  fixed command
            [*COMPOSE, *arguments], cwd=ROOT, env=self.environment, capture_output=True, text=True, check=False, timeout=900
        )  # fmt: skip
        if done.returncode:
            raise RuntimeError(done.stderr[-1500:])
        return done.stdout

    def password(self, name: str) -> str:
        return (self.secrets / name).read_text().strip()

    def config(self, *, writer: bool) -> OpenSearchConfig:
        user, secret = (
            ("rag-indexer", "rag_opensearch_indexer_password")
            if writer
            else ("rag-searcher", "rag_opensearch_searcher_password")
        )
        return OpenSearchConfig(
            f"https://localhost:{SEARCH_PORT}", user, self.password(secret),
            ca_file=str(self.secrets / "opensearch_ca"),
        )  # fmt: skip


async def load(
    database: Database,
    documents: DocumentStore,
    provider: OllamaEmbeddings,
    directory: Path,
    collection: UUID,
) -> dict[str, Any]:
    """Read, chunk, embed and store every paper, as the processing stage does, without the object store."""
    model = provider.model
    chunker = Chunker(
        model.tokenizer,
        ChunkingConfig(max_tokens=min(512, model.max_input_tokens), target_tokens=400, overlap_ratio=0.15),
    )
    embedder = Embedder(provider, EmbeddingLimits(max_items=16, max_tokens=8192))
    stats: dict[str, Any] = {"papers": 0, "chunks": 0, "seconds": 0.0, "titles": {}}
    started = time.monotonic()
    for path in sorted(directory.glob("*.xml")):
        document = JatsExtractor().extract(path.read_bytes(), "application/xml")
        if document.quality.quarantine:
            continue
        title = next((b.text for b in document.blocks if b.kind is BlockKind.TITLE), path.stem)
        chunked = chunker.chunk(document)
        embedded = await embedder.embed_chunks(chunked.chunks)
        if embedded.skipped or not chunked.chunks:
            continue
        vectors = {e.item_id: e.vector for e in embedded.embedded}
        registered = await documents.register_version(
            NewVersion(collection, "pmc", path.stem, document.source_sha256, "pending", "pending", datetime.now(UTC), title=title)
        )  # fmt: skip
        processed = [
            ProcessedChunk(
                c.ordinal, c.text, " > ".join(c.section_path),
                min((s.page for s in c.spans if s.page), default=None), max((s.page for s in c.spans if s.page), default=None),
                tuple(vectors[c.chunk_id]), c.flags,
            )
            for c in chunked.chunks
        ]  # fmt: skip
        ready, _ = await documents.save_processed(
            registered.version_id,
            processed,
            model=model.identity,
            parser_version="jats",
            chunker_version=chunker.version,
        )
        await documents.activate(registered.document_id, ready)
        async with database.transaction() as connection:
            await connection.execute(
                "INSERT INTO document_rights (source, external_id, revision, status, policy_version, fingerprint, verified_at, decision) "
                "VALUES ('pmc', $1, '', 'known', 'eval', 'eval', now(), $2::jsonb)",
                path.stem, permissions(),
            )  # fmt: skip
        stats["papers"] += 1
        stats["chunks"] += len(chunked.chunks)
        stats["titles"][path.stem] = title
    stats["seconds"] = round(time.monotonic() - started, 1)
    return stats


def normalise(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def metrics(ranked_relevance: list[list[bool]], ranked_documents: list[list[bool]]) -> dict[str, float]:
    def recall(k: int) -> float:
        return sum(any(r[:k]) for r in ranked_relevance) / len(ranked_relevance)

    def mrr() -> float:
        return sum(
            next((1 / (i + 1) for i, hit in enumerate(r) if hit), 0.0) for r in ranked_relevance
        ) / len(ranked_relevance)

    def ndcg(k: int = 10) -> float:
        total = 0.0
        for r in ranked_relevance:
            gain = sum(1 / math.log2(i + 2) for i, hit in enumerate(r[:k]) if hit)
            ideal = sum(1 / math.log2(i + 2) for i in range(min(sum(r[:k]) or 1, k)))
            total += gain / ideal if gain else 0.0
        return total / len(ranked_relevance)

    return {
        "recall@1": round(recall(1), 3), "recall@3": round(recall(3), 3), "recall@5": round(recall(5), 3),
        "recall@10": round(recall(10), 3), "mrr": round(mrr(), 3), "ndcg@10": round(ndcg(), 3),
        "doc_hit@1": round(sum(any(d[:1]) for d in ranked_documents) / len(ranked_documents), 3),
        "doc_hit@5": round(sum(any(d[:5]) for d in ranked_documents) / len(ranked_documents), 3),
    }  # fmt: skip


async def evaluate(
    retriever: Retriever,
    scope: AccessScope,
    questions: list[dict[str, Any]],
    mode: SearchMode,
    top_k: int,
    rerank: bool | str,
) -> dict[str, Any]:
    by_kind: dict[str, list[tuple[list[bool], list[bool]]]] = defaultdict(list)
    latencies: list[float] = []
    missed: list[str] = []
    details: list[dict[str, Any]] = []
    per_question: list[dict[str, Any]] = []
    for item in questions:
        started = time.monotonic()
        result = await retriever.retrieve(scope, item["question"], top_k=top_k, mode=mode, rerank=rerank)
        latencies.append(time.monotonic() - started)
        evidence = normalise(item["evidence"])
        relevant = [evidence in normalise(h.passage.text) for h in result.hits]
        right_document = [h.passage.external_id == item["document"] for h in result.hits]
        by_kind[item.get("kind", "other")].append((relevant, right_document))
        by_kind["ALL"].append((relevant, right_document))
        per_question.append(
            {
                "id": item["id"],
                "kind": item.get("kind", "other"),
                "gold_rank": next((i + 1 for i, r in enumerate(relevant) if r), None),
                "papers": [h.passage.external_id for h in result.hits],
                "scores": [round(float(h.score), 4) for h in result.hits],
            }
        )
        if not any(relevant):
            missed.append(item["id"])
            details.append(
                {
                    "id": item["id"],
                    "question": item["question"],
                    "top": [
                        (
                            h.passage.external_id,
                            h.passage.section_path[-1:] and h.passage.section_path[-1],
                            h.passage.text[:160],
                        )
                        for h in result.hits[:3]
                    ],
                }
            )
    report = {
        kind: metrics([r for r, _ in rows], [d for _, d in rows]) | {"questions": len(rows)}
        for kind, rows in by_kind.items()
    }
    ordered = sorted(latencies)
    return {
        "mode": mode.value + ("+rerank" if rerank else ""), "results": report,
        "latency_seconds": {"median": round(statistics.median(latencies), 3), "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 3)},
        "not_found_in_top_k": missed,
        "misses": details,
        "per_question": per_question,
    }  # fmt: skip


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
    chat_client: OllamaChat | None = None
    try:
        collection = await documents.ensure_collection("evaluation")
        corpus = await load(database, documents, provider, Path(arguments.dataset), collection)
        await writer.ensure()
        started = time.monotonic()
        report = await IndexSync(
            PostgresIndexSource(database), writer, provider.model.identity
        ).sync_collection(collection)
        corpus["index_seconds"] = round(time.monotonic() - started, 1)
        corpus["indexed"] = report.added
        if arguments.dump_chunks:
            async with database.transaction() as connection:
                rows = await connection.fetch(
                    "SELECT d.external_id, v.title, c.ordinal, c.section, c.page_start, c.flags, c.content FROM chunks c "
                    "JOIN document_versions v ON v.id = c.version_id JOIN documents d ON d.id = v.document_id ORDER BY d.external_id, c.ordinal"
                )
            Path(arguments.dump_chunks).write_text(
                json.dumps([dict(r) for r in rows], indent=1, default=list)
            )
        questions = json.loads(Path(arguments.questions).read_text()) if arguments.questions else []
        rerankers: list[tuple[str, Any, dict[str, Any]]] = []
        if arguments.cross_encoder:  # one or several, separated by commas: one corpus load for all of them
            for name in arguments.cross_encoder.split(","):
                before = rss_mib()
                candidate = CrossEncoderReranker(name, cache_dir=str(CACHE))
                facts = {
                    "reranker": candidate.name,
                    "cold_start_seconds": candidate.load(),
                    "memory_mib_added_by_model": round(rss_mib() - before, 1),
                }
                rerankers.append((name, candidate, facts))
        elif arguments.rerank:
            chat_client = OllamaChat(OLLAMA)
            chat_reranker = OllamaReranker(chat_client, arguments.rerank_model)
            rerankers.append(
                (
                    arguments.rerank_model,
                    chat_reranker,
                    {"reranker": chat_reranker.name + ":" + arguments.rerank_model},
                )
            )
        scope = AccessScope(frozenset({collection}))

        def retriever_with(reranker: Any) -> Retriever:
            return Retriever(
                reader,
                PostgresPassageStore(database),
                _QueryEmbedder(provider),
                profiles={PRECISE: RerankProfile(reranker, arguments.rerank_pool, 900.0)} if reranker else {},
                candidates=50,
            )

        runs = []
        for mode in [SearchMode(m) for m in arguments.modes.split(",")]:
            if not questions:
                continue
            if not (rerankers and arguments.only_rerank):
                runs.append(
                    await evaluate(
                        retriever_with(None), scope, questions, mode, arguments.top_k, rerank=False
                    )
                )
            for name, reranker, facts in rerankers:
                run_ = await evaluate(
                    retriever_with(reranker), scope, questions, mode, arguments.top_k, rerank=PRECISE
                )
                runs.append({"reranker": name, **facts, **run_})
        return {
            "model": provider.model.identity,
            "corpus": {k: v for k, v in corpus.items() if k != "titles"},
            "rerank_pool": arguments.rerank_pool,
            "runs": runs,
        }
    finally:
        await writer.aclose()
        await reader.aclose()
        await provider.aclose()
        if chat_client:
            await chat_client.aclose()
        await database.close()


class _QueryEmbedder:
    def __init__(self, provider: OllamaEmbeddings) -> None:
        self._embedder = Embedder(provider, EmbeddingLimits(max_items=16, max_tokens=8192))
        self.model_identity = provider.model.identity

    async def embed_query(self, text: str) -> Any:
        return await self._embedder.embed_query(text)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dataset")
    parser.add_argument("questions", nargs="?")
    parser.add_argument("--modes", default="keyword,vector,hybrid")
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--rerank", action="store_true", help="also run each mode with the Ollama reranker")
    parser.add_argument("--rerank-model", default="qwen2.5:7b-instruct")
    parser.add_argument("--rerank-pool", type=int, default=20, help="how many fused hits the reranker reads")
    parser.add_argument(
        "--cross-encoder",
        help="rerank with this cross-encoder model (a fastembed name; several separated by commas) instead of the chat model",
    )
    parser.add_argument("--only-rerank", action="store_true", help="skip the runs without the reranker")
    parser.add_argument("--dump-chunks")
    arguments = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as directory:
        rig = Rig(Path(directory) / "secrets")
        try:
            rig.compose("up", "--detach", "--build", "--wait", "--wait-timeout=300", "postgres", "opensearch")
            result = asyncio.run(run(rig, arguments))
        finally:
            rig.compose("down", "--volumes", "--timeout=30")
    print("RETRIEVAL_EVAL", json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
