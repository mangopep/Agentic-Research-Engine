"""The DAGs only schedule: no application code, bounded retries, and commands that really exist."""

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from rag_engine.apps import ingest

ROOT = Path(__file__).resolve().parents[2]
DAGS = sorted((ROOT / "airflow" / "dags").glob("*.py"))
APP = "/opt/airflow/rag/bin/python -m rag_engine.apps"
PLACEHOLDERS = {
    "INGEST": f"{APP}.ingest --secrets-dir /run/secrets",
    "RECONCILE": f"{APP}.reconcile --secrets-dir /run/secrets",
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
    assert {p.stem for p in DAGS} == {"ingest_pmc", "ingest_arxiv_metadata", "rights_and_reconcile"}


@pytest.mark.parametrize("path", DAGS, ids=lambda p: p.stem)
def test_a_dag_imports_nothing_of_the_application(path: Path) -> None:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    assert modules <= {"datetime", "airflow"}, modules  # scheduling only: no source logic, no engine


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
    for task_id, text in found:
        assert not any(word in text for word in ("docker", "sudo")), (task_id, text)  # no container control
        if text.startswith(PLACEHOLDERS["INGEST"] + " "):
            ingest.parser().parse_args(
                text.removeprefix(PLACEHOLDERS["INGEST"] + " ").split()
            )  # the real parser
        else:
            assert text == PLACEHOLDERS["RECONCILE"], (task_id, text)
        assert "&&" not in text
        assert ";" not in text  # one command per task: sequencing is the DAG's job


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
