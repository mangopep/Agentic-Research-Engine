"""Vectors of chunks, one per chunk and embedding model.

A vector is only meaningful with the model that made it, so the model's identity (its name and the server's
digest of it) is part of the key: embedding again with another model adds rows, it never replaces or mixes.
`vector` holds exactly `dimension` numbers. The search index will read these rows.
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE chunk_embeddings (
            chunk_id text NOT NULL REFERENCES chunks (id) ON DELETE CASCADE,
            model text NOT NULL CHECK (model <> ''),
            dimension integer NOT NULL CHECK (dimension > 0),
            vector real[] NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (chunk_id, model),
            CHECK (cardinality(vector) = dimension)
        )
        """
    )
    op.execute("CREATE INDEX chunk_embeddings_by_model ON chunk_embeddings (model)")


def downgrade() -> None:
    op.execute("DROP TABLE chunk_embeddings")
