# User Interface Design

!!! info "Status: target design"
    No user interface exists yet. This page is the design the implementation must meet. Requirements: REQ-54, REQ-56, REQ-70 to REQ-82 in [Product Requirements](../reference/requirements.md).

## Principles

- **One source of truth.** The interface shows what the API returns and nothing else. It holds no answers, metrics, documents or statuses of its own, and has no success state that the API did not report.
- **Same contract for every client.** The interface uses the public API described in [API Contracts](api.md). A capability the interface needs is added to the API first, with its contract test.
- **Self-contained.** It is built into the application image and served with it. It loads no script, font or style from another host and works with a strict content security policy.
- **Failures are visible.** Loading, empty, failed, degraded and unauthorised states are designed screens, not blank panels.
- **Incremental.** Each screen ships with its API endpoints and browser tests. A screen whose endpoints are missing is not built.

The framework is chosen in a decision record before implementation. The constraints above and browser testability with Playwright decide it.

## Screens and the API behind them

| Screen | Shows | API (planned unless noted) | Requirement |
|---|---|---|---|
| Sign in | Credentials form, session state, role | `POST /v1/session`, `DELETE /v1/session` | REQ-76 |
| Research chat | Conversation, streamed answer, abstention reason, stop | `POST /v1/answers` (stream), `GET /v1/conversations/{id}`, `DELETE /v1/answers/{id}` | REQ-70 |
| Citation view | Passage, document, version, page or section, supporting span, verification result | `GET /v1/passages/{chunk_id}` | REQ-71 |
| Knowledge base | Collections, documents, versions, rights state, upload, delete | `/v1/collections`, `/v1/collections/{id}/documents`, `POST /v1/collections/{id}/ingestions` | REQ-72 |
| Ingestion | Runs, per-document stage, failures with reason, retry | `GET /v1/ingestion-runs`, `GET /v1/jobs/{id}`, `POST /v1/jobs/{id}/retry` | REQ-73 |
| Evaluation | Runs, versions, metrics, comparison with a baseline | `GET /v1/evaluation-runs`, `GET /v1/evaluation-runs/{id}` | REQ-74 |
| Feedback | Rating and note on an answer | `POST /v1/answers/{id}/feedback` | REQ-56 |
| System health | Dependencies, queues, latency, errors, alerts | `GET /v1/system/status` | REQ-75 |

## Answer streaming in the interface

The interface renders a claim only after the API has verified it, as REQ-25 requires. The event sequence in [API Contracts](api.md#streaming-events) therefore carries claims, not raw tokens. The interface shows progress (retrieving, generating, verifying) from status events and appends each verified claim with its citations. It treats a stream without `done` as incomplete and says so. Closing the page or pressing stop cancels the server-side generation.

## Authentication and isolation

The session cookie is `HttpOnly`, `Secure` and `SameSite=Strict`. State-changing calls carry a CSRF token. Roles come from the API response, and the interface hides what a role cannot do but never relies on hiding: every call is authorised again by the API. A session that expires returns the person to sign-in without losing an unsent question.

## Rendering safety

Model output and document text are untrusted. They are rendered as text or through a sanitiser with a fixed allow-list, never as raw HTML. Links in answers are limited to citations the verifier accepted and to the source's recorded locator.

## Failure behaviour

| Condition | What the person sees |
|---|---|
| API unreachable | Offline banner, retry, no stale data presented as current |
| Dependency degraded | Degraded marker from the API response, answer limits stated |
| Generation fails mid-stream | Verified claims already shown stay, an error is shown, the answer is not marked complete |
| Insufficient evidence | The abstention reason and the closest sources, no invented answer |
| Rate limit | Wait time from the response header |

## Launch procedure

The guide in [Getting Started](../getting-started.md) takes a person from a fresh clone to a running application: prerequisites, one command to start the stack, one to load a documented sample collection, the address to open, a short list of questions with the expected kind of result, and commands to stop and clean up. It is written and verified at the same time as the first screen and is rerun from a clean clone at every acceptance.

## Acceptance

The browser suite, the pipeline acceptance and the evaluation run are described in [Testing](../production/testing.md#integrated-acceptance). The owner's manual acceptance is recorded before the milestone is closed.
