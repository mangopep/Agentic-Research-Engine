import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest

from rag_engine.engine.core.context import current_context, request_context

log = logging.getLogger("rag_engine.test")
Configure = Callable[..., Any]
SECRET = "s3cr3t-value-that-must-not-appear"  # noqa: S105


def test_context_is_removed_after_the_block() -> None:
    with request_context() as context:
        assert current_context() == context
        assert context.correlation_id == context.request_id
    assert current_context() is None


@pytest.mark.parametrize("unsafe", ["", "a b", "x\ninjected", "x" * 129, '"quote'])
def test_unsafe_incoming_identifier_is_replaced(unsafe: str) -> None:
    with request_context(unsafe, unsafe) as context:
        assert unsafe not in (context.request_id, context.correlation_id)
        assert len(context.request_id) == 32


def test_safe_identifiers_are_kept() -> None:
    with request_context("req-1", "corr.2") as context:
        assert (context.request_id, context.correlation_id) == ("req-1", "corr.2")


def test_concurrent_tasks_keep_their_own_context(json_logs: Configure) -> None:
    logs = json_logs()

    async def handle(number: int) -> None:
        with request_context(f"req-{number}"):
            for _ in range(3):
                await asyncio.sleep(0)  # let other tasks run between statements
                log.info("work", extra={"number": number})

    async def main() -> None:
        await asyncio.gather(*(handle(number) for number in range(50)))

    asyncio.run(main())
    entries = [entry for entry in logs.entries if entry["logger"] == log.name]
    assert len(entries) == 150
    assert all(entry["request_id"] == f"req-{entry['number']}" for entry in entries)


def test_concurrent_threads_keep_their_own_context() -> None:
    barrier = Barrier(8)

    def handle(number: int) -> str:
        with request_context(f"req-{number}"):
            barrier.wait(timeout=10)  # all contexts are bound at the same moment
            context = current_context()
            assert context
            return context.request_id

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(handle, range(8))) == [f"req-{number}" for number in range(8)]


def test_log_line_is_json_with_identifiers(json_logs: Configure) -> None:
    logs = json_logs()
    with request_context("req-1", "corr-1"):
        log.warning("two\nlines", extra={"max_tokens": 10, "ok": True})
    (entry,) = logs.entries  # nothing else logs here
    assert entry["level"] == "WARNING"
    assert entry["message"] == "two\nlines"
    assert (entry["request_id"], entry["correlation_id"]) == ("req-1", "corr-1")
    assert (entry["max_tokens"], entry["ok"]) == (10, True)


@pytest.mark.parametrize(
    "key",
    ["password", "api_key", "apikey", "Authorization", "access_token", "client-secret", "cookie", "dsn"],
)
def test_secret_fields_are_redacted_at_any_depth(json_logs: Configure, key: str) -> None:
    logs = json_logs()
    log.info("fields", extra={key: SECRET, "nested": {"items": [{key: SECRET}]}})
    assert SECRET not in logs.text


@pytest.mark.parametrize(
    "message",
    [
        f"Authorization: Bearer {SECRET}",
        f"connect postgresql://user:{SECRET}@db:5432/app",
        f"retry with password={SECRET}&x=1",
        f"api_key: {SECRET}",
    ],
)
def test_secret_shapes_in_text_are_redacted(json_logs: Configure, message: str) -> None:
    logs = json_logs()
    log.info(message)
    log.info("as argument %s", message)
    log.info("as field", extra={"note": message})
    assert SECRET not in logs.text


def test_configured_secret_is_redacted_anywhere_including_tracebacks(json_logs: Configure) -> None:
    logs = json_logs(SECRET)
    try:
        raise RuntimeError(f"failed with {SECRET}")
    except RuntimeError:
        log.exception("while using %s", SECRET, extra={"detail": {"value": [SECRET]}})
    assert SECRET not in logs.text
    assert "RuntimeError" in logs.entries[0]["exception"]
