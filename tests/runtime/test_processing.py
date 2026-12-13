# ruff: noqa: PT018
"""The processing stage: a stored version becomes chunks and vectors, and what cannot be trusted is refused.

Real extractors, the real chunker and embedder, and fakes for the object store, the record of documents and
the model, so that every outcome and failure can be produced exactly. The real services are used by the
integration tests and the acceptance run."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
from test_pdf import FILLER, make_pdf, prose

from rag_engine.adapters.jats import JatsExtractor
from rag_engine.adapters.pdf import PdfExtractor
from rag_engine.engine.core.embedding import EmbeddingModel
from rag_engine.engine.core.errors import (
    DependencyUnavailableError,
    IntegrityError,
    InvalidInputError,
    PayloadTooLargeError,
)
from rag_engine.engine.core.extraction import ExtractedDocument
from rag_engine.engine.core.jobs import Job
from rag_engine.engine.core.processing import Outcome, ProcessedChunk, VersionToProcess
from rag_engine.engine.core.storage import ObjectRef, StoreRole
from rag_engine.engine.services.chunker import ApproximateTokenizer, Chunker
from rag_engine.engine.services.embedder import Embedder
from rag_engine.engine.services.processing import ProcessingHandler, read_bounded, sniff

COLLECTION, DOCUMENT = uuid4(), uuid4()


def model(**changes: Any) -> EmbeddingModel:
    values: dict[str, Any] = {
        "name": "test-embed",
        "revision": "sha256:abc",
        "dimension": 8,
        "max_input_tokens": 800,
        "tokenizer": ApproximateTokenizer(),
        "normalised": True,
    }
    return EmbeddingModel(**(values | changes))


class Provider:
    """Unit vectors from a hash of the text: the same text always gives the same vector."""

    def __init__(self, m: EmbeddingModel, broken: str = "") -> None:
        self.model, self.broken = m, broken

    async def embed(self, texts: Sequence[str], kind: Any) -> list[list[float]]:
        if self.broken == "down":
            raise DependencyUnavailableError("the model server is not reachable")
        out = []
        for text in texts:
            raw = hashlib.sha256(text.encode()).digest()[: self.model.dimension]
            vector = [(b + 1) / 256 for b in raw]
            length = sum(x * x for x in vector) ** 0.5
            out.append([x / length for x in vector])
        return out


SENTENCE = "The participants took part in the trial for twelve weeks and were reviewed every four weeks."


def jats() -> bytes:
    paragraphs = "".join(
        f"<p>{SENTENCE} Visit {i} found a mean change of {i}.5 mg.</p>" for i in range(1, 14)
    )
    return (
        '<?xml version="1.0"?><article article-type="research-article"><front><article-meta>'
        "<title-group><article-title>A trial of dosing</article-title></title-group>"
        "<abstract><p>We tested a dose over twelve weeks in a randomised trial of adults.</p></abstract>"
        f"</article-meta></front><body><sec><title>Methods</title>{paragraphs}</sec>"
        f"<sec><title>Results</title>{paragraphs}</sec></body></article>"
    ).encode()


def pdf() -> bytes:
    return make_pdf(
        [[(18.0, True, "Methods"), *prose(8, tag="m")], [(18.0, True, "Results"), *prose(8, tag="r")]]
    )


class Store:
    def __init__(self, content: bytes, error: Exception | None = None) -> None:
        self.content, self.error, self.reads = content, error, 0

    async def get(self, ref: ObjectRef) -> AsyncIterator[bytes]:
        self.reads += 1
        if self.error:
            raise self.error
        yield self.content


class Stores:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def for_collection(self, collection_id: UUID, role: StoreRole) -> Any:
        return self.store

    async def for_group(self, group: str, role: StoreRole) -> Any:
        return self.store


class Records:
    def __init__(self, version: VersionToProcess | None) -> None:
        self.version = version
        self.failed: list[str] = []
        self.activated: list[UUID] = []
        self.saved: list[tuple[Sequence[ProcessedChunk], dict[str, str]]] = []

    async def version_to_process(self, version_id: UUID) -> VersionToProcess | None:
        return self.version

    async def fail_version(self, version_id: UUID, reason: str) -> None:
        self.failed.append(reason)

    async def save_processed(
        self,
        version_id: UUID,
        chunks: Sequence[ProcessedChunk],
        *,
        model: str,
        parser_version: str,
        chunker_version: str,
    ) -> tuple[UUID, bool]:
        self.saved.append((chunks, {"model": model, "parser": parser_version, "chunker": chunker_version}))
        return version_id, True

    async def activate(self, document_id: UUID, version_id: UUID) -> bool:
        self.activated.append(version_id)
        return True

    async def pending_versions(self, collection_id: UUID, limit: int) -> list[UUID]:
        return []


def extract(content: bytes, kind: str) -> ExtractedDocument:
    if kind == "pdf":
        return PdfExtractor(use_tesseract=False).extract(content, "application/pdf")
    return JatsExtractor().extract(content, "application/xml")


def version(content: bytes, status: str = "pending", **changes: Any) -> VersionToProcess:
    values: dict[str, Any] = {
        "version_id": uuid4(),
        "document_id": DOCUMENT,
        "collection_id": COLLECTION,
        "object_key": f"{COLLECTION}/{hashlib.sha256(content).hexdigest()}",
        "status": status,
        "deleted": False,
    }
    return VersionToProcess(**(values | changes))


def handler(
    content: bytes,
    records: Records,
    *,
    store_error: Exception | None = None,
    provider: Provider | None = None,
) -> tuple[ProcessingHandler, Store]:
    embedding = provider or Provider(model())
    store = Store(content, store_error)
    chunker = Chunker(embedding.model.tokenizer)
    return ProcessingHandler(
        Stores(store), records, extract, chunker, Embedder(embedding), "test-embed@sha256:abc", "pypdf+jats"
    ), store


def run(h: ProcessingHandler, version_id: UUID | None = None) -> Outcome:
    job = Job(uuid4(), "process", {"version_id": str(version_id or uuid4())}, 1, 5, uuid4())
    return asyncio.run(h.handle(job))


def test_a_jats_article_becomes_chunks_with_sections_and_vectors() -> None:
    content = jats()
    records = Records(version(content))
    h, _ = handler(content, records)
    assert run(h) is Outcome.STORED
    ((chunks, meta),) = records.saved
    assert [c.ordinal for c in chunks] == list(range(len(chunks))) and len(chunks) > 2
    assert {c.section for c in chunks} >= {"Methods", "Results"}  # the heading path travels with the chunk
    assert all(len(c.vector) == 8 and c.content for c in chunks)
    assert meta["model"] == "test-embed@sha256:abc" and "jats" in meta["parser"] and meta["chunker"]
    assert not records.failed
    assert records.activated == [
        records.version.version_id if records.version else None
    ]  # visible to searches


def test_a_pdf_becomes_chunks_that_know_their_pages() -> None:
    content = pdf()
    records = Records(version(content))
    h, _ = handler(content, records)
    assert run(h) is Outcome.STORED
    ((chunks, meta),) = records.saved
    assert {c.page_start for c in chunks} == {1, 2} and all(c.page_end for c in chunks)
    assert "pypdf" in meta["parser"]


def test_the_type_comes_from_the_bytes_not_from_a_claim() -> None:
    assert sniff(pdf()) == "pdf" and sniff(jats()) == "jats" and sniff(b"\xef\xbb\xbf" + jats()) == "jats"
    assert (
        sniff(b"MZ\x90\x00 an executable") is None
        and sniff(b"") is None
        and sniff(b"<html><body>x</body></html>") is None
    )


def test_content_that_is_neither_a_pdf_nor_an_article_is_quarantined_not_retried() -> None:
    content = b"just some text that is not a document format at all " * 20
    records = Records(version(content))
    h, _ = handler(content, records)
    assert run(h) is Outcome.QUARANTINED
    assert records.failed and "neither a PDF nor a JATS article" in records.failed[0] and not records.saved


def test_a_document_the_extractor_will_not_vouch_for_is_quarantined_with_its_reasons() -> None:
    content = make_pdf([[(10.0, False, "too short")]])  # almost no text
    records = Records(version(content))
    h, _ = handler(content, records)
    assert run(h) is Outcome.QUARANTINED
    assert "quarantined:" in records.failed[0] and not records.saved


class PickyProvider(Provider):
    """Refuses any call holding a text with the word 'poison', as a model does for an over-long text."""

    async def embed(self, texts: Sequence[str], kind: Any) -> list[list[float]]:
        if any("poison" in t for t in texts):
            raise InvalidInputError("a text is longer than the embedding model accepts")
        return await super().embed(texts, kind)


def test_a_chunk_the_model_refuses_fails_the_whole_version_and_saves_nothing() -> None:
    content = jats().replace(b"Visit 3 found", b"Visit 3 poison found")
    records = Records(version(content))
    h, _ = handler(content, records, provider=PickyProvider(model()))
    assert run(h) is Outcome.REJECTED
    assert not records.saved  # never ready with part of its text missing
    # The overlap repeats a few sentences, so a refused sentence can sit in two neighbouring chunks.
    assert "embedding refused" in records.failed[0] and "(rejected)" in records.failed[0]
    assert "ordinals [" in records.failed[0] and "nothing was saved" in records.failed[0]


def test_a_model_server_that_is_down_is_retryable_and_leaves_the_version_untouched() -> None:
    content = jats()
    records = Records(version(content))
    h, _ = handler(content, records, provider=Provider(model(), broken="down"))
    with pytest.raises(DependencyUnavailableError):
        run(h)
    assert not records.failed and not records.saved  # a retry starts from the same state


def test_a_ready_version_is_not_read_or_embedded_again() -> None:
    content = jats()
    records = Records(version(content, status="ready"))
    h, store = handler(content, records)
    assert run(h) is Outcome.ALREADY
    assert store.reads == 0 and not records.saved
    assert records.activated == [
        records.version.version_id if records.version else None
    ]  # a crash may have come before this


@pytest.mark.parametrize(
    "changes",
    [{"deleted": True}, {"status": "withdrawn"}, {"object_key": None}],
    ids=["deleted", "rights withdrawn", "no content"],
)
def test_a_version_that_is_gone_is_left_alone(changes: dict[str, Any]) -> None:
    content = jats()
    records = Records(version(content, **changes))
    h, store = handler(content, records)
    assert run(h) is Outcome.GONE and store.reads == 0 and not records.saved


def test_a_version_that_no_longer_exists_is_gone() -> None:
    h, _ = handler(jats(), Records(None))
    assert run(h) is Outcome.GONE


def test_a_damaged_object_is_an_integrity_error_not_text() -> None:
    content = jats()
    h, _ = handler(
        content,
        Records(version(content)),
        store_error=IntegrityError("the stored content does not match its digest"),
    )
    with pytest.raises(IntegrityError):
        run(h)


def test_content_that_does_not_match_the_key_it_was_stored_under_is_refused() -> None:
    real, other = jats(), b"<article>different</article>"
    records = Records(version(other))  # the record points at other's digest
    h, _ = handler(real, records)
    with pytest.raises(IntegrityError):
        run(h)
    assert not records.saved


def test_an_object_over_the_size_limit_is_refused_as_it_is_read() -> None:
    async def pieces() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"x" * 100

    with pytest.raises(PayloadTooLargeError):
        asyncio.run(read_bounded(pieces(), limit=450))
    assert FILLER  # the helper module is imported for its text
