# Testing, Evaluation and Benchmarks

!!! info "Status: partly implemented"
    Tooling and architecture tests exist. All runtime, AI evaluation and performance testing below is target design. No quality or performance results are claimed.

## Test levels

| Level | Checks | Uses |
|---|---|---|
| Unit | Chunking, fusion, budgets, state transitions | No I/O |
| Contract | Every adapter honours its port | Same suite for fake and real |
| Integration | PostgreSQL, OpenSearch, migrations, leases | Real services in containers |
| End to end | Ingest to cited answer | Small public fixture set, small or fake model |
| Browser acceptance | The application as a person uses it | Playwright, full stack, real services and models |
| Failure | Crashes, timeouts, outages, duplicate delivery | Fault injection |
| Security | Injection, access filtering, request forgery, limits | Hostile fixtures |
| Architecture | Dependency rules and packaging | Implemented |

Default tests need no network after setup, no paid service and no real credentials. Model behaviour is faked except where it is the thing under test.

## AI evaluation

Each domain pack ships a versioned set of questions, the evidence that should be found, and unanswerable questions.

| Stage | Measures |
|---|---|
| Retrieval | Recall@k, ranking quality (nDCG, MRR) |
| Citations | Share valid; share that actually support the claim |
| Answers | Correctness and groundedness against references |
| Abstention | Declines unanswerable questions without declining answerable ones |
| Agent | Task success, steps, tool errors, budget exhaustion |

A model used as a judge is checked against human labels before its scores are trusted. Results record dataset, model, prompt, chunker and code versions. A change is compared with the current baseline; thresholds are set only after a baseline exists.

## Planned comparisons

Search backends are compared as set out in [ADR 0003](../adr/0003-opensearch-derived-index.md#planned-comparison-with-pgvector).

## Performance benchmarks

Measure ingestion throughput per stage, retrieval latency, time to first token, total latency, concurrency before errors, and memory and disk use. Every result states hardware, models, corpus size and configuration. Results are comparable only when those match, so benchmarks do not run as pass/fail gates on shared CI runners.

## Integrated acceptance

A feature is accepted when it works in a browser against real services. Lower levels may use fakes; acceptance may not, and shipped code contains no mock answers, simulated metrics or hard-coded success states.

| Check | What it proves |
|---|---|
| Browser suite (Playwright) | Normal and complex questions, insufficient evidence, guardrails, citation verification, sign-in and roles, document ingestion, streaming and stopping, caching, concurrent users, dependency failure and recovery |
| Pipeline acceptance | One real document passes discovery, extraction, chunking, embedding, indexing, retrieval and generation, and appears as a verified, clickable citation. Each stage's output is checked in PostgreSQL and the index, not only on screen |
| Honesty check | With the backend failing or empty, the interface says so; a repository check finds no fixture data in shipped interface code |
| System evaluation | Answer quality, retrieval accuracy, citation accuracy, latency and reliability measured through the running application on versioned datasets; the report names dataset, model, prompt, chunker and code versions; later runs are compared with a baseline |
| Launch rehearsal | The documented launch procedure is executed from a clean clone |
| Owner acceptance | The owner launches the application, asks questions and validates the results. The outcome is recorded. Passing automated tests does not replace it |

Browser tests run on the same stack as the stack tests and record screenshots and traces on failure. Quality and latency figures are reported with hardware and configuration and are not pass/fail on shared CI runners, except the regression gate against a recorded baseline on the same configuration.
