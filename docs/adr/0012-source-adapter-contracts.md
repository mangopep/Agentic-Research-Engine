# 0012. Source adapters declare capabilities

**Status:** Accepted

**Implementation:** Implemented for the local directory and arXiv sources. Nothing orchestrates them yet: the ingestion pipeline (M04) and scheduling (M05) are not built.

## Context

The first source was a local directory with one contract: list references, fetch bytes into memory. arXiv differs in four ways that matter: documents have revisions, discovery must resume from where it stopped, PDFs are too large to hold whole, and the upstream limits request rate. A single contract either forces every source to implement operations that mean nothing to it, or hides these differences from ingestion.

## Decision

The contract in `engine/core/sources.py` is split by capability. A source implements what it can do meaningfully, and ingestion tests for the capability with `isinstance`.

| Capability | Meaning | Local directory | arXiv |
|---|---|---|---|
| `DocumentSource` | List, then read whole documents | yes | no |
| `IncrementalSource` | `discover_since(checkpoint)` returns a `Discovery` | no | yes |
| `StreamingSource` | `open(id, revision)` returns a bounded stream | no | yes |

- A `DocumentRef` carries a stable `external_id`, an optional `revision`, an optional UTC `updated_at`, a source URL and the source's metadata as it was said. A missing key means the source did not say; an empty value means it said "empty". The core invents nothing, including licences.
- A `Discovery` is an async iterable of references. Its `checkpoint` and `report` raise until the iteration has finished, so an interrupted run cannot advance anything. A checkpoint is an opaque short string owned by the source. The orchestrator stores it with the work it covers, after that work is recorded or handed off.
- A `DocumentDownload` is a stream with the rule `ObjectStore.get` already has: it raises at its end if what arrived is not what was announced, so a consumer acts only after the end.
- Failures use the engine's classes: `DependencyUnavailableError` (retry), `RateLimitedError` (retry after the stated time), `DependencyFailedError` (do not retry), `PayloadTooLargeError`, `IntegrityError`. An upstream failure is never an empty result.
- The engine core imports no source. arXiv lives in `adapters/arxiv/`.

## Consequences

- A website, API or database source implements the capabilities it can. A source without revisions leaves `revision` as `None`.
- The local directory is not streaming. If ingestion wants one path, it adds a small adapter from `DocumentSource` to `StreamingSource`; the contract does not need to change.
- The orchestrator (M04) must handle both discovery shapes. That is deliberate: they differ in what can fail and how to resume.
- `ArxivClient` enforces arXiv's request spacing inside one process. Several processes need one shared limiter, which the scheduler (M05) owns.
