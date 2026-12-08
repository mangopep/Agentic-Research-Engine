"""`python -m rag_engine.apps.groups assign|reassign|show COLLECTION [GROUP] --actor NAME`

The operator's commands for the trust group of a collection. A collection has no access to
storage until it is assigned a group whose keys exist and work. Reassigning moves its objects
to the other group, then removes the old copy. Every change is recorded with who made it.

Exit status: 0 done, 1 failed or refused, 3 the collection is in use: try again later.
"""

import argparse
import asyncio
import logging
import sys
from uuid import UUID

from rag_engine.adapters.postgres import DocumentStore
from rag_engine.apps import runtime
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.errors import ConflictError, EngineError, StorageNotConfiguredError
from rag_engine.engine.services.vault import DocumentVault

log = logging.getLogger("rag_engine.groups")


async def run(settings: Settings, arguments: argparse.Namespace) -> int:
    database = runtime.database_from(settings)
    documents = DocumentStore(database)
    stores = GroupStores.from_settings(settings, documents)
    if stores is None:
        log.error("object storage is not configured")
        return 1
    await database.open()
    try:
        vault = DocumentVault(stores, documents)
        collection: UUID = arguments.collection
        if arguments.command == "assign":
            await vault.assign(collection, arguments.group)  # the keys must exist and work
            await documents.assign_trust_group(collection, arguments.group, arguments.actor)
        elif arguments.command == "reassign":
            await vault.assign(collection, arguments.group)
            await vault.reassign(collection, arguments.group, arguments.actor)
        else:
            try:
                print(await documents.trust_group(collection))
            except StorageNotConfiguredError:
                print("(none)")
            return 0
        log.info("done", extra={"collection_id": str(collection), "trust_group": arguments.group})
    except ConflictError as error:
        log.error("refused", extra={"reason": error.detail})
        return 3
    except EngineError as error:
        log.error("failed", extra={"reason": error.detail})
        return 1
    finally:
        await database.close()
        await stores.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = runtime.argument_parser(__doc__ or "")
    parser.add_argument("command", choices=["assign", "reassign", "show"])
    parser.add_argument("collection", type=UUID)
    parser.add_argument("group", nargs="?")
    parser.add_argument("--actor", help="who is making the change (recorded)")
    arguments = parser.parse_args(argv)
    if arguments.command != "show" and not (arguments.group and arguments.actor):
        parser.error("assign and reassign need a group and --actor")
    settings = runtime.start(arguments)
    try:
        return asyncio.run(run(settings, arguments))
    except Exception:
        log.exception("command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
