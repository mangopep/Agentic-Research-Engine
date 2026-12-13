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
| `backfill_arxiv` | never (trigger by hand) | `backfill` a date range and categories, then `work`. Separate from the daily DAG: own checkpoints, own run records |

Rules the tests enforce (`tests/tooling/test_airflow_dags.py`): thin tasks, no application imports, no
catch-up, one run at a time, bounded retries with backoff, correlation IDs and durable outcome
callbacks. The callbacks log a bounded warning if the application cannot record an outcome; captured
subprocess output is never logged. Prometheus rules cover unresolved task failures, exhausted jobs,
pending rights actions, stale source checkpoints and failed reconciliation. They create Prometheus
alerts, which Alertmanager can send to a webhook you configure (it sends nothing by default).

The optional Compose profile defines an isolated Airflow deployment with its own metadata database,
LocalExecutor, API server, DAG processor and scheduler. Only the scheduler has application credentials;
the API server is loopback-only. DAG parsing and security boundaries have static tests, but live
scheduler execution, restart recovery, outage behaviour and resource use still need acceptance.

Start it locally after generating the development secrets:

```sh
make local-secrets
docker compose --profile airflow up -d --build --wait \
  airflow-api-server airflow-dag-processor airflow-scheduler
```

The profile also starts PostgreSQL, object storage and their application migration prerequisite, and the
application's background worker. The worker runs no DAG code and processes no jobs: it publishes the
operations metrics (open task failures, dead jobs, checkpoint ages, backfill state) and the dependency
health that the alerts read, so without it those alerts could not fire. It does not start the API. The API server is published at `127.0.0.1:8080` by default;
its development password is in `.secrets/airflow_admin_password`.

Not built: a cross-deployment shared arXiv request lease, and alert
delivery. The current single scheduler, `max_active_runs=1` and application pacing do not coordinate
with other installations using the same upstream account.
