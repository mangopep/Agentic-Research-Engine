"""Manage the storage keys of a trust group in the local stack.

    python scripts/trust_groups.py add GROUP --actor NAME
    python scripts/trust_groups.py rotate GROUP --actor NAME [--role rw|maint|ro]
    python scripts/trust_groups.py revoke GROUP --actor NAME

`add` writes one key for each role under `.secrets/groups/`; existing keys are never changed
and creating keys grants no collection anything. `rotate` replaces keys. `revoke` deletes them.
The object store reads keys when it starts, so restart it afterwards (`docker compose restart
objectstore`); until then the old keys still work. Applications read their key files on every
request, so they need no restart. Each change is recorded in the database first, with who made
it, and is refused if the database cannot be reached. The database is the local stack's, on
`--database-port` (default 5432, the published port).
"""

import argparse
import asyncio
import os
import secrets
import sys
from pathlib import Path

from local_secrets import DIRECTORY, ROLES, group_directories
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.core.storage import check_trust_group


class ProvisioningError(Exception):
    pass


def _targets(directory: Path, group: str, roles: tuple[str, ...] = ROLES) -> list[Path]:
    return [directory / "groups" / role / group for role in roles]


def _write_new(target: Path, content: str | None = None) -> None:
    """Create the file whole or not at all, readable by the unprivileged user in a container."""
    temporary = target.with_name(f".{target.name}.new")
    temporary.unlink(missing_ok=True)
    temporary.touch(mode=0o600, exist_ok=False)
    temporary.write_text(content or secrets.token_urlsafe(32))
    temporary.chmod(0o644)
    temporary.replace(target)


def add(directory: Path, group: str) -> bool:
    """Write the group's keys. False if all of them already exist."""
    check_trust_group(group)
    group_directories(directory)
    targets = _targets(directory, group)
    present = [target for target in targets if target.exists()]
    if len(present) == len(targets):
        return False
    if present:
        raise ProvisioningError(f"only some keys of {group} exist; remove them to issue a new set")
    for target in targets:
        _write_new(target)
    return True


def rotate(directory: Path, group: str, roles: tuple[str, ...] = ROLES) -> None:
    """Replace the keys, each file atomically. The group must exist."""
    check_trust_group(group)
    targets = _targets(directory, group, roles)
    if missing := [t for t in targets if not t.exists()]:
        raise ProvisioningError(f"{group} has no {missing[0].parent.name} key to rotate")
    for target in targets:
        _write_new(target)


def revoke(directory: Path, group: str) -> int:
    """Delete every key of the group. Returns how many existed. Objects are left alone."""
    check_trust_group(group)
    found = [target for target in _targets(directory, group) if target.exists()]
    for target in found:
        target.unlink()
    return len(found)


async def record(directory: Path, port: int, event: str, group: str, actor: str) -> None:
    password = (directory / "rag_database_password").read_text()
    database = Database(
        host="127.0.0.1", port=port, database="rag", user="rag", password=password, timeout=10
    )
    await database.open()
    try:
        await DocumentStore(database).record_group_event(event, group, actor)
    finally:
        await database.close()


def main(argv: list[str], directory: Path = DIRECTORY) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("command", choices=["add", "rotate", "revoke"])
    parser.add_argument("group")
    parser.add_argument("--actor", required=True, help="who is making the change (recorded)")
    parser.add_argument("--role", choices=ROLES)
    parser.add_argument(
        "--database-port", type=int, default=int(os.environ.get("RAG_POSTGRES_PUBLISHED_PORT", 5432))
    )
    arguments = parser.parse_args(argv)
    try:
        check_trust_group(arguments.group)
        # Recorded first: no change is made without its record.
        asyncio.run(
            record(directory, arguments.database_port, arguments.command, arguments.group, arguments.actor)
        )
        match arguments.command:
            case "add":
                message = "keys created" if add(directory, arguments.group) else "nothing to create"
            case "rotate":
                rotate(directory, arguments.group, (arguments.role,) if arguments.role else ROLES)
                message = "keys replaced"
            case _:
                message = f"{revoke(directory, arguments.group)} keys deleted"
    except (EngineError, ProvisioningError, OSError) as error:
        print(f"trust group: {getattr(error, 'detail', error)}", file=sys.stderr)
        return 1
    print(f"{arguments.group}: {message}; restart the object store so that it takes effect")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
