# Object Storage

!!! info "Status: partly implemented"
    Storage, the consistency service and reconciliation are implemented and tested against one SeaweedFS node. Nothing ingests documents yet, so no application process stores a document. See [known gaps](#known-gaps).

## Components

```mermaid
flowchart LR
    service[DocumentVault] --> contract[ObjectStore contract]
    service --> registry[DocumentStore]
    contract --> adapter[S3 adapter]
    adapter -->|private network| weed[(SeaweedFS)]
    registry --> database[(PostgreSQL)]
    reconcile[reconcile command] --> service
```

| Part | Code | Responsibility |
|---|---|---|
| Contract | `engine/core/storage.py` | Names, operations; no S3 terms |
| Consistency | `engine/services/vault.py` | Order of writes, locking, reconciliation |
| Adapter | `adapters/s3_store.py` | S3 calls, streaming, error mapping |
| Locks and references | `adapters/postgres/documents.py` | Advisory lock per collection |
| Wiring and telemetry | `apps/storage.py` | Settings, spans, metrics |
| Backup | `apps/backup.py`, `scripts/backup.py` | Export, restore and verify |

## Contract

| Operation | Behaviour |
|---|---|
| `put(collection, stream)` | Stores all or nothing. Safe to repeat |
| `get(ref)` | Streams. Raises `IntegrityError` **at the end** if content does not match its name, so act on data only after the stream finishes |
| `stat(ref)` | Size and time, or nothing |
| `delete(ref)` | A missing object is not an error |
| `list(collection)` | Objects of one collection |
| `discard_partial_uploads(collection, before)` | Frees parts left by uploads that never finished |

An object's key is `<collection id>/<SHA-256 of content>`. No caller chooses a name. A name never changes meaning, repeats are harmless, and a new document version is a new object.

Errors are engine errors: not found, permission denied, payload too large, integrity, dependency unavailable (retry) and dependency failed (do not retry). Their messages carry no address or credential.

## Upload

```mermaid
sequenceDiagram
    participant C as Caller
    participant V as DocumentVault
    participant D as PostgreSQL
    participant S as Object store
    C->>V: save(collection, stream)
    V->>D: shared collection lock
    V->>S: put (spool, hash, upload)
    S-->>V: reference
    V->>D: register version
    V->>D: release lock
```

The adapter spools the stream to a temporary file (1 MiB in memory, the rest on disk) to learn its digest, then uploads in 8 MiB parts. The process needs temporary space for the largest object; the default limit is 100 MiB.

## Download

```mermaid
sequenceDiagram
    participant C as Caller
    participant A as S3 adapter
    participant S as Object store
    C->>A: get(ref)
    A->>S: get object
    loop 1 MiB pieces
        S-->>A: bytes
        A-->>C: bytes, hashed
    end
    A-->>C: IntegrityError if the digest differs
```

## Consistency with PostgreSQL

The two cannot share a transaction. Content is written first and recorded second.

| Failure | Result | Repair |
|---|---|---|
| Upload fails or is cancelled | Nothing stored, nothing recorded | Retry |
| Process killed mid-upload | Unfinished parts only | Reconciliation discards them |
| Database connection holding a lock lost | The sweep stops before its next deletion | Run again |
| Stored, then recording fails | An unused object | Reconciliation removes it |
| Database unavailable | Nothing is stored without a lock | Retry |
| Content lost after recording | A record without content | Reconciliation reports it; restore or store again |
| Content damaged | Read raises `IntegrityError` | Store the original again |
| Same work run twice | One object, one version | None |

## Reconciliation

Per collection, under an exclusive lock, so no save is between its two steps:

1. Discard unfinished uploads older than the grace period (24 hours).
2. Remove objects uploaded before the grace period that no live document, and no document deleted within it, refers to.
3. Report recorded keys of live documents that have no object.

Before each deletion it confirms the lock is still held and reads the object's time again, so a lost database connection or a repeated upload stops the removal. This narrows the window between check and delete to one call; it cannot close it.

The exclusive lock never waits: a collection in use is skipped and checked next time. One failing collection does not stop the others. Saves hold their lock on one of five database connections kept for locks, so at most five run at once in a process; others wait up to the connect timeout and then fail as retryable.

### Scheduling contract

Nothing schedules it yet. A scheduler runs one bounded pass, which is safe to repeat and to run concurrently:

```bash
docker compose --profile app run --rm worker python -m rag_engine.apps.reconcile --secrets-dir /run/secrets
```

| Exit status | Meaning | Action |
|---|---|---|
| 0 | Every collection checked, or busy | None |
| 1 | The pass or a collection failed | Retry with backoff |
| 2 | Recorded content is missing | Do not retry; follow the [runbook](../production/runbooks.md#stored-object-missing) |

Each pass records its totals in PostgreSQL. The worker publishes the latest as `rag.storage.reconcile.last` and its age as `rag.storage.reconcile.age`, so the missing-content alert holds until a later pass finds nothing missing. The run table is not pruned yet.

## Limits, retries and cancellation

Three attempts per call with the standard backoff of the AWS library; connect and read timeouts from `RAG_LIMITS__CONNECT_TIMEOUT_SECONDS`; four calls at once per process. A running call cannot be interrupted: cancellation waits for it to end within its timeouts.

## Deployment

The Compose `app` profile runs one SeaweedFS node: master, volume, filer and S3 gateway in one container, on an internal network, with no published port. `scripts/local_secrets.py` creates the keys. At each start the store builds its credential file from them in memory. The migration command creates the bucket with the administrator key. The worker uses a key limited to reading, writing and listing that bucket.

A distributed deployment would run those parts separately with replication and TLS. It is **not built or tested**. AWS S3 and other S3 services are **untested**; Azure Blob Storage would need a new adapter.

## Security

- Non-root user, read-only filesystem, no capabilities, no set-user-ID files, memory and process limits.
- Embedded IAM, token issuing for the S3 gateway, Iceberg and Lance servers, and usage telemetry are off. No admin web server runs.
- Only ports 8333 (S3) and 18333 (S3 gRPC, guarded by a signing key) listen beyond the container.
- Tests confirm refusal of anonymous requests, wrong keys, other buckets, bucket administration, token issuing and creating table buckets.

The engine's key may read the bucket policy (none exists), list its own bucket, and list table buckets (none exist, none can be created).

**Collections are separated by the application, not by the store.** One key reads every collection. Anyone holding it can read all documents. Options are in [decision record 0011](../adr/0011-collection-isolation-in-storage.md), not yet decided.

## Encryption

| What | How | Verified |
|---|---|---|
| In transit, engine to store | TLS on the only S3 port; clients check the certificate against a configured authority. Plain HTTP is refused | Wrong authority, system authorities and HTTP are all refused |
| At rest, object content | SeaweedFS SSE-S3: a key per object, wrapped by a master key that is not on the data volume. The engine asks for it on every upload, checks the answer, and sets it as the bucket default | No plaintext found on the volume, including for a client that did not ask; a wrong master key cannot read |
| At rest, names, sizes and times | **Not encrypted** | |
| PostgreSQL, backups, temporary spool files | **Not encrypted by the engine** | |
| Between SeaweedFS parts | Inside one container, on loopback | |
| The store's gRPC port 18333 | **No TLS**; requests need the signing key | |

### Local and production

| | Local stack | Production |
|---|---|---|
| Certificate | Issued by `scripts/local_secrets.py` from an authority whose key is discarded; 365 days | Your certificate authority or secret manager |
| Master key | Generated file in `.secrets/` on the same machine as the data | A secret manager or KMS, stored apart from the volume and its backups |
| Setting | `RAG_S3_CA_FILE` points at the local authority | `RAG_ENVIRONMENT=production` refuses an `http` endpoint |

The local master key protects a copied volume, not a stolen machine. Production deployment itself is not built or tested.

### Keys and rotation

| Secret | Rotate by | Effect |
|---|---|---|
| `rag_s3_secret_key`, `rag_s3_admin_secret_key` | Replace the file, restart the store, restart its clients | Clients fail between the two restarts. Tested |
| Certificate | Remove the three `objectstore_ca`, `objectstore_tls_*` files, run `make local-secrets`, restart the store and clients | Same |
| `objectstore_encryption_key` | **Not supported.** Objects are readable only with the key that wrote them | Rotation means storing every object again |
| `objectstore_signing_key` | Replace and restart the store | Not tested |

**Keep a copy of the master key apart from the data. Losing it loses every document.**

Objects written before encryption was enabled stay unencrypted until stored again.

## Security advisories

Reviewed for SeaweedFS 4.56 on 3 December 2026. Of 57 published advisories, none records an affected range that includes 4.56. Nine have ranges or fix fields that leave doubt, and are assessed here, with one closely related record. Re-review by **15 January 2027** and on every upgrade.

| Advisory | Recorded range | Assessment |
|---|---|---|
| GHSA-xxc3-72qf-3g5r, bucket policy overrides deny | 4.46 | Outside range. The engine's key cannot set a policy (tested) |
| GHSA-349h-hpcp-79p3, admin UI reveals keys | 4.45 | Outside range. No admin UI runs |
| GHSA-3j72-rgq3-c2j7, request forgery through volume gRPC | 4.24 to 4.42 | Outside range. The volume port listens only inside the container |
| GHSA-m3m8-mrgq-hf9h, admin server without authentication | all before latest | Not applicable: the admin server is not started, and no such port listens (tested) |
| GHSA-rrpr-xm76-ww37, quota permission changes policy | 4.47 | Outside range. No quota permission is granted; policy change is refused (tested). The exact request was not reproduced |
| GHSA-25hp-4mw7-9c75, table APIs without authentication | 4.34 and later, no fix recorded | Anonymous table requests refused (tested). Iceberg and Lance servers are off. The reported header trick was not reproduced: **residual risk** |
| GHSA-p983-2j86-34vj, session secrets can be derived | 4.06 and later, no fix recorded | Token requests answered 405 (tested), so no session exists to attack |
| GHSA-f27v-hgj3-g9xg, table bucket existence disclosed | 4.34 and later, no fix recorded | No table bucket exists and none can be created (tested) |
| GHSA-whp2-qr7v-7cf3, bucket deletion ignores object lock | 4.45 and later | Object lock is unused. The engine's key cannot delete the bucket (tested) |
| GHSA-g96f-g546-47xf, S3 gRPC admin without authentication | up to 4.47 | Outside range. A signing key is also set. The gRPC port was not attacked |

A private network limits who can reach these paths. It does not fix any of them.

## Image

Upstream 4.56 is 1.07 GB, runs as root and had three HIGH findings with fixes. The derived image is about 340 MB (the binary is about 220 MB), runs as a normal user and, scanned on 3 December 2026 on ARM64 and AMD64, has no HIGH or CRITICAL finding and no secret. One finding of unknown severity remains, GO-2026-5932 in `golang.org/x/crypto`, built into the upstream binary. Review it with the advisories.

## Measurements

`make bench-storage`, one run on an Apple M4 laptop (10 cores, 16 GB), Docker with 10 CPUs and 7.7 GiB, on battery, 3 December 2026. 400 objects of 1 MiB and one of 200 MiB, 8 at a time. Targets were set before the first run. Your numbers will differ.

| Measure | Target | Measured |
|---|---|---|
| 1 MiB upload, p95 | at most 500 ms | 103 ms |
| 1 MiB download, p95 | at most 250 ms | 44 ms |
| Uploads per second | at least 20 | 52 |
| 200 MiB upload | at least 50 MiB/s | 147 MiB/s |
| 200 MiB download | at least 100 MiB/s | 255 MiB/s |
| Client Python memory, 200 MiB transfer | at most 80 MiB | 27 MiB |
| Server peak memory | at most 1024 MiB | 753 MiB |
| Restart until readable | at most 60 s | 19 s |
| Disk bytes per stored byte | at most 1.2 | 1.00 |

Downloads were 242 per second and peak server CPU 158% (1.6 cores). Client memory counts Python allocations, not the whole process. Server memory is close to its 1 GiB limit under this load. Not measured: long soak, many small files, deletion and space reclaim, or disk exhaustion.

## Versions and upgrades

The upstream image is pinned by digest in `deploy/objectstore/Dockerfile`. To upgrade: read the release notes and new advisories, change the digest, run `make image scan test-stack bench-storage`, and update this page. Back up the volume first; downgrade compatibility is not tested. Object keys carry no format version: content addressing keeps them stable across software versions.

## Tests

`make test-stack` runs the real-service tests in `tests/integration/test_storage.py`: round trips, concurrency, damage and repair, interrupted, cancelled and killed uploads, bounded memory, access refusal, hardening, store outage and restart, database outage and reconciliation.

Not tested: network loss in the middle of a download, a full disk, store data loss with restore, and more than one node.

## Known gaps

- Key rotation for encryption at rest; encryption of metadata, gRPC, PostgreSQL and backups.
- Per-collection access control in the store.
- Scheduled backup, backup encryption and retention. Manual [backup and restore](../production/runbooks.md#back-up-and-restore) is implemented and tested.
- Scheduled reconciliation.
- Uploads by an application process. Put, get and byte metrics are verified with a test script in the worker image, not by ingestion.
- Temporary space and memory sizing of the worker for large uploads.
- Distributed and cloud deployment.

## Observability

`make test-stack` verifies against the running stack: operation metrics including cancelled ones, retries, bytes, the latest reconciliation, the storage panels, both storage alerts firing and clearing, reconciliation traces with a correlation ID, secrets absent from logs and traces, and reconciliation working with the collector down. Not verified: alert delivery (none is configured) and dashboard rendering.

Troubleshooting: [storage operations failing](../production/runbooks.md#storage-operations-failing) and [stored object missing](../production/runbooks.md#stored-object-missing).
