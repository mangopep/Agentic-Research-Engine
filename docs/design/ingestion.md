# Ingestion

!!! info "Status: partly implemented"
    Source contracts, local files, arXiv metadata, PMC discovery and authorized full-text acquisition exist. Discovery, rights checks, durable jobs, versioned storage and checkpoint commits are integrated and have bounded real-service evidence. Airflow deployment and DAGs are implemented but live scheduler acceptance is pending. Document extraction, chunking, embedding and indexing are not yet implemented.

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

### Remaining source and ingestion work

Shared rate limiting across multiple deployments, downstream deletion sinks for extraction and future indexes, PDF parsing, OCR and scientific cleaning remain open. Source and rights rules are described above; the source adapters do not decide what downstream use is permitted.

### Ingestion orchestration, as built so far

The integrated discovery, rights and object-storage path has been exercised with real PostgreSQL and SeaweedFS for a bounded PMC dataset. The current acceptance is not a complete indexing pipeline: no parser, chunker, embedder or search index is wired into ingestion.

| Part | Code | What it guarantees |
|---|---|---|
| Job | `engine/core/ingestion.py` `IngestJob` | One job per exact revision (`ingest:<source>:<collection>:<id>:<revision>`). The payload holds nothing that changes between runs (the discovery time is left out), so finding a revision again can never disagree with its job |
| Discovery | `services/ingestion.py` `DiscoveryRunner` | Reads the source to its end, then commits every job and the new checkpoint in one transaction. An outage midway commits nothing |
| Checkpoint | `adapters/postgres/ingestion.py`, migration 0006 | Moved by compare-and-set under a row lock, in the transaction that creates the jobs. Two discoveries cannot both advance it; the loser gets `ConflictError` and runs again |
| Job handler | `services/ingestion.py` `IngestionHandler` | Rights first, content second: `ContentRights.authorize`, then `StreamingSource.open`, then `DocumentVault.save`. A refusal never requests the bytes. Version registration is the vault's, with the trust group of the collection |
| Outcomes | `Outcome`, `failure_for` | `stored` or `metadata-only` are successes. Rate limits retry after the stated wait; outages retry; refusals, bad content and integrity failures do not |

The handler keeps descriptive metadata and the link, through a `MetadataSink`, for every document whose rights allow them, whether or not its content is stored; a withdrawal can then remove them. The parse, chunk, embed and index stages are not built. A stored document is not "ready": nothing has parsed it.

### Contracts the next milestones build on

These say what is built and what the remaining milestones must do.

**Ingestion (M04) remaining:** complete failure-injected Airflow runs against the real database, storage and rights store; build deletion sinks for extracted text and future indexes/caches; and verify startup and scheduled completion of all pending rights actions. The current `revalidate` path is scheduled daily, but acceptance across scheduler restarts remains pending.

**Scheduling (M05) acceptance still requires:**

1. Run at most one discovery per source and collection at a time, and share one request line across every process that talks to arXiv (a lease or a single worker pool), because the limit is per operator, not per process.
2. Schedule arXiv discovery at most daily. Backfill CLI windows exist in the source adapter, but Airflow date-window backfill operation and resume acceptance remain open.
3. Be thin: a DAG task calls the same function the worker calls, and holds no source logic.
4. **Mandatory acceptance: reconciliation must not starve or exceed its save-latency limit.** The first priority-request design prevented starvation in 20/20 trials but measured 118 ms p95 during a request against a 24.5 ms steady p95 (limit 49 ms). The revised per-object-lock design is intended to avoid collection-wide save pauses; its unchanged race, starvation and latency trials still need real-service results. Thresholds must not be changed to fit a result.

### Preparing M05 (automation) and M06 (extraction)

**M05 (Airflow).** Thin DAGs, isolated Compose services, durable failure records, application metrics and alert rules are implemented. Acceptance remains pending for actual scheduled and manual runs, backfills, restart and outage recovery, failure notification delivery, and the unchanged reconciliation race/starvation/latency trials.

**M06 (extraction).** Prefer the structured source over reconstructing from PDF: PMC's JATS XML first, then text, then PDF with OCR as a fallback. Requirements, each judged against human-reviewed ground truth and not against a parser that ran: section hierarchy, reading order for multi-column pages, table structure, equations kept as the source gives them, figure captions, references, Unicode normalisation that never changes a number, unit or sign, page and source offsets for every chunk, a confidence and quality score per document, and quarantine with a reason for a document that fails them. Cleaning may not change scientific meaning; a change that does is a defect. The original is kept unchanged.

**Downstream (not built).** Retrieval must read each decision before serving: exclude retracted works by default and show their warning, never serve content the decision denies, show attribution and the source notice, and treat a withdrawal as immediate. Answers need claim-level evidence, verified citations, abstention under uncertainty, prompt-injection resistance and handling of harmful queries; preprints and single papers are not consensus. Medical answers must separate research evidence from personal diagnosis or treatment advice, and no clinical validation or device compliance is claimed. Backups and restores must not bring back content that was withdrawn: a restore replays the pending remediation before the data is served.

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

## arXiv: what each acquisition mechanism permits

Read from arXiv's official pages on 8 December 2026. Source access permissions and the copyright holder's permissions are separate: a mechanism being available grants no right in the paper, and a paper's licence grants nothing about how it may be harvested.

| Mechanism | Provides | Terms that apply | Per-paper licence | Status here |
|---|---|---|---|---|
| Search API | Metadata and search | Terms of use; at most one request every 3 seconds, one connection, for all machines together; commercial projects review the API terms and acknowledge arXiv | None ("not part of the current search API schema") | **Enabled**: discovery, metadata, revisions, canonical links |
| OAI-PMH | Metadata; formats `arXiv` and `arXivRaw` carry the licence of the **latest version only** | Same 3-second rule; metadata may be reused in non-commercial and commercial systems (CC0); links to full text must point to arXiv | Yes | **Enabled**: licence evidence, per revision |
| Direct `arxiv.org/pdf` | One PDF at a time | The terms grant retrieving and storing content "for your own personal use, or for research purposes"; robots page: "Indiscriminate automated downloads … are not permitted"; data policy: "Full-content harvesting … not permitted except by special arrangement" | On the abstract page and in OAI-PMH | **Disabled** until an arrangement is recorded. No automated bulk path to it is built around the restriction |
| Amazon S3 bulk (PDF and source tars, monthly) | Full text | The accepted mechanism for the complete corpus; requester pays; the terms of use apply; "you must link back to arXiv" if building indexes on full text; the purposes it supports are described only as "certain purposes" | Not in the bucket; from OAI-PMH | **Optional and disabled.** It is a paid resource and no payment is approved. Content would still need each paper's licence to allow storing and the uses |
| Kaggle dataset | Metadata and, by arXiv's description, full-text PDFs | Not verified: the page could not be read | Not verified | Not used |
| RSS | New-update feeds | Same 3-second rule | Not verified | Not used |

What this means for the product:

- Metadata discovery, titles, abstracts, authors, identifiers, categories, revisions and canonical links are available now and are kept (CC0). Metadata-only search works for every arXiv paper without full text.
- Full-text acquisition needs both the acquisition terms and the content rights. The rights policy enforces that: arXiv content is denied until an arrangement is recorded, and then only for papers whose licence grants each use. CC0 and CC BY papers are the clearly permitted ones; the arXiv default licence grants third parties nothing.
- Revision-specific: OAI-PMH gives the licence of the latest version, so an older revision is never given that licence; what was verified while it was latest is kept.
- Acknowledgement: arXiv asks every product using its data to state "Thank you to arXiv for use of its open access interoperability."; it is attached to every arXiv rights decision. The product must not use arXiv's names as its own brand or imply endorsement.
- Not stated by arXiv, so unresolved and treated as not granted: text and data mining, machine learning and AI use, embeddings and other derived data, commercial use of full text, and the process for a "special arrangement" (the contact page lists no category for it). A recorded arrangement is the owner's responsibility; asking arXiv is a human step.

## PubMed Central

The first source that populates a full-text knowledge base without an arrangement; the choice is in [record 0014](../adr/0014-pmc-as-the-first-full-text-source.md). Code: `adapters/pmc/source.py`.

| Part | Behaviour |
|---|---|
| Discovery | Walks the `metadata/` prefix of the public bucket in key order, a bounded number of keys and documents per run. The checkpoint holds the cursor, the newest modification seen in the current pass and the watermark of the last finished pass. A later pass reads what changed since the watermark, inclusive of it and with an overlap |
| Identity | `PMC123` is the document, `v2` the version. Each version has its own record and its own licence |
| Evidence | One request for the version's JSON record: `license_code` becomes a licence reference, `is_retracted` becomes a withdrawal, a missing code is missing, an unknown code is unusable, and a version that is no longer in the bucket is a withdrawal |
| Download | The JATS XML of the version, streamed, checked for XML, bounded in size, and compared with the MD5 in its record at the end. A mismatch raises `IntegrityError` and nothing is stored |
| Terms | Provided under the dataset's terms; the notice they require is attached to every rights decision and stored with the metadata |
| Limits | One bucket, anonymous, read only. No URL is built from data; only keys that match a strict pattern are requested |

The PMC bucket has no stated request limit. The adapter bounds concurrency (four requests) and the work per run, and uses the AWS library's retries.

### What a run does with each kind of article

| The record says | Result |
|---|---|
| CC0, CC BY, CC BY-SA (and the NC variants outside commercial use) | Stored, ready for the later stages |
| CC BY-ND, CC BY-NC-ND | Stored unchanged; not extracted, embedded or indexed |
| Author manuscript for text mining | Extraction only; metadata and link kept |
| No licence, an unknown code, or retracted | Metadata and link only |

`scripts/live_ingest.py` runs this against the real dataset and the real stack and checks every stored object.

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

Implemented as described in [Chunking](chunking.md). The summary below is the original design.

- Split on document structure first (sections, paragraphs, tables), then by size.
- Size is measured in **tokens of the embedding model**, not words, so no chunk is silently truncated.
- Neighbouring chunks overlap. Initial values: about 400 tokens with 15 percent overlap.
- The heading path is added to each chunk's embedded text; locators point to the original content only.
- A chunk ID is derived from document version, chunker version and position, which makes writes repeatable.

## Indexing

- Each index records embedding model, dimension, parser and chunker versions.
- Changing the model or chunker builds a new index and switches an alias when it passes checks. The old index is kept until then.
- Deletion and permission changes at the source are jobs with higher priority than new content.

## Historical backfill

!!! info "Status: implemented, tested on real PostgreSQL and a controlled arXiv"
    arXiv only. Not yet run against the live arXiv, and not yet run by a real Airflow scheduler. No backfill of PubMed Central: its discovery reads a bucket listing, not a date range.

**The problem.** Daily discovery follows the newest changes. It never goes back. To fill in a source's past you need a way to read a fixed range of dates, safely, without disturbing the daily run.

**Why it is separate.** The daily run keeps one checkpoint per source and collection. If a backfill used the same one, the first backfill window would overwrite it and the daily run would start from the wrong place. So a backfill never touches it.

```mermaid
flowchart LR
    daily[Daily discovery] -->|checkpoint: arxiv| jobs[(Ingestion jobs)]
    bf[Backfill: one window at a time] -->|checkpoint: arxiv.backfill.WINDOW| jobs
    bf --> runs[(Run record per window)]
    jobs --> worker[Work: rights check, download, store]
```

**How it works.**

1. You give a date range, the categories and a window size (default 31 days, at most 92). The range is cut into windows, oldest first.
2. Each window is one *run* with its own record: state, passes, how many documents were created, already there or rejected. The same window of the same query is the same run, so repeating the command continues it.
3. A window is read in passes. A pass reads up to 1,000 papers, writes their jobs and moves **only that window's checkpoint**, in one transaction. A crash cannot move the checkpoint past work that was not written.
4. A window is `completed` when the source says it has no more to give. Finished windows are skipped next time.
5. Before each pass the backfill checks how many ingestion jobs are waiting. If there are more than 2,000 (setting `--max-queued`), it stops and says so, so a backfill cannot bury the daily jobs. Run it again later.
6. The jobs are the ordinary ones. Each document revision has one job, whoever found it, so papers found by the daily run, by another window or by an overlapping range are made once.
7. Rights are unchanged: the jobs go through the same check. With no arrangement recorded with arXiv, no arXiv full text is stored; the metadata the rights allow is kept.

**Commands** (`python -m rag_engine.apps.ingest ...`, or the manual `backfill_arxiv` DAG in Airflow):

| Command | Does |
|---|---|
| `backfill --source arxiv --from 2020-01-01 --to 2021-01-01 --arxiv-categories cs.AI,cs.LG --actor NAME` | Reads the range. Needs a name for the record. Exit 0 finished, 3 stopped (budget or queue: run again), 1 a window failed |
| `backfill-status` | One line per window |
| `backfill-cancel --actor NAME [--run-id ID]` | Asks running windows to stop after their current pass. Nothing already found is undone. Running the backfill again continues them |
| `reset-checkpoint --checkpoint-key KEY --actor NAME --reason TEXT` | An **administrative recovery**, not part of a backfill. Deletes one checkpoint so that key reads from its start again. Recorded in the admin audit. Jobs already made are kept, so reading again finds them as existing |

**When something fails.**

| Failure | What happens |
|---|---|
| arXiv fails or times out in a pass | That window is marked `failed` with a short code; other windows are unaffected. Running the command again resumes it from its checkpoint |
| The process is killed mid-pass | The pass's transaction did not commit, so nothing moved. The window is still `running`; run again |
| Two runs read the same window | One moves the checkpoint first; the other gets a conflict and leaves the window to it |
| Someone cancels | The window is `cancelled` after its current pass; run again to continue |
| A pass moves nothing but says more exist | The window is marked `failed` (`no-progress`) instead of repeating forever |
| A window holds more than the API can page (30,000) | Refused with a message to narrow it: use a smaller window |

**What it does not do.** It does not bypass licensing, enable unauthorised arXiv full text, or reset any checkpoint. It cannot be cancelled in the middle of a pass. Progress counts are informational; the checkpoint is the truth. A backfill holds the arXiv rate limit with the daily run (one client, one pace in a process), but two separate processes each keep their own pace.

**Observability.** Counters `rag.backfill.passes` and `rag.backfill.documents` (result: created, existing, rejected); gauge `rag.backfill.runs` (state: running, completed, cancelled, failed, stalled). No window, category or document is a label. Alerts `BackfillWindowFailed` and `BackfillStalled`. Each pass logs its window key, counts and whether it was cut short, with the Airflow run's correlation ID.

**Tests.** 33 rule tests (window splitting properties, the runner with in-memory stores, command-line parsing and shell-unsafe input) and 11 on real PostgreSQL: the incremental checkpoint is left alone; documents found by daily and backfill runs, or by overlapping windows, are made once; a backfill and two daily discoveries at the same time; resume after the source fails mid-window; cancel and continue; no arXiv content stored without an arrangement; a delayed older revision never becomes the latest; an audited reset; finished windows are excluded from the stale-checkpoint metric; the alert rules (promtool).

Two defects found by these tests were fixed: discoveries that listed the same papers in opposite order (daily newest first, backfill oldest first) could deadlock on the jobs' unique keys, and PostgreSQL ended one; jobs are now written in one fixed order. And the stale-checkpoint alert would have counted every finished window as stale.

**Limits.** An older revision is kept from becoming the latest by the rights rule (arXiv states a licence only for the newest revision), not by comparing revision dates; versions are ordered by when the source was read. That is enough for arXiv and PubMed Central today and would need revisiting for a source whose older revisions are each licensed.

## Scheduling

The current scheduler is the optional Airflow profile, which calls bounded application commands. The DAGs are not the source of truth: jobs, checkpoints and rights actions remain durable in PostgreSQL. Additional scheduling options should be considered only if operating evidence shows the current profile is insufficient.
