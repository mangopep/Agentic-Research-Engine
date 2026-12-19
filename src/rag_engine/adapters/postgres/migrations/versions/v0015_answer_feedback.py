"""A person's rating of an answer, tied to its trace (and so to its model calls and prompt version)."""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE answer_feedback (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            trace_id text NOT NULL CHECK (char_length(trace_id) BETWEEN 1 AND 100),
            rating text NOT NULL CHECK (rating IN ('helpful', 'not-helpful', 'wrong', 'unsupported')),
            note text NOT NULL DEFAULT '' CHECK (char_length(note) <= 2000),
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX answer_feedback_trace ON answer_feedback (trace_id)")


def downgrade() -> None:
    op.execute("DROP TABLE answer_feedback")
