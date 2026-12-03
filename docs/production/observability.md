# Observability

!!! info "Status: partly implemented"
    JSON logging, request identifiers and redaction exist as a library. Metrics, traces and the collector do not.

## Logging, implemented

- One JSON object per line: `time`, `level`, `logger`, `message`, fields passed with `extra`, `request_id`, `correlation_id` and `exception`.
- Identifiers are local to each task and thread. Incoming ones are accepted only if short and made of letters, digits, `.`, `_` or `-`.
- Redaction hides configured secrets, fields with secret-like names, bearer tokens, passwords in URLs and `key=value` secrets, including in tracebacks.

Redaction is a safety net with limits: it cannot recognise an unlabelled secret it was not told about, a secret under an unusual field name, or document content. Do not log those.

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

Metric labels have bounded values. Never use user, document or request IDs as labels.

## AI observability

Per request or run: model and prompt versions, retrieved chunk IDs and ranks, grading decisions, citation verdict, token counts and time to first token. This is enough to explain *why* an answer happened without storing its text.

## Privacy

Question, passage and answer text are **not** recorded by default. An operator can enable content capture for a limited period, with retention and access controls. Logs never contain secrets or authorization headers.

## Langfuse

An optional integration, not built until needed. A self-hosted installation needs several extra services, too heavy to require on one machine. Traces use OpenTelemetry, so it remains one exporter among others. See [ADR 0006](../adr/0006-opentelemetry-first.md).

## Alerts

Alerts are added with the metrics they use, each with a short runbook. Thresholds and service level objectives come from measured behaviour, not guesses.
