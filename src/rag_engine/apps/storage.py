"""Wiring for object storage, and the spans and metrics around each operation."""

import time
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.apps.config import ConfigurationError, Settings
from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core.storage import ObjectRef, ObjectStore, StoredObject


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
    )


class ObservedStore:
    """An ObjectStore that records a span, a duration and an outcome for each operation."""

    def __init__(self, store: ObjectStore, telemetry: Telemetry) -> None:
        self._store = store
        self._telemetry = telemetry

    async def put(self, collection_id: UUID, content: AsyncIterable[bytes]) -> StoredObject:
        with self._observed("put"):
            stored = await self._store.put(collection_id, content)
        self._telemetry.stored_bytes("in", stored.size)
        return stored

    async def get(self, ref: ObjectRef) -> AsyncIterator[bytes]:
        size = 0
        with self._observed("get"):
            async for piece in self._store.get(ref):
                size += len(piece)
                yield piece
        self._telemetry.stored_bytes("out", size)

    async def stat(self, ref: ObjectRef) -> StoredObject | None:
        with self._observed("stat"):
            return await self._store.stat(ref)

    async def delete(self, ref: ObjectRef) -> None:
        with self._observed("delete"):
            await self._store.delete(ref)

    async def list(self, collection_id: UUID) -> AsyncIterator[StoredObject]:
        with self._observed("list"):
            async for stored in self._store.list(collection_id):
                yield stored

    async def discard_partial_uploads(self, collection_id: UUID, before: datetime) -> int:
        with self._observed("discard"):
            return await self._store.discard_partial_uploads(collection_id, before)

    @contextmanager
    def _observed(self, operation: str) -> Iterator[None]:
        started = time.monotonic()
        outcome = "cancelled"  # kept if neither branch below runs
        with self._telemetry.span(f"storage.{operation}"):
            try:
                yield
                outcome = "ok"
            except Exception as error:
                outcome = getattr(error, "code", "error")
                raise
            finally:
                self._telemetry.storage_finished(operation, outcome, time.monotonic() - started)
