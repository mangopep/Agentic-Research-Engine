"""Reading the arXiv API's Atom feed. The feed is untrusted input.

XML is parsed with defusedxml, which refuses entity expansion and external references. A record
that cannot be used is returned as a rejection with its reason, never dropped silently, and an
error answer (which arXiv sends as a normal feed) raises instead of looking like "no results".
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from xml.etree.ElementTree import Element

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError

ATOM = "{http://www.w3.org/2005/Atom}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
ARXIV = "{http://arxiv.org/schemas/atom}"

# New style 2401.01234, old style hep-th/9901001 or math.GT/0309136; then a version.
_ID = re.compile(
    r"(?P<id>(?:\d{4}\.\d{4,5})|(?:[a-z]+(?:-[a-z]+)*(?:\.[A-Z]{2})?/\d{7}))v(?P<version>[1-9]\d{0,3})"
)
_ABS_PREFIXES = ("http://arxiv.org/abs/", "https://arxiv.org/abs/")
_CATEGORY = re.compile(r"[A-Za-z][A-Za-z.-]{0,40}")
_SPACES = re.compile(r"\s+")
MAX_FIELD_CHARS = 100_000


@dataclass(frozen=True)
class Entry:
    arxiv_id: str  # without the version, stable across revisions
    version: int
    title: str
    abstract: str | None  # None: the feed had no summary; "": it had an empty one
    authors: tuple[str, ...]
    categories: tuple[str, ...]
    primary_category: str | None
    published: datetime  # first version, UTC
    updated: datetime  # this version, UTC
    abs_url: str
    pdf_url: str | None
    doi: str | None
    journal_ref: str | None
    comment: str | None

    @property
    def revision(self) -> str:
        return f"v{self.version}"


@dataclass(frozen=True)
class Rejected:
    reason: str
    entry_id: str | None


@dataclass(frozen=True)
class Page:
    total: int
    start: int
    per_page: int
    entries: tuple[Entry, ...]
    rejected: tuple[Rejected, ...]

    @property
    def returned(self) -> int:
        """Records the feed carried, whether or not they could be used."""
        return len(self.entries) + len(self.rejected)


def parse_page(data: bytes) -> Page:
    """Parse one response. Raises DependencyFailedError for an error answer or a feed that is
    not arXiv's, and DependencyUnavailableError for one that is truncated or not XML."""
    try:
        root = ElementTree.fromstring(data, forbid_dtd=True)
    except DefusedXmlException as error:
        raise DependencyFailedError("the feed uses XML features that are refused") from error
    except ElementTree.ParseError as error:
        raise DependencyUnavailableError("the feed is not well-formed XML") from error
    if root.tag != f"{ATOM}feed":
        raise DependencyFailedError("the response is not an Atom feed")
    items = root.findall(f"{ATOM}entry")
    for item in items:
        identifier = _text(item, f"{ATOM}id") or ""
        if "arxiv.org/api/errors" in identifier:
            message = _clean(_text(item, f"{ATOM}summary") or "")[:200]
            raise DependencyFailedError(f"arXiv rejected the request: {message}")
    total = _integer(root, f"{OPENSEARCH}totalResults")
    start = _integer(root, f"{OPENSEARCH}startIndex")
    per_page = _integer(root, f"{OPENSEARCH}itemsPerPage")
    if total is None or start is None or per_page is None:
        raise DependencyFailedError("the feed does not say how many results there are")
    entries: list[Entry] = []
    rejected: list[Rejected] = []
    for item in items:
        try:
            entries.append(_entry(item))
        except _UnusableError as problem:
            rejected.append(Rejected(str(problem), _text(item, f"{ATOM}id")))
    return Page(total, start, per_page, tuple(entries), tuple(rejected))


class _UnusableError(Exception):
    pass


def _entry(item: Element) -> Entry:
    identifier = _text(item, f"{ATOM}id")
    if identifier is None:
        raise _UnusableError("no id")
    abs_url = _https(identifier)
    prefix = next((p for p in _ABS_PREFIXES if identifier.startswith(p)), None)
    match = _ID.fullmatch(identifier.removeprefix(prefix)) if prefix else None
    if match is None:
        raise _UnusableError("the id is not a versioned arXiv identifier")
    title = _clean(_text(item, f"{ATOM}title") or "")
    if not title:
        raise _UnusableError("no title")
    published = _moment(item, f"{ATOM}published")
    updated = _moment(item, f"{ATOM}updated")
    if updated < published:
        raise _UnusableError("updated is earlier than published")
    summary = _text(item, f"{ATOM}summary")
    authors = tuple(
        name
        for author in item.findall(f"{ATOM}author")
        if (name := _clean(_text(author, f"{ATOM}name") or ""))
    )
    if not authors:
        raise _UnusableError("no authors")
    terms = (c.get("term") for c in item.findall(f"{ATOM}category"))
    categories = tuple(dict.fromkeys(t for t in terms if t is not None and _valid_category(t)))
    primary = item.find(f"{ARXIV}primary_category")
    primary_term = primary.get("term") if primary is not None else None
    return Entry(
        arxiv_id=match["id"],
        version=int(match["version"]),
        title=title,
        abstract=None if summary is None else _clean(summary),
        authors=authors,
        categories=categories,
        primary_category=primary_term if _valid_category(primary_term) else None,
        published=published,
        updated=updated,
        abs_url=abs_url,
        pdf_url=_pdf_link(item),
        doi=_clean_or_none(_text(item, f"{ARXIV}doi")),
        journal_ref=_clean_or_none(_text(item, f"{ARXIV}journal_ref")),
        comment=_clean_or_none(_text(item, f"{ARXIV}comment")),
    )


def _valid_category(term: str | None) -> bool:
    return term is not None and _CATEGORY.fullmatch(term) is not None


def _pdf_link(item: Element) -> str | None:
    for link in item.findall(f"{ATOM}link"):
        if link.get("title") == "pdf" or link.get("type") == "application/pdf":
            href = link.get("href")
            if href and href.startswith(("http://arxiv.org/", "https://arxiv.org/")):
                return _https(href)
    return None


def _https(url: str) -> str:
    """arXiv's feed names its own pages with http; they are served over https."""
    return "https://" + url.removeprefix("http://") if url.startswith("http://arxiv.org/") else url


def _text(parent: Element, tag: str) -> str | None:
    found = parent.find(tag)
    if found is None:
        return None
    return (found.text or "")[:MAX_FIELD_CHARS]


def _clean(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


def _clean_or_none(text: str | None) -> str | None:
    return None if text is None else _clean(text)


def _integer(root: Element, tag: str) -> int | None:
    value = _text(root, tag)
    return int(value) if value is not None and value.strip().isdigit() else None


def _moment(item: Element, tag: str) -> datetime:
    value = _text(item, tag)
    if value is None:
        raise _UnusableError(f"no {tag.rsplit('}', 1)[-1]}")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        raise _UnusableError(f"{tag.rsplit('}', 1)[-1]} is not a date") from None
    if parsed.tzinfo is None:
        raise _UnusableError(f"{tag.rsplit('}', 1)[-1]} has no time zone")
    return parsed.astimezone(UTC)
