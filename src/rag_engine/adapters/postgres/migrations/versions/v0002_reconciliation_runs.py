"""Results of storage reconciliation, so that they outlive the process that ran it."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE reconciliation_runs (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            removed integer NOT NULL,
            missing integer NOT NULL,
            discarded integer NOT NULL,
            skipped integer NOT NULL,
            failed integer NOT NULL,
            finished_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE reconciliation_runs")
