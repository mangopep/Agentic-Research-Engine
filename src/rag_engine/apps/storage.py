"""Wiring for object storage, and the spans and metrics around each operation."""

import asyncio
import time
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterator, Sequence
from contextlib import aclosing, contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Protocol, TypeVar
from uuid import UUID

from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.adapters.store_capacity import read_capacity
from rag_engine.apps.config import ConfigurationError, Settings
from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core.errors import StorageNotConfiguredError
from rag_engine.engine.core.storage import (
    Capacity,
    ObjectRef,
    ObjectStore,
    StoredObject,
    StoreRole,
    check_trust_group,
)

T = TypeVar("T")


def admin_store_from(settings: Settings) -> S3ObjectStore | None:
    """The store with the administrator's key, for creating the bucket. Nothing else uses it."""
    if not settings.s3_endpoint:
        return None
    key = settings.s3_admin_secret_key
    if key is None:
        raise ConfigurationError("object storage needs the administrator's secret key to create the bucket")
    return S3ObjectStore(
        endpoint=settings.s3_endpoint,
        bucket=settings.s3_bucket,
        access_key=settings.s3_admin_access_key,
        secret_key=key.get_secret_value(),
        timeout=settings.limits.connect_timeout_seconds,
        ca_file=settings.s3_ca_file,
    )


class TrustGroups(Protocol):
    async def trust_group(self, collection_id: UUID) -> str: ...


class GroupStores:
    """Stores limited to one trust group and one role, made from the group's key files.

    Keys are read again on each request, so a rotated key is used without a restart and a
    revoked one stops being used. A missing key raises StorageNotConfiguredError: nothing falls
    back to another group's key or to an administrator's.
    """

    name = "storage"

    def __init__(
        self,
        settings: Settings,
        groups: TrustGroups,
        on_retry: Callable[[], None] = lambda: None,
        wrap: Callable[[S3ObjectStore], ObjectStore] = lambda store: store,
        on_capacity: Callable[[Capacity], None] = lambda capacity: None,
    ) -> None:
        self._on_capacity = on_capacity
        self._settings = settings
        self._groups = groups
        self._on_retry = on_retry
        self._wrap = wrap
        self._made: dict[tuple[str, StoreRole], tuple[str, ObjectStore]] = {}
        self._retired: list[ObjectStore] = []
        self._making = asyncio.Lock()  # concurrent callers must not each make a client

    @classmethod
    def from_settings(cls, settings: Settings, groups: TrustGroups, **options: Any) -> "GroupStores | None":
        """None when no endpoint is set. Raises ConfigurationError if keys are not configured."""
        if not settings.s3_endpoint:
            return None
        if settings.s3_group_keys_dir is None:
            raise ConfigurationError("object storage needs RAG_S3_GROUP_KEYS_DIR")
        return cls(settings, groups, **options)

    def _reader(self) -> Callable[[], Awaitable[Capacity | None]] | None:
        url = self._settings.s3_capacity_url
        return partial(read_capacity, url) if url else None

    def _directory(self) -> Path:
        if self._settings.s3_group_keys_dir is None:
            raise ConfigurationError("object storage needs RAG_S3_GROUP_KEYS_DIR")
        return self._settings.s3_group_keys_dir

    def _secret(self, group: str, role: StoreRole) -> str:
        directory = self._directory()
        try:
            secret = (directory / role.value / check_trust_group(group)).read_text().strip()
        except FileNotFoundError:
            raise StorageNotConfiguredError(f"trust group {group} has no {role.value} key") from None
        if not secret:
            raise StorageNotConfiguredError(f"trust group {group} has an empty {role.value} key")
        return secret

    async def for_group(self, group: str, role: StoreRole) -> ObjectStore:
        secret = await asyncio.to_thread(self._secret, group, role)
        async with self._making:
            current = self._made.get((group, role))
            if current and current[0] == secret:
                return current[1]
            settings = self._settings
            if not settings.s3_endpoint:
                raise ConfigurationError("object storage needs RAG_S3_ENDPOINT")
            store = self._wrap(
                S3ObjectStore(
                    endpoint=settings.s3_endpoint,
                    bucket=settings.s3_bucket,
                    access_key=f"{group}-{role.value}",
                    secret_key=secret,
                    timeout=settings.limits.connect_timeout_seconds,
                    on_retry=self._on_retry,
                    ca_file=settings.s3_ca_file,
                    group=group,
                    capacity=partial(read_capacity, settings.s3_capacity_url)
                    if settings.s3_capacity_url
                    else None,
                )
            )
            self._made[(group, role)] = (secret, store)
        # A rotated key replaces the old client, which is left to finish what it is doing and
        # is closed with the rest.
        if current:
            self._retired.append(current[1])
        return store

    async def for_collection(self, collection_id: UUID, role: StoreRole) -> ObjectStore:
        return await self.for_group(await self._groups.trust_group(collection_id), role)

    async def open(self) -> None:
        """Nothing to do: stores are made when first needed."""

    async def check(self) -> None:
        """Every group that has a key must answer to it. No groups is not a failure."""
        directory = self._directory()
        names = await asyncio.to_thread(
            lambda: sorted(p.name for p in (directory / StoreRole.READ_WRITE.value).glob("*") if p.is_file())
        )
        for group in names:
            await (await self.for_group(group, StoreRole.READ_WRITE)).check()
        if self._settings.s3_capacity_url and (
            capacity := await read_capacity(self._settings.s3_capacity_url)
        ):
            self._on_capacity(capacity)

    async def close(self) -> None:
        made, self._made = self._made, {}
        retired, self._retired = self._retired, []
        for store in [*retired, *(store for _, store in made.values())]:
            await store.close()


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

    async def put(
        self,
        collection_id: UUID,
        content: AsyncIterable[bytes],
        on_digest: Callable[[ObjectRef], Awaitable[None]] | None = None,
    ) -> StoredObject:
        with self._observed("put"):
            stored = await self._store.put(collection_id, content, on_digest)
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

    async def delete_many(self, refs: Sequence[ObjectRef]) -> None:
        with self._observed("delete"):
            await self._store.delete_many(refs)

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
