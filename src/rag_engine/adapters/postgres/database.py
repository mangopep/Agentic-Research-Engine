"""PostgreSQL connectivity.

The pool opens connections on demand, so a process starts while the database is down and
recovers when it returns, without a restart.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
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
        # Long-held locks have their own connections, so they never starve the work done under them.
        self._lock_pool: asyncpg.Pool | None = None
        # Maintenance (reconciliation, reassignment, rights) has its own connections, so it never
        # waits behind saves for one, however many saves are running.
        self._maintenance_pool: asyncpg.Pool | None = None

    async def open(self) -> None:
        """Create the pool without connecting."""
        self._pool = await self._create_pool()
        self._lock_pool = await self._create_pool()
        self._maintenance_pool = await self._create_pool()

    async def _create_pool(self) -> asyncpg.Pool:
        return await asyncpg.create_pool(
            min_size=0,
            max_size=5,
            timeout=self._timeout,
            command_timeout=self._timeout,
            init=_configure,
            **self._options,
        )

    def transaction(self) -> AbstractAsyncContextManager[Any]:
        """One connection in one READ COMMITTED transaction, rolled back if the block raises.

        Waiting for a pooled connection is bounded, so exhaustion fails instead of queueing forever.
        """
        return self._transaction(self._pool)

    @asynccontextmanager
    async def lock_transaction(self, *, maintenance: bool = False) -> AsyncIterator[Any]:
        """A transaction for holding a lock while `transaction` is used for the work.

        Errors raised by the work under the lock pass through unchanged: only the failure of
        this connection is reported as a database failure.
        """
        failure: BaseException | None = None
        try:
            async with self._transaction(
                self._maintenance_pool if maintenance else self._lock_pool
            ) as connection:
                # The connection is idle while the work runs; a server limit must not end it.
                await connection.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
                try:
                    yield connection
                except BaseException as error:
                    failure = error
                    raise
        except DependencyUnavailableError:
            if failure is not None:
                raise failure from None
            raise

    @asynccontextmanager
    async def _transaction(self, pool: asyncpg.Pool | None) -> AsyncIterator[Any]:
        if pool is None:
            raise DependencyUnavailableError("database is not open")
        try:
            async with pool.acquire(timeout=self._timeout) as connection, connection.transaction():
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
        pools = [pool for pool in (self._pool, self._lock_pool, self._maintenance_pool) if pool is not None]
        self._pool = self._lock_pool = self._maintenance_pool = None
        for pool in pools:
            try:
                async with asyncio.timeout(self._timeout):
                    await pool.close()
            except TimeoutError:
                pool.terminate()


async def _configure(connection: Any) -> None:
    await connection.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
