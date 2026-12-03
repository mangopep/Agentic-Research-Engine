# 0005. LangGraph behind an orchestration adapter

**Status:** Proposed

**Implementation:** Not started.

## Context

Agent runs must be bounded, checkpointed, resumable and testable. The engine must stay independent of frameworks. That rule limits where a framework may live; it is no reason to rebuild what one already does well.

## Decision

Split the logic from its execution.

| Part | Where | Contains |
|---|---|---|
| Workflow definition and `WorkflowRunner` port | `engine.core` | State schema, steps, routes, budgets as plain types |
| Step logic | `engine.services` | Retrieval, grading, rewriting, verification, fail-closed rules |
| LangGraph runner | `adapters` | Turns a definition into a graph; checkpoints, resume, interrupts |
| Wiring | `apps` | Passes the definition to the chosen runner |

LangGraph types never appear outside its adapter. Token, time and tool budgets stay in the engine, so they hold with any runner. A contract test suite runs against the adapter and a minimal in-memory fake.

## Evaluation

A trial with LangGraph 1.2.25 and its in-memory checkpointer, with network access blocked, ran framework-free step functions in a graph: after an injected crash, only the failed step and later ones ran; a step limit stopped a loop; no network call was made. The PostgreSQL checkpointer was not tested.

| Criterion | LangGraph adapter | Own state machine |
|---|---|---|
| Checkpoint, resume, interrupts, branching | Provided | We design, build and prove each |
| Engine independence | Kept by the adapter boundary | Kept |
| Dependencies | About 40 packages, including `langsmith` | None |
| Behaviour under our control | Must follow LangGraph's replay model | Complete |
| Upgrade risk | Framework changes | Our own defects |

## Conditions before adoption

- `langgraph-checkpoint-postgres` depends on `psycopg`, which is LGPL-3.0. The [dependency policy](../development/dependencies.md) requires explicit maintainer review. If rejected, the adapter implements LangGraph's checkpoint interface on another driver.
- Hosted tracing stays disabled unless an operator turns it on.
- Resume after a process restart is verified against PostgreSQL.

## Consequences

Less code of our own for the hardest parts of the harness, at the price of a sizeable dependency in one adapter. A step interrupted by a crash runs again, so side effects must be idempotent.

**Revisit when:** the contract tests cannot be met, or the adapter grows larger than a runner of our own would be.
