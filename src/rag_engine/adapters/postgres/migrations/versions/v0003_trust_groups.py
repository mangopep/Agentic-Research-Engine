"""Trust groups of collections, and who changed them.

Existing collections get no group: access is never granted by a migration.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE collections ADD COLUMN trust_group text CHECK (trust_group ~ '^[a-z][a-z0-9-]{0,30}$')"
    )
    # No foreign key: the record of a change outlives the collection.
    op.execute(
        """
        CREATE TABLE storage_audit (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            at timestamptz NOT NULL DEFAULT now(),
            action text NOT NULL,
            collection_id uuid,
            trust_group text NOT NULL,
            actor text NOT NULL
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE storage_audit")
    op.execute("ALTER TABLE collections DROP COLUMN trust_group")
