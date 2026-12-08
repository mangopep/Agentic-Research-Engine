# Automation with Airflow

Airflow only schedules. Every task runs one command of the application image
(`python -m rag_engine.apps.ingest ...` or `rag_engine.apps.reconcile`), which is one bounded pass
that is safe to repeat. The DAG files import no application code, so Airflow has its own
dependencies and the engine has none of Airflow's.

| DAG | Schedule | What it runs |
|---|---|---|
| `ingest_pmc` | daily | `discover`, then `work` |
| `ingest_arxiv_metadata` | daily (arXiv asks for no more than one query a day) | `discover`, then `work`: metadata only unless an arrangement is recorded |
| `rights_and_reconcile` | daily | `revalidate` for each source, then `reconcile` |

Rules the tests enforce (`tests/tooling/test_airflow_dags.py`): thin tasks, no application imports, no
catch-up, one run at a time, bounded retries with backoff, and a task command that names a real
command and source.

Not built: deployment of Airflow itself, a shared request lease across several workers (a single
Airflow worker pool, `max_active_runs=1` and the application's own request spacing keep one process
talking to each upstream), backfill DAGs for arXiv date windows, and alert delivery.
