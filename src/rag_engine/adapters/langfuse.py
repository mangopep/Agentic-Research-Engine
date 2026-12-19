"""Send language-model calls to Langfuse, when an operator runs one.

Langfuse is optional (it is a separate service with its own storage, and this project does not add
infrastructure that nothing needs). The PostgreSQL ledger is the record; this is a view of it for people
who want Langfuse's screens. What is sent is what the ledger holds: model, prompt id and version, counts,
timing and outcome. **No prompt text and no passage text is sent**, for the reason given in
`engine/core/llm_calls.py`.

Uses the public ingestion endpoint with the project's public and secret keys. A failure is raised as a
dependency error; the caller logs it and carries on, since an answer must not wait for a dashboard.
"""

import asyncio
import logging
from typing import Protocol

import httpx

from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError, InvalidInputError
from rag_engine.engine.core.llm_calls import LlmCall

log = logging.getLogger("rag_engine.langfuse")


class LangfuseExporter:
    def __init__(
        self,
        base_url: str,
        public_key: str,
        secret_key: str,
        *,
        timeout: float = 5.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        parts = httpx.URL(base_url)
        if parts.scheme not in {"http", "https"} or not parts.host or parts.userinfo:
            raise InvalidInputError("the Langfuse address must be http(s)://host[:port] without credentials")
        if not public_key or not secret_key:
            raise InvalidInputError("Langfuse needs a public key and a secret key")
        self._client = client or httpx.AsyncClient(
            base_url=str(parts.copy_with(path="", query=None, fragment=None)).rstrip("/"),
            auth=(public_key, secret_key),
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def record(self, call: LlmCall) -> None:
        end = call.started_at.timestamp() + call.seconds
        body = {
            "batch": [
                {
                    "id": f"{call.call_id}-trace",
                    "type": "trace-create",
                    "timestamp": call.started_at.isoformat(),
                    "body": {"id": call.trace_id, "name": call.purpose},
                },
                {
                    "id": f"{call.call_id}-gen",
                    "type": "generation-create",
                    "timestamp": call.started_at.isoformat(),
                    "body": {
                        "id": str(call.call_id),
                        "traceId": call.trace_id,
                        "name": call.purpose,
                        "model": call.model,
                        "startTime": call.started_at.isoformat(),
                        "endTime": _iso(end),
                        "usage": {
                            "input": call.prompt_tokens,
                            "output": call.completion_tokens,
                            "unit": "TOKENS",
                        },
                        "level": "ERROR" if call.status == "error" else "DEFAULT",
                        "statusMessage": call.error or None,
                        "metadata": {
                            "prompt_id": call.prompt_id,
                            "prompt_version": call.prompt_version,
                            "prompt_sha256": call.prompt_sha256,
                            "finish_reason": call.finish_reason,
                            **call.details,
                        },
                    },
                },
            ]
        }  # fmt: skip
        try:
            response = await self._client.post("/api/public/ingestion", json=body)
        except httpx.HTTPError as error:
            raise DependencyUnavailableError(f"Langfuse did not answer ({type(error).__name__})") from error
        if response.status_code >= 500 or response.status_code == 429:
            raise DependencyUnavailableError(f"Langfuse answered {response.status_code}")
        if response.status_code >= 400:
            raise DependencyFailedError(f"Langfuse refused the call ({response.status_code})")
        rejected = response.json().get("errors") if response.content else None
        if rejected:
            raise DependencyFailedError("Langfuse rejected part of the batch")


def _iso(epoch: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, UTC).isoformat()


class BackgroundExport:
    """Sends each call to an exporter from a background task, so an answer never waits for a dashboard.

    A bounded queue: when Langfuse is slow or down and the queue is full, calls are dropped and counted,
    never queued without limit. The PostgreSQL ledger is the record; this is a view of it.
    """

    def __init__(self, exporter: "LlmCallSink", *, size: int = 200) -> None:
        self._exporter = exporter
        self._queue: asyncio.Queue[LlmCall] = asyncio.Queue(maxsize=size)
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0
        self.failed = 0

    async def record(self, call: LlmCall) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())
        try:
            self._queue.put_nowait(call)
        except asyncio.QueueFull:
            self.dropped += 1
            log.warning(
                "the Langfuse queue is full; a call was not exported", extra={"dropped": self.dropped}
            )

    async def _run(self) -> None:
        while True:
            call = await self._queue.get()
            try:
                await self._exporter.record(call)
            except (DependencyFailedError, DependencyUnavailableError) as error:
                self.failed += 1
                log.warning(
                    "Langfuse export failed", extra={"reason": error.detail[:200], "failed": self.failed}
                )

    async def aclose(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


class LlmCallSink(Protocol):
    async def record(self, call: LlmCall) -> None: ...


class TeeLog:
    """The ledger first, then a view of it for another system; the second never delays or fails the first."""

    def __init__(self, primary: LlmCallSink, secondary: LlmCallSink) -> None:
        self._primary, self._secondary = primary, secondary

    async def record(self, call: LlmCall) -> None:
        await self._primary.record(call)
        await self._secondary.record(call)
