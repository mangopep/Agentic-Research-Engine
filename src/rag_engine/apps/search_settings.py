"""The search index's address and accounts, from the settings."""

from rag_engine.adapters.opensearch.index import OpenSearchConfig
from rag_engine.apps.config import Settings


def index_config(settings: Settings, *, writer: bool) -> OpenSearchConfig | None:
    """The indexing account (`writer`) or the read-only search account; None when no index is configured."""
    password = settings.opensearch_indexer_password if writer else settings.opensearch_searcher_password
    if not settings.opensearch_url or password is None:
        return None
    return OpenSearchConfig(
        url=settings.opensearch_url,
        username=settings.opensearch_indexer_user if writer else settings.opensearch_searcher_user,
        password=password.get_secret_value(),
        ca_file=str(settings.opensearch_ca_file) if settings.opensearch_ca_file else None,
    )
