# How It Works

This page describes what runs today.

## Parts

```mermaid
flowchart LR
    you([You]) -->|127.0.0.1:8000| api[API]
    api --> pg[(PostgreSQL)]
    worker[Worker] --> pg
    migrate[Migration step] -->|schema| pg
    api -.optional.-> col[Collector]
    worker -.optional.-> col
    col --> prom[(Prometheus)] --> graf[Grafana]
    col -.opt in.-> jaeger[Jaeger]
```

| Part | Does | Code or config |
|---|---|---|
| API | Answers HTTP requests | `src/rag_engine/apps/api.py` |
| Worker | Watches the database. The ingestion handler exists but the worker does not run it yet; a scheduler will | `src/rag_engine/apps/worker.py` |
| Migration step | Creates the [database schema](design/data.md), then exits | `src/rag_engine/apps/migrate.py` |
| PostgreSQL | Database | `deploy/postgres/` |
| SeaweedFS | [Object storage](design/storage.md) for raw documents. The ingestion handler stores permitted documents here; no scheduled run does yet | `deploy/objectstore/` |
| Collector, Prometheus, Grafana | Metrics, alerts, dashboard | `deploy/observability/` |
| Jaeger | Request traces | `deploy/jaeger/` |

## Repository

```text
src/rag_engine/
  engine/core/       shared types, errors, limits (no frameworks)
  engine/services/   use cases: storage consistency, content rights, ingestion
  adapters/          PostgreSQL, S3 storage, local files, arXiv, PubMed Central, JATS
  domains/           per-subject packs (empty today)
  apps/              API, worker, settings, logging, telemetry
tests/               unit, architecture, tooling, docs, container tests
scripts/             developer and release tools
deploy/              database, collector, dashboard files
docs/                this site
compose.yaml         local stack
Makefile             every command; `make help` lists them
```

Code in `engine/` never imports `adapters/` or `apps/`. A check enforces this. See [modules](architecture/modules.md).

## One request

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Request guard
    participant H as Handler
    participant D as PostgreSQL
    C->>G: GET /version + token
    G->>G: request ID, token, limits, deadline
    G->>H: allowed
    H-->>G: response
    G-->>C: response + X-Request-ID
    C->>H: GET /health/ready (no token)
    H->>D: check
    H-->>C: 200 ok or 503 unavailable
```

| Request | Token | Answers |
|---|---|---|
| `GET /health/live` | No | The process runs |
| `GET /health/ready` | No | The database answers |
| `GET /version` | Yes | Version and commit |

Errors use [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem details. Interactive API pages exist only with `RAG_ENVIRONMENT=development`, at `/docs`.

## Start and stop

```mermaid
flowchart LR
    s[Read settings] -->|invalid| x[Exit 2 with the reason]
    s --> o[Open database pool] --> r[Serve]
    r -->|SIGTERM| d[Finish running work] --> c[Close] --> e[Exit 0]
```

The worker writes a heartbeat file while the database answers. Its health check reads that file.

## Networking

- All published ports listen on `127.0.0.1` only.
- Containers reach each other by service name.
- Jaeger is on a separate network. Only the collector shares it.
- The API does not provide TLS. Do not expose it to a network without a TLS proxy.

## Logs and telemetry

| Signal | Where |
|---|---|
| Logs | `docker compose logs api worker`, one JSON object per line |
| Metrics, dashboard, alerts | [Runbooks](production/runbooks.md#start-observability) |
| Traces | Off by default. [Opt in](production/runbooks.md#view-traces-opt-in) |

More: [observability](production/observability.md).

## Build, check, release

```mermaid
flowchart LR
    pr[Pull request] --> ci[Checks on 3 platforms<br/>container tests<br/>CodeQL] --> main[main] --> rel[Release PR] --> pub[Release,<br/>after approval]
```

Details: [CI](development/ci.md), [releases](production/release.md), [security](production/security.md).

## Troubleshooting

| You see | Do |
|---|---|
| `configuration error: ...` and exit 2 | Fix the named [setting](design/configuration.md) |
| `/health/ready` returns 503 | `docker compose ps postgres`, then `docker compose logs api` |
| 401 on `/version` | Send the token from `.secrets/rag_api_token` |
| Password authentication fails | The database volume was created with another password |
| Worker unhealthy | `docker compose logs worker` |
| Port already in use | Set `RAG_API_PUBLISHED_PORT` or `RAG_POSTGRES_PUBLISHED_PORT` |
| Setup fails | `make doctor` |

Recovery steps for alerts are in the [runbooks](production/runbooks.md). Database and document backup and restore exist as commands (see the [runbooks](production/runbooks.md)); nothing runs them on a schedule yet.
