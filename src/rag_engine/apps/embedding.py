"""Spans, metrics and logs around chunking and embedding.

Nothing here records the text of a chunk or a query, a document title, or an identifier of a
document or chunk: those can be restricted content or personal data, and an identifier as a label
would make the number of series unbounded. What is recorded: the model's name, counts, durations,
outcomes, and the fixed flags the chunker sets.
"""

import logging
import time
from collections import Counter
from collections.abc import Sequence

from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core.chunking import ChunkedDocument, Tokenizer
from rag_engine.engine.core.embedding import EmbeddingModel, EmbeddingProvider, InputKind
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.extraction import ExtractedDocument
from rag_engine.engine.services.chunker import Chunker
from rag_engine.engine.services.embedder import EmbeddingResult

log = logging.getLogger("rag_engine.embedding")
chunk_log = logging.getLogger("rag_engine.chunking")


def outcome_of(error: BaseException | None) -> str:
    """A small fixed set, so the label cannot grow."""
    if error is None:
        return "ok"
    if isinstance(error, DependencyUnavailableError):
        return "unavailable"  # retryable
    if isinstance(error, DependencyFailedError):
        return "failed"  # the service answered wrongly
    if isinstance(error, InvalidInputError):
        return "invalid"
    return "error"


class ObservedProvider:
    """An `EmbeddingProvider` that records each call, then returns or raises exactly what the real one did."""

    def __init__(self, provider: EmbeddingProvider, telemetry: Telemetry) -> None:
        self._provider = provider
        self._telemetry = telemetry
        self.model: EmbeddingModel = provider.model

    async def embed(self, texts: Sequence[str], kind: InputKind) -> list[list[float]]:
        model = self.model
        tokens = sum(model.tokenizer.count(t) for t in texts)
        started = time.monotonic()
        failure: BaseException | None = None
        with self._telemetry.span("rag.embedding.embed") as span:
            span.set_attribute("rag.embedding.model", model.identity)
            span.set_attribute("rag.embedding.kind", kind.value)
            span.set_attribute("rag.embedding.texts", len(texts))
            span.set_attribute("rag.embedding.tokens", tokens)
            try:
                return await self._provider.embed(texts, kind)
            except BaseException as error:
                failure = error
                span.set_attribute("rag.outcome", outcome_of(error))
                raise
            finally:
                seconds = time.monotonic() - started
                outcome = outcome_of(failure)
                self._telemetry.embedding_call(model.name, kind.value, outcome, seconds, len(texts), tokens)
                if failure is not None:
                    log.warning(
                        "embedding call failed",
                        extra={
                            "model": model.identity,
                            "outcome": outcome,
                            "texts": len(texts),
                            "seconds": round(seconds, 3),
                        },
                    )


def record_embedding_result(telemetry: Telemetry, model: EmbeddingModel, result: EmbeddingResult) -> None:
    """Counts what was skipped, by reason, and logs one line when anything was."""
    by_code = Counter(s.code for s in result.skipped)
    for code, count in by_code.items():
        telemetry.embedding_skipped(model.name, code, count)
    if result.skipped:
        log.warning(
            "chunks were not embedded",
            extra={
                "model": model.identity,
                "embedded": len(result.embedded),
                **{f"skipped_{c}": n for c, n in by_code.items()},
            },
        )


class ObservedChunker:
    """A `Chunker` that records how long it took and what it produced."""

    def __init__(self, chunker: Chunker, telemetry: Telemetry) -> None:
        self._chunker = chunker
        self._telemetry = telemetry
        self.version = chunker.version

    def chunk(self, document: ExtractedDocument) -> ChunkedDocument:
        started = time.monotonic()
        with self._telemetry.span("rag.chunking.chunk") as span:
            try:
                result = self._chunker.chunk(document)
            except BaseException:
                self._telemetry.chunking_done("error", time.monotonic() - started, 0, {}, 0)
                chunk_log.exception("chunking failed", extra={"blocks": len(document.blocks)})
                raise
            seconds = time.monotonic() - started
            flags = dict(Counter(f for c in result.chunks for f in c.flags))
            span.set_attribute("rag.chunking.chunks", len(result.chunks))
            span.set_attribute("rag.chunker.version", result.chunker_version)
        self._telemetry.chunking_done("ok", seconds, len(result.chunks), flags, result.skipped_blocks)
        chunk_log.info(
            "chunked",
            extra={
                "blocks": len(document.blocks),
                "chunks": len(result.chunks),
                "skipped_blocks": result.skipped_blocks,
                "seconds": round(seconds, 3),
                **{f"flag_{f}": n for f, n in flags.items()},
            },
        )
        return result


__all__ = ["ObservedChunker", "ObservedProvider", "Tokenizer", "outcome_of", "record_embedding_result"]
