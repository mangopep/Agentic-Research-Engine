# Runbooks

!!! success "Status: implemented"
    These match the alerts in `deploy/observability/alerts.yaml`. Alerts appear in Prometheus and on the dashboard; no notification channel is configured.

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

A process has sent nothing for two minutes.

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

## Requests rejected

The concurrency limit is reached. Check for slow requests first; they hold slots. Raise `RAG_LIMITS__MAX_CONCURRENT_REQUESTS` only if the host has spare capacity.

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

`scripts/scheduled_backup.py ROOT` makes `ROOT/backup-<UTC time>`, checks the dump and every object against the manifest, then removes the oldest backups beyond `--keep` (default 7). A failed run removes its own partial directory and leaves older backups alone. It writes `ROOT/status.json` and `ROOT/backup.prom`, and with `--pushgateway http://127.0.0.1:9091` it also sends the result to the monitoring stack.

```cron
15 2 * * *  cd /path/to/repo && python3 scripts/scheduled_backup.py /safe/place --pushgateway http://127.0.0.1:9091
```

It exits 0 when a backup succeeded, 1 when it failed and 3 when the previous run is still going. The check is not a restore: run the restore drill below from time to time.

## Backup failed or overdue

The alerts `BackupFailed`, `BackupOverdue` (no success for 26 hours) or `BackupNeverReported` fired.

1. Read `ROOT/status.json`: `error` has the last failure and `last_success_at` the last good backup. The older backups are untouched.
2. Common causes: the stack was down (`dependency` errors from `pg_dump`), the disk is full, or the scheduler did not run. Fix that, then run the script by hand.
3. If the pushgateway was down, `status.json` still tells the truth; the alert catches up at the next run.
4. Do not delete older backups by hand until a new one has succeeded.
5. A run that was killed leaves a half-written directory without a manifest. The next run removes it before it starts. It is never counted as a backup.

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
