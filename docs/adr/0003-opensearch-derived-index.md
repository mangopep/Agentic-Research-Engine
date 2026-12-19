# 0003. OpenSearch as a derived search index

**Status:** Accepted

**Implementation:** Indexing, syncing, rebuilding and access control are implemented and tested on OpenSearch 2.19.9 ([Search index](../design/search-index.md)). Queries are not built, and the pgvector comparison below is still planned.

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

## Planned comparison with pgvector

Not run yet. It needs working retrieval and an evaluation set.

- Same corpus, chunks, embeddings, queries and hardware for both, behind the `SearchIndex` port.
- Measure recall@k and nDCG (keyword, vector and hybrid, with and without access filters), p50 and p95 latency, concurrency, indexing time, memory and disk.
- Agree the acceptable quality and latency margins **before** running it.
- Publish configuration and results, whichever wins.

**Revisit when:** the comparison meets the agreed margins for pgvector, or memory use excludes target machines.
