"""Create the secret files the local Compose stack mounts. Existing files are never changed.

The directory is private to its owner. The files inside are world-readable so that the
unprivileged user in a container can read them through the mount.
"""

import secrets
import sys
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parent.parent / ".secrets"
NAMES = (
    "rag_database_password",
    "rag_api_token",
    "grafana_admin_password",
    "rag_s3_secret_key",
    "rag_s3_admin_secret_key",
    "objectstore_signing_key",
)


def create(directory: Path) -> list[str]:
    """Write each missing secret and return the names created."""
    directory.mkdir(mode=0o700, exist_ok=True)
    created = []
    for name in NAMES:
        target = directory / name
        if target.exists():
            continue
        target.touch(mode=0o600, exist_ok=False)
        target.write_text(secrets.token_urlsafe(32))
        target.chmod(0o644)
        created.append(name)
    return created


def main(argv: list[str]) -> int:
    directory = Path(argv[0]) if argv else DIRECTORY
    created = create(directory)
    print(f"{directory}: created {', '.join(created)}" if created else f"{directory}: nothing to create")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
