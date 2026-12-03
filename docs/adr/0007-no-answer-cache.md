# 0007. No answer cache at first

**Status:** Proposed

**Implementation:** Nothing to implement until a cache is justified.

## Context

Repeated questions could be answered faster from a cache.

## Decision

Do not cache answers until measurements show a need.

## Alternatives

| Option | Why not |
|---|---|
| Exact-match cache keyed on the request | Serves stale answers after re-indexing and can ignore access rights |
| Semantic cache | Adds the risk of answering a different question |

## Consequences

No stale or leaked answers, and no extra service. Repeated questions cost full inference.

**Revisit when:** Measured repeated load. A cache key must then include index version, access scope, model and prompt versions.
