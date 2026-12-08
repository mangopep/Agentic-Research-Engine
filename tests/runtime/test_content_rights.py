"""The rights service: gating, re-verification, recording changes and crash-safe unwinding."""

import asyncio
from collections.abc import Coroutine, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from rag_engine.engine.core.errors import ContentRightsError, DependencyUnavailableError
from rag_engine.engine.core.rights import (
    Action,
    Credit,
    EvidenceStatus,
    Key,
    LicenceEvidence,
    Pending,
    RightsChange,
    RightsDecision,
    RightsPolicy,
    Use,
)
from rag_engine.engine.core.sources import DocumentRef
from rag_engine.engine.services.rights import ContentRights

CC = "http://creativecommons.org/licenses/"
BY, ND = f"{CC}by/4.0/", f"{CC}by-nc-nd/4.0/"
START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
POLICY = RightsPolicy().with_arrangement("arxiv", "test arrangement")


class Clock:
    """Stands in for `datetime`: only `now` is used."""

    current = START

    @classmethod
    def now(cls, tz: object = None) -> datetime:
        return cls.current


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
            raise DependencyUnavailableError("index is unavailable")
        self.applied.append((external_id, revision, actions))


class Source:
    name = "arxiv"

    def __init__(self) -> None:
        self.licence: tuple[str, ...] = (BY,)
        self.status = EvidenceStatus.KNOWN
        self.latest = "v1"
        self.calls = 0
        self.down = False

    async def licence_evidence(self, external_id: str, revision: str | None = None) -> LicenceEvidence:
        self.calls += 1
        if self.down:
            raise DependencyUnavailableError("arXiv is unavailable")
        credit = Credit("Title", ("A. Author",), f"https://arxiv.org/abs/{external_id}")
        return LicenceEvidence(
            "arxiv", external_id, self.latest, self.status, self.licence, "test", Clock.current, credit
        )


REF = DocumentRef("2412.00001", "Title", "application/pdf", revision="v1")


def build(**options: object) -> tuple[ContentRights, Registry, Sink, Source]:
    Clock.current = START
    registry, sink, source = Registry(), Sink(), Source()
    policy = options.pop("policy", POLICY)
    return ContentRights(policy, registry, sink, now=Clock, **options), registry, sink, source  # type: ignore[arg-type]


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def test_a_permitted_document_is_authorised_and_the_decision_is_recorded() -> None:
    rights, registry, _, source = build()
    decision = run(rights.authorize(source, REF))
    assert decision.allows(Use.DOWNLOAD, Use.STORE, Use.EXTRACT, Use.EMBED, Use.INDEX)
    assert registry.decisions[("arxiv", "2412.00001", "v1")] == decision
    assert decision.attribution is not None


@pytest.mark.parametrize("licence", [ND, "https://arxiv.org/licenses/nonexclusive-distrib/1.0/", "", "junk"])
def test_a_licence_that_does_not_allow_ingestion_refuses_it(licence: str) -> None:
    rights, _, _, source = build()
    source.licence = (licence,)
    with pytest.raises(ContentRightsError):
        run(rights.authorize(source, REF))


def test_without_an_arrangement_arxiv_content_is_refused_whatever_the_licence() -> None:
    rights, _, _, source = build(policy=RightsPolicy())
    with pytest.raises(ContentRightsError, match="special arrangement"):
        run(rights.authorize(source, REF))


def test_a_commercial_deployment_also_needs_the_commercial_right() -> None:
    source = Source()
    source.licence = (f"{CC}by-nc-sa/4.0/",)
    assert run(build()[0].authorize(source, REF)).allows(Use.STORE)
    with pytest.raises(ContentRightsError, match="commercial"):
        run(build(commercial=True)[0].authorize(source, REF))


def test_a_recent_decision_is_reused_and_an_old_one_is_verified_again() -> None:
    rights, _, _, source = build(max_age=timedelta(hours=6))
    run(rights.authorize(source, REF))
    run(rights.authorize(source, REF))
    assert source.calls == 1
    Clock.current = START + timedelta(hours=7)
    run(rights.authorize(source, REF))
    assert source.calls == 2


def test_a_decision_made_under_another_policy_version_is_not_trusted() -> None:
    rights, registry, _, source = build()
    run(rights.authorize(source, REF))
    stale = registry.decisions[("arxiv", "2412.00001", "v1")]
    registry.decisions[("arxiv", "2412.00001", "v1")] = RightsDecision(
        **{**stale.__dict__, "policy_version": "old"}
    )
    run(rights.authorize(source, REF))
    assert source.calls == 2


def test_narrowing_records_the_actions_applies_them_and_clears_them() -> None:
    rights, registry, sink, source = build()
    run(rights.authorize(source, REF))
    source.licence = (ND,)
    Clock.current = START + timedelta(days=2)
    with pytest.raises(ContentRightsError):
        run(rights.authorize(source, REF))
    assert sink.applied
    _, _, actions = sink.applied[-1]
    assert set(actions) == {
        Action.DELETE_EXTRACTED_TEXT, Action.DELETE_EMBEDDINGS, Action.REMOVE_FROM_INDEX,
        Action.STOP_QUOTING, Action.DISABLE_COMMERCIAL,
    }  # fmt: skip
    assert not any(registry.waiting.values())
    assert [c.kind.value for c in registry.history] == ["new", "narrowed"]


def test_a_failure_while_unwinding_leaves_the_work_pending_and_finishable_after_a_restart() -> None:
    rights, registry, sink, source = build()
    run(rights.authorize(source, REF))
    source.licence = (ND,)
    sink.failing = True
    Clock.current = START + timedelta(days=2)
    with pytest.raises(DependencyUnavailableError):
        run(rights.decide(source, REF))
    assert any(registry.waiting.values())  # recorded before it was attempted
    assert registry.decisions[("arxiv", "2412.00001", "v1")].allows(Use.DOWNLOAD)
    assert not registry.decisions[("arxiv", "2412.00001", "v1")].allows(Use.EMBED)
    sink.failing = False
    restarted = ContentRights(POLICY, registry, sink, now=Clock)  # type: ignore[arg-type]
    assert run(restarted.finish_pending()) == 1
    assert not any(registry.waiting.values())
    assert run(restarted.finish_pending()) == 0  # nothing left, and repeating is harmless


def test_a_withdrawal_removes_everything_derived_but_keeps_the_record() -> None:
    rights, registry, sink, source = build()
    run(rights.authorize(source, REF))
    source.status = EvidenceStatus.WITHDRAWN
    run(rights.decide(source, REF))
    assert set(sink.applied[-1][2]) == set(Action)
    stored = registry.decisions[("arxiv", "2412.00001", "v1")]
    assert stored.status is EvidenceStatus.WITHDRAWN
    assert stored.metadata.allowed  # the descriptive metadata and the link survive
    assert stored.link.allowed


def test_an_outage_never_loosens_anything_and_leaves_the_stored_decision_alone() -> None:
    rights, registry, sink, source = build(max_age=timedelta(hours=1))
    first = run(rights.authorize(source, REF))
    Clock.current = START + timedelta(hours=2)
    source.down = True
    with pytest.raises(DependencyUnavailableError):
        run(rights.authorize(source, REF))  # cannot be verified, so it is not allowed
    assert registry.decisions[("arxiv", "2412.00001", "v1")] == first
    assert sink.applied == []


def test_a_new_document_that_cannot_be_checked_is_refused_not_allowed() -> None:
    rights, _, _, source = build()
    source.down = True
    with pytest.raises(DependencyUnavailableError):
        run(rights.authorize(source, REF))


def test_an_older_revision_keeps_what_was_verified_for_it_and_never_gains_more() -> None:
    rights, registry, sink, source = build()
    run(rights.authorize(source, REF))  # v1 verified under CC BY while it was the latest
    source.latest, source.licence = "v2", (ND,)  # arXiv now describes only v2
    Clock.current = START + timedelta(days=2)
    assert run(rights.authorize(source, REF)).licence_name == "CC BY 4.0"  # irrevocable per version
    assert sink.applied == []
    v2 = DocumentRef("2412.00001", "Title", "application/pdf", revision="v2")
    with pytest.raises(ContentRightsError):  # v2 has its own, narrower licence
        run(rights.authorize(source, v2))
    other = DocumentRef("2412.00002", "Other", "application/pdf", revision="v1")
    source.latest = "v2"
    with pytest.raises(
        ContentRightsError, match="verified for v2, not v1"
    ):  # never extended to the unverified
        run(rights.authorize(source, other))
    assert ("arxiv", "2412.00002", "v1") in registry.decisions


def test_revalidation_checks_what_is_old_and_counts_what_changed() -> None:
    rights, registry, sink, source = build(max_age=timedelta(days=1))
    for number in (1, 2, 3):
        run(
            rights.authorize(source, DocumentRef(f"2412.0000{number}", "T", "application/pdf", revision="v1"))
        )
    Clock.current = START + timedelta(days=2)
    source.licence = (ND,)
    result = run(rights.revalidate(source))
    assert (result.checked, result.narrowed, result.failed) == (3, 3, 0)
    assert len(sink.applied) == 3
    source.down = True
    Clock.current = START + timedelta(days=5)
    outage = run(rights.revalidate(source))
    assert (outage.checked, outage.failed) == (0, 3)  # failures are counted, not hidden, and not fatal
    assert not any(registry.waiting.values())


def test_concurrent_requests_for_one_document_agree() -> None:
    rights, registry, _, source = build()

    async def both() -> list[RightsDecision]:
        return list(await asyncio.gather(rights.authorize(source, REF), rights.authorize(source, REF)))

    first, second = run(both())
    assert first.fingerprint == second.fingerprint
    assert len(registry.decisions) == 1
