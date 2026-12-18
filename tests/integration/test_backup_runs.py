"""The backup ledger on a real PostgreSQL: what monitoring reads survives a restart and finds dead runs.

Criteria, fixed before the first run:

* a run is `running` with a fresh heartbeat; finishing it records its state, size, duration and whether it was
  verified; a run cannot be finished twice;
* the snapshot has the last success time, the latest state, the size and duration of the latest success and
  whether it was verified, for each kind separately, and 0 or `none` when nothing has happened yet;
* a run still marked running when the next starts (the lock is held, so it is dead) becomes `interrupted`, and
  its failure is the latest state until a run succeeds;
* a failed run does not replace the last success; a restore drill does not touch a backup's figures;
* the figures come back unchanged through a second connection, as they do after any process restarts.

Run with `make test-stack`.
"""

import asyncio
from typing import Any

import pytest
from test_persistence import connection as connection
from test_persistence import run

from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.adapters.postgres.backup_runs import BackupRuns

pytestmark = pytest.mark.stack


def test_a_run_is_recorded_from_start_to_finish_and_monitoring_reads_it(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        runs = BackupRuns(database)
        async with database.transaction() as conn:
            await conn.execute("DELETE FROM backup_runs")
        empty = (await runs.snapshot()).kinds["backup"]
        assert (empty.last_state, empty.last_success_epoch, empty.last_verified) == ("none", 0.0, False)

        first = await runs.start("backup", "backup-20261201T020000Z")
        running = (await runs.snapshot()).kinds["backup"]
        assert running.last_state == "running"
        assert running.last_success_epoch == 0.0
        await asyncio.sleep(1.1)
        assert (await runs.snapshot()).kinds["backup"].running_heartbeat_age_seconds >= 1.0
        await runs.heartbeat(first)
        assert (await runs.snapshot()).kinds["backup"].running_heartbeat_age_seconds < 1.0

        await runs.finish(first, ok=True, objects=12, object_bytes=3456, dump_bytes=789, verified=True)
        good = (await runs.snapshot()).kinds["backup"]
        assert good.last_state == "succeeded"
        assert good.last_success_epoch > 0
        assert (good.last_objects, good.last_object_bytes, good.last_dump_bytes) == (12, 3456, 789)
        assert good.last_verified is True
        assert good.last_duration_seconds >= 1.0
        assert good.running_heartbeat_age_seconds == 0.0

        await runs.finish(first, ok=False, error="a second finish must change nothing")
        assert (await runs.snapshot()).kinds["backup"] == good

        async with database.transaction() as conn:  # what a second connection, after a restart, would read
            row = await conn.fetchrow("SELECT state, verified, error FROM backup_runs WHERE id = $1", first)
        assert (row["state"], row["verified"], row["error"]) == ("succeeded", True, "")

    run(connection, scenario)


def test_a_failed_run_keeps_the_last_success_and_an_unverified_success_is_not_verified(
    connection: dict[str, Any],
) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        runs = BackupRuns(database)
        async with database.transaction() as conn:
            await conn.execute("DELETE FROM backup_runs")
        ok = await runs.start("backup", "a")
        await runs.finish(ok, ok=True, objects=1, object_bytes=2, dump_bytes=3, verified=True)
        before = (await runs.snapshot()).kinds["backup"]

        bad = await runs.start("backup", "b")
        await runs.finish(bad, ok=False, error="pg_dump failed")
        after = (await runs.snapshot()).kinds["backup"]
        assert after.last_state == "failed"
        assert after.last_success_epoch == before.last_success_epoch  # the failure did not replace it
        assert after.last_verified is True

        unchecked = await runs.start("backup", "c")
        await runs.finish(unchecked, ok=True, objects=1, object_bytes=2, dump_bytes=3, verified=False)
        assert (await runs.snapshot()).kinds["backup"].last_verified is False

        failed_but_claimed = await runs.start("backup", "d")  # a failure can never count as verified
        await runs.finish(failed_but_claimed, ok=False, verified=True, error="x")
        async with database.transaction() as conn:
            assert (
                await conn.fetchval("SELECT verified FROM backup_runs WHERE id = $1", failed_but_claimed)
                is False
            )

    run(connection, scenario)


def test_a_run_that_died_is_found_by_the_next_one_and_kinds_do_not_mix(connection: dict[str, Any]) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        runs = BackupRuns(database)
        async with database.transaction() as conn:
            await conn.execute("DELETE FROM backup_runs")
        drill = await runs.start("restore-drill", "backup-x")
        await runs.finish(drill, ok=True, objects=9, object_bytes=9, dump_bytes=9, verified=True)

        dead = await runs.start("backup", "dead")  # the process is killed here: nothing finishes it
        assert (await runs.snapshot()).kinds["backup"].last_state == "running"
        next_run = await runs.start("backup", "next")
        async with database.transaction() as conn:
            row = await conn.fetchrow("SELECT state, finished_at, error FROM backup_runs WHERE id = $1", dead)
        assert row["state"] == "interrupted"
        assert row["finished_at"] is not None
        assert "without reporting" in row["error"]
        await runs.finish(next_run, ok=False, error="again")
        snapshot = await runs.snapshot()
        assert snapshot.kinds["backup"].last_state == "failed"
        assert snapshot.kinds["backup"].last_success_epoch == 0.0
        drill_status = snapshot.kinds["restore-drill"]
        assert drill_status.last_state == "succeeded"
        assert drill_status.last_object_bytes == 9  # the drill's figures are its own

        after_dead = await runs.start("backup", "last")  # an interrupted run is the latest until one succeeds
        await runs.finish(after_dead, ok=True, verified=True)
        assert (await runs.snapshot()).kinds["backup"].last_state == "succeeded"

    run(connection, scenario)
