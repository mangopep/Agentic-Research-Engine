"""Start the image tagged rag-engine:local, ask it who it is, and stop it.

Proves startup, health, readiness, the version and commit it reports, and a clean shutdown.
Uses its own Compose project and ports and keeps the database in memory. Needs Docker.
"""

import json
import os
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path
from typing import Any

from local_secrets import create

ROOT = Path(__file__).resolve().parent.parent
PORT = "28000"
COMPOSE = (
    "docker",
    "compose",
    "--project-name=rag-engine-smoke",
    "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml",
    "--profile=app",
)


class SmokeError(Exception):
    pass


def get(path: str, token: str | None = None) -> Any:
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310  fixed local URL
        return json.load(response)


def expect(actual: object, wanted: object, what: str) -> None:
    if actual != wanted:
        raise SmokeError(f"{what}: expected {wanted}, got {actual}")


def smoke(version: str, commit: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        secrets = Path(directory) / "secrets"
        create(secrets)
        environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(secrets),
            "RAG_API_PUBLISHED_PORT": PORT,
            "RAG_POSTGRES_PUBLISHED_PORT": "35432",
        }

        def compose(*arguments: str) -> str:
            return subprocess.run(
                [*COMPOSE, *arguments],
                cwd=ROOT,
                env=environment,
                check=True,
                capture_output=True,
                text=True,
                timeout=600,
            ).stdout

        try:
            compose("build", "postgres", "objectstore")
            # Not the pipeline: it needs a model server, which CI lacks (it waits for one; tested separately).
            compose("up", "--detach", "--no-build", "--wait", "--wait-timeout=180", "api", "worker")
            expect(get("/health/live"), {"status": "ok"}, "liveness")
            expect(get("/health/ready")["status"], "ok", "readiness")
            token = (secrets / "rag_api_token").read_text()
            expect(get("/version", token), {"version": version, "commit": commit}, "version")
            compose("stop", "api", "worker")
            for service in ("api", "worker"):
                state = json.loads(compose("ps", "--all", "--format=json", service).splitlines()[0])
                expect(state["ExitCode"], 0, f"{service} exit code")
        except (SmokeError, OSError, subprocess.CalledProcessError):
            print(compose("logs", "--no-color", "--tail=60"), file=sys.stderr)
            raise
        finally:
            # Also removes the anonymous volume of the object store, which only this run used.
            compose("rm", "--stop", "--force", "--volumes", "objectstore")
            compose("down", "--timeout=40")


def main(argv: list[str]) -> int:
    commit = argv[0] if argv else "unknown"
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    try:
        smoke(version, commit)
    except (SmokeError, OSError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", "") or ""
        print(f"smoke: {error}\n{detail}", file=sys.stderr)
        return 1
    print(f"smoke: version {version} at {commit} started, answered and stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
