# 0009. Enforced boundaries in one package

**Status:** Accepted

**Implementation:** Implemented.

## Context

The engine must stay independent of domains and providers, and review alone does not keep it so.

## Decision

Applications and domain packs live inside `rag_engine`. Import Linter and an allow-list test enforce direction.

## Alternatives

| Option | Why not |
|---|---|
| Top-level `apps` and `domains` folders | Not installable or checkable as one unit |
| Convention only | Erodes without notice |

## Consequences

Violations fail the build. Run-time imports are not detected.

**Revisit when:** Domain packs need to be distributed separately.
