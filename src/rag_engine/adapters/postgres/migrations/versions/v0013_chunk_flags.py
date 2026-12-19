"""What a chunk's text may and may not be used for: the chunker's flags, kept with the chunk.

`ocr-numbers-unverified` means the chunk was read by OCR and holds digits. The search index copies it, search
results carry it, and answer generation must not rest a numerical claim on such a chunk. Existing chunks get
no flags; a document processed by an older chunker is found by `process reprocess` and redone.
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE chunks ADD COLUMN flags text[] NOT NULL DEFAULT '{}'")


def downgrade() -> None:
    op.execute("ALTER TABLE chunks DROP COLUMN flags")
