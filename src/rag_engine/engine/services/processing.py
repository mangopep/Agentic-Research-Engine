"""Turning a stored document into chunks and vectors, and refusing what cannot be trusted.

One job per version. The steps, and what each failure means:

* read the object; its digest is checked as it is read, so a damaged object is an `IntegrityError`, not text;
* find out what it is from its bytes (a PDF or a JATS article), never from a claimed type;
* extract; a document the extractor will not vouch for is `quarantined`: the version is marked failed with the
  reasons, and the job is finished, because a retry would read the same bytes;
* chunk and embed; if the model refuses any chunk the version is marked failed with the ordinals and nothing
  is saved, so a version is never ready with part of its text missing;
* save chunks and vectors and mark the version ready in one transaction.

A model server that does not answer is a retryable error: the job queue waits and tries again.
"""

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol
from uuid import UUID

from rag_engine.engine.core.chunking import Chunk, ChunkedDocument
from rag_engine.engine.core.errors import IntegrityError, PayloadTooLargeError
from rag_engine.engine.core.extraction import ExtractedDocument
from rag_engine.engine.core.jobs import Job
from rag_engine.engine.core.processing import (
    Outcome,
    ProcessedChunk,
    ProcessingRecords,
    VersionToProcess,
)
from rag_engine.engine.core.storage import ObjectRef, StoreResolver, StoreRole
from rag_engine.engine.services.embedder import Embedder, EmbeddingResult

log = logging.getLogger(__name__)

MAX_OBJECT_BYTES = 150 * 1024 * 1024


class Chunking(Protocol):
    version: str

    def chunk(self, document: ExtractedDocument) -> ChunkedDocument: ...


def sniff(content: bytes) -> str | None:
    """`pdf`, `jats` or None, from the first bytes. Never from a filename or a claimed media type."""
    head = content[:2048].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"%PDF-") or b"%PDF-" in content[:1024]:
        return "pdf"
    if head.startswith((b"<?xml", b"<article", b"<!DOCTYPE article")):
        return "jats"
    return None


async def read_bounded(pieces: AsyncIterator[bytes], limit: int = MAX_OBJECT_BYTES) -> bytes:
    data = bytearray()
    async for piece in pieces:
        data += piece
        if len(data) > limit:
            raise PayloadTooLargeError("the stored object is larger than the processing stage reads")
    return bytes(data)


def page_range(chunk: Chunk) -> tuple[int | None, int | None]:
    pages = [s.page for s in chunk.spans if s.page is not None]
    return (min(pages), max(pages)) if pages else (None, None)


class ProcessingHandler:
    def __init__(
        self,
        stores: StoreResolver,
        records: ProcessingRecords,
        extract: Callable[[bytes, str], ExtractedDocument],
        chunker: Chunking,
        embedder: Embedder,
        model_identity: str,
        parser_version: str,
    ) -> None:
        """`extract(content, kind)` is blocking, so it runs in a thread."""
        self._stores, self._records, self._extract = stores, records, extract
        self._chunker, self._embedder = chunker, embedder
        self._model, self._parser_version = model_identity, parser_version

    async def handle(self, job: Job) -> Outcome:
        version_id = UUID(str(job.payload["version_id"]))
        version = await self._records.version_to_process(version_id)
        if version is None or version.deleted or version.status == "withdrawn" or version.object_key is None:
            return Outcome.GONE
        if version.status == "ready":
            await self._records.activate(
                version.document_id, version.version_id
            )  # a crash may have come first
            return Outcome.ALREADY
        content = await self._read(version, version.object_key)
        kind = sniff(content)
        if kind is None:
            return await self._quarantine(version, "the stored content is neither a PDF nor a JATS article")
        document = await asyncio.to_thread(self._extract, content, kind)
        if document.quality.quarantine:
            return await self._quarantine(version, "; ".join(document.quality.reasons) or "quarantined")
        chunked = self._chunker.chunk(document)
        if not chunked.chunks:
            return await self._quarantine(version, "the document gave no chunks")
        embedded = await self._embedder.embed_chunks(chunked.chunks)
        if embedded.skipped:
            return await self._refused(version, embedded, chunked)
        by_id = {e.item_id: e.vector for e in embedded.embedded}
        ready, made = await self._records.save_processed(
            version.version_id,
            [self._processed(chunk, by_id[chunk.chunk_id]) for chunk in chunked.chunks],
            model=self._model,
            parser_version=f"{self._parser_version}/{document.extractor}-{document.extractor_version}",
            chunker_version=self._chunker.version,
        )
        await self._records.activate(version.document_id, ready)
        return Outcome.STORED if made else Outcome.ALREADY

    async def _read(self, version: VersionToProcess, object_key: str) -> bytes:
        store = await self._stores.for_collection(version.collection_id, StoreRole.READ_WRITE)
        sha = object_key.rsplit("/", 1)[-1]
        content = await read_bounded(store.get(ObjectRef(version.collection_id, sha)))
        if hashlib.sha256(content).hexdigest() != sha:  # the store checks too; this is the last look
            raise IntegrityError("the stored content does not match its digest")
        return content

    def _processed(self, chunk: Chunk, vector: Any) -> ProcessedChunk:
        start, end = page_range(chunk)
        return ProcessedChunk(
            ordinal=chunk.ordinal,
            content=chunk.text,
            section=" > ".join(chunk.section_path),
            page_start=start,
            page_end=end,
            vector=tuple(vector),
            flags=chunk.flags,
        )

    async def _quarantine(self, version: VersionToProcess, reason: str) -> Outcome:
        log.warning("a document was quarantined", extra={"reason": reason[:200]})
        await self._records.fail_version(version.version_id, f"quarantined: {reason}")
        return Outcome.QUARANTINED

    async def _refused(
        self, version: VersionToProcess, embedded: EmbeddingResult, chunked: ChunkedDocument
    ) -> Outcome:
        position = {chunk.chunk_id: chunk.ordinal for chunk in chunked.chunks}
        ordinals = sorted(position.get(s.item_id, -1) for s in embedded.skipped)
        codes = sorted({s.code for s in embedded.skipped})
        log.warning("chunks were refused by the embedding model", extra={"chunks": len(embedded.skipped)})
        await self._records.fail_version(
            version.version_id,
            f"embedding refused {len(embedded.skipped)} chunk(s) ({', '.join(codes)}); "
            f"ordinals {ordinals[:10]}; nothing was saved",
        )
        return Outcome.REJECTED
