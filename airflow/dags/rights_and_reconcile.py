"""Verify rights again, finish pending remediation, then reconcile storage.

Thin on purpose: each task runs one command of the application and holds no logic.
"""

from datetime import datetime, timedelta

from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import DAG
from ops_common import CORRELATION, INGEST, RECONCILE, record_failure, record_success

with DAG(
    dag_id="rights_and_reconcile",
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
    revalidate_pmc = BashOperator(
        task_id="revalidate_pmc", bash_command=f"{INGEST} revalidate {CORRELATION} --source pmc"
    )
    revalidate_arxiv = BashOperator(
        task_id="revalidate_arxiv", bash_command=f"{INGEST} revalidate {CORRELATION} --source arxiv"
    )
    reconcile = BashOperator(task_id="reconcile", bash_command=f"{RECONCILE} {CORRELATION}")
    [revalidate_pmc, revalidate_arxiv] >> reconcile
