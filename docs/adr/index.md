# Decision Records

**Accepted** decisions are in effect. **Proposed** decisions guide the target design and are confirmed when the part is built.

| Record | Decision | Status |
|---|---|---|
| [0001](0001-modular-monolith.md) | Modular monolith with API and worker processes | Accepted |
| [0002](0002-postgresql-source-of-truth.md) | PostgreSQL for records, job queue and run state | Proposed |
| [0003](0003-opensearch-derived-index.md) | OpenSearch as a derived search index | Proposed |
| [0004](0004-local-models-first.md) | Local models behind ports | Proposed |
| [0005](0005-agent-state-machine.md) | Engine-owned agent state machine | Proposed |
| [0006](0006-opentelemetry-first.md) | OpenTelemetry first, Langfuse optional | Proposed |
| [0007](0007-no-answer-cache.md) | No answer cache at first | Proposed |
| [0008](0008-documentation-tooling.md) | MkDocs Material for documentation | Accepted |
| [0009](0009-enforced-package-boundaries.md) | Enforced boundaries in one package | Accepted |

Add a record for a decision that is costly to reverse. Do not rewrite an accepted record; add one that supersedes it.
