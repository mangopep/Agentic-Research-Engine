# Product Requirements

!!! info "Status: partly implemented"
    This is the full requirement list for the product. A requirement listed here is not built unless its status says so.

Requirements are logical groups, not packages or services. Identifiers are stable: add new ones, never renumber. Status is **Done**, **Partial** or **Open**, as of 10 December 2026.

## A. Data ingestion and processing

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-01 | Database | PostgreSQL schema, constraints, indexes, migrations, pooling, transactions, locking | Migrations apply once and roll back whole on failure; constraints reject invalid data; load targets met | Done |
| REQ-02 | Job management | Durable queue with leases, fencing, retries, idempotency, cancellation, recovery | No job lost or run twice under concurrent workers and killed processes | Partial |
| REQ-03 | Object storage | Provider-independent streaming storage with checksums, encryption, versioning, access control, orphan recovery | Real-service tests for transfer, integrity, outage, access and reconciliation; scanned image; encryption at rest and in transit; per-trust-group keys, rotation, revocation and reassignment | Partial |
| REQ-04 | Source adapters | arXiv, local documents, extensible interface, provenance and licence | Each adapter passes one contract test; provenance and licence recorded | Partial: contracts, local, arXiv (content denied without an arrangement) and PMC adapters done; licence per document recorded for both |
| REQ-05 | Data ingestion | Discovery, download, deduplication, incremental updates, checkpoints | Re-running creates no duplicates; resumes from checkpoint | Partial: discovery, atomic checkpoint, rights-gated job handler built; real-service run and the later stages open |
| REQ-06 | Airflow | Scheduled ingestion, backfills, DAG versioning, retries, monitoring; reconciliation that cannot starve under continuous writes | DAG runs, backfills and retries safely; the reconciliation trial in `docs/design/ingestion.md` passes | Partial: isolated Airflow 3 Compose profile, thin DAGs, durable task failure records, operations gauges and alert rules implemented; live scheduler acceptance and reconciliation latency/race trials pending |
| REQ-07 | Document extraction | JATS, PDF, OCR fallback, tables, sections, page numbers, isolation | Human-reviewed scientific fixtures meet the versioned extraction thresholds; hostile files bounded | Open |
| REQ-08 | Data cleaning | Meaning-preserving normalisation, noise removal, quality checks | Malformed content rejected with reason and scientific values preserved | Open |
| REQ-09 | Chunking | Token-aware, section-aware, overlap, metadata, stable IDs | Token limits hold; same input gives same IDs | Partial: implemented and tested on constructed, random and one JATS document ([design](../design/chunking.md)); real-document and model-tokenizer checks pending |
| REQ-10 | Data lifecycle | Updates, retention, deletion, reprocessing, history, reconciliation | Deleted content leaves every store; history kept | Partial |

## B. Embeddings, indexing and retrieval

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-11 | Embedding providers | Local and extensible, batching, revisions, dimensions, normalisation | Revision and dimension recorded; bounded batches | Partial: contract, batching, vector checks and over-length handling implemented and unit-tested with a test double; no real provider adapter or model run yet |
| REQ-12 | Index management | Mappings, analyzers, shards, aliases, bulk and reindex | Reindex swaps alias without downtime | Partial: strict mapping, aliases, bulk, generation rebuild with an atomic swap, sync and recovery from PostgreSQL, TLS and two accounts, tested on a real OpenSearch. Analysers are the English defaults; shard and replica counts are not tuned |
| REQ-13 | Query processing | Validation, filters, query embedding, bounded rewriting | Invalid queries rejected; rewrites bounded | Open |
| REQ-14 | Keyword retrieval | BM25, configurable relevance | Measured on golden set | Open |
| REQ-15 | Vector retrieval | HNSW and similarity metric | Recall measured | Open |
| REQ-16 | Hybrid retrieval | RRF fusion, deduplication, weights if justified | Beats single method on golden set or is justified | Open |
| REQ-17 | Reranking | Candidates, scoring, thresholds, fallback | Gain measured; works when reranker fails | Open |
| REQ-18 | Retrieval policies | Top-K, authorisation filters, thresholds, insufficient evidence | No cross-collection results | Open |

## C. Model and generation

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-19 | Model providers | Ollama, provider interface, profiles, fallbacks | Provider swappable without core change | Open |
| REQ-20 | Prompt templates | Typed variables, IDs, versions, render checks | Rendering tested; ID recorded per answer | Open |
| REQ-21 | Prompt lifecycle | Evaluation, promotion, rollback, history | Promotion requires evaluation | Open |
| REQ-22 | Context management | Token budget, selection, order, deduplication | Budget never exceeded | Open |
| REQ-23 | Answer generation | Structured, grounded, regenerate or abstain | Invalid output never returned | Open |
| REQ-24 | Citation verification | Claim citations, exact spans, chunk IDs, versions, permissions | Deterministic check rejects unsupported citations | Open |
| REQ-25 | Streaming | SSE, verified claim buffering, disconnects, backpressure | Unverified claims never sent; disconnect cancels | Open |
| REQ-26 | Generation policies | Timeouts, retry budget, output and concurrency limits | Limits enforced under test | Open |

## D. Guardrails

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-27 | Ingestion guardrails | Malicious files, unsafe URLs, poisoned data, limits | Adversarial fixtures blocked | Open |
| REQ-28 | Input guardrails | Validation, injection detection, unsupported queries | Adversarial set measured | Open |
| REQ-29 | Retrieval guardrails | Isolation, relevance grading, sufficiency | Insufficient evidence abstains | Open |
| REQ-30 | Context guardrails | Indirect injection, instruction separation | Injection fixtures do not change behaviour | Open |
| REQ-31 | Output guardrails | Schema, sensitive data, safe rendering | Unsafe output blocked | Open |
| REQ-32 | Guardrail management | Versions, thresholds, false positives, regression | Policy change needs evaluation | Open |

## E. Backend and distributed systems

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-33 | Redis caching | Cache-aside, TTL, invalidation, stampede, isolation, versioned keys | No stale or cross-collection hit | Open |
| REQ-34 | API engineering | REST, batch, async jobs, SSE, paging, versioning | Contract tests | Partial |
| REQ-35 | API contracts | OpenAPI, typed schemas, RFC 9457 | Schema checked in CI | Partial |
| REQ-36 | Identity and access | Authentication, roles, collection isolation | Cross-collection access refused | Partial |
| REQ-37 | Concurrency | Async I/O, bounded pools, no races | Concurrency tests | Partial |
| REQ-38 | Traffic management | Proxy, rate limits, request limits, TLS | Limits enforced | Partial |
| REQ-39 | Distributed consistency | Source of truth, reconciliation, duplicate delivery | Failure matrix tested | Partial |
| REQ-40 | Resilience | Timeouts, retries, circuit breakers where justified | Dependency failure tests | Partial |
| REQ-41 | Scaling | Stateless replicas, backpressure, capacity | Multi-replica load test | Open |
| REQ-42 | Disaster recovery | Backups, restore tests, RPO, RTO, rollback | Restore rehearsed and timed | Open |

## F. Observability and evaluation

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-43 | Logging | Structured, correlated, redacted | Secrets never logged | Done |
| REQ-44 | Metrics | Latency, throughput, queue, errors, resources | Metrics asserted | Partial: source, storage, reconciliation, queue, failure-age, rights-backlog and checkpoint-age metrics implemented; Airflow-native task timing/retry/scheduling-delay and resource metrics remain open |
| REQ-45 | Tracing | OpenTelemetry across services | Trace spans services | Partial |
| REQ-46 | AI observability | Langfuse, model calls, prompts, tokens, retrieval | Trace per answer | Open |
| REQ-47 | Dashboards | Health, AI quality, ingestion | Panels show data | Partial |
| REQ-48 | Alerting | Failures, backlog, latency, errors, exhaustion | Alerts fire in test | Partial: Prometheus rules now cover unresolved task failures, dead jobs, pending rights actions, stale checkpoints and failed reconciliation; runtime firing/clearing and notification delivery remain unverified/not configured |
| REQ-49 | Evaluation datasets | Golden, adversarial, provenance | Versioned dataset | Partial |
| REQ-50 | Retrieval evaluation | Precision, recall, MRR, nDCG | Reproducible report | Partial |
| REQ-51 | Answer evaluation | Correctness, groundedness, abstention | Reproducible report | Partial |
| REQ-52 | Citation evaluation | Precision, coverage, validity, support | Reproducible report | Partial |
| REQ-53 | Evaluation automation | Regression gates, model and prompt comparison | CI gate | Partial |

## G. User interface and integrated acceptance

The product is one application, not a set of backend services. It is complete only when a person can use it in a browser and the whole path from document discovery to a verified answer works against real services. REQ-54 and REQ-56 moved here from the proposed list; their identifiers are unchanged.

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-54 | User interface | Browser application served with the product: research chat, streamed answers, clickable citations, knowledge-base management, ingestion status, evaluation results, feedback and system health | Every screen below works against the production API in a browser | Open |
| REQ-70 | Research chat | Ask a question, see the answer stream, follow-up questions in a conversation, stop a running answer, see abstention and refusal reasons | Playwright: normal, complex, insufficient-evidence and guarded questions end in the right state; stop cancels generation | Open |
| REQ-71 | Citation display | Each claim links to its source passage with document, version, page or section and the exact supporting span; a citation that fails verification is never shown as supported | Clicking a citation opens the stored passage the verifier accepted; a tampered citation is rejected in the browser test | Open |
| REQ-72 | Knowledge-base management | Create, list and delete collections; add documents by upload or source; see document, version and rights state; remove content | Created and removed content appears and disappears in the UI, API, object store and index | Open |
| REQ-73 | Ingestion status | Per-run and per-document state through discovery, extraction, chunking, embedding and indexing, with failures, reasons and retry | A forced failure is shown with its reason and recovers after retry; counts equal database counts | Open |
| REQ-74 | Evaluation results | Browse versioned evaluation runs: dataset, model, prompt and code versions, retrieval, answer, citation, latency and reliability results, and comparison with a baseline | Values shown equal the stored report; no run, no numbers | Open |
| REQ-75 | System health | Dependency state, queues, error and latency figures and active alerts read from the live system | Stopping a dependency changes the screen; restarting it recovers | Open |
| REQ-56 | User feedback | Rate an answer and add a note; the record is linked to the answer trace and shown in evaluation review | A rating in the browser is stored with the trace ID and visible to the reviewer | Open |
| REQ-76 | Authentication in the UI | Sign-in, session expiry, sign-out, roles, and collection isolation in every screen | An unauthenticated or wrong-role request is refused by the API and the UI shows it; no cross-collection result | Open |
| REQ-77 | No simulated behaviour | Every UI value comes from a production API call. The product contains no mock answers, fake metrics or hard-coded success states | A test that replaces the backend with failure shows the failure; a repository check finds no fixture data in shipped UI code | Open |
| REQ-78 | Browser acceptance tests | Playwright suite on the full stack: normal and complex questions, insufficient evidence, guardrails, citation verification, authentication, document ingestion, streaming, caching, concurrent users, failures and recovery | Suite passes on a clean checkout in CI and locally; every listed behaviour has at least one test | Open |
| REQ-79 | Pipeline acceptance | A real document is discovered, extracted, chunked, embedded, indexed, retrieved and cited in a verified answer shown in the browser, using the same code as production | One run on real documents with every stage's output checked against the database and index | Open |
| REQ-80 | System quality measurement | Answer quality, retrieval accuracy, citation accuracy, latency and reliability measured on versioned datasets, through the running application | Reproducible report that names dataset, model, prompt, chunker and code versions; regression gate in CI | Open |
| REQ-81 | Launch procedure | One documented procedure takes a person from a fresh clone to a running application they can query | The procedure is run from a clean clone and its commands and outputs are recorded in the guide | Open |
| REQ-82 | Owner acceptance | The owner launches the application, asks questions and validates results; the outcome is recorded | Written acceptance record exists. Automated tests passing is not acceptance | Open |

## Proposed additions

Capabilities found during design that the groups above do not name.

| ID | Area | Requirement | Status |
|---|---|---|---|
| REQ-55 | Messaging channel | Optional chat-bot access with the same permissions | Proposed |
| REQ-57 | Agentic workflow | Bounded retrieve, grade, rewrite, answer loop | Proposed |
| REQ-58 | Ingestion reporting | Per-run summary of fetched, failed, indexed | Proposed |
| REQ-59 | Notebooks | Runnable walkthroughs that import production modules | Proposed |
| REQ-60 | Content rights | Licence evidence per revision, a separate decision per use (including external model processing and training), deny by default, retraction kept distinct from withdrawal, change detection and deletion propagation, attribution | Partial: policy, arXiv and PMC evidence, store and stored-content enforcement done and tested on real services; retrieval, embedding and index enforcement open |
| REQ-61 | Knowledge lifecycle | Retraction, withdrawal, licence change and source removal handled idempotently and recoverably, including after backup restore | Partial: stored content and extracted text; restore replay and derived stages open |
| REQ-62 | Research safety | Retraction warnings, claim-level evidence, abstention, medical research safety | Open |
| REQ-63 | Storage memory stability | The object store's own memory does not grow under sustained load and stays below 80 percent of its limit | Met with `GOMEMLIMIT=640MiB`: six phases, 37,702 objects, 21.4 GiB within configured capacity, no refusal, own memory peak 546 MiB (53 percent), no growth, no kill (12 December 2026). The same workload without the heap limit failed the growth criterion, so the limit is applied in `compose.yaml` ([evidence](../design/storage.md#memory-under-sustained-load)). One node and one object mix; alerting on the store's own memory is open under REQ-68 |
| REQ-64 | Encryption completeness | Master key rotation; metadata, gRPC, PostgreSQL, backups and spool files encrypted | Open |
| REQ-65 | Access isolation | Trust-group isolation done; tenant isolation, per-collection keys, operator separation | Partial: trust-group roles, revocation and reassignment implemented; tenant isolation and per-collection keys are not claimed |
| REQ-66 | Backup automation | Scheduled, encrypted backups with retention; restore replays pending rights remediation | Open: manual backup and restore done |
| REQ-67 | Distributed deployment | Replicated, multi-node storage and cloud services | Open: single node only |
| REQ-68 | Storage observability | Alert delivery, rendered dashboards, own-memory alerts | Partial: metrics, traces, panels and alerts verified, including capacity alerts; delivery and memory alerts open |
| REQ-69 | Reconciliation under load | A continuously written collection is reconciled with p95 save latency within twice steady | Met on a bounded workload, limits unchanged: p95 save latency during reconciliation 40.1 ms against 21.7 ms steady (1.85x; limits 2x and 49 ms), 278,841 objects, no starved pass, nothing missing or left unreferenced (12 December 2026). The original unbounded trial was 67.5 ms against 24.5 ms (2.8x) and has not been repeated; the margin is thin and a pass takes longer as the collection grows ([storage](../design/storage.md), [ADR 0015](../adr/0015-reconciliation-without-pausing-saves.md)) |
| REQ-83 | Storage capacity | Predictable refusal when full, correct retry classification, capacity monitoring and alerts, recovery, no loss or inconsistent records | Real-store acceptance tests for each | Partial: tests pass for volume-based capacity. Byte quotas ([design](../design/storage.md#byte-quotas)) are implemented and unit-tested; the real-service test has not run yet. Recovery of volume capacity by deletion is untested |

## Requirements for every area

| ID | Area | Requirement |
|---|---|---|
| X-ARCH | Architecture | HLD, LLD, diagrams, data design, contracts, decision records, failure modes, topology, trade-offs, boundaries |
| X-VER | Versioning and maintenance | Immutable revisions or semantic versions for releases, API, migrations, documents, parsers, chunking, embeddings, mappings, retrieval, rerankers, prompts, models, output schemas, guardrails, cache, DAGs, datasets, evaluators, configuration, infrastructure, images, dependencies, documentation, domain policies; with upgrade, deprecation and rollback steps |
| X-SEC | Security | OWASP Top 10, API, LLM and Agentic lists, ASVS, MITRE ATLAS, NIST AI RMF and SSDF, SLSA, OpenSSF, CIS mapped to code and tests; SBOM, provenance; AI threat model; private staging images. No compliance claim without evidence |
| X-CODE | Code quality | SOLID, DRY, KISS, YAGNI, strict typing, PEP 8 and 257, reviewed for correctness beyond tools |
| X-TEST | Testing | Unit, property, adapter, contract, integration, API, end-to-end, regression, boundary, concurrency, transaction, security, adversarial, fault, recovery, load, stress, soak, migration, backup, restore, compatibility, AI evaluation, release artifacts; justify what does not apply |
| X-ACC | Integrated acceptance | A capability counts as done only when it works through the browser against real services, not when its backend tests pass; mocks are allowed only below the acceptance level and never in shipped code |
| X-DOC | Documentation | Simple English, diagrams, API, verified commands and outputs, configuration, security, troubleshooting, runbooks, benchmarks, release history |
| X-DEP | Deployment | Local first, cloud agnostic, AWS and Azure extensible, portable multi-architecture images, Terraform where justified, secure CI/CD; no cloud claim without test |
