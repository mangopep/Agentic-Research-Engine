"""The DAGs only schedule: no application code, bounded retries, and commands that really exist."""

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from rag_engine.apps import ingest

ROOT = Path(__file__).resolve().parents[2]
DAGS = sorted((ROOT / "airflow" / "dags").glob("*.py"))
COMPOSE_PREFIX = "docker compose --profile maintenance run --rm --no-deps"


def calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == name]


def literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except ValueError:
        return None


def render(node: ast.AST) -> str:
    """The text of a string or an f-string whose only placeholder is the COMPOSE prefix."""
    if isinstance(node, ast.Constant):
        return str(node.value)
    assert isinstance(node, ast.JoinedStr)
    out = ""
    for part in node.values:
        if isinstance(part, ast.Constant):
            out += str(part.value)
        else:
            assert isinstance(part, ast.FormattedValue)
            assert getattr(part.value, "id", None) == "COMPOSE"  # no other placeholder is allowed
            out += COMPOSE_PREFIX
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
        assert text.startswith(COMPOSE_PREFIX + " "), (task_id, text)
        rest = text.removeprefix(COMPOSE_PREFIX + " ")
        if rest.startswith("ingest "):
            ingest.parser().parse_args(rest.removeprefix("ingest ").split())  # the real parser accepts it
        else:
            assert rest == "reconcile"
        assert "&&" not in text
        assert ";" not in text  # one command per task: sequencing is the DAG's job


def test_arxiv_is_scheduled_at_most_daily() -> None:
    text = (ROOT / "airflow" / "dags" / "ingest_arxiv_metadata.py").read_text()
    assert re.search(r'schedule="@daily"', text)  # arXiv asks for no more than one query a day


def test_dependencies_run_in_the_right_order() -> None:
    for name in ("ingest_pmc", "ingest_arxiv_metadata"):
        assert "discover >> work" in (ROOT / "airflow" / "dags" / f"{name}.py").read_text()
    assert ">> reconcile" in (ROOT / "airflow" / "dags" / "rights_and_reconcile.py").read_text()


def test_the_compose_service_the_dags_call_has_only_the_keys_it_needs() -> None:
    text = (ROOT / "compose.yaml").read_text()
    block = text[text.index("\n  ingest:") : text.index("\n  backup:")]
    assert "profiles: [maintenance]" in block
    assert "/groups/rw:/run/groups/rw:ro" in block
    assert "/groups/maint:/run/groups/maint:ro" in block  # to delete withdrawn content
    assert "/groups/ro" not in block  # no backup key
    assert "rag_s3_admin_secret_key" not in block  # never the administrator's key
    assert "rag_database_password" in block
