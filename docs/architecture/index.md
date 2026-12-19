# Architecture Overview

!!! info "Status: target design"
    The [package boundaries](modules.md), a minimal API and worker, and PostgreSQL connectivity exist. The rest of the runtime described here is not built.

## Goals that shape the design

- Answers cite retrieved passages and say when evidence is insufficient.
- A new domain needs configuration and, at most, adapters. The engine does not change.
- Core functions run on one machine with no mandatory paid service.
- A crash or outage never silently loses or duplicates data.

Not goals: model training, a hosted multi-tenant service, unrestricted autonomous agents, high availability on a single host.

## System context

```mermaid
flowchart LR
    reader([User or client program])
    operator([Operator])
    system[Agentic Research Engine]
    sources[(Document sources<br/>arXiv, local files)]
    models[Model runtime<br/>Ollama]
    telemetry[Telemetry backends]

    reader -->|questions| system
    system -->|cited answers| reader
    operator -->|configures, observes| system
    system -->|fetches| sources
    system -->|prompts, embeddings| models
    system -->|traces, metrics, logs| telemetry
```

## Components

One codebase runs as two processes. The API answers requests. The worker does slow, retryable work. They share PostgreSQL, the file store and the search index, and never call each other.

```mermaid
flowchart TB
    client([Client])
    subgraph app[Application: one image, two processes]
        api[API process]
        worker[Worker process]
    end
    pg[(PostgreSQL<br/>records, jobs, run state)]
    files[(File store<br/>raw documents)]
    os[(OpenSearch<br/>keyword and vector index)]
    ollama[Ollama]
    source[(Sources)]

    ui[Web UI]
    client --> ui
    ui --> api
    client --> api
    api --> pg
    api --> os
    api --> ollama
    worker --> pg
    worker --> files
    worker --> os
    worker --> ollama
    worker --> source
```

| Component | Responsibility | Owns |
|---|---|---|
| Web UI | Chat, citations, knowledge base, ingestion, evaluation, feedback, health; built into the image, calls only the public API | No state beyond the session |
| API | Authentication, validation, retrieval, generation, agent runs | No durable state |
| Worker | Fetch, parse, chunk, embed, index, delete, reconcile | No durable state |
| PostgreSQL | Source of truth | Documents, versions, chunks, jobs, runs, conversations |
| File store | Original bytes | Raw documents, addressed by content hash |
| OpenSearch | Search | A derived index that can be rebuilt. Indexing is implemented; queries are not |
| Ollama | Inference | Model files |

## Layers

```mermaid
flowchart TB
    apps[apps<br/>wiring and entry points]
    packs[domains<br/>one pack per domain]
    adapters[adapters<br/>one per provider]
    services[engine.services<br/>use cases]
    core[engine.core<br/>document model and ports]

    apps --> adapters
    apps --> packs
    apps --> services
    packs --> services
    packs --> core
    adapters --> core
    services --> core
```

Services depend on ports (interfaces) in `engine.core`. Adapters implement them. Only `apps` knows which implementation is in use. See [modules and boundaries](modules.md).

## Data flow

The write path runs in the worker, asynchronously:

```mermaid
flowchart TB
    s[(Source)] --> fetch[Fetch] --> raw[(Raw file)]
    raw --> parse[Parse] --> chunk[Chunk] --> rec[(Chunk records)]
    rec --> embed[Embed] --> idx[(Search index)]
```

The read path runs in the API, while the client waits:

```mermaid
flowchart TB
    q([Question]) --> retrieve[Retrieve] --> check[Check version and access] --> gen[Generate] --> cite[Verify citations] --> a([Answer])
    idx[(Search index)] --> retrieve
    rec[(Chunk records)] --> check
```

## Key trade-offs

| Choice | Gain | Cost | Record |
|---|---|---|---|
| Modular monolith, two processes | Simple to run, test and change | Parts scale together | [ADR 0001](../adr/0001-modular-monolith.md) |
| PostgreSQL for records, queue and state | One durable service to operate and back up | Limited queue throughput | [ADR 0002](../adr/0002-postgresql-source-of-truth.md) |
| OpenSearch as derived index | Keyword and vector search together | Memory-hungry second store to keep in step | [ADR 0003](../adr/0003-opensearch-derived-index.md) |
| Local models first | Private, free, offline | Slower and weaker than large hosted models | [ADR 0004](../adr/0004-local-models-first.md) |
| LangGraph in an adapter | Checkpoint and resume without building them; engine stays framework-free | A sizeable dependency | [ADR 0005](../adr/0005-agent-orchestration.md) |
