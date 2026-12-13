# Airflow acceptance, 13 December 2026

!!! info "Status: partly implemented"
    Accepted by hand on real services once, on one day. Several days of schedules and delivery to a real chat tool or pager are not tested; see the end of the page.

This page records what was run against real services before the Airflow deployment was merged, what it found, and what was not tested. Times are local. The stack was the Compose `airflow`, `observability` and `traces` profiles with real PostgreSQL, the real object store, real PubMed Central (PMC) and real arXiv. Nothing was mocked.

## What was run, and the result

| Scenario | Result |
|---|---|
| The four DAGs load | Pass: no import errors |
| One run of a DAG at a time | Pass: a manual run waited behind the scheduled one |
| Discovery with no trust group on the collection | Pass: refused with a clear reason, retried later |
| Real PMC discovery | Pass: 1,000 records read, 1,000 jobs and the checkpoint committed together |
| Download, rights check, storage | Pass: about 1,000 documents stored. Author manuscripts under the text-mining policy were kept as metadata only |
| Two discoveries at the same time | Pass: one created the jobs, the other exited 3. No duplicate jobs or documents |
| A worker killed during work | Pass: its job was reclaimed after the lease ran out and finished once |
| The object store stopped for one and for five minutes | Pass: no job lost. Before the fix below, a job was dead after two and a half minutes |
| Backfill: own checkpoints, daily checkpoint untouched | Pass |
| Backfill stopped, then run again | Pass: finished windows were skipped, failed ones resumed, no duplicates |
| A real outage, through to a notification | Pass: one firing and one resolved notification at a local receiver. Nothing left the machine |
| Traces, logs, dashboards | Pass: one trace per command in Jaeger, structured logs with the Airflow correlation id, panels with data |

## What the runs found and fixed

1. **Retries too short.** A job could be dead after about two and a half minutes of outage, and nothing could requeue it. Retries now wait up to 30 minutes (about 40 minutes of outage), and `ingest requeue-dead` puts dead jobs back, with who and why in the audit.
2. **A worker took another source's jobs.** All sources shared one job kind, so the PMC worker took arXiv jobs and the arXiv worker took PMC jobs, and each refused them as invalid input. 1,622 jobs were dead in under a minute. Workers now take only their own source and collection. The dead jobs were recovered with the new command.
3. **An older revision replaced a newer one.** The latest was decided by when the source was read. A higher revision number now always wins, and a document already wrong is repaired when its highest revision is stored again.
4. **Alerts that could not fire.** The worker, which publishes the job, task-failure and checkpoint metrics, was not part of the Airflow profile.
5. **An alert that always fired.** `TelemetryMissing` required an API, which this deployment does not have.
6. **No spans from the ingest commands.** Each command and each job it works is now a span.
7. **Cancel stopped one window.** A cancel now ends the whole backfill, including one that arrives during a window's last pass.
8. **A rate limit was not respected.** After arXiv refused requests, every remaining window asked again and failed. A rate limit or an unreachable source now ends the command with exit status 3, and a later run resumes.
9. **A vulnerable image.** Alertmanager 0.28.1 failed the image scan with 49 fixed findings. Version 0.35.1 has one finding with no fix yet, the same one already accepted for Prometheus, Jaeger and Grafana, with the same expiry.

Each fix has a test that fails without it.

## Not tested

* Delivery to a real chat tool or pager. Only a local receiver was used.
* Several days of daily schedules. Everything above was run by hand or on one schedule tick.
* arXiv full text, which stays off without an arrangement with arXiv.
* More than one scheduler, and a deployment shared with other installations that use the same arXiv account.
* Host sleep: when the host slept for nine minutes, the task's token expired and Airflow ended the task and retried it. That is Airflow's behaviour; nothing was lost, but long sleeps will fail tasks.
