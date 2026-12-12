"""Read a range of arXiv's past, on request. Never scheduled, and apart from the daily discovery.

Trigger it by hand with a date range and categories. Each window of the range has its own progress and
its own checkpoint, so this DAG cannot move the daily discovery's checkpoint, and running it again
continues where it stopped. Content stays denied until an arrangement is recorded, so by default this
keeps metadata and links, exactly as the daily DAG does.

Thin on purpose: each task runs one command of the application and holds no logic. The parameters are
checked twice, here against a pattern and again by the command, because they reach a shell line.
"""

from datetime import datetime, timedelta

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG, Param
from ops_common import CORRELATION, INGEST, record_failure, record_success

_DATE = r"^\d{4}-\d{2}-\d{2}$"
_CATEGORIES = r"^[a-z-]+(\.[A-Za-z-]+)?(,[a-z-]+(\.[A-Za-z-]+)?)*$"

with DAG(
    dag_id="backfill_arxiv",
    schedule=None,
    start_date=datetime(2026, 12, 1),
    catchup=False,
    max_active_runs=1,
    params={
        "date_from": Param(
            "2024-01-01", type="string", pattern=_DATE, description="first day, UTC, inclusive"
        ),
        "date_to": Param("2024-02-01", type="string", pattern=_DATE, description="last day, UTC, exclusive"),
        "categories": Param(
            "cs.AI", type="string", pattern=_CATEGORIES, description="for example cs.AI,cs.LG"
        ),
        "window_days": Param(31, type="integer", minimum=1, maximum=92),
        "max_passes": Param(
            20, type="integer", minimum=1, maximum=200, description="discovery passes per run"
        ),
    },
    default_args={
        "retries": 3,
        "retry_delay": timedelta(minutes=5),
        "retry_exponential_backoff": True,
        "max_retry_delay": timedelta(hours=1),
        "execution_timeout": timedelta(hours=4),
        "on_retry_callback": record_failure,  # a failed try that will be tried again
        "on_failure_callback": record_failure,
        "on_success_callback": record_success,
    },
    tags=["backfill"],
) as dag:
    backfill = BashOperator(
        task_id="backfill",
        bash_command=(
            f"{INGEST} backfill {CORRELATION} --source arxiv --collection arxiv "
            "--arxiv-categories '{{params.categories}}' --from '{{params.date_from}}' "
            "--to '{{params.date_to}}' --window-days {{params.window_days}} "
            "--max-passes {{params.max_passes}} --seconds 3000 --actor airflow.{{dag.dag_id}}"
        ),
        skip_on_exit_code=3,  # stopped at its budget or while ingestion catches up: not a failure, run again
    )
    work = BashOperator(
        task_id="work",
        bash_command=f"{INGEST} work {CORRELATION} --source arxiv --collection arxiv --seconds 3000",
        trigger_rule="none_failed",  # the jobs found so far are worked even when the backfill stopped early
    )
    backfill >> work
