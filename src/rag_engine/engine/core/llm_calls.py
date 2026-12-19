"""A record of every call to a language model, kept without the text that was sent.

For each call: which model (name and digest), which prompt (id, version, hash), how many tokens, how long, and
how it ended. The text of the prompt is **not** kept here, because it holds passages from papers whose rights
may allow answering from them but not copying them into a log. The prompt's hash and version identify exactly
what was sent: the template is in the repository and the passages are in PostgreSQL under their own ids.

A record never blocks an answer: `record` failing is logged by the caller, and the answer goes on.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True)
class LlmCall:
    call_id: UUID
    trace_id: str  # the request (or evaluation run) this call belongs to
    purpose: str  # answer, rerank, judge, ...
    model: str  # name@sha256:digest
    prompt_id: str | None
    prompt_version: int | None
    prompt_sha256: str | None
    started_at: datetime
    seconds: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    finish_reason: str = ""
    status: str = "ok"  # ok or error
    error: str = ""
    details: dict[str, Any] = field(default_factory=dict)  # counts and ids only, never passage text


class LlmCallLog(Protocol):
    async def record(self, call: LlmCall) -> None: ...
