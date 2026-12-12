"""Turns chunks into vectors in bounded batches, and refuses what it cannot trust.

What it does that a provider alone does not:

* counts tokens with the model's own tokenizer and never sends a text longer than the model accepts;
  such a chunk comes back as `Skipped` with the reason, never silently truncated;
* groups texts into batches within `EmbeddingLimits`, in input order, so a large document is many
  small calls and the result is the same however it is grouped;
* checks every answer (count, dimension, finite numbers, unit length when promised);
* makes vectors unit length when asked, so one similarity measure fits every model;
* records the model's identity with every vector.

A provider that cannot be reached raises `DependencyUnavailableError`, which the caller retries.
Nothing here retries: a retry policy belongs to the job, which knows how often it has tried.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from rag_engine.engine.core.chunking import Chunk
from rag_engine.engine.core.embedding import (
    Embedded,
    EmbeddingLimits,
    EmbeddingProvider,
    InputKind,
    Skipped,
    check_vectors,
    l2_normalise,
)
from rag_engine.engine.core.errors import InvalidInputError


@dataclass(frozen=True)
class EmbeddingResult:
    embedded: tuple[Embedded, ...]
    skipped: tuple[Skipped, ...]


class Embedder:
    def __init__(
        self, provider: EmbeddingProvider, limits: EmbeddingLimits | None = None, *, unit_length: bool = True
    ) -> None:
        self._provider = provider
        self._limits = limits or EmbeddingLimits()
        self._unit_length = unit_length

    def plan(self, items: Sequence[tuple[str, str]]) -> list[list[tuple[str, str]]]:
        """Batches of (id, text) in input order within the limits. A single text over the token limit
        goes alone, because splitting it is not possible; the model's own limit already applies."""
        count = self._provider.model.tokenizer.count
        batches: list[list[tuple[str, str]]] = []
        batch: list[tuple[str, str]] = []
        used = 0
        for item in items:
            tokens = count(item[1])
            if batch and (len(batch) >= self._limits.max_items or used + tokens > self._limits.max_tokens):
                batches.append(batch)
                batch, used = [], 0
            batch.append(item)
            used += tokens
        if batch:
            batches.append(batch)
        return batches

    async def embed_chunks(self, chunks: Sequence[Chunk]) -> EmbeddingResult:
        model = self._provider.model
        sendable: list[tuple[str, str]] = []
        skipped: list[Skipped] = []
        for chunk in chunks:
            tokens = model.tokenizer.count(chunk.embed_text)
            if not chunk.embed_text.strip():
                skipped.append(Skipped(chunk.chunk_id, "the text is empty"))
            elif tokens > model.max_input_tokens:
                skipped.append(
                    Skipped(
                        chunk.chunk_id,
                        f"{tokens} tokens is over the model's limit of {model.max_input_tokens}",
                    )
                )
            else:
                sendable.append((chunk.chunk_id, chunk.embed_text))
        embedded: list[Embedded] = []
        for batch in self.plan(sendable):
            texts = [text for _, text in batch]
            vectors = await self._provider.embed(texts, InputKind.DOCUMENT)
            check_vectors(model, texts, vectors)
            for (item_id, _), vector in zip(batch, vectors, strict=True):
                embedded.append(self._record(item_id, vector))
        return EmbeddingResult(tuple(embedded), tuple(skipped))

    async def embed_query(self, text: str) -> Embedded:
        model = self._provider.model
        if not text.strip():
            raise InvalidInputError("the query is empty")
        if model.tokenizer.count(text) > model.max_input_tokens:
            raise InvalidInputError("the query is longer than the embedding model accepts")
        (vector,) = await self._provider.embed([text], InputKind.QUERY)
        check_vectors(model, [text], [vector])
        return self._record("query", vector)

    def _record(self, item_id: str, vector: Sequence[float]) -> Embedded:
        model = self._provider.model
        unit = model.normalised
        values = list(vector)
        if not unit and self._unit_length:
            values, unit = l2_normalise(values), True
        return Embedded(item_id, tuple(values), model.identity, unit)
