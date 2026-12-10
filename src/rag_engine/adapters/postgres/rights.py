"""Rights decisions in PostgreSQL."""

from collections.abc import Sequence
from datetime import datetime

from rag_engine.adapters.postgres.database import Database
from rag_engine.engine.core.rights import (
    Action,
    ChangeKind,
    Key,
    Pending,
    RightsChange,
    RightsDecision,
    decision_from_dict,
    decision_to_dict,
)

_UPSERT = """
INSERT INTO document_rights
    (source, external_id, revision, status, licence_uri, policy_version, fingerprint, verified_at,
     decision, pending_actions)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::text[])
ON CONFLICT (source, external_id, revision) DO UPDATE SET
    status = EXCLUDED.status, licence_uri = EXCLUDED.licence_uri,
    policy_version = EXCLUDED.policy_version, fingerprint = EXCLUDED.fingerprint,
    verified_at = EXCLUDED.verified_at, decision = EXCLUDED.decision, updated_at = now(),
    pending_actions = ARRAY(
        SELECT DISTINCT a FROM unnest(document_rights.pending_actions || EXCLUDED.pending_actions) AS a
    )
WHERE document_rights.verified_at <= EXCLUDED.verified_at
RETURNING 1
"""


class RightsStore:
    """Implements `RightsRegistry`. A missing revision is stored as the empty string."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def get(self, source: str, external_id: str, revision: str | None) -> RightsDecision | None:
        async with self._database.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT decision FROM document_rights "
                "WHERE source = $1 AND external_id = $2 AND revision = $3",
                source,
                external_id,
                revision or "",
            )
        return decision_from_dict(row["decision"]) if row else None

    async def record(self, decision: RightsDecision, change: RightsChange) -> None:
        """The decision, its history entry and the actions it requires, in one transaction.

        An older verification never replaces a newer one."""
        revision = decision.revision or ""
        async with self._database.transaction() as connection:
            accepted = await connection.fetchval(
                _UPSERT,
                decision.source,
                decision.external_id,
                revision,
                decision.status.value,
                decision.licence_uri,
                decision.policy_version,
                decision.fingerprint,
                decision.verified_at,
                decision_to_dict(decision),
                [a.value for a in change.actions],
            )
            if accepted is not None and change.kind is not ChangeKind.UNCHANGED:
                await connection.execute(
                    "INSERT INTO rights_events (source, external_id, revision, kind, licence_before,"
                    " licence_after, revoked, granted, policy_version, fingerprint)"
                    " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
                    decision.source,
                    decision.external_id,
                    revision,
                    change.kind.value,
                    change.licence_before,
                    change.licence_after,
                    sorted(u.value for u in change.revoked),
                    sorted(u.value for u in change.granted),
                    decision.policy_version,
                    decision.fingerprint,
                )

    async def pending(self, limit: int = 100) -> Sequence[Pending]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT source, external_id, revision, pending_actions FROM document_rights "
                "WHERE cardinality(pending_actions) > 0 ORDER BY updated_at LIMIT $1",
                limit,
            )
        return [
            Pending(
                r["source"],
                r["external_id"],
                r["revision"] or None,
                tuple(Action(a) for a in r["pending_actions"]),
            )
            for r in rows
        ]

    async def complete(self, pending: Pending) -> None:
        """Remove exactly these actions; ones added since stay."""
        async with self._database.transaction() as connection:
            await connection.execute(
                "UPDATE document_rights SET pending_actions = ARRAY("
                " SELECT a FROM unnest(pending_actions) AS a WHERE a <> ALL($4::text[])) "
                "WHERE source = $1 AND external_id = $2 AND revision = $3",
                pending.source,
                pending.external_id,
                pending.revision or "",
                [a.value for a in pending.actions],
            )

    async def due(self, source: str, verified_before: datetime, limit: int) -> Sequence[Key]:
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT source, external_id, revision FROM document_rights "
                "WHERE source = $1 AND verified_at < $2 ORDER BY verified_at LIMIT $3",
                source,
                verified_before,
                limit,
            )
        return [Key(r["source"], r["external_id"], r["revision"] or None) for r in rows]

    async def history(
        self, source: str, external_id: str, revision: str | None
    ) -> list[tuple[str, str | None]]:
        """(kind, licence after) for each change, oldest first."""
        async with self._database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT kind, licence_after FROM rights_events "
                "WHERE source = $1 AND external_id = $2 AND revision = $3 ORDER BY id",
                source,
                external_id,
                revision or "",
            )
        return [(r["kind"], r["licence_after"]) for r in rows]
