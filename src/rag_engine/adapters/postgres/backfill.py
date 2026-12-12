"""Backfill runs in PostgreSQL: progress, cancellation, queue depth and checkpoint recovery."""

from uuid import UUID

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.backfill import BackfillRun, RunState, Window
from rag_engine.engine.core.errors import InvalidInputError, NotFoundError
from rag_engine.engine.core.ingestion import INGEST_KIND

_COLUMNS = (
    "id, source, collection_id, window_key, categories, window_start, window_end, state, cancel_requested, "
    "passes, created, existing, rejected, last_error, requested_by, updated_at"
)


def _run(row: object) -> BackfillRun:
    r = dict(row)  # type: ignore[call-overload]
    return BackfillRun(
        id=r["id"],
        source=r["source"],
        collection_id=r["collection_id"],
        key=r["window_key"],
        categories=tuple(r["categories"]),
        window=Window(r["window_start"], r["window_end"]),
        state=RunState(r["state"]),
        cancel_requested=r["cancel_requested"],
        passes=r["passes"],
        created=r["created"],
        existing=r["existing"],
        rejected=r["rejected"],
        last_error=r["last_error"],
        requested_by=r["requested_by"],
        updated_at=r["updated_at"],
    )


class BackfillStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def start(
        self,
        source: str,
        collection_id: UUID,
        key: str,
        categories: tuple[str, ...],
        window: Window,
        actor: str,
    ) -> BackfillRun:
        """The run for this window, made if new. A completed run stays completed; a cancelled or
        failed one is running again, with its checkpoint and counts kept."""
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                f"""
                INSERT INTO backfill_runs
                    (source, collection_id, window_key, categories, window_start, window_end, requested_by)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (source, collection_id, window_key) DO UPDATE SET
                    state = CASE WHEN backfill_runs.state = 'completed' THEN 'completed' ELSE 'running' END,
                    cancel_requested = CASE WHEN backfill_runs.state = 'completed'
                                            THEN backfill_runs.cancel_requested ELSE false END,
                    finished_at = CASE WHEN backfill_runs.state = 'completed'
                                       THEN backfill_runs.finished_at ELSE NULL END,
                    last_error = CASE WHEN backfill_runs.state = 'completed'
                                      THEN backfill_runs.last_error ELSE '' END,
                    requested_by = EXCLUDED.requested_by,
                    updated_at = now()
                RETURNING {_COLUMNS}
                """,  # noqa: S608  (the column list is a constant)
                source,
                collection_id,
                key,
                list(categories),
                window.start,
                window.end,
                actor,
            )
        return _run(row)

    async def record_pass(self, run_id: UUID, created: int, existing: int, rejected: int) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE backfill_runs SET passes = passes + 1, created = created + $2, "
                "existing = existing + $3, rejected = rejected + $4, updated_at = now() WHERE id = $1",
                run_id,
                created,
                existing,
                rejected,
            )

    async def finish(self, run_id: UUID, state: RunState, error: str = "") -> None:
        if state is RunState.RUNNING:
            raise InvalidInputError("a run is finished as completed, cancelled or failed")
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE backfill_runs SET state = $2, last_error = $3, updated_at = now(), "
                "finished_at = now() WHERE id = $1",
                run_id,
                state.value,
                error[:64],
            )

    async def cancel_requested(self, run_id: UUID) -> bool:
        async with self._database.transaction() as connection:
            return bool(
                await connection.fetchval("SELECT cancel_requested FROM backfill_runs WHERE id = $1", run_id)
            )

    async def request_cancel(
        self, collection_id: UUID, source: str, actor: str, run_id: UUID | None = None
    ) -> int:
        """Ask the running windows of a collection and source (or one run) to stop after their current
        pass. Returns how many were asked. Nothing already discovered is undone."""
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "UPDATE backfill_runs SET cancel_requested = true, updated_at = now() "
                "WHERE collection_id = $1 AND source = $2 AND state = 'running' "
                "AND ($3::uuid IS NULL OR id = $3) "
                "RETURNING id",
                collection_id,
                source,
                run_id,
            )
            if rows:
                await connection.execute(
                    "INSERT INTO admin_audit (action, source, collection_id, subject, actor, reason) "
                    "VALUES ('backfill-cancel', $1, $2, $3, $4, $5)",
                    source,
                    collection_id,
                    str(run_id) if run_id else "all running windows",
                    actor,
                    f"{len(rows)} run(s)",
                )
        return len(rows)

    async def runs(self, collection_id: UUID | None = None, source: str | None = None) -> list[BackfillRun]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                f"SELECT {_COLUMNS} FROM backfill_runs "  # noqa: S608  (the column list is a constant)
                "WHERE ($1::uuid IS NULL OR collection_id = $1) AND ($2::text IS NULL OR source = $2) "
                "ORDER BY window_start, window_key",
                collection_id,
                source,
            )
        return [_run(row) for row in rows]

    async def state_counts(self) -> dict[str, int]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch("SELECT state, count(*) AS n FROM backfill_runs GROUP BY state")
        return {row["state"]: int(row["n"]) for row in rows}

    async def stalled(self, hours: float) -> int:
        """Runs still marked running that nothing has touched for this long."""
        async with self._database.transaction() as connection:
            return int(
                await connection.fetchval(
                    "SELECT count(*) FROM backfill_runs WHERE state = 'running' "
                    "AND updated_at < now() - make_interval(secs => $1)",
                    hours * 3600,
                )
            )

    async def queue_depth(self) -> int:
        """Ingestion jobs waiting or running: what a backfill holds back for, so it never builds a
        backlog that delays the incremental ones."""
        async with self._database.transaction() as connection:
            return int(
                await connection.fetchval(
                    "SELECT count(*) FROM jobs WHERE kind = $1 AND state IN ('queued', 'running')",
                    INGEST_KIND,
                )
            )

    async def reset_checkpoint(self, key: str, collection_id: UUID, actor: str, reason: str) -> bool:
        """Delete one checkpoint so discovery under that key reads from its start again. This is an
        administrative recovery, recorded with who and why; it is never part of a backfill. Nothing
        is lost: jobs already made are kept, and reading again finds them as existing."""
        if not actor.strip() or not reason.strip():
            raise InvalidInputError("a checkpoint reset needs who is doing it and why")
        async with self._database.transaction() as connection:
            deleted = await connection.fetchval(
                "WITH d AS (DELETE FROM source_checkpoints WHERE source = $1 AND collection_id = $2 "
                "RETURNING 1) SELECT count(*) FROM d",
                key,
                collection_id,
            )
            if not deleted:
                raise NotFoundError("there is no checkpoint under that key")
            await connection.execute(
                "INSERT INTO admin_audit (action, source, collection_id, subject, actor, reason) "
                "VALUES ('checkpoint-reset', $1, $2, $1, $3, $4)",
                key,
                collection_id,
                actor,
                reason[:200],
            )
            if ".backfill." in key:
                await connection.execute(
                    "UPDATE backfill_runs SET state = 'running', cancel_requested = false, "
                    "finished_at = NULL, updated_at = now() "
                    "WHERE collection_id = $2 AND source || '.backfill.' || window_key = $1",
                    key,
                    collection_id,
                )
        return True
