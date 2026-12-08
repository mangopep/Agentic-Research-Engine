"""A database failure while taking a collection lock is a retryable dependency failure.

Regression: a command timeout raised by the lock statement escaped as a bare TimeoutError and
ended a soak run, because lock_transaction passes the work's own errors through untouched.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import asyncpg
import pytest

from rag_engine.adapters.postgres.documents import DocumentStore
from rag_engine.engine.core.errors import ConflictError, DependencyUnavailableError


class Connection:
    def __init__(self, failure: BaseException | None, free: bool = True) -> None:
        self.failure, self.free = failure, free

    async def execute(self, *_: Any) -> None:
        if self.failure:
            raise self.failure

    async def fetchval(self, *_: Any) -> bool:
        if self.failure:
            raise self.failure
        return self.free


class Database:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Connection]:
        yield Connection(None)  # the check for a reconciliation's request: nobody asked

    @asynccontextmanager
    async def lock_transaction(self, *, maintenance: bool = False) -> AsyncIterator[Connection]:
        yield self._connection


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        OSError("reset"),
        asyncpg.PostgresConnectionError("gone"),
        asyncpg.InterfaceError("closed"),
    ],
)
@pytest.mark.parametrize("exclusive", [False, True])
def test_a_failure_taking_the_lock_is_retryable(failure: BaseException, exclusive: bool) -> None:
    store = DocumentStore(Database(Connection(failure)))  # type: ignore[arg-type]

    async def take() -> None:
        async with store.collection_lock(uuid4(), exclusive=exclusive):
            pytest.fail("the lock was never taken")

    with pytest.raises(DependencyUnavailableError) as error:
        asyncio.run(take())
    assert error.value.retryable


def test_a_busy_collection_is_still_a_conflict_not_an_outage() -> None:
    store = DocumentStore(Database(Connection(None, free=False)))  # type: ignore[arg-type]

    async def take() -> None:
        async with store.collection_lock(uuid4(), exclusive=True):
            pytest.fail("the lock was not free")

    with pytest.raises(ConflictError):
        asyncio.run(take())
