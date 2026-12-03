"""Create the storage keys of a trust group in the local stack.

    python scripts/trust_groups.py add GROUP

Writes one key for each role under `.secrets/groups/`. Existing keys are never changed.
Restart the object store afterwards so that it accepts them, then assign collections to the
group. Creating keys grants no collection anything.
"""

import secrets
import sys
from pathlib import Path

from local_secrets import DIRECTORY, ROLES, group_directories
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.storage import check_trust_group


class ProvisioningError(Exception):
    pass


def add(directory: Path, group: str) -> bool:
    """Write the group's keys. False if all of them already exist."""
    check_trust_group(group)
    group_directories(directory)
    targets = [directory / "groups" / role / group for role in ROLES]
    present = [target for target in targets if target.exists()]
    if len(present) == len(targets):
        return False
    if present:
        raise ProvisioningError(f"only some keys of {group} exist; remove them to issue a new set")
    for target in targets:
        target.touch(mode=0o600, exist_ok=False)
        target.write_text(secrets.token_urlsafe(32))
        target.chmod(0o644)  # read by the unprivileged user in a container
    return True


def main(argv: list[str], directory: Path = DIRECTORY) -> int:
    if len(argv) != 2 or argv[0] != "add":
        print(__doc__, file=sys.stderr)
        return 1
    try:
        created = add(directory, argv[1])
    except (InvalidInputError, ProvisioningError, OSError) as error:
        print(f"trust group: {error}", file=sys.stderr)
        return 1
    print(
        f"{argv[1]}: keys created; restart the object store" if created else f"{argv[1]}: nothing to create"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
