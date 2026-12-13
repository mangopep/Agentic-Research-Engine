"""`python -m rag_engine.apps.quota set COLLECTION BYTES|none --actor NAME` and `show COLLECTION`

The operator's commands for a collection's byte quota. A collection with a quota refuses new
content once the bytes it stores reach the limit, and refuses content that would not fit. Removing
the quota (`none`) lifts the limit. Lowering a quota below current use removes nothing. Every change
is recorded with who made it.

BYTES accepts a plain number or a number with KiB, MiB, GiB or TiB.

Exit status: 0 done, 1 failed or refused.
"""

import argparse
import asyncio
import logging
import re
import sys
from uuid import UUID

from rag_engine.adapters.postgres import DocumentStore
from rag_engine.apps import runtime
from rag_engine.apps.config import Settings
from rag_engine.engine.core.errors import EngineError, InvalidInputError

log = logging.getLogger("rag_engine.quota")
_UNITS = {"": 1, "KIB": 1024, "MIB": 1024**2, "GIB": 1024**3, "TIB": 1024**4}


def parse_bytes(text: str) -> int | None:
    """`none` is no limit. A number is bytes. KiB, MiB, GiB and TiB are powers of 1024."""
    word = text.strip().replace(" ", "")
    if word.lower() == "none":
        return None
    match = re.fullmatch(r"(\d+)(KiB|MiB|GiB|TiB)?", word, re.IGNORECASE)
    if match is None:
        raise InvalidInputError(
            "a quota is a whole number of bytes, optionally with KiB, MiB, GiB or TiB, or 'none'"
        )
    size = int(match.group(1)) * _UNITS[(match.group(2) or "").upper()]
    if size < 1:
        raise InvalidInputError("a quota is at least one byte; use 'none' for no limit")
    return size


async def run(settings: Settings, arguments: argparse.Namespace) -> int:
    database = runtime.database_from(settings)
    documents = DocumentStore(database)
    await database.open()
    try:
        collection: UUID = arguments.collection
        if arguments.command == "set":
            limit = parse_bytes(arguments.limit)
            await documents.set_quota(collection, limit, arguments.actor)
            log.info("quota set", extra={"collection_id": str(collection), "max_bytes": limit})
        usage = await documents.storage_usage(collection)
        print(
            f"used {usage.used_bytes} bytes; quota {'none' if usage.max_bytes is None else usage.max_bytes}"
        )
    except EngineError as error:
        log.error("failed", extra={"reason": error.detail})
        return 1
    finally:
        await database.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = runtime.argument_parser(__doc__ or "")
    parser.add_argument("command", choices=["set", "show"])
    parser.add_argument("collection", type=UUID)
    parser.add_argument("limit", nargs="?")
    parser.add_argument("--actor", help="who is making the change (recorded)")
    arguments = parser.parse_args(argv)
    if arguments.command == "set" and not (arguments.limit and arguments.actor):
        parser.error("set needs a limit and --actor")
    settings = runtime.start(arguments)
    try:
        return asyncio.run(run(settings, arguments))
    except Exception:
        log.exception("command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
