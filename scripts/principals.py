"""Add, list or remove named API clients, each with a role and the collections it may use.

    uv run python scripts/principals.py add alice viewer --collections papers --file .secrets/principals.json
    uv run python scripts/principals.py list --file .secrets/principals.json
    uv run python scripts/principals.py remove alice --file .secrets/principals.json

`add` makes a random token, shows it once, and stores only its SHA-256. Point the API at the file with
`RAG_PRINCIPALS_PATH=.secrets/principals.json docker compose ... up -d api` (or `RAG_PRINCIPALS_FILE` outside
Compose) and restart it. Roles: viewer (search, ask, compare), editor (also add documents), admin (also read
feedback). Without `--collections` a client may use every collection.
"""

import argparse
import json
import secrets
import sys
from pathlib import Path

from rag_engine.apps.principals import token_digest


def load(path: Path) -> list[dict[str, object]]:
    return list(json.loads(path.read_text())) if path.exists() else []


def save(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text(json.dumps(entries, indent=2) + "\n")
    path.chmod(0o600)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["add", "list", "remove"])
    parser.add_argument("name", nargs="?")
    parser.add_argument("role", nargs="?", choices=["viewer", "editor", "admin"])
    parser.add_argument("--collections", default="*", help="comma-separated collection names, or * for all")
    parser.add_argument("--file", type=Path, default=Path(".secrets/principals.json"))
    a = parser.parse_args(argv)
    entries = load(a.file)
    if a.command == "list":
        for e in entries:
            print(f"{e['name']:<20} {e['role']:<8} {e['collections']}")
        return 0
    if not a.name:
        parser.error("a name is needed")
    entries = [e for e in entries if e["name"] != a.name]
    if a.command == "remove":
        save(a.file, entries)
        return 0
    if not a.role:
        parser.error("add needs a role")
    token = secrets.token_urlsafe(32)
    collections: object = (
        "*" if a.collections == "*" else [c.strip() for c in a.collections.split(",") if c.strip()]
    )
    entries.append(
        {"name": a.name, "token_sha256": token_digest(token), "role": a.role, "collections": collections}
    )
    save(a.file, entries)
    print(f"{a.name} ({a.role}) token, shown once: {token}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
