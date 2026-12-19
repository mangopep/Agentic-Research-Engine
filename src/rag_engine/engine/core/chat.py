"""What the engine needs from a chat model, without naming one.

`ChatModel` is the port: an adapter for Ollama implements it today, and any other provider can tomorrow
(ADR 0004). The engine builds `ChatMessage`s from a rendered prompt and gets a `Completion` that names the
exact model (`name@sha256:digest`), how many tokens were used and why it stopped.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

MAX_TOKENS_LIMIT = 4096


@dataclass(frozen=True)
class ChatMessage:
    role: str  # system, user or assistant
    content: str


@dataclass(frozen=True)
class Completion:
    text: str
    model: str  # identity: name and digest
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0
    finish_reason: str = ""  # stop, or length when the token limit cut the answer
    token_logprobs: tuple[dict[str, float], ...] = field(
        default=()
    )  # per token: candidate -> log probability


class ChatModel(Protocol):
    async def identity(self, model: str) -> str: ...

    async def complete(
        self,
        model: str,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.0,
        max_tokens: int = 512,
        seed: int = 0,
        top_logprobs: int = 0,
        schema: dict[str, Any] | None = None,
    ) -> Completion: ...

    def stream(
        self,
        model: str,
        messages: Sequence[ChatMessage],
        *,
        temperature: float = 0.0,
        max_tokens: int = 512,
        seed: int = 0,
    ) -> AsyncIterator[str | Completion]: ...
