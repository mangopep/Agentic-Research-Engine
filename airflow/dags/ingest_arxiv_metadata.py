"""Discover arXiv papers.

Content stays denied until an arrangement is recorded, so by default this keeps metadata and links.

Thin on purpose: each task runs one command of the application and holds no logic.
"""

from datetime import datetime, timedelta

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG
from ops_common import CORRELATION, INGEST, record_failure, record_success

with DAG(
    dag_id="ingest_arxiv_metadata",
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
        task_id="discover",
        bash_command=(
            f"{INGEST} discover {CORRELATION} --source arxiv --collection arxiv "
            "--arxiv-category cs.AI --arxiv-category cs.LG"
        ),
    )
    work = BashOperator(
        task_id="work",
        bash_command=f"{INGEST} work {CORRELATION} --source arxiv --collection arxiv --seconds 3000",
    )
    discover >> work
