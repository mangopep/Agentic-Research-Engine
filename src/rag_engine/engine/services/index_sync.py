"""Keeping the search index equal to what PostgreSQL says should be searchable.

PostgreSQL is the truth (ADR 0003); the index is derived and can be rebuilt at any time. So the sync does
not follow a log of events that could be lost. It compares two sets of chunk identifiers, per collection:

* what should be indexed (`IndexSource`): chunks of live documents whose active version is ready, whose rights
  allow indexing, with a vector from the index's model;
* what the index holds.

It removes what should not be there (a withdrawn version, a deleted document, an old version that a newer one
replaced, a chunk whose rights were narrowed) and writes what is missing. Both directions are safe to repeat,
a crash half way is finished by the next run, and a chunk that fails to write is reported and tried again next
time. The same call, run against an empty index, is the rebuild.
"""

import logging
from collections.abc import Sequence
from uuid import UUID

from rag_engine.engine.core.indexing import IndexResult, IndexSource, SearchIndex, SyncReport, WriteFailure

log = logging.getLogger("rag_engine.index")

LOAD_BATCH = 200


class IndexSync:
    def __init__(self, source: IndexSource, index: SearchIndex, model: str) -> None:
        self._source, self._index, self._model = source, index, model

    async def compare(self, collection_id: UUID) -> tuple[int, int, int, int]:
        """(should be indexed, held, missing, extra) for one collection. Changes nothing."""
        wanted = await self._source.indexable_chunk_ids(collection_id, self._model)
        held = set(await self._index.chunk_ids(collection_id))
        return len(wanted), len(held), len(wanted - held), len(held - wanted)

    async def sync_collection(self, collection_id: UUID) -> SyncReport:
        wanted = await self._source.indexable_chunk_ids(collection_id, self._model)
        held = set(await self._index.chunk_ids(collection_id))
        extra = sorted(held - wanted)
        missing = sorted(wanted - held)
        removed = await self._index.delete_chunks(collection_id, extra) if extra else 0
        added = 0
        failures: list[WriteFailure] = []
        for start in range(0, len(missing), LOAD_BATCH):
            part = missing[start : start + LOAD_BATCH]
            chunks = await self._source.chunks_to_index(collection_id, self._model, part)
            found = {c.chunk_id for c in chunks}
            # Gone between the two reads (a version withdrawn meanwhile): not an error, the next run agrees.
            for chunk_id in set(part) - found:
                log.info(
                    "a chunk stopped being indexable while it was being written", extra={"chunk": chunk_id}
                )
            result: IndexResult = await self._index.upsert(chunks)
            added += result.written
            failures.extend(result.failures)
        if added or removed:
            await self._index.refresh()
        report = SyncReport(collection_id, len(wanted), added, removed, tuple(failures))
        log.info(
            "index synchronised",
            extra={
                "collection": str(collection_id),
                "wanted": report.wanted,
                "added": added,
                "removed": removed,
                "failed": len(failures),
            },
        )
        return report

    async def sync_all(self, collections: Sequence[UUID] | None = None) -> list[SyncReport]:
        """Every collection, including one with no indexable chunk left, so that an emptied collection leaves
        nothing behind in the index."""
        ids = list(collections) if collections is not None else await self._source.collections_to_index()
        return [await self.sync_collection(collection_id) for collection_id in ids]
