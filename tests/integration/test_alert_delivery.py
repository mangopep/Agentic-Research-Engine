"""Alerts reach a receiver: firing, one notification while it keeps firing, then resolved.

Real Prometheus and Alertmanager in their own Compose project. The receiver is this test process, so
nothing leaves the machine. Run with `make test-stack`.
"""

import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "rag-engine-alert-test"
PROMETHEUS_PORT, ALERTMANAGER_PORT = "29090", "29093"


class Sink(BaseHTTPRequestHandler):
    received: list[dict[str, Any]] = []  # noqa: RUF012  shared with the test on purpose

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        Sink.received.append(json.loads(body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_: object) -> None:  # keep test output quiet
        pass


@pytest.fixture(scope="module")
def sink() -> Iterator[HTTPServer]:
    Sink.received.clear()
    server = HTTPServer(("0.0.0.0", 0), Sink)  # noqa: S104  the container reaches it through the host
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def stack(sink: HTTPServer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    config = tmp_path_factory.mktemp("alerts") / "alertmanager.yaml"
    template = (ROOT / "tests/integration/alertmanager.delivery.yaml").read_text()
    config.write_text(template.replace("${SINK_PORT}", str(sink.server_port)))
    environment = os.environ | {
        "RAG_ALERTMANAGER_CONFIG": str(config),
        "RAG_PROMETHEUS_PUBLISHED_PORT": PROMETHEUS_PORT,
        "RAG_ALERTMANAGER_PUBLISHED_PORT": ALERTMANAGER_PORT,
        "COMPOSE_SECRETS_DIR": str(config.parent),  # not read: only Prometheus and Alertmanager start
    }
    compose = (
        "docker", "compose", f"--project-name={PROJECT}", "--file=compose.yaml",
        "--file=tests/integration/compose.alerts.yaml", "--profile=observability",
    )  # fmt: skip
    services = ("prometheus", "alertmanager")
    up = subprocess.run(
        [*compose, "up", "-d", "--wait", "--no-deps", *services],
        cwd=ROOT, env=environment, check=False, capture_output=True, text=True,
    )  # fmt: skip
    if up.returncode:
        subprocess.run([*compose, "logs", "--tail=20"], cwd=ROOT, env=environment, check=False)
        subprocess.run([*compose, "down", "--volumes"], cwd=ROOT, env=environment, check=False)
        pytest.fail(f"the stack did not start: {up.stderr[-1500:]}")
    try:
        yield
    finally:
        subprocess.run([*compose, "down", "--volumes"], cwd=ROOT, env=environment, check=False)


def wait_for(condition: object, seconds: float, what: str) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():  # type: ignore[operator]
            return
        time.sleep(1)
    raise AssertionError(f"timed out waiting for {what}; received {Sink.received}")


def statuses() -> list[str]:
    return [m["status"] for m in Sink.received if m["alerts"][0]["labels"]["alertname"] == "DeliveryTest"]


@pytest.mark.usefixtures("stack")
def test_an_alert_is_delivered_once_while_firing_and_again_when_resolved() -> None:
    wait_for(lambda: "firing" in statuses(), 120, "the firing notification")
    first = next(m for m in Sink.received if m["status"] == "firing")
    alert = first["alerts"][0]
    assert alert["labels"]["severity"] == "warning"
    assert alert["annotations"]["summary"] == "Test alert for the delivery path"
    wait_for(lambda: "resolved" in statuses(), 120, "the resolved notification")
    # While it fired for 25 seconds, evaluated every 2, the receiver was told once, not every time.
    assert statuses().count("firing") == 1
    assert statuses().count("resolved") == 1
    assert statuses().index("firing") < statuses().index("resolved")
