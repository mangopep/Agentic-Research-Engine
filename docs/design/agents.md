# Agents

!!! info "Status: target design"
    Not implemented.

An agent here is a **bounded, explicit workflow** with model-driven decisions at fixed points. It is not an open-ended loop that chooses its own actions.

## Default workflow

```mermaid
stateDiagram-v2
    [*] --> Scope
    Scope --> Declined: out of scope
    Scope --> Retrieve
    Retrieve --> Grade
    Grade --> Generate: enough relevant passages
    Grade --> Rewrite: not enough, budget left
    Grade --> Insufficient: not enough, no budget
    Rewrite --> Retrieve
    Generate --> Verify
    Verify --> Answered: citations valid
    Verify --> Insufficient: citations invalid
    Declined --> [*]
    Answered --> [*]
    Insufficient --> [*]
```

## Harness

The harness is the engine's step logic and budgets, executed by a runner behind the `WorkflowRunner` port: LangGraph is the [proposed runner](../adr/0005-agent-orchestration.md). Only the harness calls tools or models for a run.

| Concern | Rule |
|---|---|
| Steps | A node is a function from state to a state change and the next node |
| Budgets | Maximum steps, model calls, tool calls, tokens and wall-clock time per run |
| Failure | A failed grade or check **fails closed**: the run reports insufficient evidence or an error, never success |
| Cancellation | Checked between steps and passed to model and tool calls |
| Records | Every step stores inputs by reference, decision, latency and token use |

Relevance is graded per passage, not on all passages joined together, so one good passage is not lost among bad ones.

## Tools

- Declared with an input schema, side-effect flag, timeout and required permission.
- Allowed per domain pack and checked on every call, whatever the model asks for.
- Read-only by default. A tool with side effects needs an idempotency key and, where the domain requires it, human approval.
- Output is untrusted data, size-limited before it reaches a prompt.

## State, checkpoints and memory

| Kind | Lifetime | Stored in |
|---|---|---|
| Run state | One run | PostgreSQL checkpoint after each step |
| Conversation | Until deleted or expired | PostgreSQL |
| Long-term memory | Not planned | None |

A run resumes from its last checkpoint after a restart. A step may therefore execute twice, so model calls may be repeated and side effects must be idempotent. Checkpoints carry a workflow version; a run started under another version is ended with an explanation, not resumed blindly.

Long-term memory is left out: it raises privacy, correction and injection problems that no current requirement justifies.
