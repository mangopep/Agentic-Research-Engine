"""Where each source's discovery continues, per collection.

A checkpoint moves in the same transaction that creates the jobs it covers, by compare-and-set,
so two discoveries cannot both advance it and a crash cannot move it past work that was not made.
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE source_checkpoints (
            source text NOT NULL,
            collection_id uuid NOT NULL REFERENCES collections (id),
            value text NOT NULL,
            generation bigint NOT NULL DEFAULT 1,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (source, collection_id)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE source_checkpoints")
