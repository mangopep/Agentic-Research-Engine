# Ingestion

!!! info "Status: partly implemented"
    The source contracts, the local directory source and the arXiv source (discovery, metadata, secure streaming download) exist and are tested. Nothing calls them yet: orchestration is the next milestone. Everything else is target design, and its numbers are starting points, not measured results.

## Sources, implemented

A source lists documents, then reads one at a time (`engine/core/sources.py`). The first is a local directory (`adapters/local_files.py`).

| Rule | Why |
|---|---|
| Only `.pdf`, `.md`, `.txt`; a `.pdf` must start like a PDF | Reject the unexpected early |
| Identifiers are relative paths; links are never followed | Nothing outside the directory can be read |
| 50 MiB per file, 10,000 files | Bounded memory and run time |
| More files than the limit, or an unreadable folder, is an error | A partial list would look like deletions |

Hidden files are ignored. Each read records when it happened, which orders document versions.

## Source contracts

Defined in `engine/core/sources.py`; the reasoning is in [decision record 0012](../adr/0012-source-adapter-contracts.md). A source implements the capabilities it can do meaningfully.

| Capability | Operation | Local directory | arXiv |
|---|---|---|---|
| `DocumentSource` | `discover()`, `fetch(id)` whole | yes | no |
| `IncrementalSource` | `discover_since(checkpoint) -> Discovery` | no | yes |
| `StreamingSource` | `open(id, revision) -> DocumentDownload` | no | yes |

A `Discovery` yields `DocumentRef`s. Only after the last one has been read does it give a `checkpoint` and a `report` (yielded, duplicates, rejected records with reasons, truncated). Asking earlier raises, so an interrupted run advances nothing. The orchestrator stores the checkpoint after the references are recorded or handed off; recording a revision twice must change nothing.

## arXiv

### Rules from the official terms and manual (read 8 December 2026)

| Rule | How the adapter follows it |
|---|---|
| At most one request every 3 seconds and one connection at a time, for all of an operator's machines | One request line per process with 3 s spacing, shared by API and PDF calls. Several processes need one shared limiter (scheduler) |
| Error answers are Atom feeds, sometimes with status 200 | An error feed raises `DependencyFailedError`; it is never an empty result |
| Paging in slices of at most 2,000, at most 30,000 results per query | `page_size` is limited to 2,000, a backfill window larger than 30,000 is refused |
| One date filter, `submittedDate`; `lastUpdatedDate` can only be sorted on | Two modes, below |
| New articles appear in the API after midnight; no need to query more than once a day | Overlap of one day by default; schedule at most daily |
| The API states no licence; the default is arXiv's non-exclusive licence, others are in OAI-PMH | `license` is recorded as missing (`None`), never guessed |
| Metadata is CC0; storing and serving e-prints needs the holder's permission or a licence that allows it | Decided by the [content rights policy](#content-rights) |
| Full-content harvesting is "not permitted except by special arrangement" (OAI-PMH data policy) | Content is denied until the operator records an arrangement |
| Contact arXiv before exceeding the limits | No bulk or parallel download is implemented |

Not stated on the pages read, so verified by the live run or assumed conservatively: HTTPS support (assumed, same host), redirect behaviour (followed only within the allow-list, 3 hops), User-Agent (sent, generic), an empty-result example (a feed with zero results is valid), PDF-specific limits (the same 3 s rule is applied).

### Discovery

```mermaid
sequenceDiagram
    participant O as Orchestrator (M04)
    participant S as ArxivSource
    participant C as ArxivClient
    participant A as arXiv API
    O->>S: discover_since(checkpoint)
    loop each page until the old end, the limit or the end of results
        S->>C: get_bytes(query, start, sort)
        C->>A: GET (after the 3 s line)
        A-->>C: Atom page
        C-->>S: bytes
        S->>S: parse, reject bad records with reasons, drop repeats
        S-->>O: DocumentRef (id, revision, metadata)
    end
    O->>O: record references and jobs
    O->>S: checkpoint, report
    O->>O: store checkpoint
```

| Mode | Chosen by | Order | Checkpoint | Why |
|---|---|---|---|---|
| Incremental | no `submitted_from` | `lastUpdatedDate` descending, stop at the watermark minus the overlap | Newest revision time seen | Finds new papers and new revisions of old ones |
| Backfill | `submitted_from` (and `submitted_to`) | `submittedDate` ascending inside the window | Latest submission seen | New papers fall outside the window, so paging is stable and resumable |

- **Pagination drift.** Newest first, a paper that arrives during a run pushes older ones down a page. That repeats records, never skips one; repeats are removed by (identifier, version) and counted.
- **Boundary.** The watermark comparison is inclusive and the overlap re-reads a day, so a revision made at the same minute or shown late is not missed.
- **A cut-short run does not claim what it did not see.** If `max_documents` is reached before the old end, an incremental run keeps its starting checkpoint. A first run has nothing before it: it records the newest slice and reports `truncated`; history is for backfill. A backfill run advances to the last submission it yielded, which is safe because it reads oldest first.
- **Upstream faults are faults.** An empty or short page while the feed says more exist raises a retryable error. A checkpoint of a different query is not used (the run starts over, which re-reads more and misses nothing). A damaged checkpoint is refused.
- **Records.** A record without a versioned arXiv identifier, title, authors or valid UTC dates is rejected with its reason and counted in the report. It is not dropped silently and not repaired by guessing.

### Metadata kept with each reference

Identifier and revision, title, abstract (missing is `None`, present and empty is `""`), authors, categories, primary category, first-submission time, this revision's time, abstract-page URL, PDF URL, DOI, journal reference, comment, discovery time. `license` is `None` because the API does not say.

### Download

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant S as ArxivSource
    participant C as ArxivClient
    participant P as arxiv.org
    O->>S: open(id, revision)
    S->>S: validate id and revision, build the URL from them
    S->>C: stream(url)
    C->>C: UrlPolicy, 3 s line, resolve and check addresses
    C->>P: GET over TLS (certificate verified)
    P-->>C: headers
    S->>S: media type, declared size within limit
    S-->>O: PdfDownload
    loop pieces
        P-->>O: bytes (signature, size limit, SHA-256 as they pass)
    end
    O->>O: compare length announced with length received
```

- The URL is built from the validated identifier and revision, never taken from the feed.
- Every URL, and every redirect target, must be https on an allowed host (`arxiv.org`, `export.arxiv.org`) and the default port, without credentials. At most 3 redirects.
- The client resolves the name itself, refuses the request if any answer is loopback, private, link-local (including the cloud metadata address), multicast or reserved, including IPv4-mapped and 6to4 forms, and connects to the address it checked. A name that changes its answer afterwards gains nothing. TLS verification stays against the original name.
- Content type must be `application/pdf`, the first five bytes `%PDF-` (also across tiny pieces), the declared size within `max_pdf_bytes`, and the received size within it while streaming. A shorter body than announced raises `IntegrityError` at the end.
- Nothing is written to disk by the adapter. The bytes are untrusted and are not parsed here; extraction belongs to a later milestone.
- A download holds the one request line until it is closed. Use `async with`.

### Failure behaviour

| Failure | Result |
|---|---|
| 429, or 503 with Retry-After | `RateLimitedError` with the wait; the client waits only if it fits the deadline, never earlier than asked |
| 408, 425, 5xx, network error, truncated or malformed feed | Retry with exponential backoff and full jitter, at most 4 attempts, within a 120 s deadline per call |
| 403 | Permanent. arXiv treats continued requests after 403 as an attack: stop and check the policy |
| 404, other 4xx, error feed | Permanent, not retried |
| Certificate that does not verify | Permanent, nothing is sent |
| Redirect or URL outside the policy | `ForbiddenDestinationError`, nothing is sent |
| Oversized, wrong type, not a PDF | Refused; the transfer is cut off |
| Retries after the first body byte | None: the consumer restarts the download |
| Cancellation | The request line and the connection are released |

### Configuration

| Setting | Default | Meaning |
|---|---|---|
| `categories`, `search` | none, one required | Query: categories joined by OR, then ANDed with the expression |
| `submitted_from`, `submitted_to` | none | Backfill window (UTC); setting `submitted_from` selects backfill |
| `page_size` | 100 | 1 to 2,000 |
| `max_documents` | 1,000 | Per run, 1 to 30,000 |
| `overlap`, `backfill_overlap` | 1 day, 1 hour | Re-read before the checkpoint |
| `max_pdf_bytes` | 100 MiB | Per document |
| `min_interval_seconds` | 3 | arXiv's published limit |
| `connect_timeout`, `read_timeout`, `deadline` | 10 s, 30 s, 120 s | Per call |
| `attempts`, `backoff_base`, `backoff_cap` | 4, 3 s, 60 s | Retry budget |

These are constructor arguments of `ArxivConfig` and `ClientConfig`. Wiring them into `RAG_*` settings belongs to the orchestration milestone.

### Content rights

The decision is in [record 0013](../adr/0013-content-rights-policy.md). The rule is that nothing is allowed unless the evidence and the policy both say so.

```mermaid
sequenceDiagram
    participant O as Orchestrator (M04)
    participant R as ContentRights
    participant S as ArxivSource
    participant A as arXiv OAI-PMH
    participant D as PostgreSQL
    participant X as Downstream sink
    O->>R: authorize(source, ref)
    alt stored decision is recent and current policy
        R->>D: read
    else
        R->>S: licence_evidence(id, revision)
        S->>A: GetRecord arXivRaw (after the 3 s line)
        A-->>S: licence, versions, status
        R->>R: policy.evaluate, compare with stored
        R->>D: record decision, history, pending actions (one transaction)
        R->>X: apply pending actions (idempotent)
        R->>D: clear what was applied
    end
    R-->>O: decision, or ContentRightsError naming each refused use
```

**Evidence.** One OAI-PMH request per document revision gives the licence URI, the version list and whether the record is deleted. The licence is for the latest version. A record that does not exist, has no licence element, an empty one, repeated differing ones, or no usable version produces evidence that allows nothing.

**Decision.** Each use (download, store, extract, embed, index, quote, redistribute, commercial) has its own answer, reasons and conditions. Full ingestion needs download, store, extract, embed and index. Answering with excerpts needs quote. A deployment that declares commercial use also needs the commercial right.

| Licence | Full ingestion | Quote | Commercial | Conditions |
|---|---|---|---|---|
| CC0 | yes | yes | yes | none |
| CC BY 3.0 / 4.0 | yes | yes | yes | attribution |
| CC BY-SA 3.0 / 4.0 | yes | yes | yes | attribution; derived data that is shared carries the same licence |
| CC BY-NC-SA 3.0 / 4.0 | yes | yes | **no** | attribution; non-commercial only; ShareAlike |
| CC BY-NC-ND 3.0 / 4.0 | **no**: stored unchanged only | no | no | attribution; unchanged copies, non-commercial |
| arXiv non-exclusive licence, assumed 1991-2003 licence | **no** | no | no | rights are arXiv's alone |
| Missing, empty, conflicting, unrecognised, withdrawn, other revision | **no** | no | no | |

Every "yes" additionally requires an arrangement with arXiv, because arXiv does not allow its content to be harvested without one. Without it, only metadata (CC0) and the link back to arXiv are kept.

**Attribution.** For licences that require it the decision carries ready text: authors, title, canonical link, licence name, and a statement that changes are not endorsed. Show it wherever the document or an excerpt is shown. Links to full text must point to arXiv.

**Change.** A decision older than a day, or made under another policy version, is verified again. A narrowed licence or a withdrawal produces the list of things to undo, which the orchestrator's sink applies idempotently: delete stored content, extracted text, embeddings, index entries, stop quoting (and invalidate cached answers that quote it), stop serving. The list is stored with the decision, so a crash cannot lose it.

**Operator.** Record an arrangement with `RightsPolicy.with_arrangement("arxiv", "<reference>")`; the reference is kept with every decision made under it. Wiring this to configuration belongs to the ingestion milestone.

### Not covered by this milestone

Orchestration, storing and registering versions, jobs, scheduling, shared rate limiting across processes, calling the rights gate and the deletion sink from ingestion, PDF parsing, OCR and cleaning. Interfaces for them are the contracts above.

### Contracts the next milestones build on

These are designed, not built. They say what M03 provides and what it expects.

**Ingestion (M04) must:**

1. Read a `Discovery` to its end, register each `DocumentRef` as a job whose idempotency key is `source:external_id:revision`, and only then store the checkpoint, in the same transaction as the jobs (jobs and checkpoint are both PostgreSQL).
2. Keep one checkpoint row per (source, configuration fingerprint), updated under a lock so that two concurrent discoveries cannot both advance it; the loser reads the winner's checkpoint.
3. In each job, call `StreamingSource.open`, pass the stream to `DocumentVault.save` (which already verifies the digest while storing), and register the version with `observed_at` from the download and the revision and metadata from the reference. The collection needs a trust group (`require_storage` before accepting the job).
4. Treat `RateLimitedError.retry_after_seconds` as the job's `run_after`, `DependencyFailedError` and `IntegrityError` as dead-letter reasons, and a `DiscoveryReport.rejected` entry as a quarantine record with its reason.
5. Mark a version ready only after parsing and indexing succeed. A download is not success.
6. Call `ContentRights.authorize` before downloading, and apply `finish_pending` through a sink that deletes stored content, chunks, embeddings, index entries and cached answers; schedule `revalidate` at least daily.

**Scheduling (M05) must:**

1. Run at most one discovery per source at a time, and share one request line across every process that talks to arXiv (a lease or a single worker pool), because the limit is per operator, not per process.
2. Schedule arXiv discovery at most daily. Backfills are windows of `submitted_from` to `submitted_to`, run one after another, each resumable by its checkpoint.
3. Be thin: a DAG task calls the same function the worker calls, and holds no source logic.

**Provided by M03 for both:** the contracts in `engine/core/sources.py`, `ArxivSource`, `ArxivClient` with its observer, and the metrics `rag.source.*`. `rag.source.checkpoint.age` is set by the orchestrator, which knows when it last stored a checkpoint.

### Requirements traceability (arXiv source)

| Requirement | Evidence |
|---|---|
| Real arXiv discovery against the official interface | Live acceptance run (see the progress record); controlled-server tests for the same behaviours |
| Pagination, empty pages, drift, short pages | `test_arxiv_source`: first run, drift, empty and short pages |
| Metadata validated, missing is not empty, no invented licence | `test_arxiv_atom`: normalisation, rejection reasons, missing versus empty abstract, no licence field |
| Revisions and duplicate records | `test_arxiv_source`: new revision after a checkpoint, repeats in one run |
| Incremental discovery and checkpoint semantics | `test_arxiv_source`: overlap, truncation, interrupted runs, other query, damaged and foreign checkpoints |
| Backfill and resumption | `test_arxiv_source`: resume after a cut, documented date filter, oversized window |
| Secure, bounded, integrity-checked download | `test_arxiv_download`, `test_arxiv_http` (real TLS): type, signature, size, announced length, truncation, reset, 64 MiB streamed in bounded memory |
| SSRF, redirects, DNS rebinding, TLS | `test_arxiv_net` (policy, address classes with property tests, pinned connection), `test_arxiv_client` (redirects), `test_arxiv_http` (untrusted certificate sends nothing) |
| Rate limits, Retry-After, retry budget, deadlines | `test_arxiv_client`, `test_arxiv_http` |
| Cancellation and the single request line | `test_arxiv_download`, `test_arxiv_client` |
| Hostile XML | `test_arxiv_atom` (entity expansion, external entities, DTDs refused) |
| One contract for several sources | `test_source_contract` (local directory and arXiv) |
| Telemetry is emitted and low-cardinality | `test_source_telemetry` (values read back from a metric reader) |
| Storage and database integration, end to end | **Depends on M04**; not claimed here |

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
