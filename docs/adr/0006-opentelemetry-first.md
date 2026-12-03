# 0006. OpenTelemetry first, Langfuse optional

**Status:** Proposed

**Implementation:** Not started.

## Context

Operators need to understand behaviour without running a large telemetry stack.

## Decision

Instrument with OpenTelemetry. Prometheus and Grafana are an optional profile; Langfuse is an optional integration, built when there is a demonstrated need.

## Alternatives

| Option | Why not |
|---|---|
| Langfuse as a required component | A self-hosted install adds several services, including a second database and object store |
| Logs only | No latency breakdown or trends |

## Consequences

Vendor-neutral and light by default. Fewer LLM-specific views without Langfuse.

**Revisit when:** Prompt and trace review becomes a routine need.
