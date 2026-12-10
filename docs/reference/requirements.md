# Product Requirements

!!! info "Status: partly implemented"
    This is the full requirement list for the product. A requirement listed here is not built unless its status says so.

Requirements are logical groups, not packages or services. Identifiers are stable: add new ones, never renumber. Status is **Done**, **Partial** or **Open**, as of 3 December 2026.

## A. Data ingestion and processing

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-01 | Database | PostgreSQL schema, constraints, indexes, migrations, pooling, transactions, locking | Migrations apply once and roll back whole on failure; constraints reject invalid data; load targets met | Done |
| REQ-02 | Job management | Durable queue with leases, fencing, retries, idempotency, cancellation, recovery | No job lost or run twice under concurrent workers and killed processes | Partial |
| REQ-03 | Object storage | Provider-independent streaming storage with checksums, encryption, versioning, access control, orphan recovery | Real-service tests for transfer, integrity, outage, access and reconciliation; scanned image; encryption at rest and in transit; per-trust-group keys, rotation, revocation and reassignment | Partial |
| REQ-04 | Source adapters | arXiv, local documents, extensible interface, provenance and licence | Each adapter passes one contract test; provenance and licence recorded | Partial |
| REQ-05 | Data ingestion | Discovery, download, deduplication, incremental updates, checkpoints | Re-running creates no duplicates; resumes from checkpoint | Open |
| REQ-06 | Airflow | Scheduled ingestion, backfills, DAG versioning, retries, monitoring | DAG runs, backfills and retries safely | Open |
| REQ-07 | Document extraction | Docling, OCR fallback, tables, sections, page numbers, isolation | Fixture PDFs yield text with pages; hostile files bounded | Open |
| REQ-08 | Data cleaning | Normalisation, noise removal, quality checks | Malformed content rejected with reason | Open |
| REQ-09 | Chunking | Token-aware, section-aware, overlap, metadata, stable IDs | Token limits hold; same input gives same IDs | Open |
| REQ-10 | Data lifecycle | Updates, retention, deletion, reprocessing, history, reconciliation | Deleted content leaves every store; history kept | Partial |

## B. Embeddings, indexing and retrieval

| ID | Area | Requirement | Accepted when | Status |
|---|---|---|---|---|
| REQ-11 | Embedding providers | Local and extensible, batching, revisions, dimensions, normalisation | Revision and dimension recorded; bounded batches | Open |
| REQ-12 | Index management | Mappings, analyzers, shards, aliases, bulk and reindex | Reindex swaps alias without downtime | Open |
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
| REQ-44 | Metrics | Latency, throughput, queue, errors, resources | Metrics asserted | Partial |
| REQ-45 | Tracing | OpenTelemetry across services | Trace spans services | Partial |
| REQ-46 | AI observability | Langfuse, model calls, prompts, tokens, retrieval | Trace per answer | Open |
| REQ-47 | Dashboards | Health, AI quality, ingestion | Panels show data | Partial |
| REQ-48 | Alerting | Failures, backlog, latency, errors, exhaustion | Alerts fire in test | Partial |
| REQ-49 | Evaluation datasets | Golden, adversarial, provenance | Versioned dataset | Open |
| REQ-50 | Retrieval evaluation | Precision, recall, MRR, nDCG | Reproducible report | Open |
| REQ-51 | Answer evaluation | Correctness, groundedness, abstention | Reproducible report | Open |
| REQ-52 | Citation evaluation | Precision, coverage, validity, support | Reproducible report | Open |
| REQ-53 | Evaluation automation | Regression gates, model and prompt comparison | CI gate | Open |

## Proposed additions

Capabilities found during design that the groups above do not name.

| ID | Area | Requirement | Status |
|---|---|---|---|
| REQ-54 | User interface | Web interface for questions and sources | Proposed |
| REQ-55 | Messaging channel | Optional chat-bot access with the same permissions | Proposed |
| REQ-56 | User feedback | Record ratings linked to traces | Proposed |
| REQ-57 | Agentic workflow | Bounded retrieve, grade, rewrite, answer loop | Proposed |
| REQ-58 | Ingestion reporting | Per-run summary of fetched, failed, indexed | Proposed |
| REQ-59 | Notebooks | Runnable walkthroughs that import production modules | Proposed |
| REQ-63 | Storage memory stability | The object store's own memory does not grow under sustained load and stays below 80 percent of its limit | Partial: six-phase runs show no growth and a peak of about 550 MiB with a heap limit; a clean run within configured capacity is still needed |
| REQ-64 | Encryption completeness | Master key rotation; metadata, gRPC, PostgreSQL, backups and spool files encrypted | Open |
| REQ-65 | Access isolation | Trust-group isolation done; tenant isolation, per-collection keys, operator separation | Partial |
| REQ-66 | Backup automation | Scheduled, encrypted backups with retention; restore replays pending rights remediation | Open: manual backup and restore done |
| REQ-67 | Distributed deployment | Replicated, multi-node storage and cloud services | Open: single node only |
| REQ-68 | Storage observability | Alert delivery, rendered dashboards, own-memory alerts | Partial: metrics, traces, panels and alerts verified, including capacity alerts; delivery and memory alerts open |
| REQ-69 | Reconciliation under load | A continuously written collection is reconciled with p95 save latency within twice steady | Open: starvation solved, latency target not met (M05) |
| REQ-83 | Storage capacity | Predictable refusal when full, correct retry classification, capacity monitoring and alerts, recovery, no loss or inconsistent records | Real-store acceptance tests for each | Partial: tests pass for volume-based capacity; byte quotas and recovery by deletion open |

## Requirements for every area

| ID | Area | Requirement |
|---|---|---|
| X-ARCH | Architecture | HLD, LLD, diagrams, data design, contracts, decision records, failure modes, topology, trade-offs, boundaries |
| X-VER | Versioning and maintenance | Immutable revisions or semantic versions for releases, API, migrations, documents, parsers, chunking, embeddings, mappings, retrieval, rerankers, prompts, models, output schemas, guardrails, cache, DAGs, datasets, evaluators, configuration, infrastructure, images, dependencies, documentation, domain policies; with upgrade, deprecation and rollback steps |
| X-SEC | Security | OWASP Top 10, API, LLM and Agentic lists, ASVS, MITRE ATLAS, NIST AI RMF and SSDF, SLSA, OpenSSF, CIS mapped to code and tests; SBOM, provenance; AI threat model; private staging images. No compliance claim without evidence |
| X-CODE | Code quality | SOLID, DRY, KISS, YAGNI, strict typing, PEP 8 and 257, reviewed for correctness beyond tools |
| X-TEST | Testing | Unit, property, adapter, contract, integration, API, end-to-end, regression, boundary, concurrency, transaction, security, adversarial, fault, recovery, load, stress, soak, migration, backup, restore, compatibility, AI evaluation, release artifacts; justify what does not apply |
| X-DOC | Documentation | Simple English, diagrams, API, verified commands and outputs, configuration, security, troubleshooting, runbooks, benchmarks, release history |
| X-DEP | Deployment | Local first, cloud agnostic, AWS and Azure extensible, portable multi-architecture images, Terraform where justified, secure CI/CD; no cloud claim without test |
