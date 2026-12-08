"""Safe reassignment of a collection to another trust group.

A collection remembers the group it left until that group's copy has been removed, and every
audit row says where a collection came from.
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_NAME = "'^[a-z][a-z0-9-]{0,30}$'"
_CHECK = f"CHECK (previous_trust_group ~ {_NAME})"


def upgrade() -> None:
    op.execute(
        f"ALTER TABLE collections ADD COLUMN previous_trust_group text CHECK (previous_trust_group ~ {_NAME})"
    )
    op.execute(f"ALTER TABLE storage_audit ADD COLUMN previous_trust_group text {_CHECK}")


def downgrade() -> None:
    op.execute("ALTER TABLE storage_audit DROP COLUMN previous_trust_group")
    op.execute("ALTER TABLE collections DROP COLUMN previous_trust_group")
