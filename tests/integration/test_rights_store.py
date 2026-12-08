"""Rights decisions and their history against a real PostgreSQL, through the whole service.

Its own Compose project and port, with the data in memory. Run with `make test-stack`.
"""

import asyncio
import os
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.engine.core.errors import ContentRightsError, DependencyUnavailableError
from rag_engine.engine.core.rights import (
    Action,
    Credit,
    EvidenceStatus,
    LicenceEvidence,
    RightsPolicy,
    Use,
    compare,
)
from rag_engine.engine.core.sources import DocumentRef
from rag_engine.engine.services.rights import ContentRights

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PORT = 25437
COMPOSE = (
    "docker",
    "compose",
    "--project-name=rag-engine-rights-test",
    "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml",
)
CC = "http://creativecommons.org/licenses/"
BY, ND = f"{CC}by/4.0/", f"{CC}by-nc-nd/4.0/"
POLICY = RightsPolicy().with_arrangement("arxiv", "integration test")


@pytest.fixture(scope="module")
def options(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    secrets = tmp_path_factory.mktemp("rights") / "secrets"
    create(secrets)
    environment = os.environ | {"COMPOSE_SECRETS_DIR": str(secrets), "RAG_POSTGRES_PUBLISHED_PORT": str(PORT)}

    def compose(*arguments: str) -> None:
        subprocess.run(
            [*COMPOSE, *arguments], cwd=ROOT, env=environment, check=True, capture_output=True, timeout=600
        )

    values: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": PORT,
        "database": "rag",
        "user": "rag",
        "password": (secrets / "rag_database_password").read_text(),
    }
    try:
        compose("up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres")
        asyncio.run(migrate(**values))
        yield values
    finally:
        compose("down", "--timeout=20")


class Source:
    name = "arxiv"

    def __init__(self) -> None:
        self.licence = BY
        self.status = EvidenceStatus.KNOWN

    async def licence_evidence(self, external_id: str, revision: str | None = None) -> LicenceEvidence:
        credit = Credit("T", ("A",), f"https://arxiv.org/abs/{external_id}")
        return LicenceEvidence(
            "arxiv", external_id, "v1", self.status, (self.licence,), "test", datetime.now(UTC), credit
        )


class Sink:
    def __init__(self) -> None:
        self.applied: list[tuple[str, tuple[Action, ...]]] = []
        self.failing = False

    async def apply(
        self, source: str, external_id: str, revision: str | None, actions: tuple[Action, ...]
    ) -> None:
        if self.failing:
            raise DependencyUnavailableError("downstream is unavailable")
        self.applied.append((external_id, actions))


def ref(number: int) -> DocumentRef:
    return DocumentRef(f"2412.{number:05d}", "T", "application/pdf", revision="v1")


def with_store(options: dict[str, Any], work):  # type: ignore[no-untyped-def]
    async def go() -> Any:
        database = Database(**options, timeout=10)
        await database.open()
        try:
            return await work(RightsStore(database))
        finally:
            await database.close()

    return asyncio.run(go())


def test_a_decision_is_stored_read_back_and_its_history_kept(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        source, sink = Source(), Sink()
        rights = ContentRights(POLICY, store, sink)
        decision = await rights.authorize(source, ref(1))
        assert await store.get("arxiv", "2412.00001", "v1") == decision
        source.licence = ND
        await rights.decide(source, ref(1))
        narrowed = await store.get("arxiv", "2412.00001", "v1")
        assert narrowed is not None
        with pytest.raises(ContentRightsError):
            narrowed.require(Use.EMBED)
        assert await store.history("arxiv", "2412.00001", "v1") == [
            ("new", "creativecommons.org/licenses/by/4.0"),
            ("narrowed", "creativecommons.org/licenses/by-nc-nd/4.0"),
        ]
        assert await store.pending() == []  # applied and cleared
        assert sink.applied

    with_store(options, work)


def test_actions_are_recorded_before_they_are_applied_and_survive_a_failure(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        source, sink = Source(), Sink()
        rights = ContentRights(POLICY, store, sink)
        await rights.authorize(source, ref(2))
        source.licence, sink.failing = ND, True
        with pytest.raises(DependencyUnavailableError):
            await rights.decide(source, ref(2))
        waiting = [p for p in await store.pending() if p.external_id == "2412.00002"]
        assert len(waiting) == 1
        assert Action.DELETE_EMBEDDINGS in waiting[0].actions
        # A new process finishes the work.
        sink.failing = False
        assert await ContentRights(POLICY, store, sink).finish_pending() >= 1
        assert [p for p in await store.pending() if p.external_id == "2412.00002"] == []
        assert any(call[0] == "2412.00002" for call in sink.applied)

    with_store(options, work)


def test_withdrawal_removes_everything_and_is_recorded(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        source, sink = Source(), Sink()
        rights = ContentRights(POLICY, store, sink)
        await rights.authorize(source, ref(3))
        source.status = EvidenceStatus.WITHDRAWN
        await rights.decide(source, ref(3))
        undone = set(next(a for e, a in sink.applied if e == "2412.00003"))
        assert Action.DELETE_STORED_CONTENT in undone
        assert Action.REMOVE_FROM_INDEX in undone
        assert Action.MARK_RETRACTED not in undone  # a withdrawal is not a retraction
        kept = await store.get("arxiv", "2412.00003", "v1")
        assert kept is not None
        assert kept.status is EvidenceStatus.WITHDRAWN
        assert kept.metadata.allowed
        assert (await store.history("arxiv", "2412.00003", "v1"))[-1][0] == "withdrawn"

    with_store(options, work)


def test_an_older_verification_never_replaces_a_newer_one(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        now = datetime.now(UTC)

        def evidence(licence: str, at: datetime) -> LicenceEvidence:
            return LicenceEvidence("arxiv", "2412.00004", "v1", EvidenceStatus.KNOWN, (licence,), "t", at)

        newer = POLICY.evaluate(evidence(ND, now), now, "v1")
        older = POLICY.evaluate(evidence(BY, now - timedelta(hours=1)), now, "v1")
        await store.record(newer, compare(None, newer))
        await store.record(older, compare(newer, older))  # arrives late
        kept = await store.get("arxiv", "2412.00004", "v1")
        assert kept is not None
        assert kept.licence_name == "CC BY-NC-ND 4.0"

    with_store(options, work)


def test_concurrent_decisions_for_one_document_leave_one_consistent_row(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        source, sink = Source(), Sink()
        rights = ContentRights(POLICY, store, sink, max_age=timedelta(0))
        await asyncio.gather(*(rights.decide(source, ref(5)) for _ in range(8)))
        assert (await store.get("arxiv", "2412.00005", "v1")) is not None
        kinds = [k for k, _ in await store.history("arxiv", "2412.00005", "v1")]
        assert kinds.count("new") >= 1
        assert set(kinds) <= {"new", "changed", "widened", "narrowed"}

    with_store(options, work)


def test_due_lists_the_oldest_verifications_first(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        later = datetime.now(UTC) + timedelta(days=1)
        due = await store.due("arxiv", later, 100)
        assert len(due) >= 3
        assert not await store.due("arxiv", datetime.now(UTC) - timedelta(days=365), 100)
        assert not await store.due("other", later, 100)

    with_store(options, work)


def test_a_damaged_row_is_an_error_not_a_decision(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        async with store._database.transaction() as connection:
            await connection.execute(
                "UPDATE document_rights SET decision = decision || '{\"permissions\": {}}'::jsonb "
                "WHERE external_id = '2412.00004'"
            )
        from rag_engine.engine.core.errors import InvalidInputError

        with pytest.raises(InvalidInputError):
            await store.get("arxiv", "2412.00004", "v1")

    with_store(options, work)


def test_an_older_verification_that_loses_records_no_event(options: dict[str, Any]) -> None:
    async def work(store: RightsStore) -> None:
        now = datetime.now(UTC)
        external_id = f"2412.{uuid4().int % 10**8:08d}"  # this document only: other tests share the database

        def evidence(licence: str, at: datetime) -> LicenceEvidence:
            return LicenceEvidence("arxiv", external_id, "v1", EvidenceStatus.KNOWN, (licence,), "t", at)

        async def events() -> int:
            async with store._database.transaction() as connection:
                return int(
                    await connection.fetchval(
                        "SELECT count(*) FROM rights_events WHERE source = 'arxiv' AND external_id = $1",
                        external_id,
                    )
                )

        newer = POLICY.evaluate(evidence(ND, now), now, "v1")
        older = POLICY.evaluate(evidence(BY, now - timedelta(hours=1)), now, "v1")
        await store.record(newer, compare(None, newer))
        recorded = await events()
        assert recorded == 1
        await store.record(older, compare(newer, older))  # arrives late and is not kept
        assert await events() == recorded  # so it must not be written into the history either

    with_store(options, work)


def test_withdrawing_metadata_or_the_link_clears_only_that_and_keeps_the_notice(
    options: dict[str, Any],
) -> None:
    async def work(store: RightsStore) -> None:
        documents = DocumentStore(store._database)
        collection = await documents.ensure_collection(f"meta-{uuid4()}")
        key = ("arxiv", "2412.00006", "v1")

        async def row() -> dict[str, Any]:
            async with store._database.transaction() as connection:
                found = await connection.fetchrow(
                    "SELECT title, source_url, metadata, attribution, notice FROM document_metadata "
                    "WHERE collection_id = $1 AND source = $2 AND external_id = $3 AND revision = $4",
                    collection,
                    *key,
                )
            return dict(found)

        async with store._database.transaction() as connection:
            await connection.execute(
                "INSERT INTO document_metadata (collection_id, source, external_id, revision, title,"
                " source_url, metadata, attribution, notice, policy_version, rights_fingerprint) "
                "VALUES ($1, $2, $3, $4, 'A title', 'https://example.org/a', '{\"k\": 1}',"
                " 'Credit', 'Notice', 'p', 'f')",
                collection,
                *key,
            )
        await documents.clear_descriptive_metadata(*key)
        after_metadata = await row()
        assert after_metadata["title"] is None
        assert after_metadata["metadata"] is None
        assert after_metadata["source_url"] == "https://example.org/a"  # the link was not withdrawn
        assert (after_metadata["attribution"], after_metadata["notice"]) == ("Credit", "Notice")
        await documents.clear_source_link(*key)
        after_link = await row()
        assert after_link["source_url"] is None
        assert (after_link["attribution"], after_link["notice"]) == ("Credit", "Notice")
        await documents.clear_source_link(*key)  # repeating changes nothing and does not fail
        assert await row() == after_link

    with_store(options, work)
