"""What the retrieval and answering path reports about itself, without knowing who listens.

An `Observer` receives counts, durations and labels, never a question, a passage, an answer or a prompt.
Labels are from small fixed sets (a status, a mode, a stage, a model name), so no metric grows without bound.
A broken observer must not break an answer; the null one does nothing. The application implements this with
its existing OpenTelemetry instruments (`apps/telemetry.py`).
"""

import logging
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from typing import Any, Protocol

log = logging.getLogger("rag_engine.observe")


class Observer(Protocol):
    def span(self, name: str, **attributes: str | int | float | bool) -> AbstractContextManager[Any]:
        """A span around a step; attributes are ids and counts only."""
        ...

    def retrieved(
        self, mode: str, rerank: str, outcome: str, seconds: Mapping[str, float], hits: int
    ) -> None:
        """One retrieval: `rerank` off, fast or precise; `outcome` none, ok, timeout, failed, unavailable."""
        ...

    def model_call(
        self,
        purpose: str,
        model: str,
        outcome: str,
        seconds: float,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None: ...

    def answered(
        self, kind: str, status: str, attempts: int, seconds: float, violations: Sequence[str]
    ) -> None:
        """One finished answer or comparison, with the kinds of rule it broke (not the sentences)."""
        ...

    def rules_failed(self, kinds: Sequence[str]) -> None:
        """The kinds of rule one checked text broke (each attempt, so a corrected answer still counts)."""
        ...

    def first_claim(self, seconds: float) -> None:
        """Seconds from the request to the first checked claim reaching the client."""
        ...

    def feedback_given(self, rating: str) -> None: ...


class NullObserver:
    def span(self, name: str, **attributes: str | int | float | bool) -> AbstractContextManager[Any]:
        return nullcontext()

    def retrieved(
        self, mode: str, rerank: str, outcome: str, seconds: Mapping[str, float], hits: int
    ) -> None:
        return None

    def model_call(
        self,
        purpose: str,
        model: str,
        outcome: str,
        seconds: float,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        return None

    def answered(
        self, kind: str, status: str, attempts: int, seconds: float, violations: Sequence[str]
    ) -> None:
        return None

    def rules_failed(self, kinds: Sequence[str]) -> None:
        return None

    def first_claim(self, seconds: float) -> None:
        return None

    def feedback_given(self, rating: str) -> None:
        return None


class SafeObserver:
    """Wraps an observer so that a telemetry failure is logged and never reaches the answer."""

    def __init__(self, inner: Observer) -> None:
        self._inner = inner

    def span(self, name: str, **attributes: str | int | float | bool) -> AbstractContextManager[Any]:
        try:
            return self._inner.span(name, **attributes)
        except Exception:
            log.warning("telemetry failed to start a span", exc_info=True)
            return nullcontext()

    def retrieved(
        self, mode: str, rerank: str, outcome: str, seconds: Mapping[str, float], hits: int
    ) -> None:
        self._safely(self._inner.retrieved, mode, rerank, outcome, seconds, hits)

    def model_call(
        self,
        purpose: str,
        model: str,
        outcome: str,
        seconds: float,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        self._safely(
            self._inner.model_call, purpose, model, outcome, seconds, prompt_tokens, completion_tokens
        )

    def answered(
        self, kind: str, status: str, attempts: int, seconds: float, violations: Sequence[str]
    ) -> None:
        self._safely(self._inner.answered, kind, status, attempts, seconds, violations)

    def rules_failed(self, kinds: Sequence[str]) -> None:
        self._safely(self._inner.rules_failed, kinds)

    def first_claim(self, seconds: float) -> None:
        self._safely(self._inner.first_claim, seconds)

    def feedback_given(self, rating: str) -> None:
        self._safely(self._inner.feedback_given, rating)

    @staticmethod
    def _safely(call: Any, *arguments: Any) -> None:
        try:
            call(*arguments)
        except Exception:
            log.warning("telemetry failed to record a measurement", exc_info=True)
