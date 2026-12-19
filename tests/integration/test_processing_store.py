# ruff: noqa: E501
"""What the processing stage writes, on a real PostgreSQL.

Criteria, fixed before the first run:

* Chunks, vectors and the `ready` status are saved in one transaction: if any part fails, nothing is kept and the
  version is still pending.
* A version is ready once; saving it again changes nothing. Its vectors have the size the model gave.
* The same content stored again after it was processed does not make a second copy of its chunks: the new row is
  folded into the processed one and the document points at that.
* Failed versions can be put back, with their finished jobs, and the change is in the admin audit.
* Only versions of live documents in the collection that have content and no chunks are pending.

Run with `make test-stack`.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from test_persistence import connection as connection
from test_persistence import run

from rag_engine.adapters.postgres import Database, DocumentStore, JobQueue
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.processing import PROCESS_KIND, ProcessedChunk

pytestmark = pytest.mark.stack

MODEL = "nomic-embed-text@sha256:test"


def pending(collection: UUID, name: str, digit: str = "a") -> NewVersion:
    return NewVersion(
        collection, "test", name, digit * 64, "pending", "pending", datetime.now(UTC),
        object_key=f"{collection}/{digit * 64}", size_bytes=10,
    )  # fmt: skip


def chunks(count: int = 3, dimension: int = 4) -> list[ProcessedChunk]:
    return [
        ProcessedChunk(i, f"chunk {i} text", "Methods" if i else "", 1 + i // 2, 1 + i // 2, tuple([1.0] + [0.0] * (dimension - 1)))
        for i in range(count)
    ]  # fmt: skip


async def state(database: Database, version_id: UUID) -> tuple[str, int, int]:
    async with database.transaction() as connection:
        row = await connection.fetchrow(
            "SELECT v.status, (SELECT count(*) FROM chunks WHERE version_id = v.id) AS chunks, "
            "(SELECT count(*) FROM chunk_embeddings e JOIN chunks c ON c.id = e.chunk_id WHERE c.version_id = v.id) AS vectors "
            "FROM document_versions v WHERE v.id = $1",
            version_id,
        )
    assert row is not None
    return row["status"], row["chunks"], row["vectors"]


def test_chunks_vectors_and_readiness_are_saved_together_and_only_once(connection: dict) -> None:  # type: ignore[type-arg]
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        registered = await documents.register_version(pending(collection, "paper"))
        assert await state(database, registered.version_id) == ("pending", 0, 0)

        ready, made = await documents.save_processed(
            registered.version_id,
            chunks(),
            model=MODEL,
            parser_version="pypdf/1",
            chunker_version="chunker-2",
        )
        assert (ready, made) == (registered.version_id, True)
        assert await state(database, ready) == ("ready", 3, 3)
        async with database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT parser_version, chunker_version FROM document_versions WHERE id = $1", ready
            )
            vector = await connection.fetchval("SELECT vector FROM chunk_embeddings LIMIT 1")
        assert (row["parser_version"], row["chunker_version"]) == (
            "pypdf/1",
            "chunker-2",
        )  # the real code, not "pending"
        assert list(vector) == [1.0, 0.0, 0.0, 0.0]

        again = await documents.save_processed(
            ready, chunks(), model=MODEL, parser_version="pypdf/1", chunker_version="chunker-2"
        )
        assert again == (ready, False)  # nothing changes the second time
        assert await state(database, ready) == ("ready", 3, 3)
        assert await documents.activate(registered.document_id, ready)

        other = await documents.register_version(pending(collection, "second", "b"))
        with pytest.raises(InvalidInputError):  # vectors of different sizes in one version
            await documents.save_processed(
                other.version_id,
                [*chunks(1, 4), ProcessedChunk(1, "x", "", 1, 1, (1.0, 0.0))],
                model=MODEL, parser_version="p", chunker_version="c",
            )  # fmt: skip
        assert await state(database, other.version_id) == ("pending", 0, 0)

    run(connection, scenario)


def test_a_failure_while_saving_keeps_nothing_and_leaves_the_version_pending(connection: dict) -> None:  # type: ignore[type-arg]
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        registered = await documents.register_version(pending(collection, "paper"))
        with pytest.raises(Exception, match="model"):  # the vectors table refuses an empty model name
            await documents.save_processed(
                registered.version_id, chunks(), model="", parser_version="pypdf/1", chunker_version="c"
            )
        assert await state(database, registered.version_id) == (
            "pending",
            0,
            0,
        )  # the chunks were rolled back too
        async with database.transaction() as connection:
            versions = await connection.fetchrow(
                "SELECT parser_version FROM document_versions WHERE id = $1", registered.version_id
            )
        assert versions["parser_version"] == "pending"  # and so was the change of code version
        ok = await documents.save_processed(
            registered.version_id, chunks(), model=MODEL, parser_version="pypdf/1", chunker_version="c"
        )
        assert ok == (registered.version_id, True)  # a retry then succeeds

    run(connection, scenario)


def test_the_same_content_stored_again_is_folded_into_the_processed_version(connection: dict) -> None:  # type: ignore[type-arg]
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        first = await documents.register_version(pending(collection, "paper"))
        done, _ = await documents.save_processed(
            first.version_id, chunks(), model=MODEL, parser_version="pypdf/1", chunker_version="c"
        )
        await documents.activate(first.document_id, done)

        again = await documents.register_version(pending(collection, "paper"))  # the same bytes, stored again
        assert again.version_id != first.version_id  # a new pending row
        ready, made = await documents.save_processed(
            again.version_id, chunks(), model=MODEL, parser_version="pypdf/1", chunker_version="c"
        )
        assert (ready, made) == (first.version_id, False)  # it went into the processed row
        async with database.transaction() as connection:
            versions = await connection.fetchval(
                "SELECT count(*) FROM document_versions WHERE document_id = $1", first.document_id
            )
            latest = await connection.fetchval(
                "SELECT latest_version_id FROM documents WHERE id = $1", first.document_id
            )
        assert versions == 1  # no second copy
        assert latest == first.version_id  # and the document points at the one that remains
        assert await state(database, first.version_id) == ("ready", 3, 3)

    run(connection, scenario)


def test_failed_versions_are_put_back_with_their_jobs_and_the_change_is_audited(connection: dict) -> None:  # type: ignore[type-arg]
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        quarantined = await documents.register_version(pending(collection, "bad", "c"))
        refused = await documents.register_version(pending(collection, "refused", "d"))
        for item, reason in (
            (quarantined, "quarantined: encrypted"),
            (refused, "embedding refused 1 chunk(s)"),
        ):
            await jobs.enqueue(
                PROCESS_KIND, f"process:{item.version_id}", {"version_id": str(item.version_id)}, 5
            )
            job = await jobs.claim([PROCESS_KIND], 60, {"version_id": str(item.version_id)})
            assert job is not None
            await jobs.succeed(job)  # the job ended: the failure is the version's, not the queue's
            await documents.fail_version(item.version_id, reason)
        with pytest.raises(InvalidInputError):
            await documents.requeue_failed_versions(collection, failure_prefix="", actor="", reason="x")

        moved = await documents.requeue_failed_versions(
            collection, failure_prefix="quarantined", actor="tester", reason="the extractor was fixed"
        )
        assert moved == 1  # only the one that matches
        assert await state(database, quarantined.version_id) == ("pending", 0, 0)
        assert (await state(database, refused.version_id))[0] == "failed"
        async with database.transaction() as connection:
            job_state = await connection.fetchrow(
                "SELECT state, attempts FROM jobs WHERE idempotency_key = $1",
                f"process:{quarantined.version_id}",
            )
            other = await connection.fetchval(
                "SELECT state FROM jobs WHERE idempotency_key = $1", f"process:{refused.version_id}"
            )
            audit = await connection.fetchrow(
                "SELECT actor, reason FROM admin_audit WHERE action = 'versions-requeued' AND collection_id = $1",
                collection,
            )
        assert (job_state["state"], job_state["attempts"]) == ("queued", 0)  # it will run again
        assert other == "succeeded"  # the one not requeued is left alone
        assert (audit["actor"], audit["reason"]) == ("tester", "the extractor was fixed")

    run(connection, scenario)


def test_only_versions_with_content_and_no_chunks_of_live_documents_are_pending(connection: dict) -> None:  # type: ignore[type-arg]
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        elsewhere = await documents.ensure_collection(f"proc-{uuid4()}")
        waiting = await documents.register_version(pending(collection, "waiting", "1"))
        done = await documents.register_version(pending(collection, "done", "2"))
        await documents.save_processed(
            done.version_id, chunks(), model=MODEL, parser_version="p", chunker_version="c"
        )
        failed = await documents.register_version(pending(collection, "failed", "3"))
        await documents.fail_version(failed.version_id, "quarantined: x")
        await documents.register_version(  # stored without content: nothing to process
            NewVersion(collection, "test", "meta", "4" * 64, "pending", "pending", datetime.now(UTC))
        )
        deleted = await documents.register_version(pending(collection, "deleted", "5"))
        await documents.delete(deleted.document_id)
        await documents.register_version(pending(elsewhere, "other", "6"))
        assert await documents.pending_versions(collection, 100) == [waiting.version_id]
        # One that already has a job is not listed again, so a long list of waiting jobs cannot hide the rest.
        await jobs.enqueue(
            PROCESS_KIND, f"process:{waiting.version_id}", {"version_id": str(waiting.version_id)}, 5
        )
        assert await documents.pending_versions(collection, 100) == []
        later = await documents.register_version(pending(collection, "later", "7"))
        assert await documents.pending_versions(collection, 100) == [later.version_id]
        assert await documents.pending_versions(collection, 0) == []

    run(connection, scenario)


def test_a_failed_newest_version_does_not_hide_a_ready_one_nor_replace_what_is_shown(
    connection: dict[str, Any],
) -> None:
    """Found on a real article: v1 was ready, v2 (an empty stub) was registered and failed, and v1 was never
    shown because a newer version existed."""

    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")

        def version(digit: str, revision: str) -> NewVersion:
            return NewVersion(
                collection, "test", "paper", digit * 64, "pending", "pending", datetime.now(UTC),
                object_key=f"{collection}/{digit * 64}", size_bytes=10, source_revision=revision,
            )  # fmt: skip

        v1 = await documents.register_version(version("a", "v1"))
        v2 = await documents.register_version(version("b", "v2"))  # newer, and still pending
        await documents.save_processed(
            v1.version_id, chunks(), model=MODEL, parser_version="p", chunker_version="c"
        )
        assert not await documents.activate(
            v1.document_id, v1.version_id
        )  # a pending newer one may still be shown
        await documents.fail_version(v2.version_id, "quarantined: no body text")
        assert await documents.unactivated_versions(collection) == [(v1.document_id, v1.version_id)]
        assert await documents.activate(
            v1.document_id, v1.version_id
        )  # the newest is failed: show the ready one
        assert await documents.unactivated_versions(collection) == []

        # With something shown, a failed newest version never replaces it, and an older ready one cannot either.
        v3 = await documents.register_version(version("c", "v3"))
        await documents.save_processed(
            v3.version_id, chunks(), model=MODEL, parser_version="p", chunker_version="c"
        )
        assert await documents.activate(v3.document_id, v3.version_id)  # v3 is now the latest and ready
        v4 = await documents.register_version(version("d", "v4"))
        await documents.fail_version(v4.version_id, "quarantined: no body text")
        assert not await documents.activate(v1.document_id, v1.version_id)  # v1 must not replace v3
        async with database.transaction() as connection:
            active = await connection.fetchval(
                "SELECT active_version_id FROM documents WHERE id = $1", v1.document_id
            )
        assert active == v3.version_id

    run(connection, scenario)


OLD = ("pypdf+jats/jats-1", "chunker-1")
NEW = ("pypdf+jats/jats-2", "chunker-1")


async def processed_and_active(
    documents: DocumentStore, collection: UUID, name: str, code: tuple[str, str], digit: str = "a"
) -> Any:
    registered = await documents.register_version(pending(collection, name, digit))
    ready, _ = await documents.save_processed(
        registered.version_id, chunks(), model=MODEL, parser_version=code[0], chunker_version=code[1]
    )
    assert await documents.activate(registered.document_id, ready)
    return registered.document_id, ready


async def active_of(database: Database, document_id: UUID) -> tuple[UUID, UUID]:
    async with database.transaction() as connection:
        row = await connection.fetchrow(
            "SELECT latest_version_id, active_version_id FROM documents WHERE id = $1", document_id
        )
    assert row is not None
    return row["latest_version_id"], row["active_version_id"]


def test_a_document_made_by_older_code_is_found_and_redone_without_hiding_the_old_version(
    connection: dict[str, Any],
) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        old_doc, old = await processed_and_active(documents, collection, "old", OLD, "a")
        _, fresh = await processed_and_active(documents, collection, "fresh", NEW, "b")
        parsers = [NEW[0], "pypdf+jats/pypdf-2"]

        stale = await documents.stale_versions(collection, parsers, NEW[1], 100)
        assert [(s.external_id, s.parser_version) for s in stale] == [("old", OLD[0])]  # not the current one
        found = stale[0]
        assert (found.content_hash, found.object_key) == ("a" * 64, f"{collection}/{'a' * 64}")

        again = await documents.register_version(
            pending(collection, "old", "a")
        )  # the same bytes, stored again
        assert again.document_id == old_doc
        assert again.version_id != old
        latest, active = await active_of(database, old_doc)
        assert (latest, active) == (again.version_id, old)  # the old one is still what is shown
        assert (
            await documents.stale_versions(collection, parsers, NEW[1], 100) == []
        )  # being redone, not stale

        ready, made = await documents.save_processed(
            again.version_id, chunks(2), model=MODEL, parser_version=NEW[0], chunker_version=NEW[1]
        )
        assert made
        assert await documents.activate(old_doc, ready)
        assert await active_of(database, old_doc) == (ready, ready)
        assert await state(database, old) == ("ready", 3, 3)  # kept as history, not deleted
        assert await state(database, ready) == ("ready", 2, 2)
        assert await documents.stale_versions(collection, parsers, NEW[1], 100) == []
        assert (
            await active_of(
                database, (await documents.register_version(pending(collection, "fresh", "b"))).document_id
            )
        )[1] == fresh

    run(connection, scenario)


def test_a_redone_version_that_fails_leaves_the_old_one_showing(connection: dict) -> None:  # type: ignore[type-arg]
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        doc, old = await processed_and_active(documents, collection, "old", OLD)
        again = await documents.register_version(pending(collection, "old"))
        await documents.fail_version(again.version_id, "quarantined: the extractor refused it")
        assert (await active_of(database, doc))[1] == old
        assert await state(database, old) == ("ready", 3, 3)
        # Nothing is offered for another try until the operator puts it back: the failed one is the latest.
        assert await documents.stale_versions(collection, [NEW[0]], NEW[1], 100) == []

    run(connection, scenario)


def test_a_document_with_a_newer_version_is_not_redone_from_its_old_bytes(connection: dict) -> None:  # type: ignore[type-arg]
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        doc, old = await processed_and_active(documents, collection, "paper", OLD, "a")
        newer = await documents.register_version(
            pending(collection, "paper", "c")
        )  # a new revision, not processed yet
        assert newer.document_id == doc
        assert (
            await documents.stale_versions(collection, [NEW[0]], NEW[1], 100) == []
        )  # the newer one will be processed
        assert (await active_of(database, doc))[1] == old

    run(connection, scenario)


def test_a_chunks_flags_are_kept_and_a_versions_vectors_can_be_dropped_alone(
    connection: dict[str, Any],
) -> None:
    async def scenario(documents: DocumentStore, jobs: JobQueue, database: Database) -> None:
        collection = await documents.ensure_collection(f"proc-{uuid4()}")
        registered = await documents.register_version(pending(collection, "scan"))
        marked = [
            ProcessedChunk(0, "dose 12.5 mg", "", 1, 1, (1.0, 0.0, 0.0, 0.0), ("ocr-numbers-unverified",)),
            ProcessedChunk(1, "no digits", "", 1, 1, (0.0, 1.0, 0.0, 0.0)),
        ]
        ready, _ = await documents.save_processed(
            registered.version_id, marked, model=MODEL, parser_version="pypdf/2", chunker_version="chunker-2"
        )
        async with database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT ordinal, flags FROM chunks WHERE version_id = $1 ORDER BY ordinal", ready
            )
        assert [(r["ordinal"], list(r["flags"])) for r in rows] == [(0, ["ocr-numbers-unverified"]), (1, [])]

        await documents.drop_embeddings(ready)
        assert await state(database, ready) == ("ready", 2, 0)  # the chunks stay, the vectors go
        await documents.drop_embeddings(ready)  # repeating changes nothing
        assert await state(database, ready) == ("ready", 2, 0)

    run(connection, scenario)
