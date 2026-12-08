"""The commands a scheduler uses to tell the application about its tasks."""

from pathlib import Path
from typing import Any

import pytest

from rag_engine.apps import ingest, operations, reconcile, runtime
from rag_engine.engine.core.context import current_context


def test_the_failure_command_needs_a_task_and_a_dag() -> None:
    with pytest.raises(SystemExit):
        operations.parser().parse_args(["record-failure"])
    arguments = operations.parser().parse_args(
        ["record-failure", "--dag-id", "d", "--task-id", "t", "--run-id", "r", "--try-number", "2"]
    )
    assert (arguments.dag_id, arguments.task_id, arguments.try_number) == ("d", "t", 2)


@pytest.mark.parametrize("module", [ingest, reconcile, operations])
def test_every_command_a_scheduler_runs_accepts_a_correlation_id(module: Any) -> None:
    parser = module.parser() if hasattr(module, "parser") else None
    if parser is None:  # reconcile builds its parser inline: it must still take the option
        from rag_engine.apps import runtime

        parser = runtime.argument_parser("")
    extra = {
        "ingest": ["discover", "--source", "pmc"],
        "operations": ["record-success", "--dag-id", "d", "--task-id", "t"],
    }
    arguments = parser.parse_args(
        [*extra.get(module.__name__.rsplit(".", 1)[1], []), "--correlation-id", "airflow.d.r"]
    )
    assert arguments.correlation_id == "airflow.d.r"


def test_the_correlation_id_reaches_the_context_the_logs_and_spans_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[str] = []

    async def fake_run(settings: Any, arguments: Any) -> int:
        context = current_context()
        assert context is not None
        seen.append(context.correlation_id)
        return 0

    monkeypatch.setattr(ingest, "run", fake_run)
    monkeypatch.setattr(runtime, "start", lambda arguments: object())
    status = ingest.main(["discover", "--source", "pmc", "--correlation-id", "airflow.dag.run.task.try1"])
    assert (status, seen) == (0, ["airflow.dag.run.task.try1"])


def test_a_reason_that_could_carry_content_is_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[str] = []

    class Store:
        def __init__(self, database: Any) -> None: ...

        async def record_failure(self, *arguments: Any) -> bool:
            recorded.append(arguments[4])
            return True

    class Database:
        async def open(self) -> None: ...

        async def close(self) -> None: ...

    monkeypatch.setattr(operations, "OperationsStore", Store)
    monkeypatch.setattr(runtime, "database_from", lambda settings: Database())
    arguments = operations.parser().parse_args(
        ["record-failure", "--dag-id", "d", "--task-id", "t", "--run-id", "r",
         "--reason", "password=hunter2 and text of the paper"]
    )  # fmt: skip
    import asyncio

    assert asyncio.run(operations.run(object(), arguments)) == 0  # type: ignore[arg-type]
    assert recorded == ["failed"]  # anything but a short code becomes the plain word
