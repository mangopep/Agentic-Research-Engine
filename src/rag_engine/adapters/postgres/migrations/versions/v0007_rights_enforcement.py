"""What enforcing rights needs from the document model.

A version remembers the source's own label for its revision, so the rights of one revision can be
found. A version whose rights were withdrawn keeps its row and loses its stored object. Descriptive
metadata is kept apart, per revision, with the notice and attribution that go with it.
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE document_versions ADD COLUMN source_revision text")
    op.execute("ALTER TABLE document_versions DROP CONSTRAINT document_versions_status_check")
    op.execute(
        "ALTER TABLE document_versions ADD CONSTRAINT document_versions_status_check "
        "CHECK (status IN ('pending', 'ready', 'failed', 'withdrawn'))"
    )
    op.execute("CREATE INDEX document_versions_revision ON document_versions (document_id, source_revision)")
    op.execute(
        """
        CREATE TABLE document_metadata (
            collection_id uuid NOT NULL REFERENCES collections (id),
            source text NOT NULL,
            external_id text NOT NULL,
            revision text NOT NULL,            -- '' when the source has no revisions
            title text,
            source_url text,
            metadata jsonb,                    -- null where the source's terms do not allow keeping it
            attribution text,
            notice text,
            policy_version text NOT NULL,
            rights_fingerprint text NOT NULL,
            kept_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (collection_id, source, external_id, revision)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE document_metadata")
    op.execute("DROP INDEX document_versions_revision")
    op.execute("UPDATE document_versions SET status = 'failed' WHERE status = 'withdrawn'")
    op.execute("ALTER TABLE document_versions DROP CONSTRAINT document_versions_status_check")
    op.execute(
        "ALTER TABLE document_versions ADD CONSTRAINT document_versions_status_check "
        "CHECK (status IN ('pending', 'ready', 'failed'))"
    )
    op.execute("ALTER TABLE document_versions DROP COLUMN source_revision")
