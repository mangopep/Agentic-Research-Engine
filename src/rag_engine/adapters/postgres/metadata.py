"""Descriptive metadata kept for a document revision, as far as its rights allow."""

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.ingestion import IngestJob
from rag_engine.engine.core.rights import RightsDecision


class MetadataStore:
    """Implements `MetadataSink`."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def keep(self, job: IngestJob, decision: RightsDecision) -> None:
        """Keep what the decision allows: the link always, the descriptive fields only where the
        source's terms grant them. The notice and attribution the terms require are kept with it."""
        allowed = decision.metadata.allowed
        async with self._database.transaction() as connection:
            await connection.execute(
                "INSERT INTO document_metadata (collection_id, source, external_id, revision, title,"
                " source_url, metadata, attribution, notice, policy_version, rights_fingerprint) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) "
                "ON CONFLICT (collection_id, source, external_id, revision) DO UPDATE SET "
                " title = EXCLUDED.title, source_url = EXCLUDED.source_url, metadata = EXCLUDED.metadata,"
                " attribution = EXCLUDED.attribution, notice = EXCLUDED.notice,"
                " policy_version = EXCLUDED.policy_version, rights_fingerprint = EXCLUDED.rights_fingerprint,"
                " kept_at = now()",
                job.collection_id,
                job.source,
                job.external_id,
                job.revision or "",
                job.title if allowed else None,
                job.source_url if decision.link.allowed else None,
                dict(job.metadata) if allowed else None,
                decision.attribution,
                decision.notice,
                decision.policy_version,
                decision.fingerprint,
            )
