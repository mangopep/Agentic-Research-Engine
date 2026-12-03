# Agentic Research Engine

A free, self-hostable engine for retrieval-augmented generation (RAG) and agents that answers questions from your documents with cited, traceable evidence. Research papers are the first application. The engine itself is domain-independent.

## Implementation status

No release has been published. Each page states which of these it describes:

- **Implemented:** exists in the repository and is tested.
- **Target design:** intended behaviour that is not built yet. Names, values and interfaces may change.

| Area | Status |
|---|---|
| Package boundaries and their enforcement | Implemented |
| Developer tooling, continuous integration, supply-chain checks | Implemented |
| Documentation build and checks | Implemented |
| API with health and version endpoints, authentication and request limits | Implemented |
| Worker process (no job types yet), PostgreSQL connectivity, local Compose stack | Implemented |
| HTTP and dependency metrics, request traces, alerts, dashboard, [runbooks](production/runbooks.md) | Implemented |
| Release automation (version proposals run; publishing never run) | Partly implemented |
| Ingestion, retrieval, generation, agents | Target design |
| Model and agent telemetry, cloud deployment, published releases and images | Target design |

## Where to start

| You want to | Read |
|---|---|
| Understand the system | [Architecture overview](architecture/index.md) |
| See how code is organised and extended | [Modules and boundaries](architecture/modules.md), [domain packs and extensions](architecture/extensions.md) |
| Understand a subsystem | [Ingestion](design/ingestion.md), [retrieval and generation](design/retrieval.md), [agents](design/agents.md), [data](design/data.md) |
| Know why something was chosen | [Decision records](adr/index.md) |
| Contribute | [Contributing guide](https://github.com/mangopep/Agentic-Research-Engine/blob/main/CONTRIBUTING.md) |
