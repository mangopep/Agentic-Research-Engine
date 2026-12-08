"""Which key a collection's storage uses, without any server."""

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import trust_groups
from local_secrets import create
from rag_engine.apps.config import ConfigurationError, Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.errors import NotFoundError, StorageNotConfiguredError
from rag_engine.engine.core.storage import StoreRole


class Groups:
    def __init__(self, assigned: dict[UUID, str]) -> None:
        self.assigned = assigned

    async def trust_group(self, collection_id: UUID) -> str:
        if collection_id not in self.assigned:
            raise StorageNotConfiguredError("the collection has no trust group; an operator must assign one")
        return self.assigned[collection_id]


def settings(directory: Path | None) -> Settings:
    return Settings(
        environment="test", s3_endpoint="https://example.invalid:8333", s3_group_keys_dir=directory
    )


@pytest.fixture
def keys(tmp_path: Path) -> Path:
    create(tmp_path)
    trust_groups.add(tmp_path, "red")
    return tmp_path / "groups"


def test_a_collection_uses_the_key_of_its_group_and_role(keys: Path) -> None:
    collection = uuid4()

    async def scenario() -> None:
        stores = GroupStores(settings(keys), Groups({collection: "red"}))
        store = await stores.for_collection(collection, StoreRole.MAINTENANCE)
        assert store._prefix == "red/"  # type: ignore[attr-defined]
        assert await stores.for_collection(collection, StoreRole.MAINTENANCE) is store
        assert await stores.for_collection(collection, StoreRole.READ_ONLY) is not store
        await stores.close()

    asyncio.run(scenario())


def test_an_unassigned_collection_or_a_group_without_a_key_gets_no_store(keys: Path) -> None:
    async def scenario() -> None:
        stores = GroupStores(settings(keys), Groups({}))
        with pytest.raises(StorageNotConfiguredError):
            await stores.for_collection(uuid4(), StoreRole.READ_WRITE)
        with pytest.raises(StorageNotConfiguredError):  # no fallback to another group's key
            await stores.for_group("blue", StoreRole.READ_WRITE)
        trust_groups.rotate(keys.parent, "red", ("ro",))
        (keys / "maint" / "red").unlink()  # one role missing does not borrow another's key
        with pytest.raises(StorageNotConfiguredError):
            await stores.for_group("red", StoreRole.MAINTENANCE)

    asyncio.run(scenario())


def test_a_rotated_key_is_used_at_once_and_a_revoked_one_stops(keys: Path) -> None:
    collection = uuid4()

    async def scenario() -> None:
        stores = GroupStores(settings(keys), Groups({collection: "red"}))
        first = await stores.for_collection(collection, StoreRole.READ_WRITE)
        trust_groups.rotate(keys.parent, "red", ("rw",))
        second = await stores.for_collection(collection, StoreRole.READ_WRITE)
        assert second is not first
        trust_groups.revoke(keys.parent, "red")
        with pytest.raises(StorageNotConfiguredError):
            await stores.for_collection(collection, StoreRole.READ_WRITE)
        await stores.close()

    asyncio.run(scenario())


def test_a_missing_directory_or_endpoint_is_a_configuration_error() -> None:
    with pytest.raises(ConfigurationError):
        GroupStores.from_settings(settings(None), Groups({}))
    assert GroupStores.from_settings(Settings(environment="test"), Groups({})) is None


def test_group_keys_are_never_logged(keys: Path) -> None:
    values = settings(keys).secret_values()
    assert (keys / "rw" / "red").read_text() in values


def test_a_name_that_is_not_plain_is_refused(keys: Path) -> None:
    async def scenario() -> None:
        stores = GroupStores(settings(keys), Groups({}))
        with pytest.raises(Exception, match="trust group name"):
            await stores.for_group("../rw/red", StoreRole.READ_WRITE)

    asyncio.run(scenario())


def test_not_found_is_not_a_missing_assignment() -> None:
    assert not issubclass(NotFoundError, StorageNotConfiguredError)
