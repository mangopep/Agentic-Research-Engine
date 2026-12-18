"""A record of every backup and restore drill, so monitoring does not depend on the process that ran it.

A scheduled backup runs once a day on the host and is gone when it ends. Its outcome is written here
instead of being pushed to a service that must be running: the worker reads this table and exports the
gauges, so a restart of any process loses nothing. A run is `running` while it works and keeps its
heartbeat fresh; the next run (which holds the lock, so no other can be alive) marks one still `running`
as `interrupted`. `verified` means the dump and every object were checked against the manifest (a backup)
or the restored database and objects were checked against it (a restore drill).
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE backup_runs (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            kind text NOT NULL CHECK (kind IN ('backup', 'restore-drill')),
            state text NOT NULL DEFAULT 'running'
                CHECK (state IN ('running', 'succeeded', 'failed', 'interrupted')),
            backup_name text NOT NULL DEFAULT '' CHECK (char_length(backup_name) <= 80),
            started_at timestamptz NOT NULL DEFAULT now(),
            heartbeat_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            duration_seconds double precision CHECK (duration_seconds >= 0),
            objects bigint CHECK (objects >= 0),
            object_bytes bigint CHECK (object_bytes >= 0),
            dump_bytes bigint CHECK (dump_bytes >= 0),
            verified boolean NOT NULL DEFAULT false,
            error text NOT NULL DEFAULT '' CHECK (char_length(error) <= 500),
            CHECK ((state = 'running') = (finished_at IS NULL))
        )
        """
    )
    op.execute("CREATE INDEX backup_runs_by_kind ON backup_runs (kind, started_at DESC)")


def downgrade() -> None:
    op.execute("DROP TABLE backup_runs")
