# 0019. No Redis cache yet

**Status:** Accepted

**Implementation:** Measured on real requests through the running application (Prometheus histograms of the `rag.retrieval.duration`, `rag.model.duration` and `rag.answer.duration` metrics). Nothing is cached; the decision is what would have to be true for that to change.

## Context

The requirements ask for Redis caching "where justified by measured benefit", with isolation, invalidation and outage behaviour. [0007](0007-no-answer-cache.md) refused an answer cache because a key built from the question alone would serve stale text after re-indexing and text another person may not read. A cache is infrastructure: a service to run, secure, back up, monitor and keep consistent with PostgreSQL.

## What was measured

Five real answers through the browser against the running stack (Quick profile, `qwen2.5:7b-instruct`, M4 laptop):

| Stage | Mean time | Share of an answer |
|---|---|---|
| Embedding the question | 39 ms | 0.5 % |
| Search (both engines, including the embedding) | 90 ms | 1.1 % |
| PostgreSQL check of the candidates | 5.5 ms | 0.1 % |
| Answer model call (about 1,300 prompt tokens in, 15 out) | 8.0 s | 97 % |
| Whole answer | 8.2 s | |

## Decision

**No cache now.**

* Caching embeddings or search results would save at most about 40 to 90 ms of 8.2 s. That is not worth a service.
* The only cacheable cost is the model call. An answer cache would save about 8 s on an exact repeat of a question, for the same person, over the same collections, the same corpus version, the same model, prompt and reranking profile. We have **no measurement of how often that happens**: the evaluation sets contain no repeats, and the interface keeps the history of answers in the browser, so reopening one asks nothing. A cache whose hit rate is unknown is not justified.
* One API process serves an installation, so a process-local cache would do if one were ever needed; Redis would be needed only for several processes.

## What would change this

Any of: usage showing that more than about one question in ten is an exact repeat; a second API process; or search time growing past a second at a larger corpus. Then the design is: key = hash of (normalised question, sorted allowed collection ids and chosen document ids, corpus version, embedding digest, chat digest, prompt id and hash, reranking profile); the corpus version is the newest index sync time of the collections in scope, so re-indexing, deleting or withdrawing a document changes the key; the value holds the verified answer record only, never passage text a reader may not see; an outage of the cache is a miss, never an error; and the first measurement after enabling it is the hit rate, with a switch to turn it off.

## What this does not show

* Five requests are a small sample; the shares are stable because the model dominates, but the absolute times depend on the machine and the model.
* The prompt is processed from scratch each time. Reusing the model server's prompt cache for the fixed system part is a cheaper way to save time than any of the above, and is not done.
