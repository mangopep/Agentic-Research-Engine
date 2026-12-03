"""Create the secret files the local Compose stack mounts. Existing files are never changed.

The directory is private to its owner. The files inside are world-readable so that the
unprivileged user in a container can read them through the mount.
"""

import json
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
# The object store's own credential file, built from the two keys above.
IDENTITIES = "objectstore_identities"
BUCKET = "rag-documents"


def create(directory: Path) -> list[str]:
    """Write each missing secret and return the names created."""
    directory.mkdir(mode=0o700, exist_ok=True)
    created = []
    for name in NAMES:
        if _write_once(directory / name, secrets.token_urlsafe(32)):
            created.append(name)
    if _write_once(directory / IDENTITIES, _identities(directory)):
        created.append(IDENTITIES)
    return created


def _write_once(target: Path, content: str) -> bool:
    if target.exists():
        return False
    target.touch(mode=0o600, exist_ok=False)
    target.write_text(content)
    target.chmod(0o644)
    return True


def _identities(directory: Path) -> str:
    def identity(name: str, secret_file: str, actions: list[str]) -> dict[str, object]:
        secret = (directory / secret_file).read_text()
        return {"name": name, "credentials": [{"accessKey": name, "secretKey": secret}], "actions": actions}

    engine = [f"{action}:{BUCKET}" for action in ("Read", "Write", "List")]
    return json.dumps(
        {
            "identities": [
                identity("rag-engine", "rag_s3_secret_key", engine),
                identity("rag-admin", "rag_s3_admin_secret_key", ["Admin"]),
            ]
        }
    )


def main(argv: list[str]) -> int:
    directory = Path(argv[0]) if argv else DIRECTORY
    created = create(directory)
    print(f"{directory}: created {', '.join(created)}" if created else f"{directory}: nothing to create")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
