"""What every DAG shares: how to call the application, and how to report a task's outcome to it.

Nothing here decides anything. The callbacks run one application command and never raise, so a
problem in reporting cannot change the outcome of the task it reports on.
"""

import logging
import subprocess

APP = "/opt/airflow/rag/bin/python -m rag_engine.apps"
INGEST = f"{APP}.ingest --secrets-dir /run/secrets"
RECONCILE = f"{APP}.reconcile --secrets-dir /run/secrets"
PROCESS = f"{APP}.process --secrets-dir /run/secrets"
INDEX = f"{APP}.index --secrets-dir /run/secrets"
OPERATIONS = f"{APP}.operations --secrets-dir /run/secrets"
# Ties the application's logs and spans to the Airflow run and try. Colons and plus signs in the
# run identifier are not allowed in a correlation identifier, so they are replaced.
CORRELATION = (
    "--correlation-id airflow.{{ dag.dag_id }}.{{ run_id | replace(':', '-') | replace('+', 'p') }}"
    ".{{ task.task_id }}.try{{ ti.try_number }}"
)

log = logging.getLogger(__name__)


def _report(command: str, task: object, extra: list[str]) -> None:
    ti = task
    run = str(ti.run_id).replace(":", "-").replace("+", "p")  # type: ignore[attr-defined]
    correlation = f"airflow.{ti.dag_id}.{run}.{ti.task_id}.try{ti.try_number}"  # type: ignore[attr-defined]
    arguments = [
        *OPERATIONS.split(), command,
        "--dag-id", ti.dag_id, "--task-id", ti.task_id,  # type: ignore[attr-defined]
        "--correlation-id", correlation[:128], *extra,
    ]  # fmt: skip
    try:
        result = subprocess.run(arguments, check=False, timeout=60, capture_output=True)  # noqa: S603
    except Exception as error:
        log.warning(
            "could not report the task's outcome to the application",
            extra={"operation": command, "error_type": type(error).__name__},
        )
        return
    if result.returncode:
        # Captured output can contain credentials or document data. Keep the useful status only.
        log.warning(
            "the application did not record the task's outcome",
            extra={"operation": command, "return_code": result.returncode},
        )


def record_failure(context: dict[str, object]) -> None:
    ti = context["task_instance"]
    _report(
        "record-failure",
        context["task_instance"],
        ["--run-id", str(ti.run_id), "--try-number", str(ti.try_number)],  # type: ignore[attr-defined]
    )


def record_success(context: dict[str, object]) -> None:
    _report("record-success", context["task_instance"], [])
