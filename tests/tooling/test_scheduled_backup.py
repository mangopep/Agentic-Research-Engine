"""Scheduled backups: retention, failure handling, concurrency and the metrics they publish."""

import fcntl
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
    assert "rag_backup_last_run_success 1" in (tmp_path / sb.METRICS).read_text()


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
    text = (tmp_path / sb.METRICS).read_text()
    assert "rag_backup_last_run_success 0" in text
    assert f"rag_backup_last_success_timestamp_seconds {status['last_success_at']}" in text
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


def test_an_unreachable_pushgateway_does_not_fail_the_backup(tmp_path: Path) -> None:
    status = sb.run(tmp_path, 2, take=good_backup, now=Clock(), pushgateway="http://127.0.0.1:9")
    assert status["last_run_ok"] is True
    assert "push_error" in status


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
