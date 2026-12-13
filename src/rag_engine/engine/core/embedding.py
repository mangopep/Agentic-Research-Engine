"""What an embedding model is, and what must hold for the vectors it returns.

A vector means nothing without the model that made it. Every vector therefore travels with the
model's name, its immutable revision and its dimension, and vectors from different models are never
mixed in one index. Rules checked here, not left to each provider:

* the number of vectors equals the number of texts, in the same order;
* every vector has the model's dimension and only finite numbers;
* if the model promises unit vectors, they are unit vectors (within a tolerance);
* a text longer than the model's input limit is never sent, because the model would truncate it
  without saying so. The caller gets a `Skipped` result with the reason.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from rag_engine.engine.core.chunking import Tokenizer
from rag_engine.engine.core.errors import DependencyFailedError, InvalidInputError

UNIT_TOLERANCE = 1e-3


class InputKind(StrEnum):
    """Some models embed a question and a passage differently. The caller says which."""

    DOCUMENT = "document"
    QUERY = "query"


@dataclass(frozen=True)
class EmbeddingModel:
    name: str  # for example "nomic-embed-text"
    revision: str  # an immutable identifier: a digest or a version, never "latest"
    dimension: int
    max_input_tokens: int
    tokenizer: Tokenizer
    normalised: bool = True  # the model returns unit vectors, so cosine and dot product agree
    text_format: str = ""  # how texts are prepared (a model-specific prefix, say); a change means new vectors

    def __post_init__(self) -> None:
        if not self.name or not self.revision or self.revision.lower() == "latest":
            raise InvalidInputError("an embedding model needs a name and an immutable revision")
        if self.dimension < 1 or self.max_input_tokens < 1:
            raise InvalidInputError("dimension and input limit must be positive")

    @property
    def identity(self) -> str:
        """What is recorded with a vector and with an index."""
        base = f"{self.name}@{self.revision}/{self.dimension}"
        return f"{base}+{self.text_format}" if self.text_format else base


@dataclass(frozen=True)
class EmbeddingLimits:
    """Bounds on one call to a provider, so a large document cannot make one huge request."""

    max_items: int = 32
    max_tokens: int = 8192  # total tokens of the texts in one call, as the model's tokenizer counts

    def __post_init__(self) -> None:
        if self.max_items < 1 or self.max_tokens < 1:
            raise InvalidInputError("batch limits must be positive")


class EmbeddingProvider(Protocol):
    model: EmbeddingModel

    async def embed(self, texts: Sequence[str], kind: InputKind) -> list[list[float]]:
        """One vector per text, in order. Raises DependencyUnavailableError (retryable) when the
        service cannot be reached, DependencyFailedError when it answers wrongly."""
        ...


@dataclass(frozen=True)
class Embedded:
    item_id: str  # a chunk ID, or whatever the caller named the text
    vector: tuple[float, ...]
    model: str  # EmbeddingModel.identity
    unit_length: bool  # true if the vector has length 1, so a dot product is the cosine


@dataclass(frozen=True)
class Skipped:
    item_id: str
    reason: str  # for people
    code: str  # for metrics: "empty", "too-long" or "rejected" (the provider refused it)


def norm(vector: Sequence[float]) -> float:
    return math.sqrt(math.fsum(x * x for x in vector))


def l2_normalise(vector: Sequence[float]) -> list[float]:
    length = norm(vector)
    if length == 0.0:
        raise DependencyFailedError("the model returned a zero vector")
    return [x / length for x in vector]


def check_vectors(model: EmbeddingModel, texts: Sequence[str], vectors: Sequence[Sequence[float]]) -> None:
    """Refuses a provider answer that cannot be trusted. Raises DependencyFailedError."""
    if len(vectors) != len(texts):
        raise DependencyFailedError(f"the model returned {len(vectors)} vectors for {len(texts)} texts")
    for vector in vectors:
        if len(vector) != model.dimension:
            raise DependencyFailedError(f"a vector has {len(vector)} dimensions, expected {model.dimension}")
        if not all(math.isfinite(x) for x in vector):
            raise DependencyFailedError("a vector holds a value that is not a finite number")
        if model.normalised and abs(norm(vector) - 1.0) > UNIT_TOLERANCE:
            raise DependencyFailedError("the model promised unit vectors and returned another length")
