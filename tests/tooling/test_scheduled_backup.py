"""Scheduled backups: retention, failure handling, concurrency and the metrics they publish."""

import fcntl
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

import scheduled_backup as sb
from backup import DUMP, MANIFEST, OBJECTS, BackupError


def good_backup(directory: Path, payload: bytes = b"dump") -> dict[str, object]:
    directory.mkdir(mode=0o700, parents=True)
    (directory / DUMP).write_bytes(payload)
    (directory / OBJECTS / "g").mkdir(parents=True)
    (directory / OBJECTS / "g" / "a").write_bytes(b"12345")
    manifest = {
        "database_sha256": hashlib.sha256(payload).hexdigest(),
        "objects": 1,
        "object_bytes": 5,
    }
    (directory / MANIFEST).write_text(json.dumps(manifest))
    return manifest


class Clock:
    def __init__(self) -> None:
        self.time = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.time

    def next_day(self) -> None:
        self.time += timedelta(days=1)


def names(root: Path) -> list[str]:
    return sorted(path.name for path in root.iterdir() if path.name.startswith("backup-"))


def test_a_run_keeps_only_the_newest_and_reports_success(tmp_path: Path) -> None:
    clock = Clock()
    for _ in range(5):
        status = sb.run(tmp_path, 3, take=good_backup, now=clock)
        clock.next_day()
    assert status["last_run_ok"] is True
    assert names(tmp_path) == [
        "backup-20261203T020000Z", "backup-20261204T020000Z", "backup-20261205T020000Z"
    ]  # fmt: skip
    assert status["retained"] == 3
    assert json.loads((tmp_path / sb.STATUS).read_text())["last_run_ok"] is True


def test_a_failed_run_removes_its_partial_directory_and_keeps_older_backups(tmp_path: Path) -> None:
    clock = Clock()
    sb.run(tmp_path, 2, take=good_backup, now=clock)
    sb.run(tmp_path, 2, take=good_backup, now=clock)  # same second: refused, not overwritten
    first = names(tmp_path)
    assert first == ["backup-20261201T020000Z"]
    clock.next_day()

    def failing(directory: Path) -> dict[str, object]:
        directory.mkdir()
        (directory / DUMP).write_bytes(b"half")
        raise BackupError("pg_dump failed: connection refused")

    status = sb.run(tmp_path, 2, take=failing, now=clock)
    assert status["last_run_ok"] is False
    assert "connection refused" in str(status["error"])
    assert names(tmp_path) == first
    assert json.loads((tmp_path / sb.STATUS).read_text())["last_run_ok"] is False
    assert status["last_success_at"] == int(datetime(2026, 12, 1, 2, 0, tzinfo=UTC).timestamp())


def test_a_failure_never_prunes(tmp_path: Path) -> None:
    clock = Clock()
    for _ in range(2):
        sb.run(tmp_path, 2, take=good_backup, now=clock)
        clock.next_day()
    sb.run(tmp_path, 2, take=lambda d: (_ for _ in ()).throw(BackupError("down")), now=clock)
    assert len(names(tmp_path)) == 2


def test_a_damaged_dump_is_a_failure(tmp_path: Path) -> None:
    def damaged(directory: Path) -> dict[str, object]:
        manifest = good_backup(directory)
        (directory / DUMP).write_bytes(b"bit rot")
        return manifest

    status = sb.run(tmp_path, 2, take=damaged, now=Clock())
    assert status["last_run_ok"] is False
    assert "does not match" in str(status["error"])
    assert names(tmp_path) == []


def test_missing_objects_are_a_failure(tmp_path: Path) -> None:
    def short(directory: Path) -> dict[str, object]:
        manifest = good_backup(directory)
        (directory / OBJECTS / "g" / "a").unlink()
        return manifest

    assert sb.run(tmp_path, 2, take=short, now=Clock())["last_run_ok"] is False


def test_pruning_touches_nothing_it_did_not_make(tmp_path: Path) -> None:
    clock = Clock()
    for _ in range(3):
        sb.run(tmp_path, 2, take=good_backup, now=clock)
        clock.next_day()
    (tmp_path / "notes").mkdir()
    (tmp_path / "backup-incomplete").mkdir()  # wrong name pattern
    odd = tmp_path / "backup-20200101T000000Z"  # right name, no manifest: not a complete backup
    odd.mkdir()
    sb.prune(tmp_path, 1)
    assert (tmp_path / "notes").exists()
    assert (tmp_path / "backup-incomplete").exists()
    assert odd.exists()
    assert len(sb.complete_backups(tmp_path)) == 1


def test_a_second_run_at_the_same_time_is_refused(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    with (tmp_path / sb.LOCK).open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(sb.BusyError):
            sb.run(tmp_path, 2, take=good_backup, now=Clock())


def test_keep_below_the_minimum_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least"):
        sb.run(tmp_path, 1, take=good_backup)


class FakeLedger:
    """What the database ledger records, in memory."""

    def __init__(self, *, down: bool = False) -> None:
        self.down = down
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.id = UUID(int=7)

    def start(self, kind: str, name: str) -> UUID:
        if self.down:
            raise ConnectionRefusedError("the database is not reachable")
        self.calls.append(("start", {"kind": kind, "name": name}))
        return self.id

    def heartbeat(self, run_id: UUID) -> None:
        self.calls.append(("heartbeat", {}))

    def finish(self, run_id: UUID, **outcome: object) -> None:
        self.calls.append(("finish", outcome))


def test_the_outcome_of_a_good_run_is_recorded_with_its_size_and_that_it_was_verified(tmp_path: Path) -> None:
    ledger = FakeLedger()
    status = sb.run(tmp_path, 2, take=good_backup, now=Clock(), ledger=ledger)
    assert status["last_run_ok"] is True
    assert [name for name, _ in ledger.calls] == ["start", "finish"]
    assert ledger.calls[0][1] == {"kind": "backup", "name": "backup-20261201T020000Z"}
    finish = ledger.calls[1][1]
    assert finish == {
        "ok": True,
        "objects": 1,
        "object_bytes": 5,
        "dump_bytes": 4,
        "verified": True,
        "error": "",
    }


def test_a_failed_run_is_recorded_as_failed_and_not_verified(tmp_path: Path) -> None:
    ledger = FakeLedger()

    def failing(directory: Path) -> dict[str, object]:
        directory.mkdir()
        raise BackupError("pg_dump failed: connection refused")

    status = sb.run(tmp_path, 2, take=failing, now=Clock(), ledger=ledger)
    assert status["last_run_ok"] is False
    finish = ledger.calls[-1][1]
    assert finish["ok"] is False
    assert finish["verified"] is False
    assert "connection refused" in str(finish["error"])


def test_a_backup_that_does_not_match_its_manifest_is_recorded_as_failed(tmp_path: Path) -> None:
    ledger = FakeLedger()

    def damaged(directory: Path) -> dict[str, object]:
        manifest = good_backup(directory)
        (directory / DUMP).write_bytes(b"changed after the manifest was written")
        return manifest

    status = sb.run(tmp_path, 2, take=damaged, now=Clock(), ledger=ledger)
    assert status["last_run_ok"] is False
    assert ledger.calls[-1][1]["ok"] is False
    assert names(tmp_path) == []  # the bad backup is not kept


def test_the_heartbeat_is_kept_fresh_while_a_slow_backup_runs(tmp_path: Path) -> None:
    ledger = FakeLedger()

    def beats() -> int:
        return [name for name, _ in list(ledger.calls)].count("heartbeat")

    def slow(directory: Path) -> dict[str, object]:
        # The backup stays "running" until three beats have been recorded, so the test does not depend on how
        # fast the machine is; it fails only if the beats never come while the backup runs.
        deadline = time.monotonic() + 15
        while beats() < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        return good_backup(directory)

    sb.run(tmp_path, 2, take=slow, now=Clock(), ledger=ledger, heartbeat_seconds=0.1)
    assert beats() >= 3


def test_an_unreachable_database_does_not_stop_the_backup_and_the_status_says_so(tmp_path: Path) -> None:
    status = sb.run(tmp_path, 2, take=good_backup, now=Clock(), ledger=FakeLedger(down=True))
    assert status["last_run_ok"] is True
    assert "ConnectionRefusedError" in str(status["ledger_error"])
    assert names(tmp_path) == ["backup-20261201T020000Z"]


def test_a_backup_left_half_written_by_a_killed_run_is_removed_by_the_next_run(tmp_path: Path) -> None:
    clock = Clock()
    sb.run(tmp_path, 3, take=good_backup, now=clock)
    killed = tmp_path / "backup-20261201T030000Z"  # the earlier run died after writing the dump
    killed.mkdir()
    (killed / DUMP).write_bytes(b"half")
    clock.next_day()
    status = sb.run(tmp_path, 3, take=good_backup, now=clock)
    assert status["last_run_ok"] is True
    assert status["removed_interrupted"] == ["backup-20261201T030000Z"]
    assert not killed.exists()
    assert len(sb.complete_backups(tmp_path)) == 2  # the good one from before, and the new one


def test_a_good_backup_is_never_taken_for_an_interrupted_one(tmp_path: Path) -> None:
    sb.run(tmp_path, 3, take=good_backup, now=Clock())
    assert sb.remove_interrupted(tmp_path) == []
    assert len(sb.complete_backups(tmp_path)) == 1
