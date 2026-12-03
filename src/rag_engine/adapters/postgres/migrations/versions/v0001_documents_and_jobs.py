"""Collections, documents, versions, chunks and jobs."""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_UP = [
    """
    CREATE TABLE collections (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        name text NOT NULL UNIQUE CHECK (name <> ''),
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE documents (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        collection_id uuid NOT NULL REFERENCES collections (id),
        source text NOT NULL CHECK (source <> ''),
        external_id text NOT NULL CHECK (external_id <> ''),
        latest_version_id uuid,
        latest_observed_at timestamptz,
        active_version_id uuid,
        deleted_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (collection_id, source, external_id)
    )
    """,
    """
    CREATE TABLE document_versions (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        document_id uuid NOT NULL REFERENCES documents (id) ON DELETE CASCADE,
        content_hash text NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
        parser_version text NOT NULL,
        chunker_version text NOT NULL,
        title text NOT NULL DEFAULT '',
        object_key text,
        status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'ready', 'failed')),
        failure text,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (document_id, content_hash, parser_version, chunker_version),
        UNIQUE (document_id, id)
    )
    """,
    # A document can only point at its own versions.
    """
    ALTER TABLE documents
        ADD FOREIGN KEY (id, latest_version_id) REFERENCES document_versions (document_id, id),
        ADD FOREIGN KEY (id, active_version_id) REFERENCES document_versions (document_id, id)
    """,
    """
    CREATE TABLE chunks (
        id text PRIMARY KEY,
        version_id uuid NOT NULL REFERENCES document_versions (id) ON DELETE CASCADE,
        ordinal integer NOT NULL CHECK (ordinal >= 0),
        content text NOT NULL CHECK (content <> ''),
        section text NOT NULL DEFAULT '',
        page_start integer CHECK (page_start >= 1),
        page_end integer CHECK (page_end >= page_start),
        UNIQUE (version_id, ordinal)
    )
    """,
    """
    CREATE TABLE jobs (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        kind text NOT NULL CHECK (kind <> ''),
        idempotency_key text NOT NULL UNIQUE CHECK (idempotency_key <> ''),
        payload jsonb NOT NULL,
        state text NOT NULL DEFAULT 'queued'
            CHECK (state IN ('queued', 'running', 'succeeded', 'dead')),
        attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        max_attempts integer NOT NULL CHECK (max_attempts >= 1),
        run_after timestamptz NOT NULL DEFAULT now(),
        lease_token uuid,
        lease_expires_at timestamptz,
        last_error text,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        CHECK ((state = 'running') = (lease_token IS NOT NULL)),
        CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL))
    )
    """,
    # Only unfinished jobs are searched, so history does not slow claiming down.
    "CREATE INDEX jobs_claimable ON jobs (run_after, created_at) WHERE state IN ('queued', 'running')",
]


def upgrade() -> None:
    for statement in _UP:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE jobs, chunks, document_versions, documents, collections CASCADE")
