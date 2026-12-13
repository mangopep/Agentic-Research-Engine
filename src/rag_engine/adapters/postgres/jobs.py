"""A job queue in PostgreSQL.

Workers claim with `FOR UPDATE SKIP LOCKED`, so they never wait for each other. A claim is a
lease with a new token. Every later write must present that token, so a worker that paused
past its lease cannot overwrite the work of its successor. The database clock decides expiry.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.errors import ConflictError
from rag_engine.engine.core.jobs import Job, JobState

_ENQUEUE = """
INSERT INTO jobs (kind, idempotency_key, payload, max_attempts)
VALUES ($1, $2, $3, $4)
ON CONFLICT (idempotency_key) DO NOTHING
RETURNING id
"""

_BURY_EXHAUSTED = """
UPDATE jobs
SET state = 'dead', lease_token = NULL, lease_expires_at = NULL,
    last_error = 'lease expired on the last attempt', updated_at = now()
WHERE id IN (
    SELECT id FROM jobs
    WHERE state = 'running' AND lease_expires_at <= now() AND attempts >= max_attempts
    FOR UPDATE SKIP LOCKED
)
"""

_CLAIM = """
UPDATE jobs
SET state = 'running', attempts = attempts + 1, lease_token = gen_random_uuid(),
    lease_expires_at = now() + make_interval(secs => $2), updated_at = now()
WHERE id = (
    SELECT id FROM jobs
    WHERE kind = ANY($1::text[])
      AND ($3::jsonb IS NULL OR payload @> $3::jsonb)
      AND ((state = 'queued' AND run_after <= now())
        OR (state = 'running' AND lease_expires_at <= now() AND attempts < max_attempts))
    ORDER BY run_after, created_at
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
RETURNING id, kind, payload, attempts, max_attempts, lease_token
"""

_OWNED = "WHERE id = $1 AND lease_token = $2 AND state = 'running'"

_RENEW = f"""
UPDATE jobs SET lease_expires_at = now() + make_interval(secs => $3), updated_at = now()
{_OWNED} RETURNING id
"""  # noqa: S608  constant fragment, values are parameters

_SUCCEED = f"""
UPDATE jobs SET state = 'succeeded', lease_token = NULL, lease_expires_at = NULL,
    last_error = NULL, updated_at = now()
{_OWNED} RETURNING id
"""  # noqa: S608

_FAIL = f"""
UPDATE jobs SET
    state = CASE WHEN $4 AND attempts < max_attempts THEN 'queued' ELSE 'dead' END,
    run_after = now() + make_interval(secs => $5),
    lease_token = NULL, lease_expires_at = NULL, last_error = $3, updated_at = now()
{_OWNED} RETURNING state
"""  # noqa: S608

MAX_ERROR_LENGTH = 1000


class LeaseLostError(ConflictError):
    code = "lease-lost"
    title = "Job lease lost"


class JobQueue:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def enqueue(
        self, kind: str, idempotency_key: str, payload: Mapping[str, Any], max_attempts: int = 3
    ) -> tuple[UUID, bool]:
        """Return the job and whether this call created it.

        Repeating a request returns the first job. Reusing its key for a different one is refused.
        """
        async with self._database.transaction() as connection:
            return await self.enqueue_in(connection, kind, idempotency_key, payload, max_attempts)

    @staticmethod
    async def enqueue_in(
        connection: Any, kind: str, idempotency_key: str, payload: Mapping[str, Any], max_attempts: int = 3
    ) -> tuple[UUID, bool]:
        """`enqueue` inside a transaction the caller owns, so that other writes commit with it."""
        created = await connection.fetchval(_ENQUEUE, kind, idempotency_key, dict(payload), max_attempts)
        if created is not None:
            return created, True
        existing = await connection.fetchrow(
            "SELECT id, kind, payload FROM jobs WHERE idempotency_key = $1", idempotency_key
        )
        if existing["kind"] != kind or existing["payload"] != dict(payload):
            raise ConflictError("this idempotency key was used for a different request")
        return existing["id"], False

    async def claim(
        self, kinds: Sequence[str], lease_seconds: float, match: Mapping[str, Any] | None = None
    ) -> Job | None:
        """The next due job of one of these kinds. `match` limits it to jobs whose payload contains
        these fields: a worker for one source and collection must never take another's jobs."""
        async with self._database.transaction() as connection:
            await connection.execute(_BURY_EXHAUSTED)
            row = await connection.fetchrow(
                _CLAIM, list(kinds), lease_seconds, dict(match) if match else None
            )
        return Job(**dict(row)) if row else None

    async def renew(self, job: Job, lease_seconds: float) -> None:
        await self._write(_RENEW, job, lease_seconds)

    async def succeed(self, job: Job) -> None:
        await self._write(_SUCCEED, job)

    async def fail(self, job: Job, error: str, *, retryable: bool, delay_seconds: float = 0) -> JobState:
        """Queue the job again after a delay, or mark it dead. `error` must hold no secret."""
        state = await self._write(_FAIL, job, error[:MAX_ERROR_LENGTH], retryable, delay_seconds)
        return JobState(state)

    async def _write(self, statement: str, job: Job, *values: object) -> Any:
        async with self._database.transaction() as connection:
            result = await connection.fetchval(statement, job.id, job.lease_token, *values)
        if result is None:
            raise LeaseLostError("another worker owns this job now")
        return result
