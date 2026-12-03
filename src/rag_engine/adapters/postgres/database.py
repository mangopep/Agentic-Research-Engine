"""PostgreSQL connectivity.

The pool opens connections on demand, so a process starts while the database is down and
recovers when it returns, without a restart.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg

from rag_engine.engine.core.errors import DependencyUnavailableError


class Database:
    name = "database"

    def __init__(
        self, *, host: str, port: int, database: str, user: str, password: str | None, timeout: float
    ) -> None:
        self._options = {"host": host, "port": port, "database": database, "user": user, "password": password}
        self._timeout = timeout
        self._pool: asyncpg.Pool | None = None

    async def open(self) -> None:
        """Create the pool without connecting."""
        self._pool = await asyncpg.create_pool(
            min_size=0,
            max_size=5,
            timeout=self._timeout,
            command_timeout=self._timeout,
            init=_configure,
            **self._options,
        )

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        """One connection in one READ COMMITTED transaction, rolled back if the block raises.

        Waiting for a pooled connection is bounded, so exhaustion fails instead of queueing forever.
        """
        if self._pool is None:
            raise DependencyUnavailableError("database is not open")
        try:
            async with self._pool.acquire(timeout=self._timeout) as connection, connection.transaction():
                yield connection
        except (
            OSError,
            TimeoutError,
            asyncpg.PostgresConnectionError,
            asyncpg.InterfaceError,
            asyncpg.DeadlockDetectedError,
            asyncpg.SerializationError,
            asyncpg.InsufficientResourcesError,  # too many connections, disk full
            asyncpg.OperatorInterventionError,  # shutting down, query cancelled
            asyncpg.LockNotAvailableError,
        ) as error:
            raise DependencyUnavailableError("database is unavailable") from error

    async def check(self) -> None:
        """Run a trivial query, or raise DependencyUnavailableError."""
        if self._pool is None:
            raise DependencyUnavailableError("database is not open")
        try:
            async with asyncio.timeout(self._timeout), self._pool.acquire() as connection:
                await connection.fetchval("SELECT 1")
        except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as error:
            raise DependencyUnavailableError("database is unavailable") from error

    async def close(self) -> None:
        """Close gracefully, and abandon connections that do not answer in time."""
        pool, self._pool = self._pool, None
        if pool is None:
            return
        try:
            async with asyncio.timeout(self._timeout):
                await pool.close()
        except TimeoutError:
            pool.terminate()


async def _configure(connection: Any) -> None:
    await connection.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
