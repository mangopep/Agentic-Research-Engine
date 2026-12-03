# 0001. Modular monolith with API and worker processes

**Status:** Accepted

**Implementation:** Package boundaries exist. The processes do not.

## Context

The system has interactive requests and slow background work, a small team and a single-host target.

## Decision

One package and one image, run as an API process and a worker process. Boundaries are enforced by import rules.

## Alternatives

| Option | Why not |
|---|---|
| Microservices | Network calls, distributed failures and deployment work without a scaling need |
| A single process | Parsing would stall requests and a parser crash would take down the API |
| Several packages in a workspace | Release and tooling overhead; import rules already give the boundaries |

## Consequences

Simple to develop and operate. Components cannot be scaled or deployed independently beyond the two processes.

**Revisit when:** A part needs a different scaling or release cycle.
