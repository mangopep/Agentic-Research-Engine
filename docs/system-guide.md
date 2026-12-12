# System guide

This page explains each part of the system in plain words: what problem it solves, how it works, what happens when it fails, how it was tested, and what it cannot do. It is a map. The design pages hold the detail and the exact numbers, and each section links to them.

## How to read the status

| Label | Meaning |
|---|---|
| **Merged, verified** | On `main`, and tested against the real services it uses (PostgreSQL, SeaweedFS) |
| **Merged, partly verified** | On `main`; unit tests pass, but some real-service or real-document checks are still to do |
| **In review** | A pull request is open; not on `main` |
| **Planned** | Designed, not built |

Test results quoted here were measured on one Apple laptop with Docker, unless stated. They show that a thing worked once under a stated load. They are not guarantees for other machines.

## The path of a document

```mermaid
flowchart LR
    src[Source: arXiv, PubMed Central, local folder] --> rights{May we store it?}
    rights -->|yes| fetch[Download and check] --> store[(SeaweedFS)]
    rights -->|no| meta[(Keep only permitted metadata)]
    fetch --> db[(PostgreSQL: records and jobs)]
    store --> extract[Extract text] --> chunk[Chunk] --> embed[Embed] --> index[(Search index)]
    index --> answer[Answer with checked citations]
```

Everything up to "Extract text" exists on `main`. Chunking and embedding are in review. Indexing, retrieval, answers and the user interface are planned.

---

## PostgreSQL, migrations and jobs

**Status: merged, verified.**

- **Problem.** The system must remember which documents exist, which version is current, and which work is waiting, even if a process dies.
- **Why it exists.** Processes crash and restart. Memory is lost; a database is not.
- **Why PostgreSQL.** One reliable store with transactions, row locks and constraints, so correctness rules live in the database and not in application code (see [ADR 0002](adr/0002-postgresql-source-of-truth.md)).
- **How it works.** Tables for collections, documents, versions, chunks and a job queue. A worker takes a job with a lease (`FOR UPDATE SKIP LOCKED`) and must show the lease token to finish it. Each document registration carries the time the source was read, so a late retry of old content cannot replace newer content. Migrations run in one transaction under a lock.
- **Connects to.** The API, the worker, storage consistency and the ingestion handler all use it.
- **When it fails.** A lost connection, deadlock or full pool is reported as retryable. A job whose worker died is picked up again when its lease runs out.
- **Prevention and recovery.** Constraints and locks stop duplicates and lost updates. A backup and restore exist (below).
- **Tested.** Unit tests, real-database tests and a load test ([data design](design/data.md)).
- **Measured.** 5,000 jobs claimed and finished at 1,679 per second (p95 27 ms); 2,000 documents of 50 chunks registered at 461 per second (p95 28 ms); reading 20 chunks from 100,000 at p95 8 ms. No job was lost or claimed twice.
- **Limits.** One database, no replicas. No long soak or dataset larger than memory was tested. A deleted document cannot be registered again.

## Object storage (SeaweedFS)

**Status: merged, verified for one node.**

- **Problem.** Original documents are large and never change. They should not live inside the database.
- **Why it exists.** Keeping them in PostgreSQL would grow backups and slow the database with data that never changes.
- **Why SeaweedFS.** It speaks the S3 API, so the engine can later use a cloud store. MinIO, the first choice, was archived ([ADR 0010](adr/0010-object-storage.md)).
- **How it works.** The application talks only to its own `ObjectStore` contract. One adapter turns that into S3 calls. Each trust group has its own keys and its own prefix. Objects are encrypted at rest, and the connection uses TLS. A save writes the object first and the database record second, so the database never points at content that was not stored.
- **Connects to.** The ingestion handler stores documents; reconciliation, backup and the health check read from it.
- **When it fails.** An unreachable store gives a retryable error. A full store gives a different, non-retryable error (HTTP 507) so a job does not retry forever. This distinction exists because a 16 GiB limit was hit in a memory test and every refusal was wrongly treated as a transient outage.
- **Prevention and recovery.** Alerts when volumes reach 70 percent of the limit, at the limit, and when writes are refused; a documented way to raise the limit, and reconciliation to find mismatches.
- **Tested.** Contract tests; real-store tests for storage, backup, resilience (network cut, repeated restarts under writes, full disk, clock skew), capacity and a 20-minute soak (16,140 saves, no loss) ([storage design](design/storage.md)).
- **Measured.** 1 MiB upload p95 103 ms, download p95 44 ms; 52 uploads per second; 200 MiB upload 147 MiB/s; restart until readable 19 s; disk 1.00 bytes per stored byte.
- **Limits.** One node is one point of failure. The store reports volumes, not bytes, so the capacity warning is coarse. Memory growth under sustained load is an **open question**: see [memory under sustained load](design/storage.md#memory-under-sustained-load). Master-key rotation is not supported.

## Reconciliation

**Status: in review (PR 42). Its tests and benchmark ran on a branch, not on `main`.**

- **Problem.** A crash between "write object" and "write record" leaves an object nobody refers to, or a record whose object is gone.
- **Why it exists.** Two stores cannot be updated in one transaction.
- **Why this design.** Deleting under a collection-wide lock made saves wait. It now deletes each object under its own lock, so saves of other content never wait (ADR 0015, in the same pull request).
- **How it works.** It lists the store and the database without locks, finds old unreferenced objects and missing ones, then takes only the locks it needs to delete. It pauses between pages of 1,000 objects so saves stay fast.
- **Connects to.** Storage, PostgreSQL, telemetry and a scheduler (not built).
- **When it fails.** A busy collection is skipped and retried next pass. One failing collection does not stop the others.
- **Tested.** Contract tests at every interruption point; a real race test; a starvation trial (20 of 20 starved without the fix; every trial succeeded with it).
- **Measured.** With five continuous writers on a growing collection, p95 save latency during a pass was 40.1 ms against 21.7 ms steady (1.85x; limits 2x and 49 ms). Three runs on an overloaded laptop were invalid and are recorded as such.
- **Limits.** The margin to the limit is thin. A pass takes longer as the collection grows (68 s to 449 s). Nothing runs it on a schedule yet.

## Backup and restore

**Status: merged, verified.**

- **Problem.** Disks fail and people make mistakes.
- **How it works.** One command exports the database and the documents together and another restores them; a damaged backup is refused.
- **Tested.** A test loses a whole deployment and rebuilds it from a backup (2 passed, 76 s).
- **Limits.** Backups are not encrypted by the engine. Nothing runs them on a schedule. Recovery-time and data-loss objectives are not set. Restoring after data loss other than through a backup is untested.

## Sources: local files, arXiv, PubMed Central

**Status: merged, verified on real services (arXiv bounded live check; PMC live run).**

- **Problem.** Papers live in different places with different rules and formats.
- **Why this design.** Each source implements the same small contract (list documents, read one) and declares what it can do ([ADR 0012](adr/0012-source-adapter-contracts.md)). Adding a source does not change the core.
- **How it works.** *Local folder:* accepts a few file types, never follows links, bounds file size and count. *arXiv:* a secure client (refuses private addresses, checks TLS, bounds every stream, honours arXiv's request limits) discovers papers in batches with a checkpoint, so a restart continues where it stopped. *PubMed Central:* the first full-text source because many articles carry open licences ([ADR 0014](adr/0014-pmc-as-the-first-full-text-source.md)).
- **When it fails.** Rate limits and outages are retried after the wait the source stated. Corrupt or oversize content is refused and does not retry.
- **Tested.** Hundreds of adapter tests, real-TLS tests, a bounded live arXiv check (3 requests) and a live PMC run: 30 articles discovered, 24 stored (9 CC0, 15 CC BY) with checksum and read-back verified, 6 kept as metadata only; a second run continued without repeats.
- **Limits.** arXiv full text is **off** until an arrangement with arXiv is recorded. Bulk S3 download is optional, disabled and paid, so it is not used.

## Content rights

**Status: merged, verified.**

- **Problem.** Having a file is not the same as being allowed to store, copy, index or quote it.
- **Why it exists.** Licences and source terms differ, and they can change after we downloaded something.
- **How it works.** A policy turns evidence about a document's licence into a separate yes or no for each use: download, store, extract, embed, index, quote, redistribute, commercial use ([ADR 0013](adr/0013-content-rights-policy.md)). The default is **deny**: missing, unclear or conflicting evidence allows nothing. Decisions are per revision and are re-checked when they get old. A narrowing or withdrawal lists what must be undone.
- **When it fails.** If the source cannot be asked, the stored decision keeps governing; failing to verify is never permission.
- **Retraction and withdrawal.** They are separate. A withdrawn document's content, and the metadata and link the withdrawal covers, are removed. A retracted paper keeps its rights but is marked retracted and warned about.
- **Tested.** Policy unit tests; real-PostgreSQL tests; end-to-end ingestion tests (stored versus metadata-only by licence, narrowing and withdrawal, crash, four concurrent workers, storage outage).
- **Limits.** The licence table is an engineering default, **not legal advice**. Someone responsible for each deployment must review it.

## Ingestion handler

**Status: merged, partly verified. Nothing runs it on a schedule yet.**

- **Problem.** Turn "this paper exists" into "this paper is stored safely, with its permitted metadata".
- **How it works.** A job names a document. The handler asks the rights service first. If content is allowed it downloads, checks integrity, stores the object and records the version; either way it keeps the metadata the rights allow. Discovery creates jobs and moves its checkpoint in one transaction.
- **When it fails.** Outcomes are `stored` or `metadata-only` (both successes). Rate limits and outages retry; refusals, bad content and integrity failures do not. A worker crash leaves the job to be claimed again.
- **Tested.** Eight end-to-end tests on real PostgreSQL and SeaweedFS. One production bug was found this way and fixed: a withdrawal dropped the object's key before deleting the object, so a failed delete looked finished.
- **Limits.** The worker process on `main` does not yet run these jobs. Parsing, chunking, embedding and indexing stages follow it.

## Scheduled automation (Airflow)

**Status: in review. Not accepted.**

- **Problem.** Discovery and revalidation must run on a timetable, recover from failures and be visible to an operator.
- **Why Airflow.** It gives schedules, retries, a UI and task logs without writing a scheduler. The DAGs stay thin: they call the same commands the code uses.
- **State.** The DAGs, commands and alert rules exist on a branch with unit tests. The stack has started healthy. **Not yet shown on real services:** a scheduled run, retries, a scheduler restart, a worker crash, an upstream outage, a backfill, or alert delivery. Until those pass, treat Airflow as unproven.

## Extraction and cleaning

**Status: JATS merged, partly verified. PDF and OCR: not built.**

- **Problem.** Text and structure must be recovered from files without changing what they say.
- **How it works.** The JATS reader trusts the publisher's own structure (headings, paragraphs, tables, equations, captions, references) and refuses dangerous XML features. Cleaning is limited to Unicode normalisation and white-space collapse, and a check proves no number, sign or unit changed. A document that cannot be read is quarantined with reasons, never indexed as empty.
- **Tested.** Hand-written article fixtures and property tests. A harness runs candidate PDF extractors in separate processes with a time limit and compares them with JATS references.
- **Limits.** No PDF library is chosen. OCR is not implemented. **No evaluation on real scientific documents has been run**, so extraction quality is unmeasured.

## Chunking and embeddings

**Status: in review (chunking, PR 39; embeddings, PR 41). Unit-tested only.**

- **Chunking** cuts a document by its structure, keeps tables and equations whole, never cuts between digits, and gives every chunk a stable identifier and a pointer to the exact source text. Its design page arrives with the pull request.
- **Embeddings** is a contract and a batching service: every vector records the model and its immutable revision, texts the model would silently truncate are skipped with a reason, and every answer is checked for count, size and finite numbers.
- **Limits.** Tested only on constructed and random documents and with a test double. No real extracted document or embedding model has been run, and retrieval quality is not measured.

## Logging, tracing, metrics, dashboards and alerts

**Status: merged, verified for the API, worker, storage and database; not yet for ingestion, chunking or embeddings.**

- **Problem.** When something breaks at night, someone must see what and why without reading code.
- **How it works.** Logs are one JSON object per line with time, level, request or job ID and trace ID; secrets are removed by name and by pattern. Metrics go through an OpenTelemetry collector to Prometheus and Grafana, with alert rules and a runbook for each alert. Traces are off by default and sent to Jaeger when enabled. Telemetry failure must not break the application.
- **Tested.** A test starts the real stack and checks metrics, panels and alerts. Storage capacity alerts are tested with `promtool`.
- **Limits.** Alert **delivery** (email or chat) is not configured, only rule evaluation. Metrics for source requests exist in code; whether a dashboard panel or alert covers them has not been checked here. AI tracing with Langfuse is planned.

## Security and vulnerability management

**Status: merged, verified.**

- **How it works.** Containers run without elevated rights, ports listen on loopback only, secrets are files, and every image is scanned in CI. A scan finding with a fix fails the build unless it is on a short, dated list of accepted findings with the reason and exposure written down.
- **Recent example.** A new high-severity finding in Grafana's bundled plugins failed CI. The fix was a Grafana patch release; no exception was added.
- **Limits.** The accepted list expires on 2027-01-15 and must be reviewed. The API has no TLS of its own; do not expose it without a TLS proxy. Prompt-injection and document-poisoning controls belong to the generation stage and do not exist yet.

## Testing method

- **Levels.** Unit and property tests; contract tests; tests against real PostgreSQL and SeaweedFS; stack tests that start the containers; load, soak and fault tests; benchmarks with limits written before the first run.
- **Rules.** A limit is never changed to make a result pass. A failed run stays on record. A run on an overloaded or sleeping laptop is recorded as invalid, not as a result.
- **Today.** Green CI proves the unit and stack tests pass. It does not prove scheduled automation, extraction quality on real papers, embedding quality or retrieval quality, which are listed above as unproven.

## What is not built yet

Indexing in OpenSearch, keyword and vector retrieval, reranking, model providers and prompt management, answer generation with guardrails and citation checking, caching, the user interface and its browser tests, and continuous evaluation. See [Requirements](reference/requirements.md) for each one's state.
