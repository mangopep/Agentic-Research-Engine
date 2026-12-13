# Observability

!!! info "Status: partly implemented"
    The API and worker emit JSON logs, HTTP, source, storage and operations metrics, and request traces, with a collector, Prometheus, Grafana and alert rules in an optional Compose profile, and Jaeger in a separate opt-in profile ([runbooks](runbooks.md)). Durable job/backlog and scheduler-failure gauges are implemented. Model and retrieval signals, log collection, Langfuse, and Airflow-native scheduler metrics remain open. Alert notification delivery to a local receiver is tested; delivery to a real chat tool or pager is not. Grafana is AGPL-3.0 software, run unmodified from its own image and not distributed with this project.

## Logging, implemented

- One JSON object per line: `time`, `level`, `logger`, `message`, fields passed with `extra`, `request_id`, `correlation_id` and `exception`.
- Identifiers are local to each task and thread. Incoming ones are accepted only if short and made of letters, digits, `.`, `_` or `-`.
- Warnings and uncaught exceptions, including those in threads, go through the same handler.
- If a record cannot be formatted, only its level, logger and source location are written, never its raw arguments.

### What redaction covers

| Covered | How |
|---|---|
| Configured secrets, plain or escaped by `repr` or JSON | Removed from every part of the line, including keys, field names and tracebacks |
| Values of fields named like secrets (`password`, `api_key`, `access_token`, `authorization`, `cookie`, `dsn`) | Hidden at any depth |
| Bearer and basic tokens, passwords in URLs, `name=value` and quoted forms | Pattern match in text |

### What it cannot cover

Redaction is a safety net, not a guarantee. It does **not** protect:

- a secret it was not told about that has no recognisable label, or sits under an unusual field name
- an encoded, hashed, truncated or split form of a secret, such as base64, or one escaped more than once
- document, question or answer text, and personal data
- text after the first value of a list, such as later cookies in a header
- output that bypasses this handler: `print`, other handlers, loggers with their own handlers and `propagate` off, subprocesses, interpreter crashes, or failures before logging is configured

Do not log secrets or content.

```mermaid
flowchart LR
    api[API] --> col[OpenTelemetry Collector]
    worker[Worker] --> col
    col --> prom[(Prometheus)] --> graf[Grafana]
    col --> traces[(Trace store)] --> graf
    col -.optional.-> lf[Langfuse]
    api --> logs[Structured logs]
    worker --> logs
```

Telemetry is optional at run time. If the collector is unavailable, requests continue and telemetry is dropped.

## Signals

| Signal | Contents |
|---|---|
| Logs | JSON lines: time, level, event, request or job ID, trace ID, error type |
| Metrics | Request rate, errors, latency; queue depth and oldest job age; job outcomes; model latency and tokens; degraded and insufficient-evidence rates |
| Traces | One span per stage: retrieval, store check, model call, tool call, agent step |

The worker periodically publishes durable operations state: open Airflow task failures and their age,
job counts by state, oldest due queued-job age, pending rights actions, source checkpoint ages and
the latest storage reconciliation result. Prometheus alerts cover open task failures, dead jobs,
pending rights actions, stale checkpoints, failed reconciliation, missing objects and dependency or
storage failures. Alerts are visible in Prometheus and Grafana. The observability profile also runs
Alertmanager, which groups and de-duplicates them. By default it sends nothing: set
`RAG_ALERTMANAGER_CONFIG` to your own copy of `deploy/observability/alertmanager.webhook.example.yaml`
to send them to a webhook you choose. Delivery is tested against a local receiver
(`tests/integration/test_alert_delivery.py`): one firing notification while the alert stays active,
then one resolved notification. Delivery to a real chat tool or pager has not been tested.

Metric labels have bounded values. Never use user, document or request IDs as labels.

## AI observability

Per request or run: model and prompt versions, retrieved chunk IDs and ranks, grading decisions, citation verdict, token counts and time to first token. This is enough to explain *why* an answer happened without storing its text.

## Privacy

Question, passage and answer text are **not** recorded by default. An operator can enable content capture for a limited period, with retention and access controls. Logs never contain secrets or authorization headers.

## Langfuse

An optional integration, not built until needed. A self-hosted installation needs several extra services, too heavy to require on one machine. Traces use OpenTelemetry, so it remains one exporter among others. See [ADR 0006](../adr/0006-opentelemetry-first.md).

## Dashboards

Grafana is provisioned from files with two dashboards: **RAG engine overview** (API traffic, latency, firing alerts, reconciliation) and **Ingestion and automation** (dead jobs, open task failures, pending rights actions, job states, backfill windows, checkpoint age, source requests, storage operations, bytes downloaded, dependencies). Both read only from Prometheus. At the last acceptance run, 12 of the 13 panels of the second one showed data; the 13th, the list of firing alerts, was empty because nothing was firing.

## Alerts

Alerts are added with the metrics they use, each with a short runbook. Thresholds and service level objectives come from measured behaviour, not guesses.
