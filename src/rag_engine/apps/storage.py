"""Wiring for object storage, and the spans and metrics around each operation."""

import time
from collections.abc import AsyncGenerator, AsyncIterable, Callable, Iterator
from contextlib import aclosing, contextmanager
from datetime import datetime
from typing import TypeVar
from uuid import UUID

from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.apps.config import ConfigurationError, Settings
from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core.storage import ObjectRef, StoredObject

T = TypeVar("T")


def store_from(
    settings: Settings, *, admin: bool = False, on_retry: Callable[[], None] = lambda: None
) -> S3ObjectStore | None:
    """The configured store, or None when no endpoint is set."""
    if not settings.s3_endpoint:
        return None
    key = settings.s3_admin_secret_key if admin else settings.s3_secret_key
    if key is None:
        raise ConfigurationError("object storage needs a secret key")
    return S3ObjectStore(
        endpoint=settings.s3_endpoint,
        bucket=settings.s3_bucket,
        access_key=settings.s3_admin_access_key if admin else settings.s3_access_key,
        secret_key=key.get_secret_value(),
        timeout=settings.limits.connect_timeout_seconds,
        on_retry=on_retry,
        ca_file=settings.s3_ca_file,
    )


class ObservedStore:
    """An ObjectStore that records a span, a duration and an outcome for each operation.

    For streamed operations the duration counts only the time spent in the store, not the time
    the consumer takes between pieces, and the span is not made current across those pauses.
    """

    def __init__(self, store: S3ObjectStore, telemetry: Telemetry) -> None:
        self._store = store
        self._telemetry = telemetry
        self.name = store.name

    async def open(self) -> None:
        await self._store.open()

    async def close(self) -> None:
        await self._store.close()

    async def check(self) -> None:
        with self._observed("check"):
            await self._store.check()

    async def put(self, collection_id: UUID, content: AsyncIterable[bytes]) -> StoredObject:
        with self._observed("put"):
            stored = await self._store.put(collection_id, content)
        self._telemetry.stored_bytes("in", stored.size)
        return stored

    async def get(self, ref: ObjectRef) -> AsyncGenerator[bytes, None]:
        size = 0

        async def counted() -> AsyncGenerator[bytes, None]:
            nonlocal size
            async with aclosing(self._store.get(ref)) as source:
                async for piece in source:
                    size += len(piece)
                    yield piece

        try:
            async with aclosing(self._streamed("get", counted())) as pieces:
                async for piece in pieces:
                    yield piece
        finally:
            self._telemetry.stored_bytes("out", size)

    async def stat(self, ref: ObjectRef) -> StoredObject | None:
        with self._observed("stat"):
            return await self._store.stat(ref)

    async def delete(self, ref: ObjectRef) -> None:
        with self._observed("delete"):
            await self._store.delete(ref)

    async def list(self, collection_id: UUID) -> AsyncGenerator[StoredObject, None]:
        async with aclosing(self._streamed("list", self._store.list(collection_id))) as items:
            async for stored in items:
                yield stored

    async def discard_partial_uploads(self, collection_id: UUID, before: datetime) -> int:
        with self._observed("discard"):
            return await self._store.discard_partial_uploads(collection_id, before)

    async def _streamed(self, operation: str, source: AsyncGenerator[T, None]) -> AsyncGenerator[T, None]:
        span = self._telemetry.start_span(f"storage.{operation}")
        spent = 0.0
        outcome = "cancelled"
        try:
            while True:
                started = time.monotonic()
                try:
                    item = await anext(source)
                except StopAsyncIteration:
                    outcome = "ok"
                    return
                finally:
                    spent += time.monotonic() - started
                try:
                    yield item
                except GeneratorExit:
                    outcome = "stopped"  # the consumer needed no more
                    raise
        except Exception as error:
            outcome = getattr(error, "code", "error")
            raise
        finally:
            await source.aclose()
            span.set_attribute("rag.outcome", outcome)
            span.end()
            self._telemetry.storage_finished(operation, outcome, spent)

    @contextmanager
    def _observed(self, operation: str) -> Iterator[None]:
        started = time.monotonic()
        outcome = "cancelled"  # kept if neither branch below runs
        with self._telemetry.span(f"storage.{operation}") as span:
            try:
                yield
                outcome = "ok"
            except Exception as error:
                outcome = getattr(error, "code", "error")
                raise
            finally:
                span.set_attribute("rag.outcome", outcome)
                self._telemetry.storage_finished(operation, outcome, time.monotonic() - started)
