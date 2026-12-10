# API Contracts

!!! info "Status: partly implemented"
    The error format, health and version endpoints, authentication and request limits are implemented. The `/v1` endpoints, streaming and published OpenAPI schema are not, and those paths may change.

## Errors, implemented

Problem details ([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)), media type `application/problem+json`: `type`, `title`, `status`, `detail`, `retryable`, plus `instance` and `request_id` within a request, and `errors` or `retry_after_seconds` where relevant.

| `type` after `urn:rag-engine:error:` | Status |
|---|---|
| `invalid-input` | 422 |
| `authentication-required` | 401 |
| `permission-denied` | 403 |
| `not-found` | 404 |
| `conflict` | 409 |
| `payload-too-large` | 413 |
| `overloaded` | 429 |
| `dependency-unavailable` | 503 |
| `dependency-failed` | 502 |
| `deadline-exceeded` | 504 |
| `storage-not-configured` | 409 |
| `internal-error` | 500, with no internal detail |

## Access and limits, implemented

- Every path except `/health/live` and `/health/ready` requires `Authorization: Bearer <token>` when a token is configured. A token is mandatory unless the API listens on loopback only.
- Bodies over the size limit get 413, requests beyond the concurrency limit get 429 with `Retry-After`, and requests over the deadline get 504. Health endpoints are exempt.
- There is no per-client rate limit, TLS or authorisation by collection. Put a TLS proxy in front before exposing the API beyond one machine.
- Responses carry `X-Request-ID` and `X-Correlation-ID`. Safe values sent by the client are kept.
- `/docs` and `/openapi.json` are served only in the `development` environment, behind the same token.

## Endpoints

Only the first three exist. The rows below them are the target contract, including what the [user interface](ui.md) needs.

| Method and path | Purpose |
|---|---|
| `GET /health/live` | The process is running; checks no dependency |
| `GET /health/ready` | Required dependencies are usable |
| `GET /version` | Build version and commit |
| `POST /v1/search` | Ranked passages with locators |
| `POST /v1/answers` | Cited answer; streams with server-sent events if requested |
| `POST /v1/agent/runs` | Start a run; returns an ID |
| `GET /v1/agent/runs/{id}` | State, result and steps |
| `DELETE /v1/agent/runs/{id}` | Cancel |
| `POST /v1/collections/{id}/ingestions` | Queue ingestion |
| `GET /v1/jobs/{id}` | Job state |
| `POST /v1/jobs/{id}/retry` | Retry a failed job |
| `POST /v1/session`, `DELETE /v1/session` | Sign in and out |
| `GET /v1/conversations/{id}` | Conversation history |
| `DELETE /v1/answers/{id}` | Stop a running answer |
| `GET /v1/passages/{chunk_id}` | A cited passage with document, version and locator |
| `GET`, `POST /v1/collections`; `GET /v1/collections/{id}/documents` | Knowledge-base management |
| `GET /v1/ingestion-runs` | Ingestion runs and per-document stage |
| `GET /v1/evaluation-runs`, `GET /v1/evaluation-runs/{id}` | Stored evaluation reports |
| `POST /v1/answers/{id}/feedback` | Rating linked to the answer trace |
| `GET /v1/system/status` | Dependency, queue and alert state |

## Conventions

- JSON with typed schemas; unknown request fields are rejected.
- Errors use the format above and never include stack traces.
- Requests that create work accept `Idempotency-Key`.
- Lists use cursor pagination.
- Every response carries a request ID.
- Degraded results are marked in the response body.
- Breaking changes need a new path version. See [versioning](https://github.com/mangopep/Agentic-Research-Engine/blob/main/VERSIONING.md).

## Streaming events

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    C->>A: POST /v1/answers
    A-->>C: status (retrieving, generating, verifying)
    A-->>C: sources
    A-->>C: claim with citations (repeated, verified)
    A-->>C: done
```

An `error` event replaces `done` if generation fails. A client treats a stream without `done` as incomplete.

## API documentation

The OpenAPI schema will be generated from the code and published with this site, and a check will fail on unreviewed breaking changes. The [Python reference](../reference/python.md) is generated from docstrings today.
