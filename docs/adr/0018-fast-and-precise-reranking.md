# 0018. Fast and precise reranking

**Status:** Accepted

**Implementation:** Done and measured on real papers. A cross-encoder reranker (`adapters/crossencoder/rerank.py`, optional `rerank` extra), the chat-model reranker (`adapters/ollama/rerank.py`), per-request `fast` and `precise` profiles with their own candidate pool and time limit (`engine/services/retrieval.py`), and the evaluation (`scripts/eval_retrieval.py`).

## Context

Retrieval returns the right passage within the first ten about 85 percent of the time but at the top only about a third of the time (hybrid search, below). A reranker that reads the question and each passage together fixes much of that. The first one built asks a 7B chat model "does this passage answer the question?" for each passage. It is accurate and takes a minute per question on this Mac, which is too slow for interactive search. The target set for a faster one: reranking in one to two seconds on a MacBook M4, keeping a meaningful part of the accuracy gain, with the model's licence, start-up time and memory known.

## What was measured

Same 36 PubMed Central papers (1,815 chunks), same 32 questions (`evaluation/retrieval-questions-v1.json`), same hybrid search, same pool of the 20 best fused candidates, same `nomic-embed-text` vectors, real OpenSearch and PostgreSQL. MacBook with an M4 and 16 GiB. A hit is relevant when its chunk contains the passage that answers the question. Logs are in `test-logs/`.

| Hybrid search, 32 questions | recall@1 | recall@5 | recall@10 | MRR | nDCG@10 | median | 95th percentile |
|---|---|---|---|---|---|---|---|
| No reranking (three runs) | 0.28–0.34 | 0.66 | 0.84 | 0.47–0.49 | 0.55–0.57 | 0.04 s | 0.05–0.08 s |
| `ms-marco-MiniLM-L-6-v2` (cross-encoder) | 0.41 | 0.78 | 0.91 | 0.58 | 0.66 | 0.27 s | 0.31 s |
| `bge-reranker-base` (cross-encoder) | 0.47 | 0.84 | 0.91 | 0.63 | 0.70 | 1.17 s | 1.29 s |
| `qwen2.5:7b-instruct`, pool 20 (chat model) | 0.75 | 0.91 | 0.97 | 0.82 | 0.86 | 59.5 s | 68.2 s |
| `qwen2.5:7b-instruct`, pool 8 | 0.63 | 0.78 | 0.84 | 0.70 | 0.74 | 22.1 s | 26.2 s |

The latency is the whole search (two engines, the PostgreSQL check and the reranking). The unreranked rows differ from run to run by up to 0.06 in recall@1 because the approximate vector search and the indexing order are not identical each time; gains smaller than that are not evidence.

| | MiniLM-L-6 | bge-reranker-base | qwen2.5:7b |
|---|---|---|---|
| Licence | Apache-2.0 | MIT | Apache-2.0 |
| Download | 80 MB | 1.0 GB | 4.7 GB |
| Start-up with the files cached | 0.08 s | 1.3 s | model load by the Ollama server |
| Start-up including the download | 22 s | 221 s | (pulled once) |
| Memory added to the API process | 0.23 GiB (0.33 GiB after scoring) | 1.1 GiB (1.25 GiB after scoring) | 4.7 GB in the Ollama server |
| Scoring 20 passages of 2,000 characters (worst case) | 0.40 s | 1.7 s | about 60 s |

### Held-out check

Sixteen new questions (`evaluation/retrieval-questions-heldout-v1.json`) about five papers that were in neither the development corpus nor any earlier tuning (`pmc-heldout-v3`), written once and run once, asked against all 41 papers.

| Hybrid search, 16 held-out questions | recall@1 | recall@5 | recall@10 | MRR | nDCG@10 | median | 95th percentile |
|---|---|---|---|---|---|---|---|
| No reranking | 0.69 | 0.94 | 0.94 | 0.77 | 0.81 | 0.04 s | 0.05 s |
| `bge-reranker-base` (fast) | 0.69 | 0.94 | 0.94 | 0.80 | 0.84 | 1.28 s | 1.41 s |
| `qwen2.5:7b-instruct`, pool 20 (precise) | 0.88 | 1.00 | 1.00 | 0.94 | 0.95 | 45.9 s | 53.4 s |

On held-out questions the fast reranker held its time (1.3 s) and did no harm, but its gain was small (MRR +0.03, one question moved up) while the precise reranker's was large (MRR +0.17). The held-out set is too small and too easy to say more than that.

## Decision

* **Two profiles, chosen per request:** `fast` is `BAAI/bge-reranker-base` reading the best 20 candidates with a 10 s limit; `precise` is the chat model reading the best 20 with a 120 s limit. Both are configurable (`RAG_RERANK_*`). `rerank: true` still means `precise`, so existing clients are unchanged. Without a profile, or when it fails or runs out of time, the fused order is kept and the response says why in `degraded`.
* **`bge-reranker-base` is the fast model.** It is the only candidate that keeps a meaningful share of the gain (on the development questions MRR +0.16 of the +0.35 that the 7B model gives, recall@5 0.66 to 0.84; on the held-out questions the gain was small, see above) inside the one-to-two-second target (median 1.2 s, 95th percentile 1.3 s). MiniLM-L-6 is five times faster and uses a fifth of the memory but gives half the gain; it stays supported as a smaller option (`RAG_RERANK_FAST_MODEL`).
* **`precise` stays the default behind the "check passages more carefully" box**, since it is the most accurate by a wide margin, and is expected to take about a minute.
* The cross-encoder is an optional extra (`uv sync --extra rerank`), because it brings ONNX Runtime. Without it `fast` is unavailable and says so.

## What this does not show

* **The targets were met only in part.** The fast model meets the time target. It keeps about 45 percent of the 7B model's accuracy gain on the development questions and much less on the held-out ones; it does not match it. No lightweight model on the list was close to the 7B model's recall@1 of 0.75.
* Thirty-two development and sixteen held-out questions, both written by the author of the system, on English biomedical papers; a difference of one question is 0.03 to 0.06. The held-out set is easy (the unreranked search already finds 69 percent at rank one), so it can show that the fast reranker does no harm and little more.
* The unit tests prove ordering, limits and failure handling with a fake model, not accuracy; the numbers above come from the real-corpus evaluation. A full run through the API with the fast profile has not been measured yet.
* Only two cross-encoders were compared, by decision, to avoid an open-ended search. `bge-reranker-v2-m3` and the Jina rerankers were not tried. Neither model is trained on scientific text.
* Speed and memory are for one Mac with the system otherwise idle; a busy machine or a larger pool will be slower. Scoring cost grows with the pool and the length of the passages.
* The 7B model's accuracy was measured with log probabilities of "Yes" on its first token; a different chat model needs its own measurement.


## Correction and independent check (20 December 2026)

**The decision above was not what shipped.** The code and the settings named `Xenova/ms-marco-MiniLM-L-6-v2` as the
fast model from the day the profiles were built, and every answer evaluation used it, while this page said
`bge-reranker-base`. Nothing compared the two, so it went unnoticed. `tests/docs/test_decisions_match_configuration.py`
now fails when this page's decision and the shipped defaults differ.

**Why it mattered.** The development questions that chose between the models are not representative: there MiniLM
and bge are level (gold passage in the best six: 0.909 against 0.900). On 55 questions about papers no earlier set had
used, with the same pool of 20 (`test-logs/rerank-sweep-20261220.log`, commit `5dd903a`):

| Gold passage within the best k, 55 unseen questions | k=1 | k=3 | k=6 | k=8 | k=12 |
|---|---|---|---|---|---|
| Fused hybrid search, no reranking | 0.382 | 0.618 | 0.727 | 0.782 | 0.909 |
| `ms-marco-MiniLM-L-6-v2` | 0.327 | 0.564 | **0.655** | 0.745 | 0.873 |
| `bge-reranker-base` | 0.673 | 0.836 | **0.927** | 0.964 | 0.964 |

MiniLM is **worse than no reranking** on unseen papers (three questions had the gold passage first and lost it);
bge puts it in the best six for 93%. bge is slower (median 1.9 s, 95th percentile 2.9 s against 0.28 s; about 0.7 GiB
more memory) and that is the price of accuracy, which comes first here.

**What was changed, from these measurements.**
* The fast model is `bge-reranker-base`, pinned to a commit and file hashes (`rerankers.json`); MiniLM stays available.
* The answer step reads **8** passages, not 6: gold within the best 8 is 0.964 against 0.927 on the unseen questions
  (0.918 against 0.900 on the development ones).
* The fast limit is 10 s, not 3: the 95th percentile of the model is 2.9 s on an idle machine, so 3 s would have
  fallen back to the worse order whenever the Mac was busy.
* `/v1/answers` and `/v1/compare` use the fast reranking when the client does not say; before, only the browser did.
* **A pool of 40 was tried and not adopted:** one more unseen question found, five fewer on the development ones,
  twice the latency (median 4.0 s, 95th percentile 6.3 s). Combined at depth 8: 0.927 against 0.933 with a pool of 20.

Limits: 55 unseen and 110 development questions, one corpus of 73 papers, one run each; a difference of one
question is 0.02 to 0.01. The sealed acceptance set has not been used for any of this.
