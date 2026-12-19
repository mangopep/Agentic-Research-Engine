# Retrieval and Generation

!!! info "Status: partly implemented"
    **Implemented and tested on real services:** keyword, vector and hybrid search, the PostgreSQL re-check, the unverified-numbers flag on every result, and an optional model reranker (measured, see below).
    **Not yet built:** the API, context building, generation and the citation check (milestones M12 and M13).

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

Off by default. The built reranker (`adapters/ollama/rerank.py`) asks a local chat model, passage by passage, whether the passage answers the question, and scores the passage by the probability of "Yes" read from the first token's log probabilities. Passage text is quoted material and the model can only answer Yes or No, so an instruction inside a passage can only move its own score. It costs one model call per candidate. If the model is unavailable, the fused order is kept. It is enabled for a domain only when the measurements below show a gain worth the time.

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
