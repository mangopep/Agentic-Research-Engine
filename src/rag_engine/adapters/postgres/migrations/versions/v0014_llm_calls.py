"""A record of every language-model call, without the prompt's text (see engine/core/llm_calls.py)."""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE llm_calls (
            id uuid PRIMARY KEY,
            trace_id text NOT NULL CHECK (char_length(trace_id) BETWEEN 1 AND 100),
            purpose text NOT NULL CHECK (char_length(purpose) BETWEEN 1 AND 40),
            model text NOT NULL CHECK (char_length(model) <= 200),
            prompt_id text CHECK (char_length(prompt_id) <= 64),
            prompt_version integer CHECK (prompt_version >= 1),
            prompt_sha256 text CHECK (prompt_sha256 ~ '^[0-9a-f]{64}$'),
            started_at timestamptz NOT NULL,
            seconds double precision NOT NULL CHECK (seconds >= 0),
            prompt_tokens integer NOT NULL DEFAULT 0 CHECK (prompt_tokens >= 0),
            completion_tokens integer NOT NULL DEFAULT 0 CHECK (completion_tokens >= 0),
            finish_reason text NOT NULL DEFAULT '',
            status text NOT NULL CHECK (status IN ('ok', 'error')),
            error text NOT NULL DEFAULT '' CHECK (char_length(error) <= 500),
            details jsonb NOT NULL DEFAULT '{}'::jsonb
        )
        """
    )
    op.execute("CREATE INDEX llm_calls_trace ON llm_calls (trace_id)")
    op.execute("CREATE INDEX llm_calls_started ON llm_calls (started_at)")


def downgrade() -> None:
    op.execute("DROP TABLE llm_calls")
