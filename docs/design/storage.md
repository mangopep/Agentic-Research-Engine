# Object Storage

!!! info "Status: partly implemented"
    Storage, the consistency service, reconciliation, backup and per-trust-group credentials are implemented and tested against one SeaweedFS node and PostgreSQL. Nothing ingests documents yet, so no application process stores a document. See [known gaps](#known-gaps).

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
| Wiring and telemetry | `apps/storage.py` | `GroupStores` (a store per group and role, from key files), spans, metrics |
| Trust groups | `apps/groups.py`, `scripts/trust_groups.py` | Assign and reassign collections; create, rotate and revoke keys |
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

An object's reference is `<collection id>/<SHA-256 of content>`. In the store its key starts with the collection's trust group: `<group>/<collection id>/<SHA-256>`. No caller chooses a name. A name never changes meaning, repeats are harmless, and a new document version is a new object.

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

Per collection. Slow work happens without any lock; deletion holds only the locks of the objects it deletes ([ADR 0015](../adr/0015-reconciliation-without-pausing-saves.md)):

1. Discard unfinished uploads older than the grace period (24 hours).
2. Find objects uploaded before the grace period that no live document, and no document deleted within it, refers to.
3. Delete those, in batches of 500, each batch under the collection lock **held shared** and the **lock of every object in it that is free**. A save holds its object's lock from the moment the content's name is known until its record exists, so an object whose lock cannot be taken is being saved and is left for the next pass. For the rest the records are read again with the locks held, and only objects still unused are deleted.
4. Report recorded keys of live documents that have no object.
5. If a reassignment left a group behind, finish that cleanup. This alone still needs the collection to itself (exclusive lock, with the request described below).

Deletion keeps no record of intent: each pass derives what to delete from the listing and the records, so a crash at any point leaves either the object (found again) or no object. A failed deletion raises and is never reported as done. Saves of other content never wait for a deletion, which is the point of the design; a save of the same content waits for one object's deletion, bounded by 30 s, and then fails as retryable.

**Status.** Implemented and covered by contract tests with every interruption point (a record that appears after the first read, an object whose lock is held, a failed delete, a lost lock, large collections in batches). The real-service race test failed its first run in CI on this design (it expected the old behaviour, and its timing never let a reconciliation delete before a save arrived); the tests were corrected to the contract below and then passed on real services, three runs of the race test in a row (480 acknowledged saves each, every object present and its digest intact; 85 to 91 old orphans deleted and 21 skipped because a save held them; nothing missing). The starvation trial and the latency result of the final design (paced listing) are in [Result with paced listing](#result-with-paced-listing). The table below is the evidence for the superseded design.

### First design (superseded): the exclusive lock while deleting

Under an exclusive lock, so that no save is between its two steps, with a read of the object's time before each deletion. That narrowed the window between check and delete to one call but could not close it, and it held saves back.

#### A collection that is written all the time

Without help, a collection that is always being saved to is never free when reconciliation tries, so it is skipped every time. Measured on real services with five writers (the number of lock connections): the plain attempt found the collection busy **20 times out of 20**.

Reconciliation therefore does its slow work without any lock (listing, freeing old unfinished uploads, finding recorded objects that are gone), and takes the collection to itself only to delete objects that are **old and unreferenced** in that snapshot. If there are none, it takes no lock at all. When there are, it asks for the collection: an advisory lock request that makes new saves pause for at most `max_pause_seconds` (5 s) while the ones in flight finish. A request that is never released cannot stop saves for longer than that, and it disappears if the reconciliation dies, because it is a lock held by its connection. The exclusive lock is then tried within `wait` (30 s in the reconcile command), maintenance locks have their own connections so they never queue behind saves, and the deletion is one batch call. A reconciliation that does not get the collection in time is skipped and counted as before.

Trial (`tests/integration/test_reconcile_priority.py`, criteria fixed before the first run): 20 trials, 5 continuous writers, 30 unreferenced old objects added before each.

| Criterion | Target | Result |
|---|---|---|
| Control without the request | shows starvation | 20 of 20 starved |
| Reconciled within 3 attempts of 5 s | every trial | **met**: every trial on the first attempt |
| p95 save latency for saves during a request | at most 2 times the steady p95 | **not met**: 118 ms against a steady 24.5 ms (5 times) |
| Acknowledged saves intact, nothing recorded missing | yes | met |

The first design had a p95 of 334 ms. Moving listing outside the lock, giving maintenance its own connections, waiting for the request lock instead of trying it once and deleting in one call brought it to 118 ms, and the remaining pause is the drain of in-flight saves plus the lock round trips and the batch delete. The latency target is **not met and the threshold is not changed**. Closing the gap needed a different design, which is ADR 0015 (per-object locks instead of recorded deletion intents; both were evaluated there).

The exclusive lock never waits: a collection in use is skipped and checked next time. One failing collection does not stop the others. Saves hold their lock on one of five database connections kept for locks, so at most five run at once in a process; others wait up to the connect timeout and then fail as retryable.

### Result with paced listing

Listing is what slows saves, not locking, so reconciliation now pauses between pages of 1,000 objects (250 ms by default) and reads the recorded keys a page at a time. Measured with `tests/integration/test_reconcile_diagnostic.py` (30,000 objects first, then five writers saving as fast as they can, six reconciliation passes of 30 unreferenced objects each), on the same laptop, with limits fixed beforehand (p95 during a pass at most twice the steady p95 and at most 49 ms):

| Run | Steady p95 | During a pass | Ratio | Verdict |
|---|---|---|---|---|
| 11 December, run 1 (collection grew to 161,988) | 31.0 ms | 47.7 ms | 1.54 | both limits met |
| 11 December, runs 2, 3, 5 | 103.9 ms, 382 ms, 3,357 ms before | not usable | n/a | **invalid**: the laptop was overloaded (load average 55, 6.7 GB swap), so absolute latency means nothing |
| 12 December, run 6, quiet host (collection grew to 278,841) | 21.7 ms | 40.1 ms | 1.85 | both limits met |

In run 6 no pass was starved, nothing was missing, nothing was left unreferenced, and the clocks stayed in step. **The limits were not changed.** What this does not show: the margin to the 2x limit is thin; each pass takes longer as the collection grows (68 s for the first pass, 449 s for the sixth); the original unbounded trial, which measured 67.5 ms against 24.5 ms (2.8x) with pacing and was stopped by a clock fault, was not repeated; and one node and one laptop were used. Resource sampling was off in these runs.

### Scheduling contract

Nothing schedules it yet. A scheduler runs one bounded pass, which is safe to repeat and to run concurrently:

```bash
docker compose --profile app run --rm reconcile
```

The `reconcile` service is given the `maint` keys only. A collection with no trust group and no recorded content is skipped; one with recorded content but no group counts as failed.

| Exit status | Meaning | Action |
|---|---|---|
| 0 | Every collection checked, or busy | None |
| 1 | The pass or a collection failed | Retry with backoff |
| 2 | Recorded content is missing | Do not retry; follow the [runbook](../production/runbooks.md#stored-object-missing) |

Each pass records its totals in PostgreSQL. The worker publishes the latest as `rag.storage.reconcile.last` and its age as `rag.storage.reconcile.age`, so the missing-content alert holds until a later pass finds nothing missing. The run table is not pruned yet.

## Limits, retries and cancellation

Three attempts per call with the standard backoff of the AWS library; connect and read timeouts from `RAG_LIMITS__CONNECT_TIMEOUT_SECONDS`; four calls at once per process. A running call cannot be interrupted: cancellation waits for it to end within its timeouts.

## Deployment

The Compose `app` profile runs one SeaweedFS node: master, volume, filer and S3 gateway in one container, on an internal network, with no published port. `scripts/local_secrets.py` creates the keys. At each start the store builds its credential file from them in memory. The migration command creates the bucket with the administrator key. Each application process is given the key files of its own role for the trust groups (see [Trust groups](#trust-groups)); none has a bucket-wide key.

A distributed deployment would run those parts separately with replication and TLS. It is **not built or tested**. AWS S3 and other S3 services are **untested**; Azure Blob Storage would need a new adapter.

## Security

- Non-root user, read-only filesystem, no capabilities, no set-user-ID files, memory and process limits.
- Embedded IAM, token issuing for the S3 gateway, Iceberg and Lance servers, and usage telemetry are off. No admin web server runs.
- Only ports 8333 (S3) and 18333 (S3 gRPC, guarded by a signing key) listen beyond the container.
- Tests confirm refusal of anonymous requests, wrong keys, other buckets, bucket administration, token issuing and creating table buckets.

A trust group's key cannot read the bucket policy, list the bucket, list table buckets or create anything outside its prefix (tested).

**Collections are separated by trust group, not by tenant.** See [Trust groups](#trust-groups) and [decision record 0011](../adr/0011-collection-isolation-in-storage.md).

## Trust groups

A trust group is a set of collections that may see each other's documents. The store, not only the application, keeps groups apart.

```mermaid
flowchart LR
    row[(collections.trust_group)] --> resolve[GroupStores]
    keys[".secrets/groups/ROLE/GROUP"] --> resolve
    resolve -->|"GROUP-ROLE key, prefix GROUP/"| store[(SeaweedFS)]
```

| Role | Held by | May |
|---|---|---|
| `rw` | worker (the application) | read, list, write, delete inside its group |
| `maint` | `reconcile`, `groups` | the same, in a process that cannot ingest |
| `ro` | `backup` (export, verify) | read and list one group |

Rules, all tested against a real store:

- No group means no access. There is no default, no shared key and no fallback. A missing key raises `storage-not-configured`, not retried.
- The group comes from the collection's row, inside the collection lock, so a reassignment cannot change it mid-save.
- A group's keys cannot read, list, write, delete, batch-delete, start a multipart upload or copy into or out of another group.
- `require_storage` checks the assignment and key before work that will store content is accepted.

### Operator commands

```bash
python3 scripts/trust_groups.py add research --actor alice        # creates the three keys
docker compose --profile app restart objectstore                  # the store reads keys at start
docker compose --profile app run --rm groups assign COLLECTION research --actor alice
docker compose --profile app run --rm groups reassign COLLECTION other --actor alice
docker compose --profile app run --rm groups show COLLECTION
python3 scripts/trust_groups.py rotate research --actor alice [--role rw]
python3 scripts/trust_groups.py revoke research --actor alice
```

`assign` refuses a group whose key does not work. `reassign` and key changes are recorded in `storage_audit` (action, group, previous group, who, when). Key commands are refused if the database cannot record them. Exit status of `groups`: 0 done, 1 refused or failed, 3 collection in use.

### Reassignment

Under the collection's exclusive lock: copy every object to the new group (each verified by its digest), confirm every recorded object is present there, switch the record, then delete the old copy. A failure before the switch removes the copies and changes nothing. A failure after it leaves the old group in `collections.previous_trust_group`; the next reconciliation, or the same command, finishes the removal and clears it. The old copy is never deleted unless the new group holds the object.

### Limits

- Inside a group there is no isolation, and the object store's operator and anyone with the administrator's key can read everything.
- Compromise of the application process or the database defeats the barrier: they decide which key is used.
- The store reads identities at start. After `add`, `rotate` or `revoke`, restart it; until then old keys still work and new ones do not.
- A copy abandoned by a failed reassignment whose clean-up also failed stays in the target group until the reassignment is repeated.
- Not tested: more than a few groups, thousands of keys, distributed SeaweedFS.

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
| Group keys (`groups/<role>/<group>`) | `scripts/trust_groups.py rotate`, then restart the store | Applications read the file on each request; between the file change and the store restart they fail. Tested |
| `rag_s3_admin_secret_key` | Replace the file, restart the store | Only bucket creation is affected |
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

## Capacity

The store's capacity is `VOLUME_MAX` volumes of `VOLUME_SIZE_MB` each (defaults 20 and 1,024 MB, so 20 GiB). It adds volumes seven at a time, up to the limit. When no volume has room and none can be added, it refuses writes with a generic internal error (HTTP 500, "please try again"), exactly as for a transient fault.

**Evidence.** In two six-phase memory runs (10 December 2026) the store refused 6,242 and 6,851 writes in phases 5 and 6. In the second run, which recorded the store's state at the first refusal, the first refusal came after exactly 16,385 MiB had been written. The store's log said it could not find a writable volume, and the host disk was 19 percent used. The cause was the volume limit, not memory and not disk.

**Behaviour.**

| Situation | What happens |
|---|---|
| Room in existing volumes or the limit not reached | Writes succeed |
| Volume count at the limit, volumes still have room | Writes succeed; `StorageCapacityHigh` and `StorageVolumeLimitReached` alerts are the warning |
| No room left | A write fails; the adapter reads the store's metrics, sees the volume count at its limit, and raises `StorageCapacityError` (HTTP 507, `retryable: false`) |
| A write fails while the volume count is below the limit, or the metrics cannot be read | `DependencyUnavailableError` (HTTP 503, retryable), as before |

A refused save writes no record, so PostgreSQL never refers to content that was not stored. Everything acknowledged before the refusal stays readable, and reconciliation finds nothing missing.

The metrics address (`RAG_S3_CAPACITY_URL`, port 9327) is on the private storage network only and is never published. It carries volume counts, not object names. The adapter asks it only after a write has failed, because being at the volume limit does not by itself mean writes fail. The health check reads it for the `rag.storage.capacity` gauges (`volumes_used`, `volumes_limit`, `ratio`).

**What is not measured.** The store reports volumes, not bytes. The ratio is therefore a coarse early warning: volumes are added in batches, so a 20-volume store reads 35 percent, 70 percent, then 100 percent. In a measured run over a 40 MiB limit, the limit was reached at about 30 MiB and the first refusal came at 41 MiB. Byte-level accounting (stored bytes per collection against a configured quota) is not implemented. Whether deleting content returns room without adding volumes has not been tested.

**Acceptance** (`tests/integration/test_capacity.py`, real store and PostgreSQL, 20 volumes of 2 MB, run in order):

| Test | Shows |
|---|---|
| Sustained operation within capacity | 12 MiB written four at a time is readable and recorded |
| Approaching the maximum | Every save succeeds up to and after the volume limit; the early warning level and the limit are both seen in the metrics and in the health check's reading |
| Rejection at capacity | The first refusal is `StorageCapacityError`; further attempts are refused the same way, quickly |
| Retry classification | Full: not retryable, 507. Refused with room, or metrics unreadable: retryable, 503 |
| Alerts | The real alert rules fire at 70 percent, at the limit and when writes are refused (`promtool test rules`) |
| Consistency while full | No record for a refused save; all acknowledged content readable; reconciliation reports nothing missing; no partial object listed |
| Recovery | After the limit is raised and the store recreated, writes resume, earlier content is intact, and the records still match |

The memory profile's workload (about 17 GiB) is larger than the default 20 GiB less its overhead, which is why a profile at the default limit fails its no-refusal check. Its limit is raised for the run; the workload is not reduced.

## Byte quotas

Capacity above is about the store's volumes. A quota is about one collection: an operator can limit how many bytes a collection stores, so one collection cannot use all the room.

**Status.** Implemented and unit-tested. The real-service test (`tests/integration/test_quota.py`) is written and runs in the stack suite; its result is recorded in [requirements](../reference/requirements.md) once it has run.

| Part | What it does |
|---|---|
| Setting | `docker compose --profile app run --rm quota set COLLECTION 50GiB --actor NAME`; `none` removes the limit; `show` prints use and limit. Each change is written to the storage audit |
| Counting | Each distinct stored object counts once, for live documents. A deleted document stops counting at once. A version saved before quotas existed has size 0 until reconciliation reads its real size from the store |
| Before writing | If use has already reached the quota, the save is refused and nothing is written |
| At recording | If the content would not fit, the record is refused inside the transaction that would have written it, after taking the collection's row lock, so two saves cannot both pass the check and together go over. The object that was just written is removed |
| Error | `StorageQuotaError`, HTTP 507, code `storage-quota`, **not** retried: waiting does not help |
| Lowering a quota | Removes nothing. It only refuses new content |
| Monitoring | Gauge `rag.storage.quota` (`collections`, `ratio_max`, `collections_over_90_percent`) and counter `rag.storage.quota.refused`; alerts `StorageQuotaHigh` and `StorageQuotaRefusing`; [runbook](../production/runbooks.md#storage-quota) |

Why the row lock: counting and recording must be one decision. A collection with no quota takes no lock and does no counting, so the cost is paid only where a quota is set.

Limits and trade-offs:

- The figure is the application's record, not the store's disk use. Objects written but never recorded (a crash between the two steps) are not counted until reconciliation removes them.
- A save with a quota counts the collection's versions each time, so it slows as the collection grows. It has not been measured; the saves in the benchmark above had no quota.
- Content of a deleted document is counted again only if the document is restored; during the grace period before reconciliation it occupies the store but not the quota.
- Quotas apply to saves through the vault. Nothing else writes to the store.

## Memory under sustained load

`make memory-storage` (`scripts/memory_trend_storage.py`) writes and reads at a steady rate for three phases of 6 minutes, each followed by 3 minutes idle, and reads the container's own counters, so memory the process holds (`anon`) is told apart from page cache (`file`). Load: 4 writers and 2 readers, objects from 10 KB to 9 MB, about 18,500 objects per run. One node, 1 GiB container limit, 8 December 2026.

| Run | Criteria | Own memory peak | Own memory after each idle | Total memory | Throughput | Result |
|---|---|---|---|---|---|---|
| 1: no heap limit | v1 (fixed before the run): total below 80 percent of the limit; own memory within 10 percent after each idle; no kill | 742 MiB | 602, 401, 591 MiB | pinned at 1,024 MiB | 18,492 objects, no refusal | **Failed** v1: total memory and the symmetric drift check |
| 2: `GOMEMLIMIT=640MiB` | v2: own memory below 80 percent; own memory not more than 10 percent above its first idle value; no kill; throughput within 10 percent of run 1; no refusal | 543 MiB | 373, 440, 496 MiB | pinned at 1,024 MiB | 18,980 objects (+2.6 percent), no refusal, 46 CPU seconds per 1,000 objects | Peak, kill, throughput and refusal criteria met; **growth criterion failed** (+18 and +33 percent) |

What the evidence supports:

- **Total memory at the limit is page cache.** In both runs `file` filled the space the process did not use (up to about 500 MiB), and total memory sat at the limit while the process's own memory was 40 to 70 percent of it. The kernel reclaims cache under pressure and there was no kill in either run, so this is not a fault. It does mean an alert on total container memory would always fire; alert on own memory.
- **Run 1's own memory showed no upward trend** (602, 401, 591) but peaked at 742 MiB, 72 percent of the limit, which leaves little headroom for a burst.
- **A Go heap limit of 640 MiB lowered the own-memory peak by 27 percent** with no measurable cost in throughput or refusals. It does not by itself make the collector hold less when idle.
- **Run 2's idle values rise in every phase** (373, 440, 496 MiB). Three points cannot separate real growth (for example the store's metadata and index growing with the number of objects) from heap the collector has not yet needed to give back. The growth criterion is therefore **not met and not changed**, and the question is **open**: it needs a longer run (more phases) and a heap profile of the store.

**Six-phase runs (10 December 2026), `GOMEMLIMIT=640MiB`.** Three runs of six phases of 6 minutes writing and 3 minutes idle, about 29,000 objects each (16 GiB):

| Run | Own memory peak | Own memory after each idle (MiB) | Growth criterion | Kill | Refused writes |
|---|---|---|---|---|---|
| 8 December | 521 MiB | 502, 398, 357, 355, 503, 476 | met | none | 7,505 (volume limit) |
| 10 December, first | 542 MiB | 480, 473, 487, 384, 473, 475 | met | none | 6,242 (volume limit; one clock skew) |
| 10 December, second | 557 MiB | 489, 483, 453, 504, 439, 481 | met | none | 6,851 (volume limit) |

Own memory does not rise phase after phase: the earlier three-phase rise was not growth. The peak stays below 80 percent (819 MiB) in every run. All refusals are explained by the [volume limit](#capacity); a run within configured capacity is still to be done, so REQ-63 is not closed.

Criteria v2 were written from reasoning about what a leak is, not from run 1's numbers: page cache fills any cgroup limit by design, so total memory cannot distinguish a leak from caching; and returning memory is correct, so only growth is a fault. Run 1's failure stays on record under v1.

**Runs within configured capacity (12 December 2026).** The earlier six-phase runs stopped writing at 16 GiB because the volume limit refused writes, so they carried less data. These three runs raised `VOLUME_MAX` to 40 and wrote the whole workload (about 37,000 objects, 21 GiB, six phases of 6 minutes writing and 3 idle), with the criteria unchanged:

| Run | Heap limit | Refused | Own memory peak | Own memory after each idle (MiB) | Growth criterion |
|---|---|---|---|---|---|
| 3 phases | none | 0 | 784 MiB (76.6 percent) | 611, 274, 329 | met |
| 6 phases | none | 0 | 780 MiB | 238, 564, 570, 672, 468, 431 | **failed** (+82 percent at the worst point) |
| 6 phases | `GOMEMLIMIT=640MiB` | 0 | **546 MiB (53 percent)** | 466, 379, 511, 373, 401, 481 | **met** (worst +10 percent, then below) |

An attempt on 12 December between 04:00 and 07:42 was stopped when the laptop went to sleep with its lid closed; it is excluded and is not a result.

**What explains the failed run.** A heap profile of the failed run showed the live Go heap almost flat (270 to 317 MiB in use over six phases, about 9 MiB more per phase, following the number of objects). About 230 MiB is fixed at start (the filer's database write buffer, 112 to 128 MiB, and its log buffers). The figure the criterion reads is memory the system sees, and that depends on how much idle heap the Go runtime has given back (164 to 548 MiB released, varying from phase to phase). It was not a leak, but the criterion was not met and was not changed. With the heap limit the runtime gives memory back when it nears 640 MiB, so the figure stays flat.

**Applied.** `compose.yaml` sets `GOMEMLIMIT: 640MiB` for the object store (62 percent of its 1 GiB limit). A test fails if either number changes, because the memory run must then be repeated. The container limit is not raised.

What this does not show: one node, one laptop, one object-size mix (10 KB to 9 MB), six phases. The store's memory with far more objects than 37,000 is not measured, and the live heap does grow slowly with the object count. An alert on the store's own memory (not total memory, which always sits at the limit) is still open (REQ-68).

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

Downloads were 242 per second and peak server CPU 158% (1.6 cores).

Repeated at 1a8d2d9 (8 December, application credentials of a trust group): small upload p95 186 ms, small download p95 43 ms, 50 uploads and 241 downloads per second, 200 MiB upload 141 MiB/s and download 225 MiB/s, client Python memory 27 MiB, server peak 694 MiB, restart until readable 22 s, disk 1.001 bytes per stored byte. Every target was met. Client memory counts Python allocations, not the whole process. Server memory is close to its 1 GiB limit under this load. Not measured: long soak, many small files, deletion and space reclaim, or disk exhaustion.

## Versions and upgrades

The upstream image is pinned by digest in `deploy/objectstore/Dockerfile`. To upgrade: read the release notes and new advisories, change the digest, run `make image scan test-stack bench-storage`, and update this page. Back up the volume first; downgrade compatibility is not tested. Object keys carry no format version: content addressing keeps them stable across software versions.

## Tests

`make test-stack` runs the real-service tests against SeaweedFS and PostgreSQL. Results at commit 1a8d2d9, 8 December 2026 (logs kept privately):

| Suite | Covers | Result |
|---|---|---|
| `test_storage.py` | Round trips, concurrency, damage and repair, interrupted, cancelled and killed uploads, bounded memory, access refusal, hardening, outage and restart, consistency through failures, TLS and encryption, key rotation, and trust groups: cross-group refusal of get, put, delete, batch delete, multipart and copy, per-role limits, assignment checks, audited reassignment with failures before and after the switch, concurrent saves and reassignments, revoked keys | 25 passed, 331 s |
| `test_backup.py` | Lose a deployment and rebuild it from a backup; damaged backups refused | 2 passed, 76 s |
| `test_stack.py` | Container startup, access control, database outage and recovery, shutdown, storage metrics, traces, panels and alerts with real data | 16 passed, 490 s |
| `test_resilience.py` | A cut network, repeated unclean restarts during writes (no acknowledged save lost), a full disk reported and recovered from, a skewed clock refused clearly | 4 passed, 154 s |
| `test_persistence.py` | Migrations, documents and the job queue | part of the stack run |

### Soak

`make soak-storage` (`scripts/soak_storage.py`) saves and reads continuously in two trust groups with a reconciliation pass every few minutes and a fault every four (an unclean store restart, then a database pause), then reads every acknowledged object back.

| Run | Duration | Saves | Verified reads | Faults | Lost / damaged / missing | Save latency p50, p95 | Refusals |
|---|---|---|---|---|---|---|---|
| 7c629a4 | 20 min | 16,140 (8.3 GB) | 208,303 | 4 | 0 / 0 / 0 | 59, 148 ms | 62, all while a fault was active |
| 1a8d2d9 (final) | 10 min | 8,443 | 125,858 | 2 | 0 / 0 / 0 | 50, 98 ms | 31, all while a fault was active |

An earlier 20-minute run ended with a bare `TimeoutError`: a database statement timing out while PostgreSQL was paused escaped from the lock code instead of being a retryable error. That was a defect in the engine, fixed in 7c629a4 with a regression test that fails without the fix. Before the soak harness held only object names, it kept every object in memory and reported a misleading 2 GB; the 10-minute run's client peak is 288 MiB. An 8-minute run with larger objects first showed store errors that were the node's 20-volume capacity limit.

Reconciliation skipped a collection as busy in 3 of 8 attempts in the final soak and in 9 of 14 in the 20-minute one: the starvation described under [reconciliation](#reconciliation), which is an open M05 target.

Not tested: more than one node, restoring a store volume after data loss other than through a backup, and clients other than this adapter.

## Known gaps

Each is tracked in the [requirements](../reference/requirements.md) (REQ-03 and REQ-63 to REQ-69).

- **Memory growth.** Under sustained load the store's own memory peaked at 742 MiB of its 1 GiB limit and, with a heap limit, rose phase after phase while idle. See [memory under sustained load](#memory-under-sustained-load): open.
- **Reconciliation under continuous writes.** Starvation is solved and the latency limits were met on a bounded workload with a thin margin (see [result](#result-with-paced-listing)); a pass slows as the collection grows.
- **Encryption:** rotation of the master key is not supported; names, sizes and times, the gRPC port, PostgreSQL, backups and temporary spool files are not encrypted by the engine.
- **Access isolation:** keys limit a trust group to its prefix; inside a group, to the store's operator, and for the administrator's key there is no isolation. Not tenant isolation.
- **Backup:** manual backup and restore are implemented and tested; scheduling, backup encryption and retention are not. A restore must replay pending rights remediation before data is served.
- **Scheduled reconciliation** and scheduled rights revalidation (M05).
- **Distributed and cloud deployment:** one node only; AWS S3 and other services untested.
- **Capacity:** no byte-level accounting or quota; recovery by deleting content is untested ([capacity](#capacity)).
- **Observability:** alert delivery is not configured, dashboard rendering is not verified, and nothing alerts on the object store's own memory.
- Temporary space and memory sizing of the worker for large uploads.

## Observability

`make test-stack` verifies against the running stack: operation metrics including cancelled ones, retries, bytes, the latest reconciliation, the storage panels, both storage alerts firing and clearing, reconciliation traces with a correlation ID, secrets absent from logs and traces, and reconciliation working with the collector down. Not verified: alert delivery (none is configured) and dashboard rendering.

Troubleshooting: [storage operations failing](../production/runbooks.md#storage-operations-failing) and [stored object missing](../production/runbooks.md#stored-object-missing).
