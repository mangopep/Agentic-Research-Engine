"""What operators need to know about scheduled work: failed tasks, queue state, backlogs."""

from dataclasses import dataclass, field

from rag_engine.adapters.postgres.database import Database


@dataclass(frozen=True)
class OperationsSnapshot:
    open_failures: int
    oldest_open_failure_seconds: float
    jobs: dict[str, int] = field(default_factory=dict)  # by state
    oldest_queued_seconds: float = 0.0  # of jobs that are due now
    pending_rights_actions: int = 0
    checkpoint_ages: dict[str, float] = field(default_factory=dict)  # seconds, by source


class OperationsStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def record_failure(
        self, dag_id: str, task_id: str, run_id: str, try_number: int, reason: str, correlation_id: str
    ) -> bool:
        """Record one failed try. Reporting the same try again changes nothing; returns whether
        this call recorded it."""
        async with self._database.transaction() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO task_failures (dag_id, task_id, run_id, try_number, reason, correlation_id) "
                "VALUES ($1, $2, $3, $4, $5, $6) "
                "ON CONFLICT (dag_id, task_id, run_id, try_number) DO NOTHING RETURNING id",
                dag_id,
                task_id,
                run_id,
                try_number,
                reason[:64],
                correlation_id,
            )
        return inserted is not None

    async def resolve_failures(self, dag_id: str, task_id: str) -> int:
        """A run of the task succeeded: its open failures are over. Safe to repeat."""
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "UPDATE task_failures SET state = 'resolved', resolved_at = now() "
                "WHERE dag_id = $1 AND task_id = $2 AND state = 'open' RETURNING id",
                dag_id,
                task_id,
            )
        return len(rows)

    async def snapshot(self) -> OperationsSnapshot:
        async with self._database.transaction() as connection:
            failures = await connection.fetchrow(
                "SELECT count(*) AS n, COALESCE(EXTRACT(EPOCH FROM (now() - min(occurred_at))), 0) AS age "
                "FROM task_failures WHERE state = 'open'"
            )
            jobs = await connection.fetch("SELECT state, count(*) AS n FROM jobs GROUP BY state")
            queued = await connection.fetchval(
                "SELECT COALESCE(EXTRACT(EPOCH FROM (now() - min(run_after))), 0) "
                "FROM jobs WHERE state = 'queued' AND run_after <= now()"
            )
            rights = await connection.fetchval(
                "SELECT COALESCE(sum(cardinality(pending_actions)), 0) FROM document_rights"
            )
            checkpoints = await connection.fetch(
                "SELECT source, EXTRACT(EPOCH FROM (now() - max(updated_at))) AS age "
                # A backfill window's checkpoint stops moving when the window is done, which is not
                # staleness, and there is one per window: it would also make a label per window.
                "FROM source_checkpoints WHERE source NOT LIKE '%.backfill.%' GROUP BY source"
            )
        if failures is None:  # an aggregate query always returns a row
            raise RuntimeError("no row from an aggregate query")
        return OperationsSnapshot(
            open_failures=int(failures["n"]),
            oldest_open_failure_seconds=float(failures["age"]),
            jobs={row["state"]: int(row["n"]) for row in jobs},
            oldest_queued_seconds=float(queued or 0),
            pending_rights_actions=int(rights or 0),
            checkpoint_ages={row["source"]: float(row["age"]) for row in checkpoints},
        )
