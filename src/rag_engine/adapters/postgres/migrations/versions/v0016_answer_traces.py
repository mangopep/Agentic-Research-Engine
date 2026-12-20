"""Who asked each question, and which collections the answer used, so that feedback can be checked.

Feedback used to take any trace id from any signed-in client. A rating is accepted now only from the person
the answer was made for, and only while that person may still use every collection the answer drew on. The
unique index allows one rating per person per answer (a second replaces the first), so a client cannot stack
ratings. Ratings written before this migration carry no author; they are kept, marked, never attributed.
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE answer_traces (
            trace_id text PRIMARY KEY CHECK (char_length(trace_id) BETWEEN 1 AND 100),
            principal text NOT NULL CHECK (char_length(principal) BETWEEN 1 AND 60),
            collection_ids uuid[] NOT NULL CHECK (cardinality(collection_ids) >= 1),
            kind text NOT NULL CHECK (kind IN ('answer', 'compare')),
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX answer_traces_created ON answer_traces (created_at)")
    op.execute(
        "ALTER TABLE answer_feedback ADD COLUMN principal text NOT NULL DEFAULT 'unattributed' "
        "CHECK (char_length(principal) BETWEEN 1 AND 60)"
    )
    op.execute(
        "CREATE UNIQUE INDEX answer_feedback_one_per_author ON answer_feedback (trace_id, principal) "
        "WHERE principal <> 'unattributed'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX answer_feedback_one_per_author")
    op.execute("ALTER TABLE answer_feedback DROP COLUMN principal")
    op.execute("DROP TABLE answer_traces")
