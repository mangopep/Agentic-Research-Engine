"""arXiv as an `IncrementalSource` and a `StreamingSource`.

Discovery has two modes, chosen by configuration, because the API offers one date filter
(`submittedDate`) and cannot filter on the date of a revision:

* **Incremental** (no `submitted_from`): newest revisions first (`lastUpdatedDate` descending)
  until a record older than the checkpoint's watermark, minus an overlap, is reached. Papers
  that arrive while paging push older ones down a page, which repeats records but never skips
  one; repeats are removed by (identifier, version). The watermark moves only when the run
  reached the old end, so a run cut short by `max_documents` does not claim what it did not see.
* **Backfill** (`submitted_from` set): the window `[submitted_from, submitted_to]` oldest first
  (`submittedDate` ascending). New submissions fall outside the window, so paging is stable and
  the checkpoint is the last submission seen, resumable after an interruption. A window with more
  results than the API can page is refused: narrow it.

A page that is empty or short while the feed says more exist is an upstream fault, not the end.
Downloads are built from the validated identifier and version, never from a URL in the feed.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from rag_engine.adapters.arxiv.atom import Entry, Page, parse_page
from rag_engine.adapters.arxiv.client import ArxivClient, Observer, Opened
from rag_engine.adapters.arxiv.oai import OAI_URL, evidence_from, parse_record
from rag_engine.engine.core.errors import (
    DeadlineExceededError,
    DependencyUnavailableError,
    IntegrityError,
    InvalidInputError,
    PayloadTooLargeError,
)
from rag_engine.engine.core.rights import LicenceEvidence
from rag_engine.engine.core.sources import Checkpoint, Discovery, DiscoveryReport, DocumentRef

log = logging.getLogger("rag_engine.sources.arxiv")

API_URL = "https://export.arxiv.org/api/query"
PDF_URL = "https://arxiv.org/pdf/"
API_MAX_PAGE = 2000
API_MAX_WINDOW = 30_000
PDF_SIGNATURE = b"%PDF-"
_CATEGORY = re.compile(r"[A-Za-z][A-Za-z-]*(\.[A-Za-z-]+)?")
_ID = re.compile(r"(\d{4}\.\d{4,5}|[a-z]+(-[a-z]+)*(\.[A-Z]{2})?/\d{7})")
_REVISION = re.compile(r"v[1-9]\d{0,3}")
_FORMAT = "%Y%m%d%H%M"


@dataclass(frozen=True)
class ArxivConfig:
    categories: tuple[str, ...] = ()
    search: str | None = None  # an arXiv search expression, combined with the categories by AND
    submitted_from: datetime | None = None  # backfill window start, UTC
    submitted_to: datetime | None = None
    page_size: int = 100
    max_documents: int = 1000  # per run
    overlap: timedelta = timedelta(days=1)  # incremental: re-read this much before the watermark
    backfill_overlap: timedelta = timedelta(hours=1)  # backfill: dates have minute resolution
    max_pdf_bytes: int = 100 * 1024 * 1024

    def __post_init__(self) -> None:
        if not 1 <= self.page_size <= API_MAX_PAGE:
            raise InvalidInputError(f"page_size is 1 to {API_MAX_PAGE}")
        if not 1 <= self.max_documents <= API_MAX_WINDOW:
            raise InvalidInputError(f"max_documents is 1 to {API_MAX_WINDOW}")
        if not self.categories and not self.search:
            raise InvalidInputError("name at least one category or a search expression")
        for category in self.categories:
            if not _CATEGORY.fullmatch(category):
                raise InvalidInputError("a category looks like cs.AI or hep-th")
        for moment in (self.submitted_from, self.submitted_to):
            if moment is not None and moment.tzinfo is None:
                raise InvalidInputError("window times need a time zone")
        if self.submitted_to is not None and self.submitted_from is None:
            raise InvalidInputError("submitted_to needs submitted_from")
        if self.submitted_from and self.submitted_to and self.submitted_to <= self.submitted_from:
            raise InvalidInputError("the window is empty")
        if self.overlap < timedelta(0) or self.backfill_overlap < timedelta(0) or self.max_pdf_bytes < 1:
            raise InvalidInputError("overlap and the download limit must be positive")

    @property
    def backfill(self) -> bool:
        return self.submitted_from is not None

    def query(self) -> str:
        parts = []
        if self.categories:
            parts.append("(" + " OR ".join(f"cat:{c}" for c in self.categories) + ")")
        if self.search:
            parts.append(f"({self.search})")
        return " AND ".join(parts)

    @property
    def fingerprint(self) -> str:
        """Names what a checkpoint covers; a checkpoint of another query is not used."""
        text = json.dumps(
            [
                self.query(),
                self.submitted_from and self.submitted_from.isoformat(),
                self.submitted_to and self.submitted_to.isoformat(),
            ]
        )
        return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass
class _Run:
    seen: set[tuple[str, int]] = field(default_factory=set)
    yielded: int = 0
    duplicates: int = 0
    rejected: list[str] = field(default_factory=list)
    truncated: bool = False
    newest: datetime | None = None  # incremental: the newest revision seen
    last_submitted: datetime | None = None  # backfill: the latest submission seen
    exhausted: bool = False  # the old end (or the window's end) was reached


@dataclass(frozen=True)
class Endpoints:
    """Where arXiv lives. Every URL built from these still passes the client's `UrlPolicy`."""

    api: str = API_URL
    pdf: str = PDF_URL
    oai: str = OAI_URL


class ArxivSource:
    name = "arxiv"

    def __init__(
        self,
        config: ArxivConfig,
        client: ArxivClient,
        endpoints: Endpoints = Endpoints(),
        now: type[datetime] = datetime,
    ) -> None:
        self._config = config
        self._endpoints = endpoints
        self._client = client
        self._now = now

    async def aclose(self) -> None:
        """Release the client's connections. The command that built the source calls this once."""
        await self._client.close()

    # --- discovery -------------------------------------------------------------------------

    def discover_since(self, checkpoint: Checkpoint | None) -> Discovery:
        state = self._read_checkpoint(checkpoint)
        run = _Run()

        def finish() -> tuple[Checkpoint | None, DiscoveryReport]:
            report = DiscoveryReport(run.yielded, run.duplicates, tuple(run.rejected), run.truncated)
            return self._next_checkpoint(checkpoint, state, run), report

        return Discovery(self._observed(state, run), finish)

    async def _observed(self, state: dict[str, str], run: _Run) -> AsyncGenerator[DocumentRef, None]:
        started = time.monotonic()
        outcome = "cancelled"  # kept if the consumer stops reading
        try:
            async for ref in self._discover(state, run):
                yield ref
            outcome = "truncated" if run.truncated else "ok"
        except Exception:
            outcome = "error"
            raise
        finally:
            self._client.observer.discovery(
                outcome, time.monotonic() - started, run.yielded, run.duplicates, len(run.rejected)
            )
            log.info(
                "discovery finished",
                extra={
                    "outcome": outcome,
                    "yielded": run.yielded,
                    "duplicates": run.duplicates,
                    "rejected": len(run.rejected),
                },
            )

    async def _discover(self, state: dict[str, str], run: _Run) -> AsyncGenerator[DocumentRef, None]:
        config = self._config
        cutoff = None
        if not config.backfill and "watermark" in state:
            cutoff = datetime.fromisoformat(state["watermark"]) - config.overlap
        start = 0
        total_seen: int | None = None
        while True:
            page = await self._page(start, state)
            if config.backfill and page.total > API_MAX_WINDOW:
                raise InvalidInputError(
                    f"the window holds {page.total} results; the API pages at most 30000. Narrow it"
                )
            total_seen = page.total
            run.rejected += [f"{r.entry_id or '?'}: {r.reason}" for r in page.rejected]
            if page.returned == 0:
                if start < total_seen and start < API_MAX_WINDOW:
                    raise DependencyUnavailableError("arXiv returned an empty page while more results exist")
                run.exhausted = True
                return
            for entry in page.entries:
                if cutoff is not None and entry.updated < cutoff:
                    run.exhausted = True
                    return
                key = (entry.arxiv_id, entry.version)
                if key in run.seen:
                    run.duplicates += 1
                    continue
                if run.yielded >= config.max_documents:
                    run.truncated = True
                    return
                run.seen.add(key)
                run.yielded += 1
                run.newest = max(run.newest or entry.updated, entry.updated)
                run.last_submitted = max(run.last_submitted or entry.published, entry.published)
                yield _ref(entry)
            start += page.returned
            if start >= total_seen:
                run.exhausted = True
                return
            if page.returned < min(config.page_size, page.per_page) and start < total_seen:
                raise DependencyUnavailableError("arXiv returned a short page while more results exist")

    async def _page(self, start: int, state: dict[str, str]) -> Page:
        config = self._config
        query = config.query()
        sort = "submittedDate" if config.backfill else "lastUpdatedDate"
        if config.backfill:
            assert config.submitted_from is not None  # noqa: S101  set when backfilling
            low = (
                datetime.fromisoformat(state["cursor"]) - config.backfill_overlap
                if "cursor" in state
                else config.submitted_from
            )
            low = max(low, config.submitted_from)
            high = config.submitted_to or self._now.now(UTC)
            query = f"({query}) AND submittedDate:[{low.strftime(_FORMAT)} TO {high.strftime(_FORMAT)}]"
        params = {
            "search_query": query,
            "start": str(start),
            "max_results": str(config.page_size),
            "sortBy": sort,
            "sortOrder": "ascending" if config.backfill else "descending",
        }
        return parse_page(await self._client.get_bytes(self._endpoints.api, params))

    def _read_checkpoint(self, checkpoint: Checkpoint | None) -> dict[str, str]:
        if checkpoint is None:
            return {}
        if checkpoint.source != self.name:
            raise InvalidInputError("the checkpoint belongs to another source")
        try:
            state = json.loads(checkpoint.value)
            if not isinstance(state, dict) or state["v"] != 1 or not isinstance(state["query"], str):
                raise InvalidInputError("the checkpoint is not one this source wrote")
            if state["query"] != self._config.fingerprint:
                return {}  # another query: start over, which re-reads more but misses nothing
            return {k: v for k, v in state.items() if isinstance(v, str)}
        except (ValueError, KeyError, TypeError):
            raise InvalidInputError("the checkpoint is not one this source wrote") from None

    def _next_checkpoint(
        self, previous: Checkpoint | None, state: dict[str, str], run: _Run
    ) -> Checkpoint | None:
        """Advance only as far as this run proved. A cut-short run keeps what it started from."""
        config = self._config
        new: dict[str, object] = {"v": 1, "query": config.fingerprint}
        if config.backfill:
            if run.last_submitted is not None:
                new["cursor"] = run.last_submitted.isoformat()
            elif "cursor" in state:
                new["cursor"] = state["cursor"]
            # Oldest first, so everything before the cursor was yielded even if the run was cut short.
            return Checkpoint(self.name, json.dumps(new, sort_keys=True)) if "cursor" in new else previous
        else:
            watermark = run.newest.isoformat() if run.newest else state.get("watermark")
            if watermark is None:
                return previous  # nothing seen and nothing before: nothing to record
            new["watermark"] = watermark
            # A first run has nothing before it to lose: it takes the newest slice and says so.
            complete = run.exhausted or not state
            if run.newest and "watermark" in state:
                new["watermark"] = max(run.newest.isoformat(), state["watermark"])
        if not complete or (run.truncated and state):
            return previous
        return Checkpoint(self.name, json.dumps(new, sort_keys=True))

    # --- rights ----------------------------------------------------------------------------

    async def licence_evidence(self, external_id: str, revision: str | None = None) -> LicenceEvidence:
        """What arXiv states about the licence, for the latest revision. One OAI-PMH request.

        The evidence names the revision it is about; the caller asks the policy about the revision it
        wants, so a licence verified for v2 is never applied to v1."""
        if not _ID.fullmatch(external_id):
            raise InvalidInputError("not an arXiv identifier")
        params = {
            "verb": "GetRecord",
            "identifier": f"oai:arXiv.org:{external_id}",
            "metadataPrefix": "arXivRaw",
        }
        data = await self._client.get_bytes(self._endpoints.oai, params, kind="oai", accept="text/xml")
        return evidence_from(external_id, parse_record(data), datetime.now(UTC))

    # --- download --------------------------------------------------------------------------

    async def open(self, external_id: str, revision: str | None = None) -> "PdfDownload":
        if not _ID.fullmatch(external_id) or (revision is not None and not _REVISION.fullmatch(revision)):
            raise InvalidInputError("not an arXiv identifier and revision")
        url = f"{self._endpoints.pdf}{external_id}{revision or ''}"
        observed_at = datetime.now(UTC)  # before reading, as the contract says
        manager = self._client.stream(url, kind="pdf", accept="application/pdf")
        opened = await manager.__aenter__()
        try:
            _check_headers(opened, self._config.max_pdf_bytes)
        except BaseException:
            await manager.__aexit__(None, None, None)
            raise
        return PdfDownload(opened, manager, observed_at, self._config.max_pdf_bytes, self._client.observer)


def _ref(entry: Entry) -> DocumentRef:
    metadata: dict[str, object] = {
        "abstract": entry.abstract,
        "authors": list(entry.authors),
        "categories": list(entry.categories),
        "primary_category": entry.primary_category,
        "published": entry.published.isoformat(),
        "pdf_url": entry.pdf_url,
        "doi": entry.doi,
        "journal_ref": entry.journal_ref,
        "comment": entry.comment,
        "license": None,  # the API does not state one; the paper's licence is in the OAI-PMH record
        "discovered_at": datetime.now(UTC).isoformat(),
    }
    return DocumentRef(
        external_id=entry.arxiv_id,
        title=entry.title,
        media_type="application/pdf",
        revision=entry.revision,
        updated_at=entry.updated,
        source_url=entry.abs_url,
        metadata=metadata,
    )


def _check_headers(opened: Opened, limit: int) -> None:
    headers = opened.response.headers
    media = headers.get("content-type", "").split(";")[0].strip().lower()
    if media != "application/pdf":
        raise InvalidInputError("the response is not a PDF")
    length = headers.get("content-length")
    if length is not None:
        if not length.isdigit():
            raise DependencyUnavailableError("the response has an invalid length")
        if int(length) > limit:
            raise PayloadTooLargeError("the document is larger than allowed")


class PdfDownload:
    """One PDF as a stream. Raises at its end if the bytes are not what was announced."""

    media_type = "application/pdf"

    def __init__(
        self, opened: Opened, manager: object, observed_at: datetime, limit: int, observer: Observer
    ) -> None:
        self._observer = observer
        self._started = time.monotonic()
        self._outcome = "cancelled"
        self._opened = opened
        self._manager = manager
        self.observed_at = observed_at
        self._limit = limit
        self._digest = hashlib.sha256()
        self._size = 0
        self._closed = False
        self._iterated = False
        self._head = bytearray()

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()

    @property
    def size(self) -> int:
        return self._size

    def __aiter__(self) -> AsyncIterator[bytes]:
        if self._iterated:
            raise InvalidInputError("a download can be read only once")
        self._iterated = True
        return self._chunks()

    async def _chunks(self) -> AsyncIterator[bytes]:
        expected = self._opened.response.headers.get("content-length")
        try:
            async with asyncio.timeout_at(self._opened.deadline):
                async for piece in self._opened.response.aiter_bytes():
                    if len(self._head) < len(PDF_SIGNATURE):
                        self._head += piece[: len(PDF_SIGNATURE) - len(self._head)]
                        if not PDF_SIGNATURE.startswith(bytes(self._head)):
                            raise InvalidInputError("the content is not a PDF")
                    self._size += len(piece)
                    if self._size > self._limit:
                        raise PayloadTooLargeError("the document is larger than allowed")
                    self._digest.update(piece)
                    yield piece
            if self._size < len(PDF_SIGNATURE):
                raise InvalidInputError("the content is not a PDF")
            if expected is not None and int(expected) != self._size:
                raise IntegrityError("the download is shorter than announced")
            self._outcome = "ok"
        except TimeoutError as error:
            self._outcome = "error"
            raise DeadlineExceededError("the download took too long") from error
        except httpx.TransportError as error:
            self._outcome = "error"
            raise DependencyUnavailableError("the download was interrupted") from error
        except Exception:
            self._outcome = "error"
            raise
        finally:
            await self.aclose()

    async def __aenter__(self) -> "PdfDownload":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Always close a download, or use it as `async with`: it holds the one request line."""
        if not self._closed:
            self._closed = True
            self._observer.download(self._outcome, time.monotonic() - self._started, self._size)
            await self._manager.__aexit__(None, None, None)  # type: ignore[attr-defined]
