"""The question-answering stack as one dependency of the API: models, search, prompts and the services.

It is built when the API starts and needs the Ollama server, the search index (read account only) and
PostgreSQL. Without them the API still serves health and listings, and every question answers 503 saying
what is missing, instead of the process refusing to start.
"""

import asyncio
import importlib.util
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from rag_engine.adapters.crossencoder.rerank import CrossEncoderReranker
from rag_engine.adapters.langfuse import BackgroundExport, LangfuseExporter, TeeLog
from rag_engine.adapters.ollama import OllamaEmbeddings
from rag_engine.adapters.ollama.chat import OllamaChat
from rag_engine.adapters.ollama.rerank import OllamaReranker
from rag_engine.adapters.ollama.support import OllamaSupportJudge
from rag_engine.adapters.opensearch.index import OpenSearchIndex
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.catalog import Catalog
from rag_engine.adapters.postgres.index_source import PostgresPassageStore
from rag_engine.adapters.postgres.llm_calls import PostgresLlmCallLog
from rag_engine.adapters.postgres.metadata import MetadataStore
from rag_engine.adapters.postgres.rights import RightsStore
from rag_engine.adapters.prompt_files import load_directory
from rag_engine.apps.config import Settings
from rag_engine.apps.search_settings import index_config
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core.embedding import Embedded
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    InvalidInputError,
    NotFoundError,
    OverloadedError,
)
from rag_engine.engine.core.indexing import AccessScope
from rag_engine.engine.core.llm_calls import LlmCallLog
from rag_engine.engine.core.observe import NullObserver, Observer
from rag_engine.engine.core.retrieval import FAST, PRECISE, Passage, RerankProfile
from rag_engine.engine.core.rights import RightsPolicy
from rag_engine.engine.services.answering import AnswerService, AnswerSettings
from rag_engine.engine.services.embedder import Embedder
from rag_engine.engine.services.retrieval import Retriever
from rag_engine.engine.services.rights import ContentRights
from rag_engine.engine.services.rights_sink import DocumentDeletionSink
from rag_engine.engine.services.upload import UploadService, UploadSource
from rag_engine.engine.services.vault import DocumentVault

log = logging.getLogger("rag_engine.research")


class _QueryEmbedder:
    def __init__(self, provider: OllamaEmbeddings) -> None:
        from rag_engine.engine.core.embedding import EmbeddingLimits

        self._embedder = Embedder(provider, EmbeddingLimits(max_items=16, max_tokens=8192))
        self.model_identity = provider.model.identity

    async def embed_query(self, text: str) -> Embedded:
        return await self._embedder.embed_query(text)


class Research:
    """A dependency in the API's sense (`name`, `open`, `check`, `close`), plus what the routes call."""

    name = "research"

    def __init__(self, settings: Settings, database: Database, observer: Observer | None = None) -> None:
        self._settings, self._database = settings, database
        self.observer = observer or NullObserver()
        self._export: BackgroundExport | None = None
        self._warmup: asyncio.Task[None] | None = None
        self.catalog = Catalog(database)
        self.passages: PostgresPassageStore | None = None
        self.retriever: Retriever | None = None
        self.answers: AnswerService | None = None
        self.uploads: UploadService | None = None
        self._stores: GroupStores | None = None
        self.model_identity = ""
        self.chat_identity = ""
        self.missing: list[str] = []
        self._provider: OllamaEmbeddings | None = None
        self._chat: OllamaChat | None = None
        self._index: OpenSearchIndex | None = None
        self._ledger: LlmCallLog = PostgresLlmCallLog(database)
        self._langfuse = self._open_langfuse(settings)
        limits = settings.limits
        self._slots = asyncio.Semaphore(limits.max_concurrent_model_calls)
        self._queue_limit = limits.max_concurrent_model_calls * 4
        self._waiting = 0

    async def open(self) -> None:
        s = self._settings
        self._open_uploads()
        config = index_config(s, writer=False)
        ollama_url = s.ollama_url
        if config is None:
            self.missing.append("the search index (RAG_OPENSEARCH_URL and the searcher account)")
        if not ollama_url:
            self.missing.append("the model server (RAG_OLLAMA_URL)")
        if config is None or not ollama_url:
            log.warning("questions cannot be answered", extra={"missing": self.missing})
            return
        try:
            self._provider = await OllamaEmbeddings.connect(
                ollama_url, s.embedding_model, document_prefix=s.embedding_document_prefix,
                query_prefix=s.embedding_query_prefix,
            )  # fmt: skip
            self._chat = OllamaChat(ollama_url, read_timeout=300)
            self.chat_identity = await self._chat.identity(s.chat_model)
        except DependencyUnavailableError as error:
            self.missing.append(f"the model server ({error.detail})")
            await self.close()
            return
        except Exception as error:  # a model that is not pulled: say which, and keep the API up
            self.missing.append(str(getattr(error, "detail", error))[:200])
            await self.close()
            return
        self.model_identity = self._provider.model.identity
        self._index = OpenSearchIndex(config, self._provider.model)
        self.passages = PostgresPassageStore(self._database)
        profiles = {
            PRECISE: RerankProfile(
                OllamaReranker(self._chat, s.chat_model),
                s.rerank_precise_pool,
                s.rerank_precise_timeout_seconds,
            )
        }
        fast = self._fast_reranker(s)
        if fast is not None:
            profiles[FAST] = RerankProfile(fast, s.rerank_fast_pool, s.rerank_fast_timeout_seconds)
        self.retriever = Retriever(
            self._index,
            self.passages,
            _QueryEmbedder(self._provider),
            profiles=profiles,
            candidates=50,
            observer=self.observer,
        )
        self.answers = AnswerService(
            self.retriever,
            self._chat,
            load_directory(s.prompts_dir),
            AnswerSettings(
                s.chat_model, prompt_version=s.answer_prompt_version, check_support=s.check_support
            ),
            judge=OllamaSupportJudge(self._chat, s.chat_model, threshold=s.support_threshold),
            calls=self._ledger_with_export(),
            observer=self.observer,
        )

    @staticmethod
    def _open_langfuse(s: Settings) -> LangfuseExporter | None:
        if not (s.langfuse_url and s.langfuse_public_key and s.langfuse_secret_key):
            return None
        return LangfuseExporter(
            s.langfuse_url, s.langfuse_public_key.get_secret_value(), s.langfuse_secret_key.get_secret_value()
        )

    def _ledger_with_export(self) -> LlmCallLog:
        """The PostgreSQL ledger, and Langfuse as a background view of it when one is configured."""
        if self._langfuse is None:
            return self._ledger
        self._export = BackgroundExport(self._langfuse)
        return TeeLog(self._ledger, self._export)

    def _fast_reranker(self, s: Settings) -> CrossEncoderReranker | None:
        """The cross-encoder, or None when the `rerank` extra is not installed: "fast" is then unavailable and
        says so. The model loads in the background (the first start downloads it), so the API is ready at
        once; until it has loaded, "fast" requests are told it is still loading and keep the fused order."""
        if importlib.util.find_spec("fastembed") is None:
            log.warning("fast reranking is not available: the 'rerank' extra is not installed")
            return None
        reranker = CrossEncoderReranker(
            s.rerank_fast_model, cache_dir=str(s.rerank_cache_dir) if s.rerank_cache_dir else None
        )
        reranker.warm()
        self._warmup = asyncio.create_task(asyncio.to_thread(self._load_fast, reranker))
        return reranker

    @staticmethod
    def _load_fast(reranker: CrossEncoderReranker) -> None:
        try:
            seconds = reranker.load()
            log.info("fast reranker loaded", extra={"seconds": seconds})
        except DependencyFailedError as error:
            reranker._warming = False
            log.warning("fast reranking is not available", extra={"reason": error.detail})

    def rerank_states(self) -> dict[str, str]:
        """For the Health page: whether each profile can be used now."""
        fast = self.retriever.profile(FAST) if self.retriever else None
        state = (
            "unavailable"
            if fast is None
            else ("ready" if getattr(fast.reranker, "loaded", True) else "loading")
        )
        return {"fast": state, "precise": "ready" if self.retriever else "unavailable"}

    def _open_uploads(self) -> None:
        """Uploads need the object store; without it the route says so instead of failing late."""
        documents = DocumentStore(self._database)
        stores = GroupStores.from_settings(self._settings, documents)
        if stores is None:
            return
        self._stores = stores
        rights = ContentRights(
            RightsPolicy(),
            RightsStore(self._database),
            DocumentDeletionSink(documents, stores, None),
            commercial=self._settings.commercial_deployment,
        )
        self.uploads = UploadService(
            rights, DocumentVault(stores, documents), MetadataStore(self._database), UploadSource()
        )

    async def check(self) -> None:
        if self.missing or self._chat is None or self._index is None:
            raise DependencyUnavailableError("; ".join(self.missing) or "not started")
        await self._chat.identity(self._settings.chat_model)
        if not await self._index.readable():  # with the search account, which may only read
            raise DependencyUnavailableError("the search index has no passages yet")

    async def close(self) -> None:
        for closer in (self._chat, self._provider, self._index):
            if closer is not None:
                try:
                    await closer.aclose()
                except Exception:
                    log.debug("a client did not close cleanly", exc_info=True)
        self._chat = self._provider = self._index = None
        if self._export is not None:
            await self._export.aclose()
        if self._langfuse is not None:
            await self._langfuse.aclose()
        self._export = self._langfuse = None
        if self._stores is not None:
            await self._stores.close()
            self._stores = None

    def check_capacity(self) -> None:
        """A request that would wait behind too many others is refused at once, with a time to come
        back, instead of holding a connection until it times out."""
        if self._waiting >= self._queue_limit:
            raise OverloadedError("too many questions are waiting for the model", retry_after_seconds=30)

    @asynccontextmanager
    async def model_slot(self) -> AsyncIterator[None]:
        """One of the few places a model call may run at once, entered by a request that has been admitted."""
        self.check_capacity()
        self._waiting += 1
        try:
            async with self._slots:
                yield
        finally:
            self._waiting -= 1

    def require(self) -> tuple[Retriever, AnswerService, PostgresPassageStore]:
        if self.retriever is None or self.answers is None or self.passages is None:
            raise DependencyUnavailableError("questions cannot be answered now: " + "; ".join(self.missing))
        return self.retriever, self.answers, self.passages

    async def scope(
        self,
        collection: str | UUID | None,
        documents: list[UUID] | None = None,
        allowed: frozenset[str] | None = None,
    ) -> AccessScope:
        """The collections a question may use. A name or id is checked against the catalog; none given means
        every collection, which is what a single-user local installation wants."""
        known = [c for c in await self.catalog.collections() if allowed is None or c.name in allowed]
        if collection is None:
            chosen = {c.id for c in known}
        else:
            chosen = {c.id for c in known if c.id == collection or c.name == str(collection)}
            if not chosen:
                raise NotFoundError(f"there is no collection {collection}")
        if not chosen:
            raise InvalidInputError("there are no collections to search yet")
        wanted = set(documents or ())
        if wanted and await self.catalog.existing_documents(sorted(wanted), sorted(chosen)) != wanted:
            # One answer for a document that does not exist, one that was deleted and one in a collection the
            # caller may not use: a comparison of "two papers" that silently saw one would be wrong, and the
            # difference between the three cases would say what exists.
            raise NotFoundError("there is no such document")
        return AccessScope(frozenset(chosen), frozenset(wanted))

    async def passage(self, chunk_id: str, allowed: frozenset[str] | None = None) -> Passage:
        _, _, passages = self.require()
        scope = await self.scope(None, allowed=allowed)
        found = await passages.passages(scope, self.model_identity, [chunk_id])
        if not found:
            raise NotFoundError("there is no such passage, or it can no longer be read")
        return found[0]
