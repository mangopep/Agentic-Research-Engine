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
3. `permission-denied`: the store was started before a key in `.secrets/` changed (restart it), or the clocks of the client and the store differ by more than a few minutes. Compare `date -u` on the host with `docker compose exec objectstore date -u`. After a laptop sleeps, restart Docker if its clock lags.
4. `integrity-error`: the stored content no longer matches its name. Do not use it. Store the original file again, which replaces the damaged copy.

## Stored object missing

A document is recorded but its content is gone. Reconciliation reports the collection and keys in its log.

1. Stop and check the store's volume before changing anything. Do not delete volumes or records.
2. Restore the store from a backup, or ingest the documents again. Storing the same bytes recreates the same key.
3. Run reconciliation again. It exits with status 0 when nothing is missing.

```bash
docker compose --profile app run --rm worker python -m rag_engine.apps.reconcile --secrets-dir /run/secrets
```
