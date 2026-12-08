"""What each document revision's rights allow, and how that changed.

`document_rights` holds the current decision for each (source, document, revision), with the
downstream actions still to be applied. `rights_events` is append-only history.
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE document_rights (
            source text NOT NULL,
            external_id text NOT NULL,
            revision text NOT NULL,           -- '' when the source has no revisions
            status text NOT NULL,
            licence_uri text,
            policy_version text NOT NULL,
            fingerprint text NOT NULL,
            verified_at timestamptz NOT NULL,
            decision jsonb NOT NULL,
            pending_actions text[] NOT NULL DEFAULT '{}',
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (source, external_id, revision)
        )
        """
    )
    op.execute("CREATE INDEX document_rights_due ON document_rights (source, verified_at)")
    op.execute(
        "CREATE INDEX document_rights_pending ON document_rights (source) "
        "WHERE cardinality(pending_actions) > 0"
    )
    op.execute(
        """
        CREATE TABLE rights_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            at timestamptz NOT NULL DEFAULT now(),
            source text NOT NULL,
            external_id text NOT NULL,
            revision text NOT NULL,
            kind text NOT NULL,
            licence_before text,
            licence_after text,
            revoked text[] NOT NULL DEFAULT '{}',
            granted text[] NOT NULL DEFAULT '{}',
            policy_version text NOT NULL,
            fingerprint text NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX rights_events_document ON rights_events (source, external_id, revision, id)")


def downgrade() -> None:
    op.execute("DROP TABLE rights_events")
    op.execute("DROP TABLE document_rights")
