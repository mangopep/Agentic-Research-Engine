"""Reading the store's capacity and telling a full store from an outage."""

import asyncio
from typing import Any

import pytest

from rag_engine.adapters import s3_store, store_capacity
from rag_engine.adapters.store_capacity import parse
from rag_engine.engine.core import errors
from rag_engine.engine.core.storage import Capacity

FULL = """
SeaweedFS_volumeServer_max_volumes 6
SeaweedFS_volumeServer_volumes{collection="rag-documents",type="volume"} 6
SeaweedFS_master_volume_creation_total{result="failure"} 2
SeaweedFS_master_volume_creation_total{result="success"} 6
"""
ROOM = FULL.replace('type="volume"} 6', 'type="volume"} 3').replace('"failure"} 2', '"failure"} 0')


def test_a_store_with_no_volume_left_and_a_failed_attempt_is_exhausted() -> None:
    capacity = parse(FULL)
    assert capacity == Capacity(6, 6, 2)
    assert capacity.exhausted
    assert capacity.ratio == 1.0


def test_room_left_or_no_failed_attempt_is_not_exhausted() -> None:
    assert not parse(ROOM).exhausted  # type: ignore[union-attr]
    assert parse(ROOM).ratio == 0.5  # type: ignore[union-attr]
    full_but_never_failed = parse(FULL.replace('"failure"} 2', '"failure"} 0'))
    assert full_but_never_failed is not None
    assert not full_but_never_failed.exhausted


def test_text_that_is_not_the_stores_metrics_is_not_capacity() -> None:
    assert parse("go_goroutines 12\n") is None
    assert parse("") is None


def test_an_unreachable_address_is_not_an_error() -> None:
    assert asyncio.run(store_capacity.read_capacity("http://127.0.0.1:1/metrics", 0.2)) is None
    assert asyncio.run(store_capacity.read_capacity("file:///etc/passwd")) is None


def _store(reader: Any = None) -> Any:
    return s3_store.S3ObjectStore(
        endpoint="https://127.0.0.1:9", bucket="b", access_key="a", secret_key="k" * 16, capacity=reader
    )


def test_a_failed_write_is_reported_as_full_only_when_the_metrics_say_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outage = errors.DependencyUnavailableError("object storage failed")

    async def reading(capacity: Capacity | None) -> None:
        async def reader() -> Capacity | None:
            return capacity

        await _store(reader)._explain_refusal(outage)

    with pytest.raises(errors.StorageCapacityError) as full:
        asyncio.run(reading(Capacity(6, 6, 2)))
    assert full.value.retryable is False
    assert full.value.code == "storage-capacity"
    assert full.value.__cause__ is outage
    for other in (Capacity(3, 6, 0), None):  # room left, or metrics unreadable: still a temporary failure
        asyncio.run(reading(other))
    asyncio.run(_store(None)._explain_refusal(outage))  # no address configured
