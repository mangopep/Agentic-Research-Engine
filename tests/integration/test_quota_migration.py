"""The quota migration on a real PostgreSQL that already holds data.

Criteria, fixed before the first run:

* From revision 0009, with a collection, a document and a version recorded, upgrading adds the two columns
  and loses nothing: the version keeps its row, its size is 0 (unknown) and the collection has no quota.
* The columns refuse a quota of 0 or less and a negative size.
* A quota can then be set, and the usage it reports counts only versions with a known size.
* Downgrading to 0009 removes the columns and keeps every record; upgrading again works.
* Alembic has one head and the chain is linear with no gaps, so two branches cannot both claim a number.

Run with `make test-stack`.
"""

import asyncio
from typing import Any

import asyncpg
import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from test_persistence import connection as connection

from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.migrate import _config, migrate

pytestmark = pytest.mark.stack


async def downgrade(options: dict[str, Any], revision: str) -> None:
    url = URL.create(
        "postgresql+asyncpg",
        username=options["user"],
        password=options["password"],
        host=options["host"],
        port=options["port"],
        database=options["database"],
    )
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda c: command.downgrade(_config(c), revision))
    finally:
        await engine.dispose()


async def columns(options: dict[str, Any]) -> set[str]:
    conn = await asyncpg.connect(
        host=options["host"],
        port=options["port"],
        user=options["user"],
        password=options["password"],
        database=options["database"],
    )
    try:
        rows = await conn.fetch(
            "SELECT table_name || '.' || column_name AS name FROM information_schema.columns "
            "WHERE column_name IN ('max_bytes', 'size_bytes')"
        )
        return {r["name"] for r in rows}
    finally:
        await conn.close()


def test_the_chain_has_one_head_and_no_branches() -> None:
    config = _config(None)
    script = ScriptDirectory.from_config(config)
    revisions = list(script.walk_revisions())
    numbers = [int(r.revision) for r in reversed(revisions)]
    assert numbers == list(range(1, len(numbers) + 1))  # no gap, and no number used twice
    assert script.get_heads() == [revisions[0].revision]  # one head: the last number
    assert all(len(r.nextrev) <= 1 for r in revisions)  # a number is claimed once


def test_upgrading_a_populated_database_loses_nothing_and_can_be_undone(connection: dict[str, Any]) -> None:
    async def scenario() -> None:
        await migrate(**connection, revision="base")
        await migrate(**connection, revision="0009")
        assert not await columns(connection)
        conn = await asyncpg.connect(
            host=connection["host"], port=connection["port"], user=connection["user"],
            password=connection["password"], database=connection["database"],
        )  # fmt: skip
        try:
            collection = await conn.fetchval("INSERT INTO collections (name) VALUES ('old') RETURNING id")
            document = await conn.fetchval(
                "INSERT INTO documents (collection_id, source, external_id) "
                "VALUES ($1, 'test', 'p1') RETURNING id",
                collection,
            )
            await conn.execute(
                "INSERT INTO document_versions (document_id, content_hash, parser_version, chunker_version, "
                "title, object_key) VALUES ($1, $2, 'p', 'c', 't', $3)",
                document, "a" * 64, f"{collection}/{'a' * 64}",
            )  # fmt: skip

            await migrate(**connection)  # head
            assert await columns(connection) == {"collections.max_bytes", "document_versions.size_bytes"}
            row = await conn.fetchrow(
                "SELECT size_bytes FROM document_versions WHERE document_id = $1", document
            )
            assert row is not None
            assert row["size_bytes"] == 0  # unknown, to be filled by reconciliation
            assert await conn.fetchval("SELECT max_bytes FROM collections WHERE id = $1", collection) is None
            for statement in (
                "UPDATE collections SET max_bytes = 0",
                "UPDATE collections SET max_bytes = -5",
                "UPDATE document_versions SET size_bytes = -1",
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(statement)

            database = Database(**connection, timeout=10)
            store = DocumentStore(database)
            await database.open()
            try:
                await store.set_quota(collection, 1000, "tester")
                (usage,) = await store.quota_usages()
                assert (usage.max_bytes, usage.used_bytes) == (
                    1000,
                    0,
                )  # the size of old content is not known yet
            finally:
                await database.close()

            await downgrade(connection, "0009")
            assert not await columns(connection)
            assert await conn.fetchval("SELECT count(*) FROM document_versions") == 1  # nothing lost
            assert await conn.fetchval("SELECT version_num FROM alembic_version") == "0009"
            await migrate(**connection)  # and again
            assert await columns(connection) == {"collections.max_bytes", "document_versions.size_bytes"}
        finally:
            await conn.close()
            await migrate(**connection, revision="base")
            await migrate(**connection)  # leave the module's database as it found it

    asyncio.run(scenario())
