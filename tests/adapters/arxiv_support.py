"""A controlled stand-in for arXiv's API and PDF servers, in process.

It implements what the adapter relies on and what the official manual documents: `start` and
`max_results`, `sortBy` and `sortOrder`, the `submittedDate` range, Atom with opensearch totals,
error feeds that arrive with status 200, and PDFs by identifier and version.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from xml.sax.saxutils import escape

import httpx

from rag_engine.adapters.arxiv.client import ArxivClient, ClientConfig, RateLimiter
from rag_engine.adapters.arxiv.net import UrlPolicy

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
PDF = b"%PDF-1.7\n" + b"x" * 1000 + b"\n%%EOF\n"


@dataclass
class Paper:
    arxiv_id: str
    version: int = 1
    published: datetime = T0
    updated: datetime | None = None
    title: str = "A title"
    abstract: str | None = "An abstract."
    authors: tuple[str, ...] = ("Ada Lovelace",)
    categories: tuple[str, ...] = ("cs.AI",)
    pdf: bytes = PDF
    licences: tuple[str, ...] = ("http://creativecommons.org/licenses/by/4.0/",)
    deleted: bool = False

    @property
    def last_updated(self) -> datetime:
        return self.updated or self.published


def feed(entries: list[str], total: int, start: int, per_page: int) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"'
        ' xmlns:arxiv="http://arxiv.org/schemas/atom">'
        f"<opensearch:totalResults>{total}</opensearch:totalResults>"
        f"<opensearch:startIndex>{start}</opensearch:startIndex>"
        f"<opensearch:itemsPerPage>{per_page}</opensearch:itemsPerPage>" + "".join(entries) + "</feed>"
    ).encode()


def entry_xml(p: Paper) -> str:
    summary = "" if p.abstract is None else f"<summary>{escape(p.abstract)}</summary>"
    authors = "".join(f"<author><name>{escape(a)}</name></author>" for a in p.authors)
    cats = "".join(f'<category term="{c}" scheme="http://arxiv.org/schemas/atom"/>' for c in p.categories)
    return (
        f"<entry><id>http://arxiv.org/abs/{p.arxiv_id}v{p.version}</id>"
        f"<updated>{p.last_updated.isoformat()}</updated><published>{p.published.isoformat()}</published>"
        f"<title>{escape(p.title)}</title>{summary}{authors}{cats}"
        f'<arxiv:primary_category term="{p.categories[0]}"/>'
        f'<link href="http://arxiv.org/abs/{p.arxiv_id}v{p.version}" rel="alternate" type="text/html"/>'
        f'<link title="pdf" href="http://arxiv.org/pdf/{p.arxiv_id}v{p.version}"'
        ' rel="related" type="application/pdf"/>'
        "</entry>"
    )


def error_feed(message: str) -> bytes:
    return feed(
        [
            "<entry><id>http://arxiv.org/api/errors#bad</id><title>Error</title>"
            f"<summary>{escape(message)}</summary></entry>"
        ],
        1,
        0,
        1,
    )


@dataclass
class FakeArxiv:
    papers: list[Paper] = field(default_factory=list)
    calls: list[httpx.Request] = field(default_factory=list)
    # Called with (call number, request); may return a response to replace the normal answer.
    intercept: Callable[[int, httpx.Request], httpx.Response | None] | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.intercept and (replaced := self.intercept(len(self.calls), request)):
            return replaced
        if request.url.path == "/api/query":
            return self._query(request)
        if request.url.path == "/oai":
            return self._oai(request)
        if match := re.fullmatch(r"/pdf/(.+)v(\d+)", request.url.path):
            for p in self.papers:
                if p.arxiv_id == match[1] and p.version == int(match[2]):
                    return httpx.Response(200, content=p.pdf, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    def _oai(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        known = q.get("identifier", "").removeprefix("oai:arXiv.org:")
        versions = sorted((p for p in self.papers if p.arxiv_id == known), key=lambda p: p.version)
        ns = 'xmlns="http://www.openarchives.org/OAI/2.0/" xmlns:r="http://arxiv.org/OAI/arXivRaw/"'
        if not versions:
            body = f'<OAI-PMH {ns}><error code="idDoesNotExist">no such record</error></OAI-PMH>'
            return httpx.Response(200, content=body.encode(), headers={"content-type": "text/xml"})
        latest = versions[-1]
        status = ' status="deleted"' if latest.deleted else ""
        licences = "".join(f"<r:license>{escape(u)}</r:license>" for u in latest.licences)
        listed = "".join(
            f'<r:version version="v{p.version}"><r:date>x</r:date></r:version>' for p in versions
        )
        metadata = (
            ""
            if latest.deleted
            else (
                f"<metadata><r:arXivRaw><r:id>{known}</r:id><r:title>{escape(latest.title)}</r:title>"
                f"<r:authors>{escape(', '.join(latest.authors))}</r:authors>"
                f"{listed}{licences}</r:arXivRaw></metadata>"
            )
        )
        body = (
            f"<OAI-PMH {ns}><GetRecord><record><header{status}><identifier>oai:arXiv.org:{known}</identifier>"
            f"<datestamp>2026-12-08</datestamp></header>{metadata}</record></GetRecord></OAI-PMH>"
        )
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/xml"})

    def _query(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        found = list(self.papers)
        if window := re.search(r"submittedDate:\[(\d{12}) TO (\d{12})\]", q.get("search_query", "")):
            low, high = (datetime.strptime(g, "%Y%m%d%H%M").replace(tzinfo=UTC) for g in window.groups())
            found = [p for p in found if low <= p.published <= high]
        by_submission = q.get("sortBy") == "submittedDate"
        found.sort(
            key=lambda p: (p.published if by_submission else p.last_updated, p.arxiv_id),
            reverse=q.get("sortOrder") == "descending",
        )
        start, size = int(q.get("start", 0)), int(q.get("max_results", 10))
        page = found[start : start + size]
        return httpx.Response(200, content=feed([entry_xml(p) for p in page], len(found), start, size))


def make_client(fake: FakeArxiv, **config: object) -> ArxivClient:
    settings = {
        "min_interval_seconds": 0.0,
        "backoff_base_seconds": 0.001,
        "backoff_cap_seconds": 0.005,
        "attempts": 3,
    }
    return ArxivClient(
        ClientConfig(**(settings | config)),  # type: ignore[arg-type]
        policy=UrlPolicy(),
        transport=httpx.MockTransport(fake.handler),
        limiter=RateLimiter(0),
    )


def day(n: int) -> datetime:
    return T0 + timedelta(days=n)
