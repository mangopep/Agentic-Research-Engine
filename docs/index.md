# Agentic Research Engine

A free, self-hostable engine for retrieval-augmented generation (RAG) and agents that answers questions from your documents with cited, traceable evidence. Research papers are the first application. The engine itself is domain-independent.

## Start here

| You want to | Read |
|---|---|
| Run it | [Getting started](getting-started.md) |
| Understand what runs today | [How it works](how-it-works.md) |
| Understand every part in plain words | [System guide](system-guide.md) |
| Install a release | [Install](production/install.md) |
| See what each release contains | [Release history](releases/index.md) |
| See every product requirement and its state | [Requirements](reference/requirements.md) |

## Implementation status

Each page states which of these it describes:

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
| [Database schema, migrations and job queue](design/data.md) (no job producers yet) | Implemented |
| Release pipeline for images and Python packages | Implemented |
| [Object storage](design/storage.md): encryption, per-group keys, capacity handling, backup and restore, reconciliation | Implemented, with known gaps (memory growth question open, reconciliation under load not yet merged) |
| Sources: [local files, arXiv, PubMed Central](design/ingestion.md) and [content rights](adr/0013-content-rights-policy.md) | Implemented and tested on real services |
| Ingestion handler: rights check, download, store, keep permitted metadata | Implemented; not run by a scheduler yet |
| JATS extraction; PDF extractor comparison harness | Implemented; no PDF extractor chosen, no real-document evaluation yet |
| Scheduled automation with Airflow | In review; not yet accepted |
| Documentation site | Implemented |
| Chunking, embeddings, indexing, retrieval, generation, agents, user interface | Target design |
| Model and agent telemetry, cloud deployment | Target design |

## Go deeper

| You want to | Read |
|---|---|
| Understand the planned system | [Architecture overview](architecture/index.md) |
| See how code is organised and extended | [Modules and boundaries](architecture/modules.md), [domain packs and extensions](architecture/extensions.md) |
| Understand a subsystem | [Ingestion](design/ingestion.md), [retrieval and generation](design/retrieval.md), [agents](design/agents.md), [data](design/data.md) |
| Know why something was chosen | [Decision records](adr/index.md) |
| Contribute | [Contributing guide](https://github.com/mangopep/Agentic-Research-Engine/blob/main/CONTRIBUTING.md) |
