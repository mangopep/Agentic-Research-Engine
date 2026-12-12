"""Historical backfill runs, and an audit of administrative recovery acts.

One row per window of a backfill, so each has its own progress, state and checkpoint key. The counts
are informational: the window's checkpoint (in `source_checkpoints`, under its own key, never the
incremental one) is what says where reading continues. `admin_audit` records who did what to a
checkpoint and why; it holds identifiers and a short reason only.
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE backfill_runs (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            source text NOT NULL CHECK (source <> ''),
            collection_id uuid NOT NULL REFERENCES collections (id),
            window_key text NOT NULL CHECK (window_key <> ''),
            categories text[] NOT NULL,
            window_start timestamptz NOT NULL,
            window_end timestamptz NOT NULL CHECK (window_end > window_start),
            state text NOT NULL DEFAULT 'running'
                CHECK (state IN ('running', 'completed', 'cancelled', 'failed')),
            cancel_requested boolean NOT NULL DEFAULT false,
            passes integer NOT NULL DEFAULT 0,
            created bigint NOT NULL DEFAULT 0,
            existing bigint NOT NULL DEFAULT 0,
            rejected bigint NOT NULL DEFAULT 0,
            last_error text NOT NULL DEFAULT '' CHECK (char_length(last_error) <= 64),
            requested_by text NOT NULL CHECK (requested_by <> ''),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            UNIQUE (source, collection_id, window_key)
        )
        """
    )
    op.execute("CREATE INDEX backfill_runs_open ON backfill_runs (state) WHERE state <> 'completed'")
    op.execute(
        """
        CREATE TABLE admin_audit (
            id bigserial PRIMARY KEY,
            at timestamptz NOT NULL DEFAULT now(),
            action text NOT NULL CHECK (action <> ''),
            source text NOT NULL,
            collection_id uuid,
            subject text NOT NULL,
            actor text NOT NULL CHECK (actor <> ''),
            reason text NOT NULL CHECK (char_length(reason) <= 200)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE admin_audit")
    op.execute("DROP TABLE backfill_runs")
