"""The DAGs only schedule: no application code, bounded retries, and commands that really exist."""

import ast
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from rag_engine.apps import index, ingest, process, runtime

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "airflow" / "dags"))
import ops_common  # noqa: E402  the helper the DAGs share; it imports nothing of Airflow or the application

SAMPLE_PARAMS = {
    "date_from": "2020-01-01",
    "date_to": "2020-02-01",
    "categories": "cs.AI,cs.LG",
    "window_days": "31",
    "max_passes": "20",
}
DAGS = sorted(p for p in (ROOT / "airflow" / "dags").glob("*.py") if p.stem != "ops_common")
PLACEHOLDERS = {
    "INGEST": ops_common.INGEST,
    "RECONCILE": ops_common.RECONCILE,
    "CORRELATION": ops_common.CORRELATION,
    "PROCESS": ops_common.PROCESS,
    "INDEX": ops_common.INDEX,
}


def calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == name]


def literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except ValueError:
        return None


def render(node: ast.AST) -> str:
    """The text of a string or an f-string whose only placeholders are the module's command prefixes."""
    if isinstance(node, ast.Constant):
        return str(node.value)
    assert isinstance(node, ast.JoinedStr)
    out = ""
    for part in node.values:
        if isinstance(part, ast.Constant):
            out += str(part.value)
        else:
            assert isinstance(part, ast.FormattedValue)
            name = getattr(part.value, "id", None)
            assert name in PLACEHOLDERS, name  # no other placeholder is allowed
            out += PLACEHOLDERS[name]
    return out


def commands(path: Path) -> list[tuple[str, str]]:
    """(task id, command text) of every task, with the compose prefix filled in."""
    found = []
    for call in calls(ast.parse(path.read_text()), "BashOperator"):
        keywords = {k.arg: k.value for k in call.keywords}
        found.append((str(literal(keywords["task_id"])), render(keywords["bash_command"])))
    return found


def test_the_dags_exist() -> None:
    assert {p.stem for p in DAGS} == {
        "ingest_pmc",
        "ingest_arxiv_metadata",
        "rights_and_reconcile",
        "backfill_arxiv",
    }


@pytest.mark.parametrize("path", DAGS, ids=lambda p: p.stem)
def test_a_dag_imports_nothing_of_the_application(path: Path) -> None:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    assert modules <= {"datetime", "airflow", "ops_common"}, (
        modules
    )  # scheduling only: no source logic, no engine


@pytest.mark.parametrize("path", DAGS, ids=lambda p: p.stem)
def test_a_dag_does_not_catch_up_runs_one_at_a_time_and_retries_a_bounded_number_of_times(path: Path) -> None:
    (dag,) = calls(ast.parse(path.read_text()), "DAG")
    options = {k.arg: k.value for k in dag.keywords}
    assert literal(options["catchup"]) is False
    assert literal(options["max_active_runs"]) == 1
    defaults = options["default_args"]
    assert isinstance(defaults, ast.Dict)  # timedelta calls are not literals: read the keys instead
    keys = {literal(k): v for k, v in zip(defaults.keys, defaults.values, strict=True) if k is not None}
    assert 1 <= literal(keys["retries"]) <= 5
    assert literal(keys["retry_exponential_backoff"]) is True
    assert "max_retry_delay" in keys
    assert "execution_timeout" in keys


@pytest.mark.parametrize("path", DAGS, ids=lambda p: p.stem)
def test_every_task_runs_one_real_command_of_the_application(path: Path) -> None:
    found = commands(path)
    assert found
    for task_id, rendered in found:
        assert ops_common.CORRELATION in rendered, task_id  # every command carries the run's correlation id
        text = rendered.replace(ops_common.CORRELATION, "--correlation-id airflow.dag.run.task.try1")
        text = re.sub(
            r"\{\{params\.(\w+)\}\}", lambda m: SAMPLE_PARAMS[m.group(1)], text
        )  # a triggered run's values
        text = text.replace("{{dag.dag_id}}", "dag").replace("'", "")  # the shell removes the quotes
        assert not any(word in text for word in ("docker", "sudo")), (task_id, text)  # no container control
        if text.startswith(ops_common.INGEST + " "):
            ingest.parser().parse_args(text.removeprefix(ops_common.INGEST + " ").split())  # the real parser
        elif text.startswith(ops_common.PROCESS + " "):
            process.parser().parse_args(text.removeprefix(ops_common.PROCESS + " ").split())
        elif text.startswith(ops_common.INDEX + " "):
            index.parser().parse_args(text.removeprefix(ops_common.INDEX + " ").split())
        else:
            prefix = ops_common.RECONCILE + " "
            assert text.startswith(prefix), (task_id, text)
            runtime.argument_parser("").parse_args(text.removeprefix(prefix).split())
        assert "&&" not in text
        assert ";" not in text  # one command per task: sequencing is the DAG's job


@pytest.mark.parametrize("path", DAGS, ids=lambda p: p.stem)
def test_every_dag_reports_each_task_outcome_to_the_application(path: Path) -> None:
    (dag,) = calls(ast.parse(path.read_text()), "DAG")
    defaults = {k.arg: k.value for k in dag.keywords}["default_args"]
    assert isinstance(defaults, ast.Dict)
    names = {
        literal(k): getattr(v, "id", None) for k, v in zip(defaults.keys, defaults.values, strict=True) if k
    }
    assert names["on_failure_callback"] == "record_failure"  # the last try failed
    # In Airflow 3 a failed try that will be retried runs on_retry_callback, and on_failure_callback runs only
    # once the retries are used up. Without this one the first tries, and any failure a retry cures, were
    # never recorded: found when the real scheduler failed a task and the failure table stayed empty.
    assert names["on_retry_callback"] == "record_failure"
    assert names["on_success_callback"] == "record_success"


def test_the_callbacks_only_call_the_application_and_never_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    class Task:
        dag_id, task_id, run_id, try_number = "d", "t", "scheduled__2026-12-08T00:00:00+00:00", 2

    made: list[list[str]] = []

    def fake_run(arguments: list[str], **options: object) -> None:
        made.append(arguments)
        raise OSError("the application could not be started")

    monkeypatch.setattr(subprocess, "run", fake_run)  # the module calls subprocess.run
    ops_common.record_failure({"task_instance": Task()})  # raising here would hide the real failure
    ops_common.record_success({"task_instance": Task()})
    failure = made[0]
    assert (
        failure[failure.index("--correlation-id") + 1]
        == "airflow.d.scheduled__2026-12-08T00-00-00p00-00.t.try2"
    )
    assert failure[-4:] == ["--run-id", Task.run_id, "--try-number", "2"]
    assert "record-success" in made[1]


def test_a_failed_outcome_report_is_visible_without_logging_its_output(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def failed_run(arguments: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(arguments, 1, stdout=b"secret token", stderr=b"paper contents")

    monkeypatch.setattr(subprocess, "run", failed_run)
    ops_common.record_failure(
        {"task_instance": type("Task", (), {"dag_id": "d", "task_id": "t", "run_id": "r", "try_number": 1})()}
    )

    assert "did not record" in caplog.text
    assert caplog.records[-1].__dict__["return_code"] == 1
    assert caplog.records[-1].__dict__["operation"] == "record-failure"
    assert "secret token" not in caplog.text
    assert "paper contents" not in caplog.text


def test_arxiv_is_scheduled_at_most_daily() -> None:
    text = (ROOT / "airflow" / "dags" / "ingest_arxiv_metadata.py").read_text()
    assert re.search(r'schedule="@daily"', text)  # arXiv asks for no more than one query a day


def test_dependencies_run_in_the_right_order() -> None:
    for name in ("ingest_pmc", "ingest_arxiv_metadata"):
        assert "discover >> work" in (ROOT / "airflow" / "dags" / f"{name}.py").read_text()
    assert ">> reconcile" in (ROOT / "airflow" / "dags" / "rights_and_reconcile.py").read_text()


def service(name: str) -> str:
    text = (ROOT / "compose.yaml").read_text()
    start = re.search(rf"\n  {name}:[^\n]*\n", text).start()  # type: ignore[union-attr]
    following = re.search(r"\n  [a-z-]+:[^\n]*\n|\n[a-z]", text[start + 1 :])
    return text[start : start + 1 + following.start()] if following else text[start:]


def test_only_the_scheduler_holds_application_keys_and_none_holds_the_administrator_key() -> None:
    scheduler = service("airflow-scheduler")
    assert "/groups/rw:/run/groups/rw:ro" in scheduler
    assert "/groups/maint:/run/groups/maint:ro" in scheduler  # to delete withdrawn content
    assert "/groups/ro" not in scheduler  # no backup key
    assert "rag_database_password" in scheduler
    for name in (
        "airflow-db",
        "airflow-init",
        "airflow-api-server",
        "airflow-dag-processor",
        "airflow-scheduler",
    ):
        block = service(name)
        assert "rag_s3_admin_secret_key" not in block, name  # never the administrator's key
        assert "docker.sock" not in block, name  # no way to control the host's containers
        assert "privileged" not in block, name
    for name in ("airflow-api-server", "airflow-dag-processor", "airflow-init"):
        block = service(name)
        assert "/run/groups" not in block, name
        assert "rag_database_password" not in block, name


def test_scheduled_operations_alerts_have_runbooks() -> None:
    rules = (ROOT / "deploy" / "observability" / "alerts.yaml").read_text()
    runbooks = (ROOT / "docs" / "production" / "runbooks.md").read_text()
    expected = {
        "ScheduledTaskFailureOpen": "scheduled-task-failure-open",
        "IngestionJobsExhausted": "ingestion-jobs-exhausted",
        "RightsRemediationPending": "rights-remediation-pending",
        "SourceCheckpointStale": "source-checkpoint-stale",
        "ReconciliationFailed": "reconciliation-failed",
    }
    for alert, section in expected.items():
        assert f"alert: {alert}" in rules
        assert f"runbooks.md#{section}" in rules
        assert f"## {section.replace('-', ' ')}" in runbooks.casefold()


def test_airflow_is_pinned_bounded_and_kept_apart() -> None:
    dockerfile = (ROOT / "airflow" / "Dockerfile").read_text()
    assert re.search(r"FROM apache/airflow:3\.\d+\.\d+-python3\.12@sha256:[0-9a-f]{64}", dockerfile)
    text = (ROOT / "compose.yaml").read_text()
    assert "AIRFLOW__CORE__EXECUTOR: LocalExecutor" in text
    assert "airflow-pgdata" in service("airflow-db")  # its own metadata database and volume
    for name in ("airflow-db", "airflow-api-server", "airflow-dag-processor", "airflow-scheduler"):
        assert "mem_limit:" in service(name), name
    assert "profiles: [airflow]" in text  # optional: the default stack does not start it
    assert "127.0.0.1:" in service("airflow-api-server")  # published on the loopback only
    assert "profiles: [app, airflow]" in service("migrate")
    assert "profiles: [app, airflow]" in service("objectstore")
    assert "condition: service_completed_successfully" in service("airflow-scheduler")


def test_every_path_a_dockerfile_copies_is_allowed_by_dockerignore() -> None:
    """The ignore file is an allowlist; a file it leaves out is missing from the build, as the
    first real deployment of the Airflow image showed (the DAGs were not in the build context)."""
    root = Path(__file__).resolve().parents[2]
    allowed = [
        line[1:].strip("/")
        for line in (root / ".dockerignore").read_text().splitlines()
        if line.startswith("!")
    ]
    for dockerfile in (root / "Dockerfile", root / "airflow" / "Dockerfile"):
        for line in dockerfile.read_text().splitlines():
            parts = line.split()
            if not parts or parts[0] != "COPY" or any(p.startswith("--from") for p in parts):
                continue
            for source in parts[1:-1]:
                path = source.removeprefix("./").strip("/")
                assert any(path == a or path.startswith(a + "/") for a in allowed), (
                    f"{dockerfile.name} copies {source}, which .dockerignore excludes"
                )


def test_tasks_reach_the_api_server_by_its_service_name() -> None:
    """Tasks run in the scheduler's container but talk to the API server's execution API. Left at its
    default (localhost) every task failed with "connection refused" in the first real run."""
    root = Path(__file__).resolve().parents[2]
    text = (root / "compose.yaml").read_text()
    line = next(item for item in text.splitlines() if "AIRFLOW__CORE__EXECUTION_API_SERVER_URL" in item)
    assert "http://airflow-api-server:8080/execution/" in line
    assert "airflow-api-server:" in text  # the service the URL names


def test_the_database_url_command_prints_no_trailing_newline() -> None:
    """`echo` ended the URL with a newline, so Airflow looked for a database named "airflow<newline>"
    (found when the stack was first really started)."""
    root = Path(__file__).resolve().parents[2]
    text = (root / "compose.yaml").read_text()
    line = next(item for item in text.splitlines() if "airflow-db:5432" in item and "sh -c" in item)
    assert "echo" not in line
    assert "printf %s" in line
