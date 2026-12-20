"""The model-call ledger on a real PostgreSQL.

Criteria, fixed before the first run:

* a call is stored with its model digest, prompt id, version and hash, token counts, timing and outcome,
  and read back unchanged through another connection;
* recording the same call twice stores it once (a retry cannot double the token counts);
* calls of one trace come back in the order they started, and another trace's calls do not;
* the table refuses a prompt hash that is not a SHA-256, and a negative token count.

Run with `make test-stack`.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg
import pytest
from test_persistence import connection as connection
from test_persistence import run

from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.llm_calls import PostgresLlmCallLog
from rag_engine.engine.core.llm_calls import LlmCall

pytestmark = pytest.mark.stack
HASH = "a" * 64


def call(trace: str, offset: int = 0, **changes: Any) -> LlmCall:
    fields: dict[str, Any] = {
        "call_id": uuid4(), "trace_id": trace, "purpose": "answer", "model": "qwen2.5:7b-instruct@sha256:abc",
        "prompt_id": "answer", "prompt_version": 1, "prompt_sha256": HASH,
        "started_at": datetime(2026, 12, 19, 10, 0, tzinfo=UTC) + timedelta(seconds=offset), "seconds": 2.5,
        "prompt_tokens": 900, "completion_tokens": 120, "finish_reason": "stop", "status": "ok",
        "details": {"passages": 6, "numbers_unverified_passages": 1},
    }  # fmt: skip
    return LlmCall(**{**fields, **changes})


def test_a_call_is_stored_once_and_read_back_in_order_for_its_trace(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        ledger = PostgresLlmCallLog(database)
        trace, other = f"t-{uuid4()}", f"t-{uuid4()}"
        late, early = call(trace, 5, purpose="judge"), call(trace, 0)
        for each in (late, early, early, call(other)):  # `early` twice: a retry
            await ledger.record(each)
        stored = await ledger.for_trace(trace)
        assert [c.purpose for c in stored] == ["answer", "judge"]
        assert stored[0] == early
        assert stored[0].details == {"passages": 6, "numbers_unverified_passages": 1}
        assert len(await ledger.for_trace(other)) == 1

    run(connection, scenario)


def test_the_table_refuses_a_malformed_hash_and_negative_counts(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        ledger = PostgresLlmCallLog(database)
        for bad in (call("t", prompt_sha256="xyz"), call("t", prompt_tokens=-1), call("t", status="maybe")):
            with pytest.raises(asyncpg.CheckViolationError):
                await ledger.record(bad)

    run(connection, scenario)
