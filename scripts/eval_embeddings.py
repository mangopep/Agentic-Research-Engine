"""Chunk and embed real papers with a real Ollama model, and measure what comes out.

    uv run python scripts/eval_embeddings.py DATASET_DIR MODEL [--url http://127.0.0.1:11434]
        [--document-prefix "search_document: "] [--query-prefix "search_query: "] [--papers N]

DATASET_DIR holds NAME.pdf and NAME.xml pairs (see scripts/eval_pdf_extractors.py). Each PDF goes through the
PDF extractor, the chunker and the embedder, as ingestion would. The XML is used only to take a title and some
sentences to ask questions with.

Measured:

* chunks: how many, how long, whether any crosses a section, whether a number was lost, and how good the
  chunker's token estimate is against the model's own count;
* embedding: vectors correct (count, dimension, finite, unit length), time per call, chunks and tokens per
  second, peak memory of the Ollama processes;
* retrieval: a title finds its paper; a sentence taken from a paper finds that paper among all chunks of all
  papers. These are proxies for topical quality, not a judgement of answer quality.

Targets, fixed before the first run and checked in `verdict` (nothing is relaxed to pass):
 no chunk crosses a section; no number lost; no chunk refused by the model; every vector the right size;
 a title finds its paper among the best 5 papers in at least 85 percent of cases; so does a sentence from the
 paper, with its own chunk left out; the model's token count is never over the chunker's estimate by so much
 that a chunk exceeds the model's context.
"""

import argparse
import asyncio
import json
import math
import re
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from rag_engine.adapters.jats import JatsExtractor
from rag_engine.adapters.ollama import OllamaEmbeddings
from rag_engine.adapters.pdf import PdfExtractor
from rag_engine.engine.core.chunking import Chunk, ChunkingConfig
from rag_engine.engine.core.embedding import EmbeddingLimits, InputKind
from rag_engine.engine.core.extraction import BlockKind, numeric_tokens
from rag_engine.engine.services.chunker import Chunker
from rag_engine.engine.services.embedder import Embedder

RETRIEVAL_TARGET = 0.85
TOP_PAPERS = 5


class PeakMemory:
    """The largest total resident memory, in MiB, of all processes called ollama, sampled twice a second."""

    def __init__(self) -> None:
        self.peak = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            out = subprocess.run(
                ["/bin/ps", "-axo", "rss=,comm="], capture_output=True, text=True, check=False
            ).stdout
            total = sum(int(line.split()[0]) for line in out.splitlines() if "ollama" in line.lower())
            self.peak = max(self.peak, total / 1024)
            self._stop.wait(0.5)

    def __enter__(self) -> "PeakMemory":
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()


class Timed:
    """An embedding provider that records how long each call took and how many texts it held."""

    def __init__(self, provider: OllamaEmbeddings) -> None:
        self._provider = provider
        self.model = provider.model
        self.calls: list[tuple[float, int]] = []

    async def embed(self, texts: Sequence[str], kind: InputKind) -> list[list[float]]:
        started = time.perf_counter()
        try:
            return await self._provider.embed(texts, kind)
        finally:
            self.calls.append((time.perf_counter() - started, len(texts)))


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text) if len(s.split()) >= 12]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))  # the vectors are unit length


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(int(len(ordered) * share), len(ordered) - 1)]


def paper_rank(
    query: Sequence[float], index: Sequence[tuple[str, str, Sequence[float]]], paper: str, skip: str | None
) -> int:
    """Where `paper` stands among papers ordered by their best-matching chunk. `skip` is the chunk the
    question was taken from."""
    scored = sorted(
        ((cosine(query, vector), owner) for chunk_id, owner, vector in index if chunk_id != skip),
        reverse=True,
    )
    seen: list[str] = []
    for _, owner in scored:
        if owner not in seen:
            seen.append(owner)
    return seen.index(paper) + 1 if paper in seen else len(seen) + 1


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", type=Path)
    parser.add_argument("model")
    parser.add_argument("--url", default="http://127.0.0.1:11434")
    parser.add_argument("--document-prefix", default="")
    parser.add_argument("--query-prefix", default="")
    parser.add_argument("--papers", type=int, default=0)
    parser.add_argument("--batch", type=int, default=16)
    parser.add_argument(
        "--format", choices=["pdf", "jats"], default="pdf", help="read each paper's PDF or its XML"
    )
    arguments = parser.parse_args()

    provider = await OllamaEmbeddings.connect(
        arguments.url,
        arguments.model,
        document_prefix=arguments.document_prefix,
        query_prefix=arguments.query_prefix,
    )
    timed = Timed(provider)
    model = provider.model
    config = ChunkingConfig(
        max_tokens=min(512, model.max_input_tokens), target_tokens=400, overlap_ratio=0.15
    )
    chunker = Chunker(model.tokenizer, config)
    embedder = Embedder(timed, EmbeddingLimits(max_items=arguments.batch, max_tokens=8192))
    extractor = PdfExtractor(use_tesseract=False)

    pdfs = sorted(arguments.dataset.glob("*.pdf"))
    if arguments.papers:
        pdfs = pdfs[: arguments.papers]
    report: dict[str, object] = {
        "model": model.name,
        "revision": model.revision,
        "dimension": model.dimension,
        "context": model.max_input_tokens,
    }

    # --- extract and chunk ---------------------------------------------------------------------
    corpus: list[tuple[str, Chunk]] = []
    queries: dict[str, tuple[str, list[str]]] = {}
    quarantined: list[str] = []
    crossed = lost_numbers = skipped_blocks = 0
    mixed_tables = table_chunks = split_tables = equations = cut_equations = 0
    paragraph_chars = chunk_chars = 0
    started = time.perf_counter()
    for pdf in pdfs:
        if arguments.format == "jats":
            doc = JatsExtractor().extract(pdf.with_suffix(".xml").read_bytes(), "application/xml")
        else:
            doc = extractor.extract(pdf.read_bytes(), "application/pdf")
        if doc.quality.quarantine:
            quarantined.append(pdf.stem)
            continue
        chunked = chunker.chunk(doc)
        skipped_blocks += chunked.skipped_blocks
        corpus += [(pdf.stem, chunk) for chunk in chunked.chunks]
        for chunk in chunked.chunks:
            used = {span.locator for span in chunk.spans}
            paths = {
                b.section_path
                for b in doc.blocks
                if b.span.locator in used and b.kind is not BlockKind.HEADING
            }
            crossed += len(paths) > 1
        mixed_tables += sum(
            BlockKind.TABLE in c.kinds and len(c.kinds) > 1 for c in chunked.chunks
        )  # a table is never mixed with prose
        table_chunks += sum(BlockKind.TABLE in c.kinds for c in chunked.chunks)
        split_tables += sum("table-split" in c.flags for c in chunked.chunks)
        for block in doc.blocks:
            if block.kind is BlockKind.EQUATION:
                equations += 1
                cut_equations += not any(block.text in c.text for c in chunked.chunks)  # never cut
        kept = Counter[str]()
        for chunk in chunked.chunks:
            kept += numeric_tokens(chunk.text)
        wanted = Counter[str]()
        for block in doc.blocks:
            if block.kind in {BlockKind.PARAGRAPH, BlockKind.TABLE, BlockKind.LIST_ITEM}:
                wanted += numeric_tokens(block.text)
        lost_numbers += sum((wanted - kept).values())
        paragraph_chars += sum(len(b.text) for b in doc.blocks if b.kind is BlockKind.PARAGRAPH)
        chunk_chars += sum(len(c.text) for c in chunked.chunks)
        xml = JatsExtractor().extract(pdf.with_suffix(".xml").read_bytes(), "application/xml")
        title = next((b.text for b in xml.blocks if b.kind is BlockKind.TITLE), "")
        body = [b.text for b in xml.blocks if b.kind is BlockKind.PARAGRAPH and len(b.text.split()) >= 40]
        picks = [s[1] for s in (sentences(t) for t in body[1 :: max(len(body) // 4, 1)]) if len(s) > 1][:4]
        queries[pdf.stem] = (title, picks)
    chunks = [chunk for _, chunk in corpus]
    tokens = [chunk.token_count for chunk in chunks]
    report["papers"] = len(pdfs) - len(quarantined)
    report["quarantined"] = quarantined
    report["chunking"] = {
        "chunks": len(chunks),
        "seconds": round(time.perf_counter() - started, 1),
        "tokens_estimated": {
            "median": statistics.median(tokens),
            "p95": percentile([float(t) for t in tokens], 0.95),
            "max": max(tokens),
        },
        "tiny_chunks_under_40_tokens": sum(t < 40 for t in tokens),
        "oversize_flagged": sum("oversize" in c.flags for c in chunks),
        "overlap_flagged": sum("overlap" in c.flags for c in chunks),
        "crossed_a_section": crossed,
        "numbers_lost": lost_numbers,
        "text_kept_share": round(chunk_chars / max(paragraph_chars, 1), 3),
        "blocks_left_out_on_purpose": skipped_blocks,
        "table_chunks": table_chunks,
        "table_chunks_mixed_with_prose": mixed_tables,
        "tables_split_with_header_repeated": split_tables,
        "equations": equations,
        "equations_cut_or_missing": cut_equations,
    }

    # --- how good is the token estimate? -------------------------------------------------------
    sample = chunks[:: max(len(chunks) // 60, 1)]
    ratios: list[float] = []
    over_context = 0
    async with httpx.AsyncClient(base_url=arguments.url, timeout=120) as client:
        for chunk in sample:
            text = arguments.document_prefix + chunk.embed_text
            answer = await client.post("/api/embed", json={"model": arguments.model, "input": [text]})
            actual = answer.json().get("prompt_eval_count")
            if actual:
                ratios.append(actual / chunk.token_count)
                over_context += actual > model.max_input_tokens
    report["token_estimate"] = {
        "sampled": len(ratios),
        "model_over_estimate_median": round(statistics.median(ratios), 3),
        "p95": round(percentile(ratios, 0.95), 3),
        "max": round(max(ratios), 3),
        "chunks_over_the_models_context": over_context,
    }

    # --- embed everything ----------------------------------------------------------------------
    with PeakMemory() as memory:
        started = time.perf_counter()
        embedded = await embedder.embed_chunks(chunks)
        seconds = time.perf_counter() - started
    vectors = {e.item_id: e.vector for e in embedded.embedded}
    wrong = [
        e.item_id
        for e in embedded.embedded
        if len(e.vector) != model.dimension
        or not all(math.isfinite(x) for x in e.vector)
        or abs(math.sqrt(sum(x * x for x in e.vector)) - 1) > 1e-3
    ]
    durations = [d for d, _ in timed.calls]
    report["embedding"] = {
        "embedded": len(embedded.embedded),
        "skipped": [(s.item_id[:10], s.code) for s in embedded.skipped],
        "vectors_wrong": len(wrong),
        "seconds": round(seconds, 1),
        "chunks_per_second": round(len(embedded.embedded) / seconds, 1),
        "tokens_per_second": round(sum(tokens) / seconds),
        "calls": len(timed.calls),
        "call_seconds": {
            "median": round(statistics.median(durations), 3),
            "p95": round(percentile(durations, 0.95), 3),
            "max": round(max(durations), 3),
        },
        "peak_ollama_memory_mib": round(memory.peak),
    }

    # --- retrieval quality ---------------------------------------------------------------------
    index = [(c.chunk_id, paper, vectors[c.chunk_id]) for paper, c in corpus if c.chunk_id in vectors]
    text_of = {c.chunk_id: c.text for _, c in corpus}
    title_ranks: list[int] = []
    sentence_ranks: list[int] = []
    query_seconds: list[float] = []
    for paper, (title, picks) in queries.items():
        if title:
            began = time.perf_counter()
            query = (await embedder.embed_query(title)).vector
            query_seconds.append(time.perf_counter() - began)
            title_ranks.append(paper_rank(query, index, paper, None))
        for sentence in picks:
            query = (await embedder.embed_query(sentence)).vector
            own = next(
                (cid for cid, owner, _ in index if owner == paper and sentence[:40] in text_of[cid]), None
            )
            sentence_ranks.append(paper_rank(query, index, paper, own))
    report["retrieval"] = {
        "papers_in_index": len({owner for _, owner, _ in index}),
        "title_queries": len(title_ranks),
        "title_paper_in_top5": round(sum(r <= TOP_PAPERS for r in title_ranks) / max(len(title_ranks), 1), 3),
        "title_mrr": round(statistics.mean(1 / r for r in title_ranks), 3) if title_ranks else None,
        "sentence_queries": len(sentence_ranks),
        "sentence_same_paper_in_top5": round(
            sum(r <= TOP_PAPERS for r in sentence_ranks) / max(len(sentence_ranks), 1), 3
        ),
        "sentence_mrr": round(statistics.mean(1 / r for r in sentence_ranks), 3) if sentence_ranks else None,
        "query_seconds_median": round(statistics.median(query_seconds), 3) if query_seconds else None,
    }
    await provider.aclose()

    chunking: dict[str, float] = report["chunking"]  # type: ignore[assignment]
    retrieval: dict[str, float] = report["retrieval"]  # type: ignore[assignment]
    report["verdict"] = {
        "no_chunk_crosses_a_section": chunking["crossed_a_section"] == 0,
        "no_number_lost": chunking["numbers_lost"] == 0,
        "no_table_mixed_with_prose": chunking["table_chunks_mixed_with_prose"] == 0,
        "no_equation_cut": chunking["equations_cut_or_missing"] == 0,
        "none_refused": not embedded.skipped,
        "vectors_right": not wrong,
        "none_over_context": over_context == 0,
        "title_hit": retrieval["title_paper_in_top5"] >= RETRIEVAL_TARGET,
        "sentence_hit": retrieval["sentence_same_paper_in_top5"] >= RETRIEVAL_TARGET,
    }
    print("EMBED_EVAL " + json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
