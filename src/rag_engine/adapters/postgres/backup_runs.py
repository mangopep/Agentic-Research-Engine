"""The ledger of backups and restore drills, and what monitoring reads from it."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from rag_engine.adapters.postgres.database import Database

Kind = Literal["backup", "restore-drill"]
KINDS: tuple[Kind, ...] = ("backup", "restore-drill")
STATES = ("running", "succeeded", "failed", "interrupted")


@dataclass(frozen=True)
class KindStatus:
    """What is known about one kind of run. Sizes and timings are those of the latest success."""

    last_state: str = "none"  # of the latest run, or none when there never was one
    last_success_epoch: float = 0.0  # 0 when none ever succeeded
    last_duration_seconds: float = 0.0
    last_objects: int = 0
    last_object_bytes: int = 0
    last_dump_bytes: int = 0
    last_verified: bool = False
    running_heartbeat_age_seconds: float = 0.0  # of the oldest run still marked running; 0 when none


@dataclass(frozen=True)
class BackupSnapshot:
    kinds: dict[str, KindStatus]


class BackupRuns:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def start(self, kind: Kind, backup_name: str = "") -> UUID:
        """Begin a run. The caller holds the run lock, so a run still marked running is dead: it ended without
        saying so, and is recorded as interrupted."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE backup_runs SET state = 'interrupted', finished_at = now(), "
                "duration_seconds = EXTRACT(EPOCH FROM (now() - started_at)), "
                "error = 'the run ended without reporting an outcome' "
                "WHERE kind = $1 AND state = 'running'",
                kind,
            )
            run_id: UUID = await connection.fetchval(
                "INSERT INTO backup_runs (kind, backup_name) VALUES ($1, $2) RETURNING id",
                kind,
                backup_name[:80],
            )
        return run_id

    async def heartbeat(self, run_id: UUID) -> None:
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE backup_runs SET heartbeat_at = now() WHERE id = $1 AND state = 'running'", run_id
            )

    async def finish(
        self,
        run_id: UUID,
        *,
        ok: bool,
        objects: int = 0,
        object_bytes: int = 0,
        dump_bytes: int = 0,
        verified: bool = False,
        error: str = "",
        backup_name: str | None = None,
    ) -> None:
        """End a run once. Ending an ended run changes nothing."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE backup_runs SET state = $2, finished_at = now(), "
                "duration_seconds = EXTRACT(EPOCH FROM (now() - started_at)), "
                "objects = $3, object_bytes = $4, dump_bytes = $5, "
                "verified = $6 AND $2 = 'succeeded', error = $7, "
                "backup_name = COALESCE($8, backup_name) WHERE id = $1 AND state = 'running'",
                run_id,
                "succeeded" if ok else "failed",
                objects,
                object_bytes,
                dump_bytes,
                verified,
                error[:500],
                backup_name[:80] if backup_name is not None else None,
            )

    async def snapshot(self) -> BackupSnapshot:
        found: dict[str, KindStatus] = {}
        async with self._database.transaction() as connection:
            for kind in KINDS:
                latest = await connection.fetchval(
                    "SELECT state FROM backup_runs WHERE kind = $1 ORDER BY started_at DESC LIMIT 1", kind
                )
                success = await connection.fetchrow(
                    "SELECT EXTRACT(EPOCH FROM finished_at) AS at, duration_seconds, objects, object_bytes, "
                    "dump_bytes, verified FROM backup_runs WHERE kind = $1 AND state = 'succeeded' "
                    "ORDER BY finished_at DESC LIMIT 1",
                    kind,
                )
                age = await connection.fetchval(
                    "SELECT COALESCE(EXTRACT(EPOCH FROM (now() - min(heartbeat_at))), 0) "
                    "FROM backup_runs WHERE kind = $1 AND state = 'running'",
                    kind,
                )
                found[kind] = KindStatus(
                    last_state=latest or "none",
                    last_success_epoch=float(success["at"]) if success else 0.0,
                    last_duration_seconds=float(success["duration_seconds"] or 0) if success else 0.0,
                    last_objects=int(success["objects"] or 0) if success else 0,
                    last_object_bytes=int(success["object_bytes"] or 0) if success else 0,
                    last_dump_bytes=int(success["dump_bytes"] or 0) if success else 0,
                    last_verified=bool(success["verified"]) if success else False,
                    running_heartbeat_age_seconds=float(age or 0),
                )
        return BackupSnapshot(found)
