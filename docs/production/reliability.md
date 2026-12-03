# Reliability

!!! info "Status: partly implemented"
    A PostgreSQL outage makes readiness fail and recovers without a restart, and both processes stop cleanly. The rest is target design.

## Failure modes

| Failure | Response | Visible as |
|---|---|---|
| Embedding model down | Keyword search only | Result marked degraded |
| Generation model down or too slow | Stop at the deadline | Error, never a partial answer shown as complete |
| Search index down | Fail the request | 503 with retry guidance |
| PostgreSQL down | Fail requests; readiness fails | 503 |
| Source down or rate limiting | Back off and retry the job | Job delayed |
| Worker crash | Lease expires, job reclaimed | Higher attempt count |
| API crash mid-run | Run resumes from checkpoint | Delayed result |
| Disk full | Stop writes, keep reads where safe | Alert, failed jobs |
| Telemetry down | Drop telemetry | Gap in dashboards |
| Corrupt or hostile document | Mark failed, continue others | Job `dead` with reason |

An error is never reported as "no results".

## Timeouts and retries

- Every network and model call has a timeout, within an overall request deadline.
- Retry only transient errors, only for operations safe to repeat, with exponential backoff, jitter and a small attempt limit.
- Retry in one layer only, so retries do not multiply.
- After repeated failures, stop calling a dependency briefly and fail fast.

## Idempotency

| Operation | Made repeatable by |
|---|---|
| Ingestion job | Unique job key and content hash |
| Index write | Deterministic chunk ID |
| API request creating work | `Idempotency-Key` |
| Tool with side effects | Idempotency key stored with the run |

## Overload and shutdown

Concurrency to the model runtime is limited; excess requests are rejected early instead of queued without bound. On shutdown, the API stops accepting requests and finishes or cancels those in progress; the worker stops claiming jobs and releases leases.

## Limits of a single host

The local deployment has no high availability: a host failure stops the service. The design aims for correct recovery, not continuous service.
