"""A reranker made of a small cross-encoder: one model pass scores the question against each passage.

A cross-encoder reads the question and a passage together and returns one relevance score, in a single
batched pass on the CPU (ONNX), with no chat model and no generated text. That is what makes it fast enough
for an interactive search; whether it keeps enough of the accuracy of the large chat-model reranker is
decided by the retrieval evaluation (ADR 0018).

The model is one of the **pinned** ones (`pinned.py`, `rerankers.json`): one commit of one repository, each
file checked against its SHA-256 before use, only data files, nothing run from the repository, and no network
once the files are in place. A name that is not in the manifest is refused. It is loaded on first use (the
"cold start"), in a worker thread so the event loop is never blocked. A passage is untrusted text but is only
ever scored, never followed, so an instruction inside it can change nothing except its own score.

Needs the optional `rerank` extra (`fastembed`); without it, building the reranker raises a clear error.
"""

import asyncio
import threading
import time
from collections.abc import Sequence
from typing import Any

from rag_engine.adapters.crossencoder import pinned
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError
from rag_engine.engine.core.retrieval import Retrieved

DEFAULT_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"


class CrossEncoderReranker:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        cache_dir: str | None = None,
        threads: int | None = None,
        max_passage_chars: int = 2000,
    ) -> None:
        self.name = f"cross-encoder:{model}"
        self._model_name, self._cache, self._threads, self._limit = (
            model,
            cache_dir,
            threads,
            max_passage_chars,
        )
        self._encoder: Any = None
        self._lock = threading.Lock()
        self.cold_start_seconds: float | None = None
        self._warming = False

    def warm(self) -> None:
        """Marks that a load is under way, so requests meanwhile are told so instead of waiting for it."""
        self._warming = True

    def load(self) -> float:
        """Load the model if needed; returns the seconds that took (0 if it was already loaded)."""
        with self._lock:
            if self._encoder is not None:
                return 0.0
            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder
            except ImportError as error:
                raise DependencyFailedError(
                    "the cross-encoder reranker needs the 'rerank' extra: uv sync --extra rerank"
                ) from error
            started = time.monotonic()
            folder = pinned.ensure(self._model_name, self._cache)  # fetched and verified, or refused
            try:
                self._encoder = TextCrossEncoder(
                    model_name=self._model_name,
                    cache_dir=self._cache,
                    threads=self._threads,
                    specific_model_path=str(folder),  # a local folder: fastembed downloads nothing
                    local_files_only=True,
                )
            except Exception as error:  # a missing file, a failed download, a model that is not supported
                raise DependencyFailedError(f"the reranking model could not be loaded: {error}") from error
            self.cold_start_seconds = round(time.monotonic() - started, 3)
            self._warming = False
            return self.cold_start_seconds

    @property
    def loaded(self) -> bool:
        return self._encoder is not None

    async def rerank(self, question: str, hits: Sequence[Retrieved], top_k: int) -> list[Retrieved]:
        if not hits:
            return []
        if not self.loaded and self._warming:
            raise DependencyUnavailableError("the reranking model is still loading")
        scores = await asyncio.to_thread(self._score, question, [h.passage for h in hits])
        ordered = sorted(
            zip(hits, scores, strict=True), key=lambda pair: (-pair[1], pair[0].passage.chunk_id)
        )
        return [Retrieved(hit.passage, score, hit.ranks) for hit, score in ordered[:top_k]]

    def _score(self, question: str, passages: Sequence[Any]) -> list[float]:
        self.load()
        texts = [p.text[: self._limit] for p in passages]
        try:
            return [float(s) for s in self._encoder.rerank(question, texts)]
        except Exception as error:
            raise DependencyFailedError(f"the reranking model failed: {error}") from error
