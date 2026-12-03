# 0002. PostgreSQL for records, job queue and run state

**Status:** Proposed

**Implementation:** Not started.

## Context

Jobs, documents and agent checkpoints must survive crashes and change together.

## Decision

PostgreSQL is the source of truth, including a leased job queue.

## Alternatives

| Option | Why not |
|---|---|
| Airflow as a required component | Several services and its own database for a short linear pipeline. It stays an optional integration |
| Redis with a task library | A second stateful service and no shared transaction with the records |
| Kafka | Far more than the expected volume needs |

## Consequences

One durable service. We own lease, retry and scheduling code, and queue throughput is limited.

**Revisit when:** Measured queue contention, or pipelines with complex dependencies.
