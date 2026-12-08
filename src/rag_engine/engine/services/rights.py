"""Deciding, recording and enforcing what a document's rights allow.

Order matters in each step, so a crash leaves a state that can be finished and never one that
hides a lost right:

1. The new decision is recorded together with the downstream actions it requires (pending).
2. The actions are applied. Each is idempotent.
3. Only then are they cleared. `finish_pending` repeats steps 2 and 3 after a restart.

A source that cannot be asked is not a reason to allow anything: the error propagates, and the
stored decision, if any, keeps governing until it is verified again.
"""

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.core.rights import (
    FULL_INGESTION,
    Action,
    ChangeKind,
    EvidenceStatus,
    LicenceEvidence,
    RightsChange,
    RightsDecision,
    RightsPolicy,
    Use,
    compare,
)
from rag_engine.engine.core.sources import DocumentRef

log = logging.getLogger("rag_engine.rights")

DEFAULT_MAX_AGE = timedelta(days=1)  # arXiv's metadata is rebuilt nightly


class LicensedSource(Protocol):
    name: str

    async def licence_evidence(self, external_id: str, revision: str | None = None) -> LicenceEvidence:
        """What the source states about this document's licence now."""
        ...


@dataclass(frozen=True)
class Pending:
    source: str
    external_id: str
    revision: str | None
    actions: tuple[Action, ...]


@dataclass(frozen=True)
class Key:
    source: str
    external_id: str
    revision: str | None


class RightsRegistry(Protocol):
    async def get(self, source: str, external_id: str, revision: str | None) -> RightsDecision | None: ...

    async def record(self, decision: RightsDecision, change: RightsChange) -> None:
        """Store the decision as current, append the change to the history and add the change's
        actions to the pending ones, all in one transaction. Safe to repeat."""
        ...

    async def pending(self, limit: int = 100) -> Sequence[Pending]: ...

    async def complete(self, pending: Pending) -> None:
        """Clear exactly these actions. Actions added meanwhile stay pending."""
        ...

    async def due(self, source: str, verified_before: datetime, limit: int) -> Sequence[Key]: ...


class DeletionSink(Protocol):
    async def apply(
        self, source: str, external_id: str, revision: str | None, actions: tuple[Action, ...]
    ) -> None:
        """Undo these things downstream (stored content, chunks, embeddings, index entries, cached
        answers). Idempotent: applying it twice, or to what is already gone, succeeds."""
        ...


@dataclass(frozen=True)
class Revalidation:
    checked: int = 0
    changed: int = 0
    narrowed: int = 0
    withdrawn: int = 0
    failed: int = 0


class ContentRights:
    def __init__(
        self,
        policy: RightsPolicy,
        registry: RightsRegistry,
        sink: DeletionSink,
        *,
        max_age: timedelta = DEFAULT_MAX_AGE,
        commercial: bool = False,
        now: type[datetime] = datetime,
    ) -> None:
        self._policy = policy
        self._registry = registry
        self._sink = sink
        self._max_age = max_age
        self._commercial = commercial
        self._now = now

    async def authorize(
        self, source: LicensedSource, ref: DocumentRef, uses: Collection[Use] = FULL_INGESTION
    ) -> RightsDecision:
        """The decision for this revision, or ContentRightsError naming what is refused.

        A stored decision is used only while it is recent and made under the current policy
        version; otherwise the source is asked again."""
        decision = await self._current(source, ref)
        needed = [*uses, Use.COMMERCIAL] if self._commercial else list(uses)
        decision.require(*needed)
        return decision

    async def decide(self, source: LicensedSource, ref: DocumentRef) -> RightsDecision:
        """Ask the source, decide, record, and unwind anything no longer allowed."""
        evidence = await source.licence_evidence(ref.external_id, ref.revision)
        before = await self._registry.get(source.name, ref.external_id, ref.revision)
        if (
            before is not None
            and before.status is EvidenceStatus.KNOWN
            and evidence.status is EvidenceStatus.KNOWN
            and evidence.revision != ref.revision
        ):
            # The source now describes a newer revision and says nothing about this one. A licence
            # chosen for a version is irrevocable, so what was verified for it stays; nothing is
            # ever extended to a revision that was not verified.
            return before
        decision = self._policy.evaluate(evidence, self._now.now(UTC), revision_asked=ref.revision)
        change = compare(before, decision)
        await self._registry.record(decision, change)
        if change.kind is not ChangeKind.UNCHANGED:
            log.info(
                "rights changed",
                extra={"source": source.name, "change": change.kind.value, "revoked": len(change.revoked)},
            )
        await self.finish_pending()
        return decision

    async def _current(self, source: LicensedSource, ref: DocumentRef) -> RightsDecision:
        stored = await self._registry.get(source.name, ref.external_id, ref.revision)
        if (
            stored is not None
            and stored.policy_version == self._policy.version
            and self._now.now(UTC) - stored.verified_at < self._max_age
        ):
            return stored
        return await self.decide(source, ref)

    async def finish_pending(self) -> int:
        """Apply and clear every recorded action. Returns how many items were finished.

        Raises the first error after trying the rest, so one stuck item does not block the others."""
        done = 0
        first: EngineError | None = None
        for item in await self._registry.pending():
            try:
                await self._sink.apply(item.source, item.external_id, item.revision, item.actions)
                await self._registry.complete(item)
                done += 1
            except EngineError as error:
                first = first or error
                log.warning(
                    "deletion propagation failed", extra={"source": item.source, "reason": error.detail}
                )
        if first is not None:
            raise first
        return done

    async def revalidate(
        self, source: LicensedSource, *, older_than: timedelta | None = None, limit: int = 100
    ) -> Revalidation:
        """Ask the source again about documents not verified recently, oldest first."""
        cutoff = self._now.now(UTC) - (older_than if older_than is not None else self._max_age)
        counts = {"checked": 0, "changed": 0, "narrowed": 0, "withdrawn": 0, "failed": 0}
        for key in await self._registry.due(source.name, cutoff, limit):
            ref = DocumentRef(key.external_id, "", "", revision=key.revision)
            before = await self._registry.get(key.source, key.external_id, key.revision)
            try:
                after = await self.decide(source, ref)
            except EngineError as error:
                counts["failed"] += 1
                log.warning("revalidation failed", extra={"source": key.source, "reason": error.detail})
                continue
            counts["checked"] += 1
            change = compare(before, after)
            counts["changed"] += change.kind not in {ChangeKind.UNCHANGED, ChangeKind.NEW}
            counts["narrowed"] += change.kind is ChangeKind.NARROWED
            counts["withdrawn"] += change.kind is ChangeKind.WITHDRAWN
        return Revalidation(**counts)
