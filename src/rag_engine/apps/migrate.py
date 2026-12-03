"""`python -m rag_engine.apps.migrate`: prepare the database schema and storage bucket, then exit."""

import asyncio
import logging
import sys

from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.apps.runtime import argument_parser, start
from rag_engine.apps.storage import store_from
from rag_engine.engine.core.errors import DependencyUnavailableError

log = logging.getLogger("rag_engine.migrate")


async def prepare_bucket(store: S3ObjectStore, attempts: int = 30, delay: float = 2) -> None:
    """Create the bucket, waiting for a store whose port is open before it can serve."""
    for attempt in range(1, attempts + 1):
        try:
            await store.create_bucket()
            return
        except DependencyUnavailableError:
            if attempt == attempts:
                raise
            await asyncio.sleep(delay)


def main(argv: list[str] | None = None) -> int:
    settings = start(argument_parser(__doc__ or "").parse_args(argv))
    password = settings.database_password
    try:
        asyncio.run(
            migrate(
                host=settings.database_host,
                port=settings.database_port,
                database=settings.database_name,
                user=settings.database_user,
                password=password.get_secret_value() if password else None,
            )
        )
    except Exception:
        log.exception("migration failed; the schema is unchanged")
        return 1
    log.info("schema is up to date")
    try:
        if store := store_from(settings, admin=True):
            asyncio.run(prepare_bucket(store))
            log.info("storage bucket is ready")
    except Exception:
        log.exception("could not prepare object storage")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
