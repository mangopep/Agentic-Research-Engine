# Ingestion

!!! info "Status: partly implemented"
    Only the source interface and the local directory source exist. Nothing calls them yet. Everything else is target design, and its numbers are starting points, not measured results.

## Sources, implemented

A source lists documents, then reads one at a time (`engine/core/sources.py`). The first is a local directory (`adapters/local_files.py`).

| Rule | Why |
|---|---|
| Only `.pdf`, `.md`, `.txt`; a `.pdf` must start like a PDF | Reject the unexpected early |
| Identifiers are relative paths; links are never followed | Nothing outside the directory can be read |
| 50 MiB per file, 10,000 files | Bounded memory and run time |
| More files than the limit, or an unreadable folder, is an error | A partial list would look like deletions |

Hidden files are ignored. Each read records when it happened, which orders document versions.

## Pipeline

```mermaid
sequenceDiagram
    participant W as Worker
    participant P as PostgreSQL
    participant S as Source
    participant F as File store
    participant M as Embedder
    participant I as Search index
    W->>P: Claim job (lease)
    W->>S: Fetch document
    W->>F: Store raw bytes by content hash
    W->>P: Record new version (pending)
    W->>W: Parse and chunk
    W->>P: Save chunks
    W->>M: Embed chunks in batches
    W->>I: Upsert by chunk ID
    W->>P: Make version active, queue cleanup (one transaction)
    W->>I: Delete previous version's chunks
```

Each stage records its result, so a retried job resumes instead of starting again. An unchanged content hash ends the job early.

## Extraction

- The first parser is Docling, run in a separate process with page, size, time and memory limits.
- OCR is off by default: it is slow and changes results.
- A document that cannot be parsed is marked failed with a reason. It is never indexed as empty.

## Chunking

- Split on document structure first (sections, paragraphs, tables), then by size.
- Size is measured in **tokens of the embedding model**, not words, so no chunk is silently truncated.
- Neighbouring chunks overlap. Initial values: about 400 tokens with 15 percent overlap.
- The heading path is added to each chunk's embedded text; locators point to the original content only.
- A chunk ID is derived from document version, chunker version and position, which makes writes repeatable.

## Indexing

- Each index records embedding model, dimension, parser and chunker versions.
- Changing the model or chunker builds a new index and switches an alias when it passes checks. The old index is kept until then.
- Deletion and permission changes at the source are jobs with higher priority than new content.

## Scheduling

A small scheduler in the worker will insert jobs on a schedule, using a unique key per source and time window so that duplicates are impossible. Airflow is not required: this pipeline is short and linear. It can later be an [optional integration](../architecture/extensions.md#optional-integrations) for pipelines with complex dependencies or backfills.
