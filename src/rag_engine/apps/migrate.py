"""`python -m rag_engine.apps.migrate`: bring the database schema up to date, then exit."""

import asyncio
import logging
import sys

from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.apps.runtime import argument_parser, start

log = logging.getLogger("rag_engine.migrate")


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
    return 0


if __name__ == "__main__":
    sys.exit(main())
