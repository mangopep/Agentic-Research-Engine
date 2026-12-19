"""The real containers: startup, access control, database failure and recovery, shutdown.

Uses its own Compose project and ports and no volume. Run with `make test-stack`.
"""

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import trust_groups
from local_secrets import create

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PORT = "18000"
ENVIRONMENT = os.environ | {
    "RAG_API_PUBLISHED_PORT": PORT,
    "RAG_POSTGRES_PUBLISHED_PORT": "15432",
    "RAG_JAEGER_PUBLISHED_PORT": "26686",
    "RAG_PROMETHEUS_PUBLISHED_PORT": "19090",
    "RAG_GRAFANA_PUBLISHED_PORT": "13000",
    "RAG_OTLP_ENDPOINT": "",
    "RAG_TRACES_EXPORTER": "nop",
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
    trust_groups.add(directory, "obs")  # the group the storage tests use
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
        # Only the anonymous volumes of these containers: stored test objects.
        compose("rm", "--stop", "--force", "--volumes", "objectstore")
        compose("down", "--timeout=40")


def test_clean_start_is_healthy_and_protected(stack: None, token: str) -> None:
    assert get("/health/live") == (200, {"status": "ok"})
    assert get("/health/ready") == (200, {"status": "ok", "checks": {"database": "ok"}})
    assert get("/version")[0] == 401
    assert get("/version", token)[0] == 200
    assert state("worker")["Health"] == "healthy"


@pytest.mark.model
def test_the_pipeline_is_healthy_when_a_model_server_is_reachable(stack: None) -> None:
    """The pipeline needs a real embedding model at start, so it is not in the stack CI starts: run with
    `make test-models` on a machine with ollama and nomic-embed-text."""
    compose("--profile=models", "up", "--detach", "--wait", "--wait-timeout=180", "pipeline")
    assert state("pipeline")["Health"] == "healthy"


def test_no_program_in_the_image_can_change_user(stack: None) -> None:
    search = "find / -xdev -type f -perm /6000 2>/dev/null; true"  # some folders are closed to us
    assert compose("exec", "-T", "api", "sh", "-c", search) == ""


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
    for secret in sorted(p for p in secret_dir.rglob("*") if p.is_file()):
        assert secret.read_text() not in logs


def test_processes_stop_cleanly_and_start_again(stack: None) -> None:
    compose("stop", "api", "worker")
    for service in ("api", "worker"):
        assert state(service)["ExitCode"] == 0, compose("logs", service)
        assert "shutdown complete" in compose("logs", service)
    compose("up", "--detach", "--wait", "--wait-timeout=120", "api", "worker")
    assert ready() == 200


def fetch(port: int, path: str, password: str | None = None) -> Any:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    if password:
        encoded = base64.b64encode(f"admin:{password}".encode()).decode()
        request.add_header("Authorization", f"Basic {encoded}")
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310  fixed local URL
        return json.load(response)


def query(expression: str) -> list[dict[str, Any]]:
    answer = fetch(19090, "/api/v1/query?" + urllib.parse.urlencode({"query": expression}))
    result: list[dict[str, Any]] = answer["data"]["result"]
    return result


def alert_states(name: str) -> set[str]:
    return {
        alert["state"]
        for alert in fetch(19090, "/api/v1/alerts")["data"]["alerts"]
        if alert["labels"]["alertname"] == name
    }


@pytest.fixture(scope="module")
def observed(stack: None) -> Iterator[None]:
    ENVIRONMENT["RAG_OTLP_ENDPOINT"] = "http://otel-collector:4318"
    ENVIRONMENT["RAG_TRACES_EXPORTER"] = "otlp_grpc"
    everything = ("--profile=observability", "--profile=traces")
    try:
        compose(*everything, "up", "--detach", "--wait", "--wait-timeout=180")
        yield
    finally:
        ENVIRONMENT["RAG_OTLP_ENDPOINT"] = ""
        ENVIRONMENT["RAG_TRACES_EXPORTER"] = "nop"
        compose("rm", "--stop", "--force", "--volumes", "objectstore")
        compose(*everything, "down", "--timeout=40")


def test_metrics_traces_dashboard_and_rules_arrive(observed: None, token: str, secret_dir: Path) -> None:
    compose(
        "--profile=observability",
        "exec",
        "-T",
        "prometheus",
        "promtool",
        "check",
        "rules",
        "/etc/prometheus/alerts.yaml",
    )
    assert get("/version", token)[0] == 200
    wait_for(lambda: bool(query('rag_dependency_up{job="rag-api"} == 1')), "API metrics", 90)
    wait_for(lambda: bool(query('rag_dependency_up{job="rag-worker"} == 1')), "worker metrics")
    wait_for(
        lambda: bool(query('rag_http_server_duration_seconds_count{http_route="/version"}')),
        "request metrics",
    )
    wait_for(
        lambda: (
            "GET /version"
            in [item["name"] for item in fetch(26686, "/api/v3/operations?service=rag-api")["operations"]]
        ),
        "a trace",
    )
    password = (secret_dir / "grafana_admin_password").read_text()
    wait_for(
        lambda: fetch(13000, "/api/dashboards/uid/rag-overview", password)["dashboard"]["panels"] != [],
        "the dashboard",
    )


def test_the_trace_store_is_reachable_only_by_the_collector(observed: None) -> None:
    probe = "import socket\ntry: socket.getaddrinfo('jaeger', 4317)\nexcept OSError: print('unreachable')"
    assert compose("exec", "-T", "api", "python", "-c", probe).strip() == "unreachable"


def test_the_trace_store_is_off_unless_asked_for(stack: None) -> None:
    services = compose("--profile=observability", "config", "--services").split()
    assert "otel-collector" in services
    assert "jaeger" not in services


def test_losing_the_collector_costs_only_telemetry(observed: None, token: str) -> None:
    compose("--profile=observability", "stop", "otel-collector")
    try:
        for _ in range(5):
            assert get("/version", token)[0] == 200
        assert ready() == 200
    finally:
        compose("--profile=observability", "start", "otel-collector")
    wait_for(lambda: bool(query('rag_dependency_up{job="rag-api"} == 1')), "metrics to resume", 90)


# Runs in the worker image: storage work that no application process does yet, observed the
# same way, including a cancelled operation.
STORAGE_ACTIVITY = """
import asyncio, uuid
from rag_engine.apps import runtime, telemetry
from rag_engine.apps.config import load_settings
from rag_engine.apps.storage import GroupStores, ObservedStore
from rag_engine.engine.core.storage import StoreRole
from pathlib import Path

async def main():
    settings = load_settings(secrets_dir=Path("/run/secrets"))
    instruments = telemetry.configure(settings.otlp_endpoint, "rag-activity")
    stores = GroupStores(settings, None, wrap=lambda s: ObservedStore(s, instruments))
    store = await stores.for_group("obs", StoreRole.READ_WRITE)

    async def content():
        yield b"observed" * 1000

    async def stalls():
        yield b"never finished"
        await asyncio.sleep(60)

    stored = await store.put(uuid.uuid4(), content())
    async for _ in store.get(stored.ref):
        pass
    try:
        async with asyncio.timeout(0.5):
            await store.put(uuid.uuid4(), stalls())
    except TimeoutError:
        pass
    await store.delete(stored.ref)
    await stores.close()
    await instruments.close()

asyncio.run(main())
"""

MISSING_RECORD = """
WITH c AS (INSERT INTO collections (name, trust_group) VALUES ('observability', 'obs') RETURNING id),
d AS (INSERT INTO documents (collection_id, source, external_id)
      SELECT id, 'test', 'gone' FROM c RETURNING id, collection_id)
INSERT INTO document_versions (document_id, content_hash, parser_version, chunker_version, object_key)
SELECT id, repeat('a', 64), 'p', 'c', collection_id || '/' || repeat('a', 64) FROM d
"""


def has_data(expression: str) -> bool:
    return bool(query(expression))


def run_to_exit(expect: tuple[int, ...], *arguments: str) -> str:
    done = subprocess.run(
        [*COMPOSE, "run", "--rm", "--no-deps", *arguments],
        cwd=ROOT,
        env=ENVIRONMENT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert done.returncode in expect, done.stdout + done.stderr
    return done.stdout + done.stderr


def reconcile(*expect: int) -> str:
    return run_to_exit(expect, "reconcile")


def sql(statement: str) -> str:
    return compose("exec", "-T", "postgres", "psql", "-U", "rag", "-d", "rag", "-v",
                   "ON_ERROR_STOP=1", "-tAc", statement)  # fmt: skip


def jaeger_spans(service: str) -> str:
    end = datetime.now(UTC)
    window = {
        "query.service_name": service,
        "query.start_time_min": (end - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "query.start_time_max": end.isoformat().replace("+00:00", "Z"),
    }
    return json.dumps(fetch(26686, "/api/v3/traces?" + urllib.parse.urlencode(window)))


def test_storage_metrics_traces_and_panels_hold_real_data(observed: None, secret_dir: Path) -> None:
    compose("run", "--rm", "migrate")
    run_to_exit((0,), "worker", "python", "-c", STORAGE_ACTIVITY)
    count = "rag_storage_operation_duration_seconds_count"
    for operation, outcome in (("put", "ok"), ("get", "ok"), ("delete", "ok"), ("put", "cancelled")):
        series = f'{count}{{operation="{operation}",outcome="{outcome}"}} > 0'
        wait_for(partial(has_data, series), series, 60)
    for direction in ("in", "out"):
        assert query(f'rag_storage_transferred_bytes_total{{direction="{direction}"}} == 8000')
    wait_for(lambda: bool(query(f'{count}{{operation="check",outcome="ok"}} > 0')), "worker checks")

    sql("INSERT INTO collections (name, trust_group) VALUES ('traced', 'obs') ON CONFLICT DO NOTHING")
    found = [json.loads(line) for line in reconcile(0).splitlines() if '"reconciled"' in line]
    correlation = found[0]["request_id"]  # shared by the pass's logs and spans
    assert correlation.startswith("reconcile-")
    wait_for(lambda: bool(query('rag_storage_reconcile_last{result="failed"} == 0')), "the recorded run", 60)
    assert query("rag_storage_reconcile_age_seconds < 300")
    wait_for(lambda: "storage." in jaeger_spans("rag-reconcile"), "reconciliation spans", 60)
    assert correlation in jaeger_spans("rag-reconcile")

    password = (secret_dir / "grafana_admin_password").read_text()
    panels = fetch(13000, "/api/dashboards/uid/rag-overview", password)["dashboard"]["panels"]
    wanted = [p for p in panels if p["title"].startswith(("Storage", "Latest reconciliation"))]
    assert len(wanted) == 4
    for panel in wanted:
        expression = panel["targets"][0]["expr"]
        wait_for(partial(has_data, expression), f"data for {panel['title']}", 90)


def test_storage_outage_counts_retries_and_raises_an_alert_that_clears(observed: None) -> None:
    compose("stop", "objectstore")
    try:
        wait_for(lambda: "firing" in alert_states("StorageOperationsFailing"), "the alert to fire", 200)
        assert query("rag_storage_retries_total > 0")
        assert query('rag_dependency_up{job="rag-worker",dependency="storage"} == 0')
    finally:
        compose("start", "objectstore")
    wait_for(lambda: not alert_states("StorageOperationsFailing"), "the alert to clear", 240)


def test_missing_content_raises_an_alert_that_clears(observed: None) -> None:
    compose("run", "--rm", "migrate")
    sql(MISSING_RECORD)
    reconcile(2)
    wait_for(lambda: "firing" in alert_states("StoredObjectMissing"), "the alert to fire", 90)
    sql("UPDATE documents SET deleted_at = now() - interval '2 days' WHERE external_id = 'gone'")
    reconcile(0)
    wait_for(lambda: not alert_states("StoredObjectMissing"), "the alert to clear", 90)


def test_storage_work_goes_on_without_the_collector_and_nothing_leaks_secrets(
    observed: None, secret_dir: Path
) -> None:
    traces = jaeger_spans("rag-reconcile") + jaeger_spans("rag-worker")
    compose("--profile=observability", "stop", "otel-collector")
    try:
        started = time.monotonic()
        reconcile(0)
        assert time.monotonic() - started < 90
    finally:
        compose("--profile=observability", "start", "otel-collector")
    logs = compose("--profile=observability", "--profile=traces", "logs", "--no-color")
    for path in sorted(p for p in secret_dir.rglob("*") if p.is_file()):
        if path.name == "objectstore_ca" or path.name == "objectstore_tls_cert":
            continue  # public certificates
        value = path.read_text().strip()
        assert value not in logs, f"{path.name} appears in logs"
        assert value not in traces, f"{path.name} appears in traces"


def test_database_outage_raises_an_alert_that_clears(observed: None) -> None:
    compose("stop", "postgres")
    try:
        wait_for(lambda: "firing" in alert_states("DependencyDown"), "the alert to fire", 150)
    finally:
        compose("start", "postgres")
    wait_for(lambda: not alert_states("DependencyDown"), "the alert to clear", 90)
