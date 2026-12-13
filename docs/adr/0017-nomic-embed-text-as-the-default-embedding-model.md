# 0017. nomic-embed-text as the default embedding model

**Status:** Accepted

**Implementation:** The Ollama adapter, the chunker and the embedder are implemented. Both candidate models were run on 36 real papers through the real extractor, chunker and embedder (`scripts/eval_embeddings.py`). Retrieval quality on real user questions has not been measured, because no question set exists yet.

## Context

[0004](0004-local-models-first.md) says Ollama is the default for embeddings but not which model. The model sets the vector size in the search index, the time to ingest a library, and how much memory the machine needs. Changing it later means embedding everything again.

## What was measured

Two models that Ollama serves under open licences, on the same 36 PubMed Central papers (2,419 chunks of about 360 tokens each, from PDFs). Local Mac, one model server.

| | nomic-embed-text | bge-m3 |
|---|---|---|
| Licence | Apache-2.0 | MIT |
| Vector size / context | 768 / 2,048 tokens | 1,024 / 8,192 tokens |
| Chunks embedded per second | 31 | 9 |
| Slowest call of 152 (95th percentile) | 0.68 s | 2.5 s |
| Peak memory of the model server | 429 MiB | 1,771 MiB |
| A paper's title finds the paper (among the best 5 papers) | 100% | 100% |
| A sentence from a paper finds the paper (best 5, own chunk left out) | 94.4% | 95.8% |
| Mean reciprocal rank of that sentence | 0.87 | 0.92 |
| Texts refused, vectors wrong, numbers lost | 0, 0, 0 | 0, 0, 0 |

Both passed every target fixed in advance: every vector the right size and unit length, no chunk refused, no number lost, no chunk crossing a section, titles and sentences finding their paper in at least 85 percent of cases.

## Decision

**`nomic-embed-text` is the default.** It is 3.5 times faster, uses a quarter of the memory, and its retrieval measures are within two queries of bge-m3's on 144 (a difference this size is not evidence that either is better). The documents are embedded with the prefix `search_document: ` and questions with `search_query: `; the adapter takes both as settings and records them with the vectors.

**`bge-m3` stays available** as a configured alternative for a collection that needs longer chunks or better scores. Models are identified by the server's digest, so vectors from different models are never mixed in one index (see the adapter tests, and the live test of a model replaced under the same name).

## What this does not show

* The retrieval measures are proxies. A title or a sentence from a paper finding that paper tells us the vectors are topical, not that a question gets the right passage. A real question set and judged answers are needed, and are part of the evaluation work still to come.
* Thirty-six papers, in English, mostly biomedical.
* Our estimate of tokens (three characters to one) was right on median and 10 percent low at worst. Chunks are at most 512 estimated tokens, so no chunk came near either model's context. A model with a 512-token context, such as `mxbai-embed-large`, would need a smaller chunk limit.
* Speed and memory are for one Mac. A larger library is a linear multiple of the speed: 100,000 chunks is about 54 minutes with nomic-embed-text and about 3 hours with bge-m3.
* A chunk the model refuses is skipped, counted and reported (see the pull request that adds batch isolation). Nothing yet stores a skipped chunk for a later retry; the ingestion pipeline has to.
