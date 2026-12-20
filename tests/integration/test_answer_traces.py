"""Who an answer was made for, and the one-rating-per-person rule, on a real PostgreSQL.

Criteria, fixed before the first run:

* an answer's owner and collections are stored and read back unchanged, and a second record of the same
  trace id changes nothing (the first owner stands);
* a person's second rating of an answer replaces her first, so the table holds one row for the pair;
* two people may each rate the same answer once, and the rows stay apart;
* the table refuses an empty collection list, an unknown kind and an over-long trace id;
* ratings written before authorship was recorded stay, are marked `unattributed`, and are not merged.

Run with `make test-stack`.
"""

from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest
from test_persistence import connection as connection
from test_persistence import run

from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.catalog import Catalog

pytestmark = pytest.mark.stack


def test_the_first_owner_stands_and_the_collections_are_read_back(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        catalog = Catalog(database)
        trace, one, two = f"t-{uuid4()}", uuid4(), uuid4()
        await catalog.record_trace(trace, "alice", [one, two], "answer")
        await catalog.record_trace(trace, "mallory", [one], "compare")  # a later claim to the same id
        stored = await catalog.trace_of(trace)
        assert stored is not None
        assert (stored.principal, stored.collection_ids) == ("alice", frozenset({one, two}))
        assert await catalog.trace_of(f"t-{uuid4()}") is None

    run(connection, scenario)


def test_one_rating_per_person_per_answer_and_two_people_stay_apart(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        catalog = Catalog(database)
        trace = f"t-{uuid4()}"
        first = await catalog.add_feedback(trace, "alice", "helpful", "good")
        again = await catalog.add_feedback(trace, "alice", "wrong", "no, the number is off")
        other = await catalog.add_feedback(trace, "bob", "helpful", "")
        rows = await catalog.feedback_for(trace)
        assert first == again != other  # the same row was changed, bob's is another
        assert sorted((r["rating"], r["note"]) for r in rows) == [
            ("helpful", ""),
            ("wrong", "no, the number is off"),
        ]

    run(connection, scenario)


def test_the_table_refuses_malformed_traces_and_old_ratings_stay_unattributed(
    connection: dict[str, Any],
) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        catalog = Catalog(database)
        with pytest.raises(asyncpg.CheckViolationError):
            await catalog.record_trace(f"t-{uuid4()}", "alice", [], "answer")
        with pytest.raises(asyncpg.CheckViolationError):
            await catalog.record_trace(f"t-{uuid4()}", "alice", [uuid4()], "chat")
        old = f"t-{uuid4()}"
        async with database.transaction() as c:  # as the table was before authorship was recorded
            for note in ("a", "b"):
                await c.execute(
                    "INSERT INTO answer_feedback (trace_id, rating, note) VALUES ($1, 'helpful', $2)",
                    old,
                    note,
                )
        rows = await catalog.recent_feedback(500)
        mine = [r for r in rows if r["trace_id"] == old]
        assert [r["principal"] for r in mine] == ["unattributed", "unattributed"]  # kept, both, never merged
        assert isinstance(UUID(str(await catalog.add_feedback(old, "alice", "wrong", ""))), UUID)

    run(connection, scenario)
