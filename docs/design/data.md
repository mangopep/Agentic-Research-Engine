# Data, Consistency and Recovery

!!! info "Status: target design"
    Not implemented. The schema is a sketch; migrations will define it.

## Schema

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
