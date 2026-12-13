# Data, Consistency and Recovery

!!! info "Status: partly implemented"
    The schema, migrations, document versioning and job queue below are implemented and tested against PostgreSQL. Nothing creates jobs or reads chunks yet. [Object storage](storage.md) and its reconciliation are implemented. The search index, conversations and backups are target design.

## Implemented

| Part | Code |
|---|---|
| Schema | `src/rag_engine/adapters/postgres/migrations/` |
| Documents and chunks | `src/rag_engine/adapters/postgres/documents.py` |
| Job queue | `src/rag_engine/adapters/postgres/jobs.py` |
| Migration command | `python -m rag_engine.apps.migrate` |

```mermaid
erDiagram
    collections ||--o{ documents : holds
    documents ||--o{ document_versions : has
    document_versions ||--o{ chunks : split_into
```

`jobs` stands alone. A document points to its latest and its active version.

| Operation | One transaction does | Protection |
|---|---|---|
| Register a version | Upsert document and version; mark it latest unless a later reading exists, or unless its source revision (`v2`) is lower than the latest one's | Unique keys; the document row is locked; `observed_at` order, and revision numbers compared as numbers when both can be |
| Save chunks | Replace chunks, mark the version ready | Version row lock; ready versions never change |
| Activate | Switch the active version | Refused if a newer version was registered |
| Claim a job | Take one runnable job with a lease | `FOR UPDATE SKIP LOCKED` |
| Finish a job | Write the result | The current lease token is required |

Each registration carries the time the source was read. A job keeps that time, so a late retry for old content cannot replace newer content.

Isolation is READ COMMITTED. Row locks and constraints give the guarantees above. A deadlock, serialisation failure, lost connection or exhausted server is reported as retryable. Waiting for one of the five pooled connections is bounded. Five more are reserved for [storage locks](storage.md#reconciliation). Migration `0002` adds the record of reconciliation passes.

Limit: a deleted document cannot be registered again.

Migrations run as one transaction under an advisory lock, so two runs cannot collide and a failed run changes nothing. Compose runs them before the API and worker start.

Test it: `make test-stack` for behaviour, `make bench-database` for load.

### Measured under load

One run on an Apple M4 laptop, PostgreSQL 18 in Docker with a disk volume. Targets were set before the first run. Your numbers will differ.

| Workload | Target (p95) | Measured p50 / p95 / p99 | Rate |
|---|---|---|---|
| 5,000 jobs, 4 pools, 32 workers: claim and finish | 100 ms, 200 per second | 18 / 27 / 40 ms | 1,679 per second |
| 2,000 documents of 50 chunks, 10 writers: register, save, activate | 250 ms | 21 / 28 / 34 ms | 461 per second |
| Read 20 chunks from 100,000, 10 readers | 50 ms | 5 / 8 / 10 ms | 2,054 per second |

No job was lost or claimed twice. Client connections stayed within four pools of five. PostgreSQL peaked at about 223 MiB and 4.7 CPU cores.

The first run missed the read target: p95 was 144 ms. Just after bulk loading, stale statistics made PostgreSQL probe `chunks` once per document. The query now starts from the requested chunk IDs.

Not measured: long soak runs, datasets larger than memory, or several API replicas.

## Target schema

```mermaid
erDiagram
    COLLECTION ||--o{ DOCUMENT : contains
    DOCUMENT ||--o{ DOCUMENT_VERSION : has
    DOCUMENT_VERSION ||--o{ CHUNK : split_into
    COLLECTION ||--o{ JOB : schedules
    CONVERSATION ||--o{ MESSAGE : has
    CONVERSATION ||--o{ RUN : starts
    RUN ||--o{ CHECKPOINT : records
    DOCUMENT {
        uuid id PK
        uuid collection_id FK
        text external_id
        uuid active_version_id FK
        timestamptz deleted_at
    }
    DOCUMENT_VERSION {
        uuid id PK
        text content_hash
        text status
        jsonb metadata
        text parser_version
    }
    CHUNK {
        text id PK
        int ordinal
        text content
        jsonb locator
    }
    JOB {
        uuid id PK
        text idempotency_key UK
        text state
        int attempts
        timestamptz lease_expires_at
    }
```

Schema changes use versioned migrations (Alembic), run as a separate step. The application never creates or alters tables at startup.

## Trust groups and audit

| Column or table | Meaning |
|---|---|
| `collections.trust_group` | Storage group of the collection; null means no storage access. Migration 0003 grants nothing to existing rows |
| `collections.previous_trust_group` | Set between a reassignment's switch and the removal of the old copy (migration 0004) |
| `storage_audit` | One row per group event (`group-create`, `group-rotate`, `group-revoke`), `assign`, `reassign` and `cleanup`, with group, previous group, actor and time. Not pruned |

See [Trust groups](storage.md#trust-groups).

## Job queue

Workers claim jobs with `SELECT ... FOR UPDATE SKIP LOCKED` and hold a lease they must renew. A job whose lease expires is claimed again. Each claim gets a new token, and a worker with an old token cannot commit, so a paused worker cannot overwrite newer work. After the attempt limit a job is marked `dead` and reported.

## Consistency

PostgreSQL and OpenSearch cannot share a transaction, so the design does not pretend they do.

- PostgreSQL decides what exists, which version is active and who may read it.
- The index is written first for a new version, then PostgreSQL activates it.
- Every search result is checked against PostgreSQL before use. Stale, deleted or forbidden chunks are dropped, which is why search over-fetches.
- A reconciliation job compares the two and repairs differences.

The read path therefore never returns removed content, although a very recent version may take a moment to become searchable.

## Lifecycle

| Event | Effect |
|---|---|
| New version | Indexed beside the old one, activated, old chunks removed |
| Delete | Hidden immediately in PostgreSQL, then purged from index and files |
| Conversation expiry | Messages, runs and checkpoints removed after the retention period |
| Failed ingestion | Previous active version stays |

## Backup and recovery

| Loss | Recovery |
|---|---|
| Search index | Rebuild from PostgreSQL and files |
| File store | Restore from backup; otherwise re-fetch what the source still has |
| PostgreSQL | Restore backup, then reconcile the index |

PostgreSQL and the file store are backed up; restores are rehearsed. Recovery time and data-loss objectives will be set from measured restores.
