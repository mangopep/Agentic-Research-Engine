"""The real containers: startup, access control, database failure and recovery, shutdown.

Uses its own Compose project and ports and no volume. Run with `make test-stack`.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from local_secrets import create

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PORT = "18000"
ENVIRONMENT = os.environ | {
    "RAG_API_PUBLISHED_PORT": PORT,
    "RAG_POSTGRES_PUBLISHED_PORT": "15432",
}
COMPOSE = (
    "docker",
    "compose",
    "--project-name=rag-engine-test",
    "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml",
    "--profile=app",
)


@pytest.fixture(scope="module")
def secret_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("stack") / "secrets"
    create(directory)
    ENVIRONMENT["COMPOSE_SECRETS_DIR"] = str(directory)
    return directory


@pytest.fixture(scope="module")
def token(secret_dir: Path) -> str:
    return (secret_dir / "rag_api_token").read_text()


def compose(*arguments: str) -> str:
    done = subprocess.run(
        [*COMPOSE, *arguments], cwd=ROOT, env=ENVIRONMENT, capture_output=True, text=True, timeout=600
    )
    assert done.returncode == 0, f"compose {' '.join(arguments)} failed:\n{done.stderr}"
    return done.stdout


def get(path: str, token: str | None = None) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def wait_for(condition: Callable[[], bool], what: str, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if condition():
                return
        except (OSError, AssertionError):
            pass
        time.sleep(1)
    pytest.fail(f"timed out waiting for {what}\n{compose('logs', '--tail=40')}")


def state(service: str) -> dict[str, Any]:
    lines = compose("ps", "--all", "--format=json", service).splitlines()
    result: dict[str, Any] = json.loads(lines[0])
    return result


def ready() -> int:
    return get("/health/ready")[0]


@pytest.fixture(scope="module")
def stack(secret_dir: Path) -> Iterator[None]:
    try:
        compose("up", "--detach", "--build", "--wait", "--wait-timeout=180")
        yield
    finally:
        compose("down", "--timeout=40")


def test_clean_start_is_healthy_and_protected(stack: None, token: str) -> None:
    assert get("/health/live") == (200, {"status": "ok"})
    assert get("/health/ready") == (200, {"status": "ok", "checks": {"database": "ok"}})
    assert get("/version")[0] == 401
    assert get("/version", token)[0] == 200
    assert state("worker")["Health"] == "healthy"


def test_processes_run_without_root_and_cannot_write_the_image(stack: None) -> None:
    assert compose("exec", "-T", "api", "id", "-u").strip() == "10001"
    probe = "import pathlib\ntry: pathlib.Path('/opt/x').touch()\nexcept OSError: print('refused')"
    assert compose("exec", "-T", "api", "python", "-c", probe).strip() == "refused"


@pytest.mark.parametrize(("break_it", "mend_it"), [("stop", "start"), ("pause", "unpause")])
def test_database_outage_and_recovery(stack: None, break_it: str, mend_it: str) -> None:
    """`stop` refuses connections; `pause` accepts nothing and must be bounded by a timeout."""
    restarts_before = compose("ps", "--quiet", "api", "worker")
    compose(break_it, "postgres")
    try:
        wait_for(lambda: ready() == 503, "readiness to fail")
        assert get("/health/live")[0] == 200
        wait_for(lambda: state("worker")["Health"] == "unhealthy", "the worker to notice", 90)
    finally:
        compose(mend_it, "postgres")
    wait_for(lambda: ready() == 200, "readiness to recover")
    wait_for(lambda: state("worker")["Health"] == "healthy", "the worker to recover", 90)
    assert compose("ps", "--quiet", "api", "worker") == restarts_before  # recovered, not replaced


def test_logs_hold_no_secret(stack: None, secret_dir: Path) -> None:
    logs = compose("logs", "--no-color")
    assert "dependency unavailable" in logs
    for secret in secret_dir.iterdir():
        assert secret.read_text() not in logs


def test_processes_stop_cleanly_and_start_again(stack: None) -> None:
    compose("stop", "api", "worker")
    for service in ("api", "worker"):
        assert state(service)["ExitCode"] == 0, compose("logs", service)
        assert "shutdown complete" in compose("logs", service)
    compose("up", "--detach", "--wait", "--wait-timeout=120", "api", "worker")
    assert ready() == 200
