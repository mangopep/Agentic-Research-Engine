# 0003. OpenSearch as a derived search index

**Status:** Proposed

## Context

Hybrid search needs keyword and vector retrieval with filtering.

## Decision

OpenSearch holds an index that can always be rebuilt. It is never authoritative.

## Alternatives

| Option | Why not |
|---|---|
| PostgreSQL with pgvector and full-text search | Strongest alternative: removes a heavy service and the consistency work. Its built-in ranking is not BM25, and tuning options are narrower |
| A dedicated vector database | Still needs a keyword engine, or accepts weaker keyword search |

## Consequences

Good hybrid retrieval, at the price of memory and keeping two stores in step.

**Revisit when:** Evaluation shows pgvector retrieval is good enough, or memory use excludes target machines.
