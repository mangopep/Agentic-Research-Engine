# Retrieval and Generation

!!! info "Status: target design"
    Not implemented. Defaults must be confirmed by evaluation.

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

## Search modes

| Mode | Strength | Weakness |
|---|---|---|
| Keyword (BM25) | Exact names, codes and rare terms; cheap | Misses paraphrases |
| Vector | Meaning across different wording | Weak on exact identifiers |
| Hybrid (default) | Both, merged with Reciprocal Rank Fusion | Two queries and an embedding per request |

RRF merges by rank, so keyword and vector scores never need to be made comparable. It relies on OpenSearch 2.19 or later.

If embedding fails, the request falls back to keyword search and the response says so.

## Reranking

Off by default. A cross-encoder can improve ordering but adds latency and memory on modest hardware. It is enabled for a domain only when its evaluation shows a worthwhile gain.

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
