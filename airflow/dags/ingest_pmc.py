"""Discover and ingest PubMed Central open access articles.

Thin on purpose: each task runs one command of the application and holds no logic. `process` turns the stored
documents into chunks and vectors; it is skipped where no embedding server is configured. `index` makes the
search index equal to what PostgreSQL says is searchable; it is skipped where no search index is configured.
"""

from datetime import datetime, timedelta

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG
from ops_common import CORRELATION, INDEX, INGEST, PROCESS, record_failure, record_success

with DAG(
    dag_id="ingest_pmc",
    schedule="@daily",
    start_date=datetime(2026, 12, 1),
    catchup=False,
    max_active_runs=1,
    default_args={
        "retries": 3,
        "retry_delay": timedelta(minutes=5),
        "retry_exponential_backoff": True,
        "max_retry_delay": timedelta(hours=1),
        "execution_timeout": timedelta(hours=2),
        "on_retry_callback": record_failure,  # a failed try that will be tried again
        "on_failure_callback": record_failure,
        "on_success_callback": record_success,
    },
    tags=["ingestion"],
) as dag:
    discover = BashOperator(
        task_id="discover", bash_command=f"{INGEST} discover {CORRELATION} --source pmc --collection pmc"
    )
    work = BashOperator(
        task_id="work",
        bash_command=f"{INGEST} work {CORRELATION} --source pmc --collection pmc --seconds 3000",
    )
    process = BashOperator(
        task_id="process",
        bash_command=f"{PROCESS} run {CORRELATION} --collection pmc --seconds 3000",
        skip_on_exit_code=2,  # no embedding server is configured: the stage is off, not broken
    )
    index = BashOperator(
        task_id="index",
        bash_command=f"{INDEX} sync {CORRELATION}",
        skip_on_exit_code=2,  # no search index or embedding server: the stage is off, not broken
    )
    discover >> work >> process >> index
