"""In-memory stand-ins for the rights registry and the downstream deletion sink."""

from collections.abc import Sequence
from datetime import datetime

from rag_engine.engine.core.errors import DependencyUnavailableError
from rag_engine.engine.core.rights import Action, Key, Pending, RightsChange, RightsDecision


class Registry:
    def __init__(self) -> None:
        self.decisions: dict[tuple[str, str, str | None], RightsDecision] = {}
        self.history: list[RightsChange] = []
        self.waiting: dict[tuple[str, str, str | None], set[Action]] = {}

    async def get(self, source: str, external_id: str, revision: str | None) -> RightsDecision | None:
        return self.decisions.get((source, external_id, revision))

    async def record(self, decision: RightsDecision, change: RightsChange) -> None:
        key = (decision.source, decision.external_id, decision.revision)
        self.decisions[key] = decision
        self.history.append(change)
        self.waiting.setdefault(key, set()).update(change.actions)

    async def pending(self, limit: int = 100) -> Sequence[Pending]:
        return [Pending(*k, tuple(sorted(a))) for k, a in self.waiting.items() if a]

    async def complete(self, pending: Pending) -> None:
        self.waiting[(pending.source, pending.external_id, pending.revision)] -= set(pending.actions)

    async def due(self, source: str, verified_before: datetime, limit: int) -> Sequence[Key]:
        return [
            Key(*k) for k, d in self.decisions.items() if k[0] == source and d.verified_at < verified_before
        ][:limit]


class Sink:
    def __init__(self) -> None:
        self.applied: list[tuple[str, str | None, tuple[Action, ...]]] = []
        self.failing = False

    async def apply(
        self, source: str, external_id: str, revision: str | None, actions: tuple[Action, ...]
    ) -> None:
        if self.failing:
            raise DependencyUnavailableError("downstream is unavailable")
        self.applied.append((external_id, revision, actions))
