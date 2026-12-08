"""Licence evidence from arXiv's OAI-PMH interface (`arXivRaw` format).

The search API states no licence; OAI-PMH does, as one `<license>` element for the latest version
of a paper (arXiv's licence page says versions can differ, and earlier versions' licences are not
exposed here, so evidence is for the latest revision only). The record is untrusted XML, parsed
with defusedxml. Nothing is inferred: a missing, empty, repeated or differing element is reported
as exactly that.
"""

import re
from dataclasses import dataclass
from datetime import datetime

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError
from rag_engine.engine.core.rights import Credit, EvidenceStatus, LicenceEvidence

OAI = "{http://www.openarchives.org/OAI/2.0/}"
RAW = "{http://arxiv.org/OAI/arXivRaw/}"
OAI_URL = "https://oaipmh.arxiv.org/oai"
PROVENANCE = "arXiv OAI-PMH GetRecord arXivRaw"
_VERSION = re.compile(r"v[1-9]\d{0,3}")
_SPACES = re.compile(r"\s+")


@dataclass(frozen=True)
class OaiRecord:
    found: bool  # False when arXiv has no such record
    deleted: bool
    licences: tuple[str, ...]  # every <license> text, exactly as sent; empty strings are kept
    versions: tuple[str, ...]
    title: str
    authors: tuple[str, ...]
    datestamp: str | None


def parse_record(data: bytes) -> OaiRecord:
    """Parse a GetRecord response. Raises DependencyFailedError for an error that retrying
    cannot fix and DependencyUnavailableError for a response that is not complete XML."""
    try:
        root = ElementTree.fromstring(data, forbid_dtd=True)
    except DefusedXmlException as error:
        raise DependencyFailedError("the record uses XML features that are refused") from error
    except ElementTree.ParseError as error:
        raise DependencyUnavailableError("the record is not well-formed XML") from error
    if root.tag != f"{OAI}OAI-PMH":
        raise DependencyFailedError("the response is not an OAI-PMH answer")
    for problem in root.findall(f"{OAI}error"):
        if problem.get("code") == "idDoesNotExist":
            return OaiRecord(False, False, (), (), "", (), None)
        raise DependencyFailedError(f"arXiv answered with the OAI-PMH error {problem.get('code', '?')[:40]}")
    record = root.find(f"{OAI}GetRecord/{OAI}record")
    if record is None:
        raise DependencyFailedError("the answer holds no record")
    header = record.find(f"{OAI}header")
    deleted = header is not None and header.get("status") == "deleted"
    datestamp = None
    if header is not None and (stamp := header.find(f"{OAI}datestamp")) is not None:
        datestamp = (stamp.text or "").strip()[:20] or None
    raw = record.find(f"{OAI}metadata/{RAW}arXivRaw")
    if raw is None:
        return OaiRecord(True, deleted, (), (), "", (), datestamp)
    licences = tuple((e.text or "").strip() for e in raw.findall(f"{RAW}license"))
    versions = tuple(v.get("version", "") for v in raw.findall(f"{RAW}version"))
    title = _SPACES.sub(" ", (raw.findtext(f"{RAW}title") or "")).strip()[:1000]
    authors = _SPACES.sub(" ", (raw.findtext(f"{RAW}authors") or "")).strip()[:2000]
    return OaiRecord(True, deleted, licences, versions, title, (authors,) if authors else (), datestamp)


def evidence_from(external_id: str, record: OaiRecord, verified_at: datetime) -> LicenceEvidence:
    """What the record proves about the licence of the latest revision, and nothing more."""
    versions = [v for v in record.versions if _VERSION.fullmatch(v)]
    latest = versions[-1] if versions else None
    credit = Credit(
        record.title,
        record.authors,
        f"https://arxiv.org/abs/{external_id}{latest or ''}",
    )

    def make(status: EvidenceStatus, uris: tuple[str, ...] = ()) -> LicenceEvidence:
        return LicenceEvidence("arxiv", external_id, latest, status, uris, PROVENANCE, verified_at, credit)

    if not record.found:
        return make(EvidenceStatus.MISSING)  # arXiv has no record, so nothing is established
    if record.deleted:
        return make(EvidenceStatus.WITHDRAWN)
    if latest is None:
        return make(EvidenceStatus.MALFORMED)  # no usable version: the revision cannot be named
    if not record.licences:
        return make(EvidenceStatus.MISSING)
    if any(not value for value in record.licences):
        return make(EvidenceStatus.MALFORMED, record.licences)
    if len(set(record.licences)) > 1:
        return make(EvidenceStatus.CONFLICTING, record.licences)
    return make(EvidenceStatus.KNOWN, (record.licences[0],))
