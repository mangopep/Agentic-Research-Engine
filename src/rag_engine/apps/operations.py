"""`python -m rag_engine.apps.operations record-failure|record-success ...`

What a scheduler tells the application about its own tasks. Each is safe to repeat. A failure is
recorded once per try however many times it is reported, and stays open until a later run of the
same task succeeds. Recording is not alerting: the worker publishes the open failures as a metric,
and a rule on that metric is what reaches an operator.

Exit status: 0 recorded (or already recorded), 1 could not be recorded.
"""

import asyncio
import logging
import re
import sys
from typing import Any

from rag_engine.adapters.postgres.operations import OperationsStore
from rag_engine.apps import runtime
from rag_engine.apps.config import Settings
from rag_engine.engine.core.context import request_context

log = logging.getLogger("rag_engine.operations")
_REASON = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def parser() -> Any:
    p = runtime.argument_parser(__doc__ or "")
    p.add_argument("command", choices=["record-failure", "record-success"])
    p.add_argument("--dag-id", required=True)
    p.add_argument("--task-id", required=True)
    p.add_argument("--run-id", default="")
    p.add_argument("--try-number", type=int, default=0)
    p.add_argument("--reason", default="failed", help="a short code, not a message")
    return p


async def run(settings: Settings, arguments: Any) -> int:
    database = runtime.database_from(settings)
    await database.open()
    try:
        store = OperationsStore(database)
        if arguments.command == "record-failure":
            if not arguments.run_id:
                log.error("a failure needs the run it belongs to")
                return 1
            reason = arguments.reason if _REASON.fullmatch(arguments.reason) else "failed"
            correlation = arguments.correlation_id or f"{arguments.dag_id}.{arguments.run_id}"
            new = await store.record_failure(
                arguments.dag_id,
                arguments.task_id,
                arguments.run_id,
                arguments.try_number,
                reason,
                correlation[:128],
            )
            log.info("task failure recorded", extra={"new": new, "dag": arguments.dag_id})
        else:
            resolved = await store.resolve_failures(arguments.dag_id, arguments.task_id)
            log.info("task failures resolved", extra={"resolved": resolved, "dag": arguments.dag_id})
        return 0
    finally:
        await database.close()


def main(argv: list[str] | None = None) -> int:
    arguments = parser().parse_args(argv)
    settings = runtime.start(arguments)
    try:
        with request_context("operations", arguments.correlation_id):
            return asyncio.run(run(settings, arguments))
    except Exception:
        log.exception("operations command failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
