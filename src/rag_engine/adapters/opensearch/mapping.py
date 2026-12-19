"""The index mapping, as data, and the names derived from it.

Choices that differ from the reference implementation this was reviewed against, and why:

* The vector engine is `lucene`, not `nmslib`. Lucene applies a filter *while* it searches the
  graph, which is how a collection filter can be mandatory without losing recall. The `nmslib`
  engine is deprecated in current OpenSearch releases.
* The dimension and the model are not constants: they come from the embedding model, are written
  into the mapping's `_meta`, and are checked when the index is opened.
* The mapping is `strict`: a field that is not listed is an error, not a silent new field.
* Every document has a collection, and the text has two analysers: one that stems words for
  recall, and one that does not, so an exact term can be matched. Neither keeps a number's sign
  or unit; that is a limit of the standard tokenizer and is stated in the design page.
"""

import hashlib
from typing import Any

from rag_engine.engine.core.indexing import SCHEMA_VERSION

ALIAS = "rag-chunks"
SPACE = "cosinesimil"  # vectors are unit length, so this equals the dot product


def slug(model_identity: str) -> str:
    """A short, stable tag of the embedding model for the index name."""
    return hashlib.sha256(model_identity.encode()).hexdigest()[:10]


def physical_name(alias: str, model_identity: str, generation: int) -> str:
    return f"{alias}-v{SCHEMA_VERSION}-{slug(model_identity)}-g{generation}"


def index_body(
    model_identity: str,
    dimension: int,
    *,
    shards: int = 1,
    replicas: int = 0,
    m: int = 16,
    ef_construction: int = 128,
    ef_search: int = 100,
) -> dict[str, Any]:
    return {
        "settings": {
            "index": {
                "number_of_shards": shards,
                "number_of_replicas": replicas,
                "knn": True,
                "knn.algo_param.ef_search": ef_search,
                "refresh_interval": "5s",
                "mapping.total_fields.limit": 100,
            },
            "analysis": {
                "analyzer": {
                    "text_stemmed": {
                        "type": "custom",
                        "tokenizer": "standard",
                        "filter": ["lowercase", "english_stop", "english_stemmer"],
                    },
                    "text_exact": {"type": "custom", "tokenizer": "standard", "filter": ["lowercase"]},
                },
                "filter": {
                    "english_stop": {"type": "stop", "stopwords": "_english_"},
                    "english_stemmer": {"type": "stemmer", "language": "light_english"},
                },
            },
        },
        "mappings": {
            "dynamic": "strict",
            "_meta": {
                "schema_version": SCHEMA_VERSION,
                "embedding_model": model_identity,
                "dimension": dimension,
            },
            "properties": {
                "chunk_id": {"type": "keyword"},
                "collection_id": {"type": "keyword"},
                "document_id": {"type": "keyword"},
                "version_id": {"type": "keyword"},
                "source": {"type": "keyword"},
                "external_id": {"type": "keyword"},
                "ordinal": {"type": "integer"},
                "text": {
                    "type": "text",
                    "analyzer": "text_stemmed",
                    "fields": {"exact": {"type": "text", "analyzer": "text_exact"}},
                },
                "title": {"type": "text", "analyzer": "text_stemmed"},
                "section_path": {"type": "keyword"},
                "section": {"type": "text", "analyzer": "text_stemmed"},
                "page_start": {"type": "integer"},
                "page_end": {"type": "integer"},
                "content_sha256": {"type": "keyword"},
                "chunker_version": {"type": "keyword"},
                "embedding_model": {"type": "keyword"},
                "quote_allowed": {"type": "boolean"},
                "flags": {"type": "keyword"},
                "numbers_unverified": {"type": "boolean"},
                "indexed_at": {"type": "date"},
                "embedding": {
                    "type": "knn_vector",
                    "dimension": dimension,
                    "method": {
                        "name": "hnsw",
                        "engine": "lucene",
                        "space_type": SPACE,
                        "parameters": {"m": m, "ef_construction": ef_construction},
                    },
                },
            },
        },
    }


def document(chunk: Any, indexed_at: str) -> dict[str, Any]:
    """An `IndexedChunk` as the index stores it. Only listed fields exist: the mapping is strict."""
    return {
        "chunk_id": chunk.chunk_id,
        "collection_id": str(chunk.collection_id),
        "document_id": str(chunk.document_id),
        "version_id": str(chunk.version_id),
        "source": chunk.source,
        "external_id": chunk.external_id,
        "ordinal": chunk.ordinal,
        "text": chunk.text,
        "title": chunk.title,
        "section_path": list(chunk.section_path),
        "section": " > ".join(chunk.section_path),
        "page_start": chunk.page_start,
        "page_end": chunk.page_end,
        "content_sha256": chunk.content_sha256,
        "chunker_version": chunk.chunker_version,
        "embedding_model": chunk.embedding_model,
        "quote_allowed": chunk.quote_allowed,
        "flags": list(chunk.flags),
        "numbers_unverified": chunk.numbers_unverified,
        "indexed_at": indexed_at,
        "embedding": list(chunk.vector),
    }


def collection_filter(collection_ids: Any) -> dict[str, Any]:
    """The filter every search carries. Built from an `AccessScope`, which cannot be empty."""
    return {"terms": {"collection_id": sorted(str(c) for c in collection_ids)}}


def scope_filters(scope: Any) -> list[dict[str, Any]]:
    """The filters every search carries: the collections, and the chosen documents when there are any."""
    filters = [collection_filter(scope.collection_ids)]
    if scope.document_ids:
        filters.append({"terms": {"document_id": sorted(str(d) for d in scope.document_ids)}})
    return filters


MAX_QUERY_CHARS = 2000


def keyword_query(text: str, scope: Any, size: int) -> dict[str, Any]:
    """BM25 over the chunk's text (stemmed, and unstemmed for exact terms), its title and its section name.
    The collection filter is part of the query body, not an option: there is no way to build it without."""
    return {
        "size": size,
        "_source": False,
        "docvalue_fields": ["chunk_id"],
        "track_total_hits": False,
        "query": {
            "bool": {
                "must": [
                    {
                        "multi_match": {
                            "query": text[:MAX_QUERY_CHARS],
                            "type": "best_fields",
                            "fields": ["text^3", "text.exact^1.5", "title^2", "section^1.5"],
                        }
                    }
                ],
                "filter": scope_filters(scope),
            }
        },
    }


def vector_query(vector: Any, scope: Any, size: int) -> dict[str, Any]:
    """Approximate nearest neighbours. The filter is applied while the graph is walked (Lucene engine), so a
    collection with few chunks still gets `size` results if it has them."""
    return {
        "size": size,
        "_source": False,
        "docvalue_fields": ["chunk_id"],
        "track_total_hits": False,
        "query": {
            "knn": {
                "embedding": {
                    "vector": list(vector),
                    "k": size,
                    "filter": {"bool": {"filter": scope_filters(scope)}},
                }
            }
        },
    }
