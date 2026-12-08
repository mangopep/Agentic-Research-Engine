"""Verify rights again, finish pending remediation, then reconcile storage.

Thin on purpose: each task runs one command of the application image and holds no logic.
"""

from datetime import datetime, timedelta

from airflow import DAG
from airflow.operators.bash import BashOperator

COMPOSE = "docker compose --profile maintenance run --rm --no-deps"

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
    },
    tags=["ingestion"],
) as dag:
    revalidate_pmc = BashOperator(
        task_id="revalidate_pmc", bash_command=f"{COMPOSE} ingest revalidate --source pmc"
    )
    revalidate_arxiv = BashOperator(
        task_id="revalidate_arxiv", bash_command=f"{COMPOSE} ingest revalidate --source arxiv"
    )
    reconcile = BashOperator(task_id="reconcile", bash_command=f"{COMPOSE} reconcile")
    [revalidate_pmc, revalidate_arxiv] >> reconcile
