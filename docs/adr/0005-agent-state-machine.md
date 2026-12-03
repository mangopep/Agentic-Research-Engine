# 0005. Engine-owned agent state machine

**Status:** Proposed

## Context

The workflow is small and must be bounded, checkpointed and testable. The engine may not import frameworks.

## Decision

A small explicit state machine in `engine.services`, with checkpoints through a repository port.

## Alternatives

| Option | Why not |
|---|---|
| LangGraph inside the engine | Breaks the rule that the engine has no framework dependency |
| LangGraph as an adapter | Possible, but the engine would still need its own workflow description, for little gain at this size |
| Free-form tool-calling loop | Hard to bound, test and audit |

## Consequences

Little code, full control of budgets and failure behaviour. We build checkpoint and resume ourselves and get no ecosystem features.

**Revisit when:** Workflows need parallel branches, nested graphs or human pauses that would be costly to build.
