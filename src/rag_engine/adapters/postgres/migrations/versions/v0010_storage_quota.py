"""Byte quotas: a collection may be given a limit on the content it stores.

`size_bytes` on a version is the size of its stored object. Versions recorded before this migration
have 0, meaning unknown, so usage is under-counted for them until `recount_sizes` fills the figure
from the store. A quota of NULL means no limit.
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE collections ADD COLUMN max_bytes bigint CHECK (max_bytes > 0)")
    op.execute(
        "ALTER TABLE document_versions "
        "ADD COLUMN size_bytes bigint NOT NULL DEFAULT 0 CHECK (size_bytes >= 0)"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE document_versions DROP COLUMN size_bytes")
    op.execute("ALTER TABLE collections DROP COLUMN max_bytes")
