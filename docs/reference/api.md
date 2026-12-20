# HTTP API

!!! success "Status: implemented"
    Every route below exists, is covered by tests (`tests/runtime/test_research_api.py`) and is used by the browser interface. A test fails if a route of the application is missing from this page.

Base path `/v1`. Every request needs `Authorization: Bearer <token>`. Errors are `application/problem+json` with a stable `type` (`urn:rag-engine:error:…`), a `title`, a `detail` and, for `429`, `retry_after_seconds` and a `Retry-After` header. Responses are `Cache-Control: no-store`. Bodies reject unknown fields. Pages are bounded: `limit` is at most 200, and a cursor (`after`) comes from the previous page.

## Who may call what

| Role | May |
|---|---|
| viewer | `GET` collections, documents, passages, system status; `POST` search, answers, compare, feedback |
| editor | everything a viewer may, and add documents |
| admin | everything an editor may, and read everyone's feedback |

A client limited to some collections sees only those: the others are absent from listings and a request for one is `404`. Roles, collections and limits: [security](../production/security.md).

## Routes

| Route | Role | What it does |
|---|---|---|
| `GET /v1/collections` | viewer | The collections you may use, with document, searchable and passage counts. |
| `GET /v1/collections/{id}/documents?limit&after` | viewer | Documents with their state: `searchable`, `processing` or `failed` (with the reason), passage count, and how many scanned passages have unverified numbers. |
| `POST /v1/collections/{id}/documents?may_use=true&filename=` | editor | The file is the body (PDF or PubMed Central XML). `may_use=true` is your statement that you may use it; without it nothing is stored. `202`: it is read, split and indexed in the background. |
| `POST /v1/search` | viewer | `question`, optional `collection`, `documents`, `mode` (`keyword`, `vector`, `hybrid`), `top_k` (1–30), `rerank` (`false`, `"fast"`, `"precise"`). Returns passages with scores, ranks, place in the paper, licence, whether the text may be shown, and `degraded` when something could not be done as asked. |
| `GET /v1/passages/{chunk_id}` | viewer | One stored passage: text only where its licence allows quoting, its paper, section, pages, stored version, licence and credit. |
| `POST /v1/answers` | viewer | `question`, optional `collection`, `documents`, `rerank` (`"fast"` when omitted; `false` switches it off), `stream`. See below. |
| `POST /v1/compare` | viewer | Like answers, for `documents` (2–6 required): each paper is searched on its own. |
| `POST /v1/answers/{trace_id}/feedback` | viewer | `rating` (`helpful`, `wrong`, `unsupported`, `not-helpful`) and an optional `note`. Accepted only from the client the answer was made for (the trace id comes from `X-Trace-ID`) and only while that client may still use every collection the answer drew on; a second rating replaces the first. Any other case, a missing answer, someone else's answer, a collection since lost, is the same `404`. It is not used as evaluation or training data. |
| `GET /v1/feedback?limit` | admin | Recent ratings, with who gave them (`unattributed` for those written before authorship was recorded). |
| `GET /v1/system/status` | viewer | Whether answering is ready, the models in use, what is missing, and whether each reranking profile is `ready`, `loading` or `unavailable`. |
| `GET /health/live`, `GET /health/ready`, `GET /version` | none | Probes and the build. |
| `GET /ui/` | none | The browser interface (its files only; every data call needs the token). |

## An answer

`status` is `verified`, `repaired` (after one correction), `partial` (sentences that failed were removed), `insufficient_evidence` (the papers do not say), `needs_clarification` (the question does not say which study it is about and the best passages come from four or more papers: `text` lists the candidate studies by their own titles, each cited, and asks which is meant; no model was used and `support` is `clarification`; ask again with `documents` set to one of the cited `document_id`s) or `unverified` (it failed the checks and is withheld; `text` is empty). **`support` says what was checked**: `meaning_checked` (the rules for citations, numbers and words, and a model's judgement that each sentence follows from its cited passages) or `numbers_and_citations` (the rules only). `verified` never means more than the checks named in `support`.

Other fields: `text`, `claims` (each sentence with its citation numbers), `citations` (number, passage id, paper, section, pages), `violations` (which rule failed and why), `attempts`, `model` (name and digest), `prompt` (id and version), `retrieved`, `seconds`, `note` (what the system did on the way, for example that it widened the search), `degraded` (what retrieval could not do as asked) and `trace_id`, which joins the answer to its logs, traces, model-call records and feedback.

With `stream: true` the response is a server-sent event stream: `start`, `status` (`waiting`, `retrieving`, `generating`, `verifying`, `correcting`), `sources`, then one `claim` per sentence **after** the answer has passed its checks, then `done` with the full record, or `error`. Nothing unchecked is streamed as an answer. A client that disconnects cancels the work.
