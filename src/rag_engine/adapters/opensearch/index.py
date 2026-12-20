"""The search index on OpenSearch, over its REST interface.

No client library: the calls are few, the library is large, and every call here is bounded and
classified in one place. What this adds to bare requests:

* every wait is bounded (connect and read timeouts, a cap on concurrent requests, a cap on answer
  size), redirects are refused, and credentials are never sent over plain HTTP to a non-loopback host;
* writes go in bounded `_bulk` batches (documents and bytes), each chunk keyed by its own ID, so a
  retry writes the same documents again and changes nothing;
* a failure of the whole request raises `DependencyUnavailableError` (the job retries; idempotence
  makes that safe), while a failure of single documents is returned in the result with a flag that
  says whether trying again can help (a full queue can; a mapping error cannot);
* the index is opened with a check of schema version, embedding model and dimension, so vectors
  of one model never meet those of another;
* every delete, count and listing carries the collection, so no call can reach another collection.
"""

import asyncio
import json
import ssl
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx

from rag_engine.adapters.opensearch import mapping
from rag_engine.engine.core.embedding import EmbeddingModel
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    InvalidInputError,
)
from rag_engine.engine.core.indexing import (
    SCHEMA_VERSION,
    AccessScope,
    IndexedChunk,
    IndexInfo,
    IndexResult,
    WriteFailure,
)
from rag_engine.engine.core.retrieval import MAX_CANDIDATES, Candidate

LOOPBACK = {"localhost", "127.0.0.1", "::1"}
PAGE = 1000


@dataclass(frozen=True)
class OpenSearchConfig:
    url: str
    username: str = ""
    password: str = ""
    ca_file: str | None = None
    alias: str = mapping.ALIAS
    shards: int = 1
    replicas: int = 0
    bulk_max_docs: int = 200
    bulk_max_bytes: int = 5 * 1024 * 1024
    connect_timeout: float = 5.0
    read_timeout: float = 60.0
    max_concurrent: int = 2
    max_response_bytes: int = 32 * 1024 * 1024

    def __post_init__(self) -> None:
        parts = urlsplit(self.url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise InvalidInputError(
                "the OpenSearch address must be http(s)://host[:port] without credentials"
            )
        if parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise InvalidInputError("the OpenSearch address must not contain a path, query or fragment")
        if self.password and parts.scheme != "https" and parts.hostname not in LOOPBACK:
            raise InvalidInputError("credentials are not sent over plain HTTP to another host")
        if self.bulk_max_docs < 1 or self.bulk_max_bytes < 1024:
            raise InvalidInputError("bulk limits are too small")

    @property
    def origin(self) -> str:
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc}"


class OpenSearchIndex:
    def __init__(
        self,
        config: OpenSearchConfig,
        model: EmbeddingModel | None,
        *,
        client: httpx.AsyncClient | None = None,
        target: str | None = None,
    ) -> None:
        """`target` names one physical index to read and write instead of the alias: how a new generation is
        filled while the alias still serves the old one."""
        self._config, self._chosen_model = config, model
        self._target = target or config.alias
        self._slots = asyncio.Semaphore(max(1, config.max_concurrent))
        self._client = client or httpx.AsyncClient(
            base_url=config.origin,
            auth=(config.username, config.password) if config.username else None,
            verify=ssl.create_default_context(cafile=config.ca_file) if config.ca_file else True,
            timeout=httpx.Timeout(config.read_timeout, connect=config.connect_timeout),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=max(1, config.max_concurrent) + 1),
        )

    @property
    def model(self) -> EmbeddingModel:
        """Needed to create, open or write an index. Deleting needs none: `model=None` is for the code that
        only removes chunks when a right is withdrawn."""
        if self._chosen_model is None:
            raise InvalidInputError("this use of the index has no embedding model")
        return self._chosen_model

    async def count_of(self, index: str) -> int:
        """How many chunks one physical index holds."""
        _, body = await self._call("GET", f"/{quote(index)}/_count", None)
        return int(body.get("count", 0))

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- opening ----------------------------------------------------------------------------

    async def ensure(self) -> IndexInfo:
        current = await self.current()
        if current is None:
            name = mapping.physical_name(self._config.alias, self.model.identity, 1)
            body = mapping.index_body(
                self.model.identity,
                self.model.dimension,
                shards=self._config.shards,
                replicas=self._config.replicas,
            )
            created = await self._call("PUT", f"/{name}", body, allow={400})
            if created[0] == 400 and "resource_already_exists" not in json.dumps(created[1]):
                raise DependencyFailedError("OpenSearch refused the index definition")
            await self._call(
                "POST", "/_aliases", {"actions": [{"add": {"index": name, "alias": self._config.alias}}]}
            )
            current = name
        meta = await self._meta(current)
        if (meta.get("schema_version"), meta.get("embedding_model"), meta.get("dimension")) != (
            SCHEMA_VERSION,
            self.model.identity,
            self.model.dimension,
        ):
            raise DependencyFailedError(
                f"the index {current} was built for {meta}, "
                f"not for schema {SCHEMA_VERSION} and {self.model.identity}"
            )
        return IndexInfo(
            current, SCHEMA_VERSION, self.model.identity, self.model.dimension, await self._count()
        )

    async def current(self) -> str | None:
        # Scoped to this alias's own indexes: the indexing account may look at nothing else, and a
        # question about an alias that does not exist yet would otherwise range over every index.
        alias = quote(self._config.alias)
        status, body = await self._call("GET", f"/{alias}*/_alias/{alias}", None, allow={404})
        if status == 404:
            return None
        names = sorted(body)
        if len(names) != 1:
            raise DependencyFailedError(
                f"the alias {self._config.alias} points at {len(names)} indexes, not one"
            )
        return names[0]

    async def readable(self) -> bool:
        """Whether the search alias answers a search. The question-answering account may read the chunk
        indexes and nothing more, and looking up an alias is a different permission (it answered 403, and the
        health page said "unavailable" while answers were being given). A count is a read."""
        status, _ = await self._call("GET", f"/{quote(self._config.alias)}/_count", None, allow={404})
        return status != 404

    async def _meta(self, index: str) -> dict[str, Any]:
        _, body = await self._call("GET", f"/{quote(index)}/_mapping", None)
        return dict(body.get(index, {}).get("mappings", {}).get("_meta", {}))

    async def _count(self) -> int:
        _, body = await self._call("GET", f"/{quote(self._target)}/_count", None)
        return int(body.get("count", 0))

    # --- writing ----------------------------------------------------------------------------

    async def upsert(self, chunks: Sequence[IndexedChunk]) -> IndexResult:
        failures: list[WriteFailure] = []
        sendable: list[IndexedChunk] = []
        for chunk in chunks:
            if chunk.embedding_model != self.model.identity:
                failures.append(
                    WriteFailure(chunk.chunk_id, "the vector is from another embedding model", False)
                )
            elif len(chunk.vector) != self.model.dimension:
                failures.append(WriteFailure(chunk.chunk_id, "the vector has the wrong dimension", False))
            else:
                sendable.append(chunk)
        written = 0
        now = datetime.now(UTC).isoformat(timespec="seconds")
        for batch in self._batches(sendable, now):
            lines = []
            for chunk, doc in batch:
                lines.append(json.dumps({"index": {"_index": self._target, "_id": chunk.chunk_id}}))
                lines.append(json.dumps(doc, separators=(",", ":")))
            _, body = await self._call("POST", "/_bulk", "\n".join(lines) + "\n", ndjson=True)
            items = body.get("items", [])
            if len(items) != len(batch):
                raise DependencyFailedError("the bulk answer does not match the request")
            for (chunk, _), item in zip(batch, items, strict=True):
                result = next(iter(item.values()))
                status = int(result.get("status", 500))
                if 200 <= status < 300:
                    written += 1
                else:
                    reason = str(result.get("error", {}).get("type", status))
                    failures.append(WriteFailure(chunk.chunk_id, reason, status == 429 or status >= 500))
        return IndexResult(written, tuple(failures))

    def _batches(
        self, chunks: Sequence[IndexedChunk], now: str
    ) -> list[list[tuple[IndexedChunk, dict[str, Any]]]]:
        batches: list[list[tuple[IndexedChunk, dict[str, Any]]]] = []
        batch: list[tuple[IndexedChunk, dict[str, Any]]] = []
        size = 0
        for chunk in chunks:
            doc = mapping.document(chunk, now)
            length = len(json.dumps(doc, separators=(",", ":"))) + 100
            if batch and (
                len(batch) >= self._config.bulk_max_docs or size + length > self._config.bulk_max_bytes
            ):
                batches.append(batch)
                batch, size = [], 0
            batch.append((chunk, doc))
            size += length
        if batch:
            batches.append(batch)
        return batches

    # --- searching ---------------------------------------------------------------------------

    async def keyword(self, scope: AccessScope, text: str, size: int) -> list[Candidate]:
        if not text.strip():
            raise InvalidInputError("the question is empty")
        body = mapping.keyword_query(text, scope, self._bounded(size))
        return await self._candidates(body, "keyword")

    async def vector(self, scope: AccessScope, vector: Sequence[float], size: int) -> list[Candidate]:
        if len(vector) != self.model.dimension:
            raise InvalidInputError("the query vector has the wrong dimension")
        body = mapping.vector_query(vector, scope, self._bounded(size))
        return await self._candidates(body, "vector")

    @staticmethod
    def _bounded(size: int) -> int:
        if size < 1:
            raise InvalidInputError("a search asks for at least one result")
        return min(size, MAX_CANDIDATES)

    async def _candidates(self, body: dict[str, Any], method: str) -> list[Candidate]:
        _, answer = await self._call("POST", f"/{quote(self._target)}/_search", body)
        hits = answer.get("hits", {}).get("hits", [])
        return [
            Candidate(hit["fields"]["chunk_id"][0], rank, float(hit.get("_score") or 0.0), method)
            for rank, hit in enumerate(hits, start=1)
        ]

    # --- deleting, listing ------------------------------------------------------------------

    async def _delete_where(self, filters: list[dict[str, Any]]) -> int:
        query = {"query": {"bool": {"filter": filters}}}
        _, body = await self._call(
            "POST", f"/{quote(self._target)}/_delete_by_query?refresh=true&conflicts=proceed", query
        )
        if body.get("failures"):
            raise DependencyUnavailableError("OpenSearch could not delete every matching chunk")
        return int(body.get("deleted", 0))

    async def delete_version(self, collection_id: UUID, version_id: UUID) -> int:
        return await self._delete_where(
            [{"term": {"collection_id": str(collection_id)}}, {"term": {"version_id": str(version_id)}}]
        )

    async def delete_document(self, collection_id: UUID, document_id: UUID) -> int:
        return await self._delete_where(
            [{"term": {"collection_id": str(collection_id)}}, {"term": {"document_id": str(document_id)}}]
        )

    async def delete_collection(self, collection_id: UUID) -> int:
        return await self._delete_where([{"term": {"collection_id": str(collection_id)}}])

    async def delete_chunks(self, collection_id: UUID, chunk_ids: Sequence[str]) -> int:
        deleted = 0
        for start in range(0, len(chunk_ids), 500):
            part = list(chunk_ids[start : start + 500])
            deleted += await self._delete_where(
                [{"term": {"collection_id": str(collection_id)}}, {"terms": {"chunk_id": part}}]
            )
        return deleted

    async def chunk_ids(self, collection_id: UUID) -> list[str]:
        found: list[str] = []
        after: list[Any] | None = None
        while True:
            query: dict[str, Any] = {
                "size": PAGE,
                "_source": False,
                "docvalue_fields": ["chunk_id"],
                "sort": [{"chunk_id": "asc"}],
                "query": {"bool": {"filter": [{"term": {"collection_id": str(collection_id)}}]}},
            }
            if after:
                query["search_after"] = after
            _, body = await self._call("POST", f"/{quote(self._target)}/_search", query)
            hits = body.get("hits", {}).get("hits", [])
            found.extend(hit["fields"]["chunk_id"][0] for hit in hits)
            if len(hits) < PAGE:
                return found
            after = hits[-1]["sort"]

    async def refresh(self) -> None:
        """Makes what was written searchable now instead of within the refresh interval."""
        await self._call("POST", f"/{quote(self._target)}/_refresh", None)

    async def generation(self) -> int:
        """The generation number of the index the alias points at (0 when there is none)."""
        current = await self.current()
        return int(current.rsplit("-g", 1)[1]) if current else 0

    # --- generations: reindex, swap, roll back -----------------------------------------------

    async def create_generation(self, generation: int) -> str:
        name = mapping.physical_name(self._config.alias, self.model.identity, generation)
        body = mapping.index_body(
            self.model.identity,
            self.model.dimension,
            shards=self._config.shards,
            replicas=self._config.replicas,
        )
        await self._call("PUT", f"/{name}", body)
        return name

    async def copy_into(self, source: str, destination: str) -> int:
        """Copies one index into another on the server, vectors included. Used when only the mapping
        changes. A new embedding model needs the chunks embedded again, which this cannot do."""
        _, body = await self._call(
            "POST",
            "/_reindex?wait_for_completion=true&refresh=true",
            {"source": {"index": source}, "dest": {"index": destination}},
        )
        if body.get("failures"):
            raise DependencyUnavailableError("the copy between indexes did not complete")
        return int(body.get("created", 0)) + int(body.get("updated", 0))

    async def swap(self, old: str | None, new: str) -> None:
        """Moves the alias in one atomic call: no search sees both indexes or neither. With no old index the
        alias is simply added."""
        actions: list[dict[str, Any]] = []
        if old:
            actions.append({"remove": {"index": old, "alias": self._config.alias}})
        actions.append({"add": {"index": new, "alias": self._config.alias}})
        await self._call("POST", "/_aliases", {"actions": actions})

    async def retire(self, name: str) -> None:
        """Deletes an index that is not the alias's target. The caller keeps the old one until the new
        one is trusted."""
        if await self.current() == name:
            raise InvalidInputError("the index the alias points at cannot be retired")
        await self._call("DELETE", f"/{quote(name)}", None, allow={404})

    # --- the one place a request is made ------------------------------------------------------

    async def _call(
        self, method: str, path: str, body: Any, *, allow: set[int] | None = None, ndjson: bool = False
    ) -> tuple[int, dict[str, Any]]:
        headers = {"content-type": "application/x-ndjson"} if ndjson else None
        content = body if ndjson else (json.dumps(body) if body is not None else None)
        if content is not None and not ndjson:
            headers = {"content-type": "application/json"}
        data = bytearray()
        try:
            async with (
                self._slots,
                self._client.stream(method, path, content=content, headers=headers) as response,
            ):
                async for piece in response.aiter_bytes():
                    data += piece
                    if len(data) > self._config.max_response_bytes:
                        raise DependencyFailedError("OpenSearch's answer is larger than allowed")
                status = response.status_code
        except httpx.HTTPError as error:
            raise DependencyUnavailableError(f"OpenSearch did not answer ({type(error).__name__})") from error
        if allow and status in allow:
            return status, _json(bytes(data))
        if status in {429, 502, 503, 504} or status >= 500:
            raise DependencyUnavailableError(f"OpenSearch answered {status}")
        if not 200 <= status < 300:
            raise DependencyFailedError(f"OpenSearch answered {status}")
        return status, _json(bytes(data))


def _json(content: bytes) -> dict[str, Any]:
    if not content:
        return {}
    try:
        value = json.loads(content)
    except ValueError as error:
        raise DependencyFailedError("OpenSearch's answer is not JSON") from error
    if not isinstance(value, dict):
        raise DependencyFailedError("OpenSearch's answer is not an object")
    return value
