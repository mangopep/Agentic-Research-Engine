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
