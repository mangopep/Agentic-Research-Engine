# Runbooks

!!! success "Status: implemented"
    These match the alerts in `deploy/observability/alerts.yaml`. Alerts appear in Prometheus, Alertmanager (`http://127.0.0.1:9093`) and on the dashboard. Alertmanager sends nothing until you give it a receiver; see [observability](observability.md).

## Start observability

```sh
make local-secrets
RAG_OTLP_ENDPOINT=http://otel-collector:4318 \
  docker compose --profile app --profile observability up -d --build --wait
```

| Interface | Address |
|---|---|
| Grafana, user `admin`, password in `.secrets/grafana_admin_password` | `http://127.0.0.1:3000` |
| Prometheus and alerts | `http://127.0.0.1:9090/alerts` |

Prometheus and Jaeger have no authentication; they are published on loopback only. Traces need the [opt-in step](#view-traces-opt-in). Without `RAG_OTLP_ENDPOINT` nothing is exported.

To follow one request, take `X-Request-ID` from the response, find it in the logs (`docker compose logs api | grep <id>`), then, with traces on, open the `trace_id` of that line in Jaeger.

## View traces, opt in

Tracing is off by default. The Jaeger release used here has a known vulnerability with no fixed release yet ([details](security.md#accepted-image-findings)). Without this step the collector receives traces and discards them.

```sh
RAG_OTLP_ENDPOINT=http://otel-collector:4318 RAG_TRACES_EXPORTER=otlp_grpc \
  docker compose --profile app --profile observability --profile traces up -d --build --wait
```

Traces are then at `http://127.0.0.1:16686`. Turn them off again when you finish:

```sh
docker compose --profile traces rm --stop --force jaeger
docker compose --profile app --profile observability up -d --wait
```

## Telemetry missing

The worker has sent nothing for two minutes (`TelemetryMissing`), or an API that was reporting 30 minutes ago has stopped (`ApiTelemetryLost`). A deployment that never ran an API, such as the Airflow profile, does not raise the second.

1. `docker compose ps -a`: is the process or the collector stopped?
2. `docker compose logs api worker otel-collector`: look for export errors.
3. Check that the processes were started with `RAG_OTLP_ENDPOINT`.

Requests are unaffected by a collector outage. Data from the outage is lost.

## Dependency down

1. `docker compose ps postgres` and `docker compose logs postgres`.
2. Check disk space with `df -h` and `docker system df`. Do not delete volumes.
3. Start it with `docker compose start postgres`. The API and worker recover without a restart.

If PostgreSQL runs but authentication fails, the password file no longer matches the one the volume was created with.

## High error rate

1. On the dashboard, note which status codes rose.
2. 503: follow [dependency down](#dependency-down). 504: follow [high latency](#high-latency). 500: find `request failed` in the API logs and, with traces on, open its trace.
3. If it began with a deployment, return to the previous version.

## High latency

1. Compare routes on the latency panel. With [traces on](#view-traces-opt-in), open slow traces in Jaeger.
2. Check host load with `docker stats --no-stream`.

## Answers withheld

More than a quarter of answers failed the checks (a number not in its source, a sentence with no support, a citation that was not provided).

1. On the Answers and models dashboard, read "Rules that answers broke" to see which rule.
2. If one rule dominates after a model or prompt change, return to the previous model (`RAG_CHAT_MODEL`) or prompt version; the prompt version is in every answer's details and in the model-call ledger.
3. Ask a question that used to work. If it is withheld too, the model is the cause; if only some questions are, look at the passages they retrieved (search with the same question).

## Reranking failing

The reranker (fast or precise) is failing or timing out; results fall back to the unreranked order and say so.

1. Fast: check the API logs for `fast reranking is not available` (the `rerank` extra or the model files are missing) or for time-outs (raise `RAG_RERANK_FAST_TIMEOUT_SECONDS` only if the host is busy).
2. Precise: it needs the answer model; see [model calls failing](#model-calls-failing).

## Model calls failing

Calls to the answer model are failing.

1. `ollama list` and `curl http://127.0.0.1:11434/api/tags`: is the server up and the model present?
2. The Health page shows whether answering is ready. Restart the model server if needed; answers resume without restarting the API.
3. Look at the ledger for the cause: `SELECT status, error, count(*) FROM llm_calls WHERE started_at > now() - interval '1 hour' GROUP BY 1, 2;`

## Requests rejected

The concurrency limit is reached. Check for slow requests first; they hold slots. Raise `RAG_LIMITS__MAX_CONCURRENT_REQUESTS` only if the host has spare capacity.

## Scheduled task failure open

Airflow reported a failed task, and a later successful run has not cleared the record.

1. In Airflow, inspect the DAG run and task log. The application stores only DAG, task and run identifiers, try number, correlation ID and a short reason code; it does not store task output.
2. Check `docker compose --profile airflow logs airflow-scheduler airflow-dag-processor airflow-api-server` and the matching application logs.
3. Fix the dependency or source error, then rerun the task or DAG. A successful callback resolves the open failure. If the callback itself failed, verify the durable record from PostgreSQL before clearing anything.

## Ingestion jobs exhausted

One or more durable jobs are in the `dead` state.

1. Inspect the worker logs and the job's recorded error code and attempt count in PostgreSQL.
2. Fix the underlying condition before requeueing. Do not reset attempt counts or change the idempotency key.
3. Keep the job in `dead` until the cause is fixed. Never edit attempt counts or job state by hand.
4. Then put them back with the audited command. It only touches dead jobs of one source and collection, can be limited to one kind of error, names who and why in the admin audit, and gives each job one more attempt than it has used, so a job that is still bad dies again instead of looping:

```bash
docker compose --profile app run --rm worker python -m rag_engine.apps.ingest requeue-dead \
  --source pmc --collection pmc --error-prefix dependency-unavailable --actor YOUR_NAME --reason "why"
```

A dependency outage does not usually need this: retries wait 30 seconds, 2 minutes, 8 minutes and then 30 minutes, which carries a job through about 40 minutes.

## Rights remediation pending

A rights change has durable actions that have not been applied downstream.

1. Follow [rights narrowed or document withdrawn](#rights-narrowed-or-document-withdrawn).
2. Restore the failing sink, then run the `rights_and_reconcile` DAG or `ingest revalidate` for the affected source.
3. Confirm `pending_actions` is empty. Do not clear it manually.

## Source checkpoint stale

A PMC or arXiv checkpoint is more than 48 hours old, which exceeds the daily schedule plus one missed run.

1. Inspect the corresponding DAG's latest run and scheduler health.
2. Check source rate-limit errors and PostgreSQL availability. Do not advance checkpoints manually.
3. Run discovery for that source and confirm the checkpoint advances only after discovery and durable job creation commit together.

## Reconciliation failed

The latest reconciliation could not complete at least one collection.

1. Inspect the `rag-reconcile` logs using the run correlation ID and identify whether the database, group credential or object store failed.
2. Resolve the dependency issue and rerun the `rights_and_reconcile` DAG. Reconciliation is safe to retry.
3. Verify the next recorded pass has zero failed and missing objects. The rule records an alert in Prometheus; no notification channel is configured.

## Storage operations failing

1. On the dashboard, note which operations and outcomes rose.
2. A certificate error in the log: the certificate expired (365 days locally) or `RAG_S3_CA_FILE` names another authority. See [keys and rotation](../design/storage.md#keys-and-rotation).
2. `dependency-unavailable`: run `docker compose ps objectstore` and `docker compose logs objectstore`. Check disk space with `df -h`. Start it with `docker compose start objectstore`. Do not delete volumes.
3. `permission-denied`: the store was started before a key in `.secrets/groups/` changed (restart it), or the collection's group has no key (see [no trust group](#collection-has-no-trust-group)), or the clocks of the client and the store differ by more than a few minutes. Compare `date -u` on the host with `docker compose exec objectstore date -u`. After a laptop sleeps, restart Docker if its clock lags.
4. `integrity-error`: the stored content no longer matches its name. Do not use it. Store the original file again, which replaces the damaged copy.

## Storage capacity

Alerts: `StorageCapacityHigh` (70 percent of the volume limit), `StorageVolumeLimitReached` (no volume can be added; only the free space inside existing volumes is left, which is the last warning before writes fail), `StorageFull` (the store refuses writes). Writes refused for lack of room fail with `storage-capacity` (HTTP 507) and are **not** retried: waiting does not help.

1. On the storage dashboard, read `rag_storage_capacity` (`volumes_used`, `volumes_limit`). The limit is `VOLUME_MAX` volumes of `VOLUME_SIZE_MB` each (defaults 20 and 1024).
2. Free room by removing content you no longer need. Whether this returns room without adding volumes has not been tested, so do not rely on it.
3. Or add room: raise `VOLUME_MAX` (and check that the host has the disk), then recreate the store with `docker compose up -d objectstore`. The data volume is kept.
4. Check that the host has free disk space (`df -h`). A full host disk looks the same to the application but the alert reads `StorageOperationsFailing`, not capacity.
5. Failed jobs with `storage-capacity` are not retried automatically. After room exists, re-queue them.
6. Nothing acknowledged is lost when the store is full, and no record is written for a refused save. Reconciliation (`docker compose --profile app run --rm reconcile`) confirms it.

## Historical backfill

Read a range of arXiv's past on request. It is separate from the daily discovery: it uses its own checkpoints and never moves the daily one. Alerts: `BackfillWindowFailed` (a window failed and nobody ran it again) and `BackfillStalled` (a window says it is running but has not moved for six hours).

**Start or continue** (the same command does both):

```bash
docker compose --profile app run --rm ingest backfill --source arxiv --collection arxiv \
  --from 2020-01-01 --to 2021-01-01 --arxiv-categories cs.AI,cs.LG --actor YOUR_NAME
```

In Airflow, trigger `backfill_arxiv` and fill in the dates and categories. Exit status 3 (a skipped task in Airflow) is not an error: the command stopped at its pass limit, or is waiting for ingestion to work through its queue. Run it again.

1. **See progress:** `... ingest backfill-status --source arxiv --collection arxiv`. A window is `completed`, `running`, `cancelled` or `failed`.
2. **A window failed:** the error code is on the status line. `rate-limited` or `dependency-unavailable` means arXiv or the database did not answer. The command stops at that window (exit status 3) instead of asking again for every other window; wait, then run it again, and it resumes from the window's checkpoint. After a rate limit, wait an hour or more before trying again, and use fewer or smaller windows. `no-progress` means a pass found more but moved nothing; use a smaller `--window-days`.
3. **Stalled:** the process that was reading it died. Run the command again.
4. **Stop it:** `... ingest backfill-cancel --source arxiv --collection arxiv --actor YOUR_NAME`. The command stops after the pass it is in and starts no further window; nothing found is undone. Run the backfill again to continue.
5. **Waiting for the queue:** the backfill stops while more than 2,000 ingestion jobs wait. Let `work` catch up, then run it again.
6. **Reading a window again from its start** (only if its checkpoint is wrong, for example it was read with the wrong category): this is an administrative recovery, not a normal step. `... ingest reset-checkpoint --source arxiv --collection arxiv --checkpoint-key arxiv.backfill.KEY --actor YOUR_NAME --reason "why"`. The key is in the log of the window's passes. It is recorded in the admin audit. Never reset the key `arxiv` unless the daily discovery itself is wrong; doing so re-reads the newest papers and creates nothing twice.

Nothing here stores arXiv full text: that stays off until an arrangement with arXiv is recorded.

## Storage quota

A collection can be given a byte limit. Alerts: `StorageQuotaHigh` (a collection has used 90 percent or more of its quota) and `StorageQuotaRefusing` (a save was refused because a collection reached its quota). A refused save fails with `storage-quota` (HTTP 507) and is **not** retried: waiting does not help. Nothing already stored is touched, and no record is written for a refused save.

1. See the numbers: `docker compose --profile app run --rm quota show COLLECTION_ID`. It prints the bytes used and the quota.
2. Free room by deleting documents you no longer need. Content of a deleted document stops counting at once and is removed from the store by the next reconciliation.
3. Or raise the limit: `docker compose --profile app run --rm quota set COLLECTION_ID 50GiB --actor YOUR_NAME`. `none` removes the limit. Every change is recorded in the storage audit.
4. Lowering a quota below what is stored removes nothing. It only refuses new content.
5. Failed jobs with `storage-quota` are not retried automatically. After room exists, re-queue them.

What the figure means: bytes of each distinct stored object, counted once, for live documents. Versions saved before quotas existed show size 0 until the next reconciliation reads their real size from the store, so usage can be under-counted until then. This is **not** the store's own disk or volume use; that is [storage capacity](#storage-capacity).

## Processing: failed versions

A version is `failed` when its document could not be turned into chunks and vectors: the extractor refused it, or the embedding model refused a chunk. Nothing of it is searchable, and nothing is half saved.

1. List them: `SELECT d.external_id, v.failure FROM document_versions v JOIN documents d ON d.id = v.document_id WHERE v.status = 'failed' ORDER BY v.created_at DESC LIMIT 50;`
2. `quarantined: ...` carries the extractor's reasons (encrypted, no text, too many unreadable pages, garbled text, a number that changed). If the file is bad, leave it. If the extractor is wrong, fix it, and then:
3. `embedding refused ...` names the ordinals. The usual cause is a chunk the model counts as longer than our estimate. Use a model with a longer context, or a smaller `max_tokens` in the chunking settings.
4. Put them back, with who and why in the audit: `docker compose --profile app run --rm process requeue-failed --collection NAME --failure-prefix quarantined --actor YOUR_NAME --reason "why"`, then run `process run` again.

## Processing: documents made by older code

When the extractor or the chunker is changed so that its output changes (the extractor's version number goes up), what was processed before still carries the old text. Documents made before the formula fix, for example, held TeX set-up lines in some paragraphs.

1. See what is out of date, by the code that made it: `docker compose --profile app run --rm process reprocess --collection NAME --dry-run`. It changes nothing.
2. Redo them: the same command without `--dry-run`. Each document's stored bytes are stored again as a new version and processed. **The old version stays the one that is shown, and keeps its chunks, until the new one is ready.** If the new one fails, the old one keeps showing. A document with a newer revision is left to that revision.
3. A second run finds nothing to do. Old versions are kept as history; they are not shown or searched.
4. A version that failed (`quarantined: ...`) is not tried again until [an operator puts it back](#processing-failed-versions).

## Search index differs from PostgreSQL, or is lost

The index is derived data. `docker compose --profile maintenance run --rm index status` lists, per collection, what should be indexed, what is, and the difference (exit 1 if they differ).

1. A difference: run `index sync`. It removes what must not be there and writes what is missing. It is safe to repeat and to run after a crash. A chunk that failed to write is reported; run it again.
2. The index is lost or damaged: start OpenSearch, run `index sync`. The same pass against an empty index rebuilds it. After a mapping change use `index rebuild`: it fills a new generation, checks it, and moves the alias in one call, so searches never see a half-filled index.
3. `index` exits 2: the search address, the indexing password or the embedding server is not set. The ingestion DAG skips the task in that case.
4. A password change needs a new search volume (`docker compose down` the search service and remove `opensearch-data`), then `index sync`: the account store is read from its files only at the first start, and the index is derived data.
5. After restoring PostgreSQL from a backup, run `index sync`: the index may hold chunks the restored database does not.

## Embedding server not answering

The processing jobs retry on their own: 30 seconds, 2 minutes, 8 minutes, then every 30 minutes, for about 40 minutes in all. If the server is back by then, nothing needs doing.

1. Is it running? `curl http://127.0.0.1:11434/api/version`. On the Mac, `ollama serve`.
2. Is the model there? `ollama list` must show the model in `RAG_EMBEDDING_MODEL`. `ollama pull nomic-embed-text` otherwise.
3. From a container the address is `http://host.docker.internal:11434`. If `RAG_OLLAMA_URL` is empty, the `process` task is skipped, not failed.
4. Jobs that used up their attempts are dead and raise the dead-job alert: [recover them](#ingestion-jobs-exhausted) with `ingest requeue-dead` (use `--source`, and `--error-prefix dependency-unavailable`).

## Stored object missing

A document is recorded but its content is gone. Reconciliation reports the collection and keys in its log.

1. Stop and check the store's volume before changing anything. Do not delete volumes or records.
2. [Restore](#back-up-and-restore), or ingest the documents again. Storing the same bytes recreates the same key.
3. Run reconciliation again. It exits with status 0 when nothing is missing.

```bash
docker compose --profile app run --rm reconcile
```

## Collection has no trust group

`storage-not-configured`: the collection has no group, or its group's key is missing. Nothing is stored and nothing is retried.

1. `docker compose --profile app run --rm groups show COLLECTION`
2. No group: create the group's keys if needed (`scripts/trust_groups.py add`), restart the store, then `groups assign COLLECTION GROUP --actor NAME`.
3. A group with no key file: it was revoked or never created. Restore its files from the saved `.secrets/`, or `add` it, restart the store, and check with `groups assign` (it checks the key).

## Rotate or revoke a group's keys

1. `python3 scripts/trust_groups.py rotate GROUP --actor NAME` (or `revoke`). It is recorded first.
2. `docker compose --profile app restart objectstore`. Until then the old keys still work.
3. Applications pick up the new files on their next request. If `permission-denied` persists, the store was not restarted.
4. A revoked group's objects remain. Reassign collections away, or delete the group's prefix deliberately.

## Reassignment did not finish

`groups reassign` exited 1 or 3, or the process died.

1. Exit 3: the collection is in use; try again later.
2. `groups show COLLECTION` and `SELECT trust_group, previous_trust_group FROM collections WHERE id = ...`.
3. `previous_trust_group` set: the move happened and the old copy is being removed. Run `docker compose --profile app run --rm reconcile`; it finishes the removal.
4. Not set and the group is unchanged: nothing moved. Repeat the command.

## Back up and restore

A backup holds the database dump, every stored object and a manifest. Redis, search indexes and telemetry are not included.

```bash
python3 scripts/backup.py backup /safe/place/2026-12-04     # the directory must not exist
```

The stack keeps running. The database is dumped first and objects are copied afterwards, so every record in the dump has its content, provided the backup finishes within the 24-hour reconciliation grace period.

**Protect the result.** Documents are exported unencrypted; encrypt the directory with your own tool before it leaves the machine. Keep a copy of `.secrets/` separately.

To restore into a new deployment:

```bash
make local-secrets            # put the saved .secrets/ back first, including groups/: restored collections need their groups' keys
docker compose --profile app up -d --wait postgres objectstore
docker compose --profile app run --rm migrate
python3 scripts/backup.py restore /safe/place/2026-12-04
docker compose --profile app up -d --wait
```

Restore refuses a database that holds collections, checks the dump against the manifest, checks every object against its digest, and then reads every referenced object. Objects are encrypted again with the new store's key, so the old master key is not needed.

| Objective | Value | State |
|---|---|---|
| Recovery point (RPO) | The start of the last backup; target 24 hours | Script, alerts and failure handling tested against a real stack (one backup, one restore drill, one killed run, one failed run). **Not yet run on a daily schedule for several days** |
| Recovery time (RTO) | Target 1 hour on one host | Measured on a real ingestion database: restore of 1,268 objects (180 MiB) and about 11,600 jobs took 37 s, backup 8 s. Larger libraries have **not been measured** |
| Retention | Keep at least 7 daily backups | `scripts/scheduled_backup.py` keeps the newest 7 (`--keep`, never fewer than 2) and prunes only after a verified success |

If a restore fails, fix the cause and run it again against an empty database; copied objects are skipped over safely.

## Scheduled backups

`scripts/scheduled_backup.py ROOT` makes `ROOT/backup-<UTC time>`, checks the dump and every object against the manifest, then removes the oldest backups beyond `--keep` (default 7). A failed run removes its own partial directory and leaves older backups alone.

```cron
15 2 * * *  cd /path/to/repo && uv run python scripts/scheduled_backup.py /safe/place
```

It exits 0 when a backup succeeded, 1 when it failed and 3 when the previous run is still going. It writes `ROOT/status.json`, and it records every run in the stack's database (the `backup_runs` table), so nothing has to be running when the backup does and a restart of any process loses nothing. A run is written when it starts and its heartbeat is kept fresh while it works; the next run marks one that was killed as `interrupted`. The worker turns the table into metrics (`rag_backup_*`, one set for `backup` and one for `restore-drill`): the last success time, the latest state, size, object count, duration, whether it was verified, and the age of the heartbeat of a run still going. The check against the manifest is not a restore: run the restore drill below from time to time.

If the database cannot be reached, the backup cannot be taken either: the run fails, `status.json` says why, and `BackupOverdue` fires when no backup has succeeded for 26 hours (while the worker cannot reach the database `DependencyDown` fires at once).

| Alert | Means |
|---|---|
| `BackupFailed` | the latest run failed or was interrupted |
| `BackupOverdue` | no backup has succeeded for more than 26 hours |
| `BackupNeverSucceeded` | none has ever succeeded on this stack (after 26 hours) |
| `BackupStalled` | a run is marked running but has not reported for two hours |
| `BackupNotVerified` | the latest success was not checked against its manifest |
| `RestoreDrillFailed`, `RestoreDrillOverdue` | see [restore drill](#restore-drill) |

## Backup failed or overdue

1. Read `ROOT/status.json`: `error` has the last failure and `last_success_at` the last good backup. The older backups are untouched.
2. `SELECT kind, state, backup_name, started_at, finished_at, error FROM backup_runs ORDER BY started_at DESC LIMIT 10;` shows the history, including interrupted runs.
3. Common causes: the stack was down (`dependency` errors from `pg_dump`), the object store was stopped, the disk is full, or the scheduler did not run. Fix that, then run the script by hand.
4. Do not delete older backups by hand until a new one has succeeded.
5. A run that was killed leaves a half-written directory without a manifest. The next run removes it before it starts, and records the dead run as `interrupted`. It is never counted as a backup.
6. After a restore from backup, a run that was going when the dump was taken is recorded as interrupted by the restore itself; the next backup clears any alert it raised.

## Restore drill

`uv run python scripts/restore_drill.py ROOT` restores the newest backup into a separate, empty stack with its own volumes, ports and fresh secrets, so it cannot reach the real one, and checks it: the backup still matches its manifest; every object a document refers to is present and intact, read back with the read-only keys; the schema revision is the manifest's; each counted table holds between the rows counted just before and just after the dump; no ready version lacks chunks and no chunk lacks a vector; the store holds exactly the objects the manifest lists. It removes its volumes at the end and records the result in `backup_runs` as a `restore-drill`. Run it monthly and after changing the backup or storage layout.

`RestoreDrillFailed` means the latest drill failed, so the backups are not known to be restorable: read its output, fix the cause (a missing key for a trust group, a damaged dump, a schema change that the restore does not handle) and run it again. `RestoreDrillOverdue` means none has succeeded for 35 days.

## Rights narrowed or document withdrawn

Reconciliation of rights found that a document's licence now allows less, or that arXiv withdrew it.

1. The decision and its history are in `document_rights` and `rights_events`. `SELECT kind, licence_before, licence_after, revoked FROM rights_events WHERE external_id = '...' ORDER BY id`.
2. Actions still to be applied are in `document_rights.pending_actions`. They are applied again by the next run of the deletion step; they are never dropped.
3. If they stay pending, the downstream sink is failing: check its logs (`deletion propagation failed`). Fix the cause; do not clear the column by hand.
4. Cached answers that quoted the document must be invalidated. A document that was quoted to users before the change cannot be recalled.

## Content is refused for an arXiv paper

`content-rights-denied` names each refused use and the reason.

- "special arrangement": arXiv content is denied until an arrangement is recorded. This is expected by default.
- "not recognised", "no licence", "not a usable URI", "more than one licence": the evidence is unusable; the paper is metadata-only. Do not edit the decision. If arXiv's record is wrong, ask the submitter or arXiv.
- "verified for v2, not v1": the licence of an older revision was never verified. Use the newest revision.
- A licence like CC BY-NC-ND: stored unchanged but not extracted, embedded or indexed.
