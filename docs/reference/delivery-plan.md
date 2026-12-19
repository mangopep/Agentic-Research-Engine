# Phase 2 delivery plan, M09–M15

!!! info "Status: partly implemented"
    M01–M10 are built and measured on real services. M11–M15 are audited below; the gaps are the work that remains. Statuses were set by reading the code and tests on branch `feat/retrieval` on 2026-12-19; **verified** means run against real services, not against fakes.

The milestones group the requirements in [requirements.md](requirements.md) (same IDs); they add none. They complete and prove what exists. Status words: **verified**, **unverified** (built, tested only with fakes or not run live), **partial**, **missing**.

## M11 — LLMOps and model lifecycle (REQ-19 to REQ-22, REQ-46)

| Item | Status | Basis and gap |
|---|---|---|
| Model provider ports, configurable models | unverified | Chat and embedding ports, Ollama adapters, `chat_model` and embedding settings. Embeddings verified live (ADR 0017); chat adapter has a live test, no recorded answer run |
| Model versioning and provenance | unverified | Models are identified by server digest; each answer and ledger row records model, prompt id, version and hash. Not shown on a live answer |
| Versioned prompts, typed variables, validation | verified | 11 prompt tests: placeholders equal declared variables, limits, no re-expansion, released versions immutable |
| Langfuse | unverified | Optional exporter without prompt or passage text, adapter tests only; never run against a Langfuse |
| Traces, latency, tokens, errors | partial | PostgreSQL ledger of every call (real database test); Prometheus and trace spans for the model stack are not seen on a live answer |
| Context window and token budgets | partial | Evidence is capped in characters per paper and in total, not counted in tokens |
| Timeouts, cancellation, failures | unverified | Retry within a budget, refusal not retried, a closed page cancels the work (fake tests); not exercised with a real model |
| Local first, no paid service required | verified | Ollama, PostgreSQL, OpenSearch; Langfuse and the cross-encoder are optional |

## M12 — Answer generation and scientific correctness (REQ-23 to REQ-26, REQ-13, REQ-29 to REQ-31, REQ-49 to REQ-52, REQ-62)

| Item | Status | Basis and gap |
|---|---|---|
| Context from authorized retrieval | verified | Scope cannot be empty; PostgreSQL re-check (real services) |
| Grounded answers, claim citations, page and version links | unverified | Deterministic checker (known citation, numbers present in the cited passage, quote limits): 18 tests. No live answer run recorded |
| Unsupported claims and abstention | unverified | Failing sentences cut or the answer withheld; model refusal is an honest "insufficient" (fake model) |
| Prompt injection and malicious documents | partial | Quoting cannot be closed by passage text (property tests); no adversarial documents run through a real model |
| OCR number uncertainty | verified at the checker | A number only an unverified passage holds is never accepted; real OCR evidence in ADR 0016 |
| Query rewriting, retrieval grading | missing | Not built (REQ-13, REQ-29). Self-correction is bounded: at most 3 repairs, default 1 |
| Comparison across documents | unverified | Each paper searched alone, 2–6 papers; fake-model tests |
| Answer, groundedness and citation evaluation | partial | Script and 40 questions exist (`scripts/eval_answers.py`); no recorded run, no regression gate |

## M13 — APIs, caching and reliability (REQ-33 to REQ-41, REQ-34, REQ-35)

| Item | Status | Basis and gap |
|---|---|---|
| REST and SSE | unverified | `/v1` search, answers, compare, streaming, feedback, browse; tests with fakes |
| Redis caching | missing, to be decided by measurement | Retrieval takes about 0.04 s; answers take seconds to a minute and ADR 0007 refuses an answer cache. Cache only what a measurement shows is worth it |
| Authentication, authorization, isolation | partial | One shared bearer token; collection scope enforced in every query; no roles or per-user collections |
| Validation, limits, budgets | partial | Unknown fields refused, sizes and times per route, a bounded number of waiting questions refused with a retry time; no per-client rate limit |
| Concurrency, cancellation, backpressure | unverified | Model slot and capacity check; not run under concurrent real load |
| Errors and degraded modes | verified in part | Problem responses; hybrid falls back to keyword, reranking falls back to fused order, both reported |
| End-to-end latency | missing | Retrieval measured; the API with fast and precise reranking has not been |

## M14 — Working application and integrated acceptance (REQ-54, REQ-56, REQ-70 to REQ-79)

| Item | Status | Basis and gap |
|---|---|---|
| Streamed answers, clickable citations, source passage | unverified | Ask view, passage panel, stop button; strict content policy tested; never driven in a browser |
| Quick, Careful, Off | unverified | Select added, request reaches the service (tests) |
| Comparison, uploads, library | unverified | Views and routes exist; uploads tested with fakes and PMC/PDF paths |
| Ingestion and processing status | partial | A status view exists; per-document stages and retry are not shown |
| Evaluation results view (REQ-74) | missing | |
| Feedback | unverified | Stored with the trace id (fake test); not shown to a reviewer |
| System health | partial | A status view; not tested by stopping a dependency |
| Sign-in | unverified | Token sign-in; no session expiry or roles |
| Playwright on the real stack | missing | No browser test exists |
| Discovery-to-answer pipeline in the browser | missing | Pipeline verified to embedding (`make live-pipeline`); not through retrieval and answers |

### M14 design specification (added 2026-12-19)

The interface is a research workspace of Apple-level finish, built on the existing one, not beside it. **Architecture decision:** keep the current approach (static files served by the API, ES modules, no build step, no framework). It already meets the strict content policy (no inline code, no outside hosts, no network font), needs no Node toolchain in the wheel, and 465 lines are cheap to split. The rewrite is a split into `tokens` (themes and semantic tokens), `components`, `api` (the client and its error handling), `state`, and one module per feature. Nothing is reimplemented that works; the API contracts do not change.

| Requirement | Plan |
|---|---|
| Identity | One restrained system: type scale, 4 px spacing grid, hairline borders, two shadow levels, one accent per theme; no gradients except a faint Aurora atmosphere; system font stack (SF Pro on Apple), optionally a bundled open-licence font |
| Eight themes | Aurora (initial brand), Pearl, Obsidian, Midnight, Rose Quartz, Emerald, Paper, Cosmic, as semantic tokens only (background, surface, text, border, accent, status, chart, shadow, type, space, motion); components never use a raw colour. System light or dark picks the starting theme; the user's choice is stored and applied before first paint |
| Workspace | Welcome and composer; collapsible sidebar with searchable history; streamed answer with inline citations; source inspector; comparison workspace; library with upload and version state; ingestion monitor; evaluation and feedback; health and settings; Quick, Careful and Off; command palette and global search; desktop, tablet and mobile layouts |
| History | Stored in the browser only unless the API already stores it; no invented server features |
| Interaction | Keyboard navigation, accessible tooltips, loading, empty, error and retry states, cancellation, reduced motion |
| Honesty | Every value comes from the API. A view whose backend does not exist yet says so and is listed as a gap, not drawn with sample data |
| Acceptance | Playwright against the real stack and real models: all eight themes, three viewports with real screenshots inspected, keyboard use, WCAG 2.2 AA contrast checks (axe), streaming, citations, upload, comparison, errors and recovery; layout shift, load time and memory recorded |

### M14 additions: mobile, scrolling, performance, security (added 2026-12-19)

| Area | Requirement | Status and plan |
|---|---|---|
| Mobile | 320 to 2560 px, portrait and landscape; drawer navigation; bottom-sheet inspector; composer above the keyboard; safe areas and dynamic viewport height; 44 px targets; 16 px inputs (no zoom); no horizontal scroll; wide tables, equations and code scroll inside their own box | Built into the new styles and checked in Playwright at 320, 375, 390, 430, 768, 1024, 1440, 1920 and 2560 px. **Limit:** no physical phone or tablet is attached to this machine, so touch and keyboard behaviour is verified in Chromium, Firefox and WebKit device emulation only; that is stated in the acceptance record and real-device testing is left to the owner's pass |
| Scrolling | Native scrolling; follow the stream only while the reader is at the bottom; a "jump to latest" control; stable position as content renders; restore position per conversation; bounded DOM | Built in the research view; measured with a long-conversation fixture that is labelled as a fixture, never shown as research |
| Performance | LCP 2.5 s, INP 200 ms, CLS 0.1, acknowledgement 100 ms, no sustained long tasks, no unbounded memory growth; cold and warm separately; mobile CPU and slow-network throttling | Measured with Playwright and Chrome traces; P50 and P95 reported only where the sample justifies them; no frameworks, no web fonts, no build step, so the payload is small by construction |
| Frontend security | No raw HTML from models or documents; links limited to http(s) and same-origin; strict CSP; frame protection; Permissions-Policy; private responses not cached; no secrets in the bundle | Text-only rendering is built and tested (no `innerHTML`, enforced by a test over every UI file). To add: Permissions-Policy, a streamed-XSS test, URL-scheme checks. **Decision needed later:** the access token is held in `sessionStorage` (this tab only, never `localStorage`); an HttpOnly cookie session with CSRF protection needs a login route and per-user identity that do not exist yet (REQ-36, REQ-76), so it is tracked there, not claimed |
| Lifecycle latency | Request acceptance, retrieval, reranking, context, time to first token, first verified content, streaming rate, verification, total, cancellation | Server-side timings exist for retrieve, rerank and total; first token, first verified content and cancellation are not yet recorded. To be added and measured before any optimisation |
| Browsers | Chromium, Firefox, WebKit | Playwright runs all three |

## M15 — Final acceptance and release preparation (REQ-80 to REQ-82, F-08, F-12 to F-14)

All open: traceability for groups C–G, the remaining OCR and backup risk treatment (REQ-07, REQ-08, REQ-66), resource measurements, clean-clone installation, API documentation, runbooks, release and rollback notes, and the owner's acceptance pack. REQ-82 is the owner's, and Phase 3 does not start before it.

## Accuracy first (added 2026-12-19)

Accuracy outranks speed, caching and milestone dates. Rules in force: every stage is measured on its own (retrieval, ranking, context, generation, checks); every wrong answer is traced to a root cause and gets a permanent regression test; an answer is never called verified because its words or numbers appear in a passage, so an answer records whether its **meaning** was also checked and the page says exactly what was checked; development, first held-out and independent benchmark sets are kept apart and used under the rules in [evaluation/README.md](https://github.com/mangopep/Agentic-Research-Engine/blob/main/evaluation/README.md); thresholds and the 95 % engineering target are never changed to fit a result, and any speed work must first show unchanged accuracy. The measured results, with their limits, are in [ADR 0020](../adr/0020-answer-accuracy.md).

## Order of work

1. Run the real answer evaluation and a real streamed answer, fix what it shows (M11, M12).
2. Close the M13 gaps that a measurement or a test justifies; no new infrastructure without a number.
3. Playwright on the real stack with the missing views (M14).
4. Documentation, traceability and the acceptance pack (M15).
