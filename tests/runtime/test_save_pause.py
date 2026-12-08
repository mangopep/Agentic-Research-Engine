"""A save pauses, for a bounded time, while a reconciliation has asked for its collection."""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from rag_engine.adapters.postgres.documents import DocumentStore
from rag_engine.engine.core.errors import DependencyUnavailableError


class Connection:
    def __init__(self, free: list[bool]) -> None:
        self.free = free
        self.probes = 0

    async def fetchval(self, *_: Any) -> bool:
        self.probes += 1
        return self.free[min(self.probes - 1, len(self.free) - 1)]


class Database:
    def __init__(self, connection: Connection, fail: bool = False) -> None:
        self.connection, self.fail = connection, fail

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Connection]:
        if self.fail:
            raise DependencyUnavailableError("database is unavailable")
        yield self.connection


def wait(free: list[bool], pause: float = 0.3, fail: bool = False) -> tuple[float, Connection]:
    connection = Connection(free)
    store = DocumentStore(Database(connection, fail), max_pause_seconds=pause)  # type: ignore[arg-type]
    started = time.monotonic()
    asyncio.run(store._wait_for_priority(uuid4()))
    return time.monotonic() - started, connection


def test_a_collection_nobody_asked_for_costs_one_quick_probe() -> None:
    seconds, connection = wait([True])
    assert connection.probes == 1
    assert seconds < 0.1


def test_a_save_waits_until_the_request_ends() -> None:
    seconds, connection = wait([False, False, True])
    assert connection.probes == 3
    assert 0.03 < seconds < 0.25


def test_a_request_that_never_ends_cannot_stop_saves_for_longer_than_the_pause() -> None:
    seconds, connection = wait([False], pause=0.2)
    assert connection.probes > 3
    assert 0.2 <= seconds < 0.5  # it gave up and went ahead


def test_a_database_that_cannot_be_asked_does_not_add_a_second_failure() -> None:
    seconds, connection = wait([False], fail=True)
    assert connection.probes == 0
    assert seconds < 0.1
