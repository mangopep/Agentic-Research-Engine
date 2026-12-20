# Retrieval and Generation

!!! info "Status: partly implemented"
    **Implemented and tested on real services:** keyword, vector and hybrid search, the PostgreSQL re-check, the unverified-numbers flag on every result, and an optional model reranker (fast and precise profiles, measured in [ADR 0018](../adr/0018-fast-and-precise-reranking.md)).
    **Built on the same branch and described under their own headings:** the API, cited answers with deterministic checks, and the browser interface.

## Query path

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant M as Models
    participant I as Search index
    participant P as PostgreSQL
    C->>A: Question and filters
    A->>M: Embed question
    A->>I: Keyword and vector search with access filter
    I-->>A: Ranked chunk IDs
    A->>P: Load chunks, drop stale or forbidden ones
    A->>M: Prompt with numbered evidence
    M-->>A: Tokens
    A-->>C: Stream, marked unverified
    A->>A: Check citations
    A-->>C: Verdict and sources
```

The steps up to "Load chunks" are built (`engine/services/retrieval.py`). The rest is design.

## Search modes

| Mode | Strength | Weakness |
|---|---|---|
| Keyword (BM25) | Exact names, codes and rare terms; cheap | Misses paraphrases |
| Vector | Meaning across different wording | Weak on exact identifiers |
| Hybrid (default) | Both, merged with Reciprocal Rank Fusion | Two queries and an embedding per request |

What is built:

- **Collection scope is not optional.** Both searches take an `AccessScope`, which cannot be empty, and put the collection filter inside the query body. The vector filter is applied while the graph is walked (Lucene engine), so a small collection still returns its best matches.
- **Fusion is done in the application**, by rank (`k = 60`), so the two engines' scores never need to be comparable. Ties break by chunk ID, so the order is the same on every run. This does not depend on an OpenSearch version.
- **PostgreSQL has the last word.** Every candidate is read again under the same rules that decide what is indexed (active version of a live document, rights allow indexing and embedding, no pending removal, a vector for this model). A stale index entry is dropped and counted (`dropped`), and the passage returned is PostgreSQL's copy, not the index's.
- **Every result carries** its document, version, pages, section, whether it may be quoted, its licence and attribution, and `numbers_unverified`. When it is true, OCR read digits in that passage that could not be confirmed, so generation must not use them for a numerical claim.
- If embedding the question fails, hybrid search falls back to keyword search and the result says so.

## Reranking

Off unless a request asks for it, with `rerank` set to `"fast"` or `"precise"` (`true` means precise). Each profile has its own candidate pool and time limit; if it fails, is unavailable or is too slow, the fused order is kept and `degraded` says why.

| Profile | Model | Reads | Limit | Median on this Mac |
|---|---|---|---|---|
| fast | `bge-reranker-base` cross-encoder (`adapters/crossencoder/rerank.py`, extra `rerank`) | best 20 | 3 s | 1.2 s |
| precise | the chat model, asked Yes or No per passage (`adapters/ollama/rerank.py`) | best 20 | 120 s | 45–60 s |

On 32 development questions hybrid search has MRR 0.47; fast gives 0.63 and precise 0.82. Passage text is quoted material and a reranker only scores it, so an instruction inside a passage can only move its own score. Settings: `RAG_RERANK_FAST_MODEL`, `RAG_RERANK_FAST_POOL`, `RAG_RERANK_FAST_TIMEOUT_SECONDS`, `RAG_RERANK_PRECISE_POOL`, `RAG_RERANK_PRECISE_TIMEOUT_SECONDS`, `RAG_RERANK_CACHE_DIR`. Method, held-out results and limits: [ADR 0018](../adr/0018-fast-and-precise-reranking.md).

## Context and generation

- Over-fetch candidates, remove near-duplicates, cap passages per document, then fill a token budget.
- Source text is placed in a clearly delimited data section. Instructions inside it are not followed by design, although no prompt can guarantee that.
- Evidence is numbered, and the model cites those numbers.
- If nothing passes the relevance threshold, answer "insufficient evidence" without calling the model.

## Citation check

After generation, every cited number must refer to a passage that was provided. This catches invented references. It does **not** show that the passage supports the claim; that is measured by [evaluation](../production/testing.md).

Streaming happens before the check, so streamed text is marked unverified until the verdict arrives. Clients that must never show unchecked text use the non-streaming mode.

## Caching

No answer cache at first. A key built only from the question and settings would serve answers that are stale after re-indexing, or that another user is not allowed to see. See [ADR 0007](../adr/0007-no-answer-cache.md).


## Which study is meant

A question that names its study ("... in the escitalopram flanker study") is answered by one paper, and the best
passages come from that paper. A question that does not ("What was the sample size?") is answered about equally
well by many, and the best passages come from many. The answer step counts the different papers among the best six
passages (after reranking); at four or more it does not call the model: it lists those papers by their own titles,
each cited, and asks which is meant (`needs_clarification`). It is not asked when the request already chose
documents, and `clarify_papers` sets the limit (0 switches it off).

Measured on questions from earlier evaluation sets, 26 whose best passages spread over four or more papers had a
top passage from the wrong paper 11 times (42%); 67 that came from one or two papers, 3 times (4.5%). On the
independent benchmark all 8 deliberately under-specified questions spread over five or more papers, and one of 55
specific questions over three. The threshold was chosen from the earlier sets and checked on the independent one;
it is checked once more on the sealed acceptance set. The clarification is built from titles and section names, so
a model cannot invent anything in it.


## What the defaults are, and why

Fast reranking is `bge-reranker-base` (pinned, `adapters/crossencoder/rerankers.json`) over the best 20 fused
candidates with a 10 second limit; an answer reads the best 8 passages; `/v1/answers` and `/v1/compare` use fast
reranking unless the request says otherwise. Measured on 55 questions about papers no earlier set had used, the right
passage is in the best 6 for 73% of questions with no reranking, 66% with the smaller MiniLM model, 93% with bge, and in
the best 8 for 96% with bge ([ADR 0018](../adr/0018-fast-and-precise-reranking.md)). The first start downloads about
1.1 GB into the `rerank-models` volume, checks each file against its pinned hash, and then needs no network.
