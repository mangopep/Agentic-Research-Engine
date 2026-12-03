"""Apply schema migrations. Run as its own step; the application never changes the schema."""

from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

# Any fixed number: it only has to be the same for every process that migrates this database.
_LOCK = 7_244_001


def _config(connection: Any) -> Config:
    config = Config()
    config.set_main_option("script_location", "rag_engine.adapters.postgres:migrations")
    config.attributes["connection"] = connection
    return config


async def migrate(
    *, host: str, port: int, database: str, user: str, password: str | None, revision: str = "head"
) -> None:
    """Move the schema to `revision` in one transaction. `base` removes it.

    Concurrent runs take turns on an advisory lock, and a failure leaves the schema as it was.
    """
    url = URL.create(
        "postgresql+asyncpg", username=user, password=password, host=host, port=port, database=database
    )
    engine = create_async_engine(url, poolclass=NullPool)

    def apply(connection: Any) -> None:
        action = command.downgrade if revision == "base" else command.upgrade
        action(_config(connection), revision)

    try:
        async with engine.begin() as connection:
            await connection.execute(text("SET LOCAL lock_timeout = '30s'"))
            await connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK})
            await connection.run_sync(apply)
    finally:
        await engine.dispose()
