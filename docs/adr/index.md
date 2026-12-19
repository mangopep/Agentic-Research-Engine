# Decision Records

**Accepted** is a decision in effect; **Proposed** guides the design and awaits confirmation. Neither means built: see the implementation column.

| Record | Decision | Status | Implementation |
|---|---|---|---|
| [0001](0001-modular-monolith.md) | Modular monolith with API and worker processes | Accepted | Package boundaries exist. The processes do not. |
| [0002](0002-postgresql-source-of-truth.md) | PostgreSQL for records, job queue and run state | Proposed | Not started. |
| [0003](0003-opensearch-derived-index.md) | OpenSearch as a derived search index | Proposed | Not started. |
| [0004](0004-local-models-first.md) | Local models behind ports | Proposed | Not started. |
| [0005](0005-agent-orchestration.md) | LangGraph behind an orchestration adapter | Proposed | Not started. |
| [0006](0006-opentelemetry-first.md) | OpenTelemetry first, Langfuse optional | Proposed | Not started. |
| [0007](0007-no-answer-cache.md) | No answer cache at first | Proposed | Nothing to implement until a cache is justified. |
| [0008](0008-documentation-tooling.md) | MkDocs Material for documentation | Accepted | Implemented. |
| [0009](0009-enforced-package-boundaries.md) | Enforced boundaries in one package | Accepted | Implemented. |
| [0010](0010-object-storage.md) | SeaweedFS for local object storage | Accepted | Single node. |
| [0011](0011-collection-isolation-in-storage.md) | A second barrier between collections in object storage | Accepted | Implemented for trust groups; not tenant isolation. |
| [0015](0015-reconciliation-without-pausing-saves.md) | Reconciliation deletes under per-object locks | Accepted | Implemented. Bounded benchmark met both limits; margin thin; original trial not repeated. |
| [0020](0020-answer-accuracy.md) | How answer accuracy is measured | Proposed | Method fixed; results being added. |
| [0019](0019-no-redis-cache-yet.md) | No Redis cache yet | Accepted | Measured: retrieval is about 1 % of an answer; hit rate of repeats is unknown, so nothing is cached. |
| [0018](0018-fast-and-precise-reranking.md) | Fast and precise reranking | Accepted | Two cross-encoders and the 7B reranker measured on 32 development and 16 held-out questions; fast meets the time target, not the accuracy of precise. |
| [0017](0017-nomic-embed-text-as-the-default-embedding-model.md) | nomic-embed-text as the default embedding model | Accepted | Measured on 36 real papers; retrieval on real questions not measured. |
| [0016](0016-pdf-extraction-with-pypdf-and-ocr-fallback.md) | PDF extraction with pypdf, and OCR for pages without text | Accepted for text, order, numbers, tables | Headings not accepted; no real scans tested; not wired into ingestion. |
| [0014](0014-pmc-as-the-first-full-text-source.md) | PubMed Central Open Access as the first full-text source | Accepted | Adapter and live run done; biomedical domain only. |
| [0013](0013-content-rights-policy.md) | A content rights policy decides what may be done with a document | Accepted | Policy, evidence, store and ingestion enforcement done. |
| [0012](0012-source-adapter-contracts.md) | Source adapters declare capabilities | Accepted | Local directory and arXiv. |

Add a record for a decision that is costly to reverse. Do not rewrite an accepted record; add one that supersedes it.
