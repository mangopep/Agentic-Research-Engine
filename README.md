# Agentic Research Engine

A free, self-hostable engine for retrieval-augmented generation (RAG) and agents that answers questions from your documents with cited, traceable evidence. Research papers are its first application, not its limit.

> No release has been published yet. This README describes the system's design.

[Goals](#goals) · [Architecture](#architecture) · [Domains and providers](#domains-and-providers) · [Deployment](#deployment) · [Security](#security-and-privacy) · [Contributing](#contributing) · [License](#license)

## Why

Finding answers across many long documents is slow. General-purpose chat assistants can state unsupported claims, hide their sources and require sending data to a third party. The aim here is research assistance you can inspect, adapt and run on hardware you control.

## Goals

- Answer from retrieved passages, cite them, and say when evidence is insufficient.
- Serve new domains through configuration and adapters, without changing the engine.
- Run core functions locally with no mandatory paid service.
- Recover from failures without losing or duplicating data.
- Make retrieval and answer quality measurable and reproducible.

**Out of scope:** model training, a hosted multi-tenant service and unrestricted autonomous agents.

Core functions depend only on software you can run yourself. Commercial providers are optional adapters. Model weights and source documents carry their own licenses, which operators must check.

## Principles

| Principle | In practice |
|---|---|
| Domain-neutral engine | No source, subject or document type is assumed by shared code |
| Modular monolith | One codebase, run as an API process and a worker process |
| Dependencies point inward | Core code imports no framework, database or vendor SDK |
| Plug-and-play | Typed ports, selected by configuration, verified by contract tests |
| One source of truth | Stored records and raw files are authoritative; the search index is rebuildable |
| Bounded execution | Requests and agent runs have step, time and token limits |
| Explicit failure | Degraded results are labelled; errors are never reported as empty results |
| No speculative abstraction | A port exists only where a real second implementation or test needs it |

## Architecture

### Engine and applications

```mermaid
flowchart TB
    apps[Entry points<br/>API · CLI · worker]
    packs[Domain packs<br/>research papers first]
    adapters[Adapters<br/>sources · parsers · models · storage · telemetry]

    subgraph engine[Reusable engine]
        services[Services<br/>ingest · retrieve · generate · agent · evaluate]
        core[Core<br/>document model and ports]
        services --> core
    end

    apps -->|use| services
    apps -->|load| packs
    apps -->|wire| adapters
    packs -->|configure and extend| engine
    adapters -->|implement ports| core
```

Arrows between code modules show dependencies. The engine never imports a domain pack or an adapter.

| Module | Contains | May depend on |
|---|---|---|
| `engine/core` | Document model, ports, policy interfaces | Standard library and validation types |
| `engine/services` | Use cases and agent runtime | `engine/core` |
| `adapters` | Provider implementations | `engine/core` and vendor libraries |
| `domains/<name>` | Configuration, schemas, prompts, policies, workflows, tools, evaluation data | `engine` |
| `apps` | Composition: loads a domain pack and wires adapters | All of the above |

Adapters do not import each other or any domain pack. Automated import checks are to enforce these rules.

### Runtime services

```mermaid
flowchart LR
    user([Client]) --> api[API and CLI]
    sources[(Data sources)] --> worker[Ingestion worker]
    api --> pg[(PostgreSQL<br/>records · jobs · agent state)]
    worker --> pg
    worker --> files[(File store<br/>raw documents)]
    api --> os[(OpenSearch<br/>keyword and vector index)]
    worker --> os
    api --> models[Ollama<br/>generation and embeddings]
    worker --> models
    api --> otel[OpenTelemetry collector]
    worker --> otel
```

### Shared document model

Every source is converted to the same shape:

| Field | Purpose |
|---|---|
| Collection | Isolates one domain or dataset from another |
| Source identity and version | Idempotent updates and deletion |
| Content blocks with locators | Chunking, and citations to a page, section, URL or record |
| Metadata | Validated against a schema the domain declares |
| Access labels | Filtering results by what the caller may read |

### Ingestion

```mermaid
flowchart LR
    trigger[Schedule or request] --> queue[(Job queue)]
    queue --> fetch[Source adapter<br/>fetch]
    fetch --> parse[Parser<br/>normalise]
    parse --> chunk[Chunking strategy]
    chunk --> embed[Embed]
    embed --> index[Index]
    index --> publish[Publish version]
```

- Jobs are idempotent and use leases. A failed stage is retried a limited number of times, then recorded as failed.
- A document's new version becomes visible before the old one is removed.
- Deletions and permission changes at the source are propagated.
- Records carry parser, chunker and embedding model versions.
- Full rebuilds write a new index and switch an alias when complete.

### Retrieval and generation

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant R as Retrieval
    participant S as Search index
    participant M as Model provider
    C->>A: Question and filters
    A->>R: Retrieve with caller permissions
    R->>M: Embed question
    R->>S: Keyword and vector search
    S-->>R: Passages fused by rank
    R-->>A: Passages with locators
    A->>M: Prompt within token budget
    M-->>A: Tokens
    A-->>C: Stream marked as unverified
    A->>A: Check citations against passages
    A-->>C: Verification result and sources
```

The default strategy combines BM25 and vector search with Reciprocal Rank Fusion. A citation check confirms that a cited passage was retrieved, not that it supports the claim; support is measured by evaluation.

### Agent execution

```mermaid
flowchart TD
    q[Question] --> policy{Domain policy<br/>allows it?}
    policy -- no --> decline[Decline with reason]
    policy -- yes --> retrieve[Retrieve]
    retrieve --> grade{Enough relevant<br/>passages?}
    grade -- yes --> generate[Generate]
    grade -- no --> budget{Budget left?}
    budget -- yes --> rewrite[Rewrite query]
    rewrite --> retrieve
    budget -- no --> insufficient[Report insufficient evidence]
    generate --> cite{Citations valid?}
    cite -- yes --> answer[Cited answer]
    cite -- no --> insufficient
```

This is the default workflow. A domain supplies the policy and prompts, or registers its own workflow.

- **State:** checkpointed after each step, so runs can resume or be cancelled.
- **Tools:** typed, allow-listed, time-limited and audited. Read-only unless granted more; side effects need an idempotency key.
- **Memory:** conversation and run state, scoped to its owner, with retention limits.
- **Evaluation:** versioned datasets and criteria per domain for retrieval, grounding and latency.

## Domains and providers

A **domain pack** holds everything specific to one use case: source and parser selection, extraction and chunking settings, metadata schema, retrieval profile, prompts, tools, policies and evaluation criteria. Adding a domain should mainly need configuration, plus an adapter when a new kind of source or format is involved. Custom code in a pack runs with the application's privileges and must be trusted.

The research pack uses an arXiv source, PDF parsing and section-aware chunking. A local-file source provides a second, lightweight path to check that nothing research-specific has leaked into the engine. Websites, APIs, databases and enterprise document systems fit the same source port.

| Port | Default adapter |
|---|---|
| Data source | arXiv, local files |
| Document parser | Docling |
| Embedding and generation models | Ollama |
| Search index | OpenSearch |
| File store | Local filesystem |
| Records, job queue and checkpoints | PostgreSQL |
| Telemetry | OpenTelemetry |

Adapters declare their capabilities, such as embedding dimension and context length. Changing the embedding model requires re-indexing.

## Technology choices

| Technology | Why | Trade-off |
|---|---|---|
| Python 3.12 | Mature parsing and model libraries | CPU-bound work needs separate processes |
| FastAPI | Typed validation, async and streaming | Blocking calls must be isolated |
| Docling | Preserves document structure | Heavy dependencies and memory use |
| PostgreSQL with Alembic | One service for records, jobs and checkpoints, with versioned schema changes | Limited queue throughput |
| OpenSearch | Keyword and vector search in one engine | Significant memory use |
| Ollama | Local and offline models | Speed and quality limited by hardware |
| LangGraph | Explicit agent graphs with checkpoints | Framework dependency, kept behind the agent runtime |
| OpenTelemetry | Vendor-neutral telemetry | Needs a backend to explore data |
| uv and Docker Compose | Reproducible local setup | Single host by default |

A response cache and other services are added only when measurements justify them.

## Deployment

The same container images and configuration schema are intended for every environment. These mappings are design targets and depend on each provider's versions and features.

| Need | Local | AWS | Azure |
|---|---|---|---|
| API and worker | Docker Compose | ECS or EKS | Container Apps or AKS |
| PostgreSQL | Container | RDS for PostgreSQL | Database for PostgreSQL |
| OpenSearch 2.19 or later | Container | OpenSearch Service | Self-managed on AKS |
| Raw files | Local volume | S3, with an adapter | Blob Storage, with an adapter |
| Models | Ollama | Ollama on GPU compute | Ollama on GPU compute |
| Secrets | Uncommitted environment file | Secrets Manager | Key Vault |

Cloud resources can incur charges.

## Reliability and observability

| Failure | Response |
|---|---|
| Embedding model unavailable | Fall back to keyword search and label the result |
| Search index unavailable | Return a service-unavailable error |
| Generation too slow or unavailable | Stop at the deadline and return an error |
| Worker stops mid-job | The lease expires and the job is retried |
| Telemetry unavailable | Continue and drop telemetry |

Stored records and raw files are backed up, and restores are exercised. Traces, metrics and structured logs share a request identifier. Agent runs record decisions, tool calls, latency and token use. Service level objectives are set from measurements.

## Security and privacy

- API authentication, rate limits and collection-level authorisation.
- Permission filters are applied during retrieval, before any text reaches a model.
- Services listen locally by default, with no default passwords. Secrets are never committed or logged.
- Source content is untrusted input and cannot grant tools or permissions.
- Fetching is limited by destination, size and type, including blocks on private network addresses for web sources.
- Question and document text stays out of telemetry unless an operator enables it.
- Conversation data can be deleted, and retention is configurable.
- With local providers, questions are not sent to external model services. Remote data sources are still contacted.

## Repository layout

```text
apps/{api,worker}/
src/rag_engine/
  engine/{core,services}/
  adapters/
domains/research/
tests/{unit,contract,integration,e2e,eval,security}/
notebooks/                experiments by engineering concept
docs/                     design, decisions and operations
infra/                    local deployment
```

## Engineering standards

- [Conventional Commits](https://www.conventionalcommits.org/) and [Semantic Versioning](https://semver.org/).
- Formatting, linting, type checks and tests pass before merge.
- Unit, contract, integration, end-to-end, evaluation, security, load and failure-injection testing.
- Secret scanning, static analysis and dependency auditing.
- Architecture Decision Records for significant decisions.

Detailed design, decision records and operating guides belong in `docs/`. The HTTP API is described by an OpenAPI schema generated from the code.

## Contributing

Open an issue before a substantial change. Keep pull requests focused, include tests and documentation, and explain the reasoning. Never include secrets, private data or material you may not redistribute.

## Code of Conduct

Be respectful, assume good faith and keep criticism about the work. A formal policy based on the [Contributor Covenant](https://www.contributor-covenant.org/) will be published with a reporting contact.

## Security policy

Do not report vulnerabilities in public issues, pull requests or discussions. Report them privately through [GitHub security advisories](https://github.com/mangopep/Agentic-Research-Engine/security/advisories/new), with affected versions, reproduction steps and impact. Please allow time for a fix before disclosure.

## License

Licensed under the [Apache License 2.0](LICENSE).

## Acknowledgments

Built on the work of the FastAPI, PostgreSQL, OpenSearch, Docling, Ollama, LangGraph and OpenTelemetry communities.

Thank you to arXiv for use of its open access interoperability. This project is not affiliated with or endorsed by arXiv. Use of arXiv must follow its terms, including rate limits and each paper's license.
