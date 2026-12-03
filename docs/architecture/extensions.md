# Domain Packs and Extension Contracts

!!! info "Status: target design"
    The packages `domains` and `adapters` exist and are empty. No interface on this page is implemented. Signatures are indicative.

## Domain-independent engine

The engine knows about collections, documents, blocks, chunks, queries, evidence and answers. It does not know about papers, authors, categories or any other subject. Whatever is specific to a use case lives in a **domain pack**.

## Document model

| Field | Purpose |
|---|---|
| `collection` | Isolates one dataset and its access rules |
| `source_id`, `external_id` | Stable identity at the source |
| `content_hash` | Detects change; makes updates idempotent |
| `blocks[]` | Text, table or code with a **locator**: page, section path, URL fragment or record key |
| `metadata` | Validated against the schema the domain declares |
| `access_labels` | Who may retrieve it |

Locators make citations checkable. A parser that cannot produce them must say so, and its citations point to the document only.

## Domain pack

```text
domains/<name>/
  pack.yaml        sources, parser, chunking, retrieval profile, limits
  schema.json      metadata schema
  prompts/         versioned prompt templates
  policy.py        scope and refusal rules (optional)
  tools.py         extra agent tools (optional)
  eval/            questions, expected evidence, thresholds
```

A pack is chosen by configuration at startup. It is trusted code with the application's privileges: install only packs you would run as a program.

| A new domain needs | When |
|---|---|
| Configuration, schema, prompts, evaluation data | Always |
| A source or parser adapter | A new kind of source or format |
| A tool or policy | Behaviour configuration cannot express |
| An engine change | Should never be needed; treat it as a design defect |

The planned research pack will use an arXiv source and section-aware chunking. A planned local-files pack is a second, deliberately plain domain, to catch research-specific assumptions.

## Ports

Ports are typed interfaces in `engine.core`.

| Port | Essential operations | Contract |
|---|---|---|
| `Source` | `list_changes(cursor)`, `fetch(ref)` | Resumable by cursor; reports deletions; respects rate limits |
| `Parser` | `parse(raw) -> blocks` | Deterministic for one version; bounded time, pages and memory |
| `Chunker` | `chunk(blocks) -> chunks` | Pure function; keeps locators; declares its version |
| `Embedder` | `embed_documents`, `embed_query` | Declares model, dimension and input limit |
| `Generator` | `generate(prompt, limits) -> stream` | Honours deadline, token limit and cancellation |
| `Reranker` | `rerank(query, passages)` | Optional; stable ordering for ties |
| `SearchIndex` | `upsert`, `delete`, `search(query, filters)` | Idempotent by chunk ID; applies filters inside the search |
| `Repository` | Documents, jobs, runs, conversations | Transactional; lease-safe job claiming |
| `BlobStore` | `put`, `get`, `delete` | Content-addressed and idempotent |
| `WorkflowRunner` | `start`, `resume`, `cancel`, `state` | Runs an engine-defined workflow; checkpoints each step; enforces the step limit |
| `Tool` | `name`, `input_schema`, `invoke` | Declares side effects, timeout and required permission |

Rules for every adapter:

- Translate provider errors into a small engine set: transient, permanent, rejected input.
- Declare capabilities instead of failing late.
- Pass the shared contract test suite for its port.

A port is added only when a real implementation or test needs it. `Reranker` stays unimplemented until evaluation shows it helps.

## Optional integrations

Neither is required, and neither is built. Each is added only when there is a demonstrated need.

| Integration | How it would attach | Core effect |
|---|---|---|
| Airflow | Calls the ingestion API to schedule or backfill; the built-in scheduler is turned off for those sources | None: no Airflow import or dependency |
| Langfuse | Receives OpenTelemetry data from the collector | None: configuration only |
