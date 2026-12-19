# Search Index

!!! info "Status: partly implemented"
    Writing, syncing, deleting, rebuilding and securing the index are implemented and tested on a real OpenSearch and a real PostgreSQL. **Queries** (keyword, vector, hybrid, reranking) are the next milestone and are not built: nothing reads the index yet. Where a statement below is about search, it says so.

The index finds chunks quickly. It is **derived data** ([ADR 0003](../adr/0003-opensearch-derived-index.md)): PostgreSQL and the stored files are the truth, and the index can be deleted and made again from them at any time.

## What is indexed

A chunk is indexed when **all** of these hold, decided by PostgreSQL and nothing else:

- it belongs to the active version of a live document, and that version is `ready`;
- the document's stored rights decision allows **embedding** and **indexing**, and no action that removes it from the index or the vectors is still pending;
- it has a vector from the embedding model the index was built for.

Each index document is keyed by the chunk's own ID, so writing it twice is one document.

| Field | Meaning |
|---|---|
| `chunk_id`, `collection_id`, `document_id`, `version_id`, `source`, `external_id` | Stable identity and the owner; every query and delete carries the collection |
| `text`, `title`, `section`, `section_path` | What is searched and quoted. The title is empty when the rights do not allow metadata |
| `page_start`, `page_end`, `ordinal` | Where the chunk is, for a citation |
| `quote_allowed` | The rights allow quoting this text in an answer |
| `numbers_unverified`, `flags` | `ocr-numbers-unverified`: the chunk was read by OCR and holds digits (see below). `retracted`: the work was retracted |
| `embedding_model`, `embedding` | The model's identity (name, digest, dimension, text format) and the vector |
| `content_sha256`, `chunker_version`, `indexed_at` | Provenance |

The mapping is **strict**: a field that is not listed is an error. The vector field is HNSW on the Lucene engine, which applies the collection filter *while* it walks the graph, so a mandatory filter does not cost recall. The dimension and the model are not constants: they are written into the mapping's `_meta` and checked every time the index is opened, so vectors of two models never share an index.

## Unverified numbers

OCR reads digits unreliably ([ADR 0016](../adr/0016-pdf-extraction-with-pypdf-and-ocr-fallback.md)). The extractor marks every OCR block that holds a digit; the chunker puts `ocr-numbers-unverified` on each chunk made from such a block; the chunk table keeps it (`chunks.flags`); the index copies it into `flags` and `numbers_unverified`; search results will carry it. **Answer generation must not base a numerical claim on a chunk with this flag.** It may use the chunk's words, and it must say the numbers were not verified. The flag is on the chunk, so a chunk that joins an OCR paragraph with others carries it too (chunks never join text across sections).

| Part | Status |
|---|---|
| Extractor marks OCR blocks that hold digits | Implemented, tested |
| Chunker flag, chunk table column, index fields | Implemented, tested on real PostgreSQL and OpenSearch |
| Search results carry the flag | Implemented (M10) |
| Generation refuses numerical claims from flagged chunks | Pending (M12) |

## Staying equal to PostgreSQL

The two stores cannot share a transaction, so the index is not updated from a log of events that could be lost. `index sync` compares two sets of chunk IDs per collection, what PostgreSQL says should be there and what the index holds, removes what must not be there and writes what is missing.

| Event | Effect at the next sync |
|---|---|
| New version of a document | The new chunks are written and the old version's are removed in the same pass |
| Version withdrawn, document deleted | Its chunks leave the index |
| Rights narrowed | Chunks leave the index; an action still pending also keeps them out |
| Quotation no longer allowed | The chunk stays and `quote_allowed` is false |
| A write failed | Reported with whether to try again; the next pass writes it |
| The process died half way | The next pass finishes it |
| The index is lost | The same pass, run against an empty index, rebuilds it |

When a right is withdrawn, the rights sink does not wait for a sync: it removes the version from the index (and drops its vectors) in the same step that records the action as applied. Without a configured index there is nothing to remove, and that is logged.

Every search result will still be checked against PostgreSQL before use (`DocumentStore.active_chunks`, implemented), so a stale entry cannot leak removed content.

## Access control

| Layer | What it does | Status |
|---|---|---|
| TLS on every connection, no anonymous access | A certificate from the stack's own authority; protocol 1.2 and 1.3 | Implemented, tested |
| Two accounts | `rag-indexer` writes and creates only `rag-chunks*` indexes; `rag-searcher` can only read them. The administrator's password is given to nothing | Implemented, tested: a read-only write, delete, another index, cluster settings and the security index are all refused with 403 |
| Only what search needs is installed | The security plugin and k-NN; the other 20 plugins of the official image are removed | Implemented |
| Collection isolation | `AccessScope` cannot be empty, every delete and listing carries the collection, and every search must carry the caller's collections | Implemented for writes and deletes (tested); searches arrive with M10 |
| Document-level security in OpenSearch per collection | Not used. Isolation is enforced by this code, not by the server | By design, stated here |

## Operating it

```bash
docker compose --profile maintenance run --rm index status    # what should be indexed, what is, the difference
docker compose --profile maintenance run --rm index sync      # make them equal (also a task of the ingestion DAG)
docker compose --profile maintenance run --rm index rebuild   # new generation, checked, then the alias moves
```

`rebuild` fills a new index generation while the alias still serves the old one, checks that it holds exactly what PostgreSQL says it should, and then moves the alias in one call. It keeps the old generation unless `--retire-old` is given. Use it after a mapping change.

The embedding server must be reachable (the model's identity is read from it), and `RAG_OPENSEARCH_URL` set. Without them the command exits 2 and the DAG task is skipped, not failed.

## What was measured

| Check | Result |
|---|---|
| Real OpenSearch 2.19.9 with security on, real PostgreSQL | 4 tests: accounts and powers, model and dimension check, PostgreSQL deciding what is searchable (new version, narrowed right, pending removal, quote flag, withdrawal, deletion, another collection untouched, repeat changes nothing), rebuild by generation and recovery from a deleted index |
| Scripted-server tests of the adapter | 12: batching, idempotent IDs, failure classification, wrong model or dimension refused, delete scoping, paging, alias swap, address and credential rules, response size cap |
| Sync service | 6: add, remove, repeat, empty collection, batches, partial failure and recovery |
| Image scan | The derived image scans clean (no accepted finding) |

**Query latency and recall** are measured on 36 real papers and 32 questions (`scripts/eval_retrieval.py`, [ADR 0018](../adr/0018-fast-and-precise-reranking.md)); hybrid search answers in about 0.04 s. **Not measured yet:** indexing throughput and memory at corpus scale, the planned comparison with pgvector in ADR 0003, and an index-lag metric (the worker does not report one yet).

## Image

`deploy/opensearch/Dockerfile` builds from the official 2.19.9 image with only the security and k-NN plugins, two library patches inside the security plugin (Guava 33.7.2 and snappy-java 1.1.10.9, checked against pinned digests) and the unused `shadow-utils` package removed. The unmodified image had nine fixable findings, all in components removed or patched here. Return to the official image when a release fixes them.
