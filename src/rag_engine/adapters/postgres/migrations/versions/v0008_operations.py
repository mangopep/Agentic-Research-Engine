"""Failures of scheduled tasks, kept durably.

A scheduler reports each failed try of a task once: the same report arriving again changes
nothing. A failure stays open until a later run of the same task succeeds. Nothing free-form is
stored, only identifiers and a short reason, so a failure record cannot carry document content or
credentials.
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE task_failures (
            id bigserial PRIMARY KEY,
            dag_id text NOT NULL CHECK (dag_id <> ''),
            task_id text NOT NULL CHECK (task_id <> ''),
            run_id text NOT NULL CHECK (run_id <> ''),
            try_number integer NOT NULL CHECK (try_number >= 0),
            reason text NOT NULL CHECK (char_length(reason) <= 64),
            correlation_id text NOT NULL,
            state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'resolved')),
            occurred_at timestamptz NOT NULL DEFAULT now(),
            resolved_at timestamptz,
            UNIQUE (dag_id, task_id, run_id, try_number),
            CHECK ((state = 'resolved') = (resolved_at IS NOT NULL))
        )
        """
    )
    op.execute("CREATE INDEX task_failures_open ON task_failures (dag_id, task_id) WHERE state = 'open'")


def downgrade() -> None:
    op.execute("DROP TABLE task_failures")
