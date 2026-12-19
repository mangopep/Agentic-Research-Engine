"""What a document's rights allow, decided the same way for every source.

A source supplies *evidence* about a document revision: the licence it states, where that came
from and when it was checked. A versioned *policy* turns the evidence into a *decision* with a
separate answer for each use. The rule throughout is that nothing is allowed by default:
missing, malformed, conflicting, unrecognised or withdrawn evidence, and licences that grant
nothing to third parties, deny every use of the content. Only descriptive metadata and the link
back to the source can survive, and only where the source's terms allow it.

This is an engineering policy, not legal advice. Its table of licences is data with a version,
meant to be reviewed by whoever is responsible for the deployment.
"""

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from urllib.parse import urlsplit

from rag_engine.engine.core.errors import ContentRightsError, InvalidInputError

POLICY_VERSION = "2026-12-19.1"
MAX_URI_CHARS = 300


class Use(StrEnum):
    DOWNLOAD = "download"
    STORE = "store"
    EXTRACT = "extract"
    EMBED = "embed"
    INDEX = "index"
    QUOTE = "quote"
    REDISTRIBUTE = "redistribute"
    COMMERCIAL = "commercial"
    # Sending the text to a model provider is a transfer to a third party with its own terms, and
    # training changes a model that outlives the document. Neither is assumed from a licence that
    # does not mention it: only a public-domain dedication grants them.
    EXTERNAL_PROCESSING = "external-processing"
    TRAIN = "train"


# Reading a document into the engine needs all of these. Answering with excerpts also needs QUOTE.
FULL_INGESTION = (Use.DOWNLOAD, Use.STORE, Use.EXTRACT, Use.EMBED, Use.INDEX)


class EvidenceStatus(StrEnum):
    KNOWN = "known"  # exactly one well-formed licence reference
    MISSING = "missing"  # the source said nothing about a licence
    MALFORMED = "malformed"  # something is there, but it is not a usable reference
    CONFLICTING = "conflicting"  # more than one different licence for the same revision
    UNVERIFIED_REVISION = "unverified-revision"  # the evidence is about another revision
    WITHDRAWN = "withdrawn"  # the source says the document was withdrawn or deleted


@dataclass(frozen=True)
class Credit:
    """What a person needs in order to credit the work."""

    title: str
    authors: tuple[str, ...]
    source_url: str | None


@dataclass(frozen=True)
class LicenceEvidence:
    source: str
    external_id: str
    revision: str | None  # the revision this evidence is about; None if the source has no revisions
    status: EvidenceStatus
    licence_uris: tuple[str, ...]  # exactly as the source gave them
    provenance: str  # where it came from, for example "arXiv OAI-PMH GetRecord arXivRaw"
    verified_at: datetime
    credit: Credit | None = None
    # The work was retracted by its publisher or authors. That is a scientific judgement and not a
    # change of rights: the licence is unaffected, but the work is not evidence to rely on.
    retracted: bool = False

    def __post_init__(self) -> None:
        if self.verified_at.tzinfo is None:
            raise InvalidInputError("verified_at needs a time zone")


@dataclass(frozen=True)
class SourceTerms:
    """What a source's own terms say, apart from any one document's licence."""

    source: str
    metadata_licence: str | None  # licence of descriptive metadata; None: no grant
    # "per-licence": the document's licence decides. "arrangement-required": the source forbids
    # harvesting its content unless an arrangement exists. "denied": never.
    full_content: str = "per-licence"
    arrangement: str | None = None  # the operator's reference to such an arrangement
    link_back_required: bool = False  # links to content must point to the source
    notice: str | None = None  # what the source requires to be shown wherever its data is used


@dataclass(frozen=True)
class Permission:
    allowed: bool
    reasons: tuple[str, ...] = ()
    conditions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Grant:
    name: str
    uris: tuple[str, ...]  # normalised forms (see `normalise_uri`)
    allowed: frozenset[Use]
    attribution: bool
    conditions: Mapping[Use, tuple[str, ...]] = field(default_factory=dict)
    note: str = ""
    only_for: frozenset[str] = frozenset()  # sources whose evidence may name it; empty means any


ALL = frozenset(Use)
BASE = ALL - {Use.EXTERNAL_PROCESSING, Use.TRAIN}  # what a licence that is silent on them can grant
_SA = "if derived data is shared, it carries the same licence (ShareAlike)"
_NC = "non-commercial purposes only"


def _grant(
    name: str, uris: tuple[str, ...], allowed: Collection[Use], attribution: bool, **kw: object
) -> Grant:
    return Grant(name, uris, frozenset(allowed), attribution, **kw)  # type: ignore[arg-type]


LICENCES: tuple[Grant, ...] = (
    _grant(
        "CC0 1.0",
        (
            "creativecommons.org/publicdomain/zero/1.0",
            "creativecommons.org/share-your-work/public-domain/cc0",
        ),
        ALL,
        False,
    ),
    _grant("CC BY 4.0", ("creativecommons.org/licenses/by/4.0",), BASE, True),
    _grant("CC BY 3.0", ("creativecommons.org/licenses/by/3.0",), BASE, True),
    _grant(
        "CC BY-SA 4.0",
        ("creativecommons.org/licenses/by-sa/4.0",),
        BASE,
        True,
        conditions={Use.REDISTRIBUTE: (_SA,), Use.EMBED: (_SA,), Use.INDEX: (_SA,), Use.EXTRACT: (_SA,)},
    ),
    _grant(
        "CC BY-SA 3.0",
        ("creativecommons.org/licenses/by-sa/3.0",),
        BASE,
        True,
        conditions={Use.REDISTRIBUTE: (_SA,), Use.EMBED: (_SA,), Use.INDEX: (_SA,), Use.EXTRACT: (_SA,)},
    ),
    _grant(
        "CC BY-NC-SA 4.0",
        ("creativecommons.org/licenses/by-nc-sa/4.0",),
        BASE - {Use.COMMERCIAL},
        True,
        conditions={u: (_NC,) for u in Use if u is not Use.COMMERCIAL} | {Use.REDISTRIBUTE: (_NC, _SA)},
    ),
    _grant(
        "CC BY-NC-SA 3.0",
        ("creativecommons.org/licenses/by-nc-sa/3.0",),
        BASE - {Use.COMMERCIAL},
        True,
        conditions={u: (_NC,) for u in Use if u is not Use.COMMERCIAL} | {Use.REDISTRIBUTE: (_NC, _SA)},
    ),
    # NoDerivatives: copying and sharing unchanged is allowed. Whether text extraction, embeddings
    # or an index are adaptations is not settled, so they are denied rather than assumed.
    _grant(
        "CC BY-NC-ND 4.0",
        ("creativecommons.org/licenses/by-nc-nd/4.0",),
        {Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE},
        True,
        conditions=dict.fromkeys((Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE), (_NC, "unchanged copies only")),
        note="NoDerivatives: extraction, embedding, indexing and quotation are not granted",
    ),
    _grant(
        "CC BY-NC-ND 3.0",
        ("creativecommons.org/licenses/by-nc-nd/3.0",),
        {Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE},
        True,
        conditions=dict.fromkeys((Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE), (_NC, "unchanged copies only")),
        note="NoDerivatives: extraction, embedding, indexing and quotation are not granted",
    ),
    # PMC states a Creative Commons licence by code and not by version. The terms that matter here
    # do not differ between versions, so these grants are written without one.
    _grant("CC BY", ("creativecommons.org/licenses/by",), BASE, True),
    _grant(
        "CC BY-SA",
        ("creativecommons.org/licenses/by-sa",),
        BASE,
        True,
        conditions={Use.REDISTRIBUTE: (_SA,), Use.EMBED: (_SA,), Use.INDEX: (_SA,), Use.EXTRACT: (_SA,)},
    ),
    _grant(
        "CC BY-NC",
        ("creativecommons.org/licenses/by-nc",),
        BASE - {Use.COMMERCIAL},
        True,
        conditions={u: (_NC,) for u in Use if u is not Use.COMMERCIAL},
    ),
    _grant(
        "CC BY-NC-SA",
        ("creativecommons.org/licenses/by-nc-sa",),
        BASE - {Use.COMMERCIAL},
        True,
        conditions={u: (_NC,) for u in Use if u is not Use.COMMERCIAL} | {Use.REDISTRIBUTE: (_NC, _SA)},
    ),
    _grant(
        "CC BY-ND",
        ("creativecommons.org/licenses/by-nd",),
        {Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE, Use.COMMERCIAL},
        True,
        conditions=dict.fromkeys((Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE), ("unchanged copies only",)),
        note="NoDerivatives: extraction, embedding, indexing and quotation are not granted",
    ),
    _grant(
        "CC BY-NC-ND",
        ("creativecommons.org/licenses/by-nc-nd",),
        {Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE},
        True,
        conditions=dict.fromkeys((Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE), (_NC, "unchanged copies only")),
        note="NoDerivatives: extraction, embedding, indexing and quotation are not granted",
    ),
    # PMC marks author manuscripts whose full text is "available for text mining" and "may also be
    # used consistent with the principles of fair use". Mining is extraction and analysis; keeping,
    # embedding, indexing and quoting are not named, so they are not assumed.
    _grant(
        "PMC author manuscript, text mining",
        ("pmc.ncbi.nlm.nih.gov/tools/textmining/tdm",),
        {Use.DOWNLOAD, Use.STORE, Use.EXTRACT},
        False,
        note="PMC allows text mining of this manuscript; other uses are not stated",
    ),
    # The licence a submitter gives arXiv grants rights to arXiv only; third parties get none.
    _grant(
        "arXiv non-exclusive distribution licence 1.0",
        ("arxiv.org/licenses/nonexclusive-distrib/1.0",),
        (),
        False,
        note="grants rights to arXiv only; reuse needs the copyright holder's permission",
    ),
    _grant(
        "arXiv assumed licence 1991-2003",
        ("arxiv.org/licenses/assumed-1991-2003",),
        (),
        False,
        note="treated like the non-exclusive licence",
    ),
)

# What a person asserts about a file they give to their own installation. Evidence of this kind can come only
# from the upload source, which records who asserted it and when; a published source naming this URI is
# treated as an unrecognised licence. It grants what a researcher needs to read their own papers with the
# engine, and nothing that leaves the installation.
OWNER_SUPPLIED_URI = "https://rights.agentic-research-engine.invalid/owner-supplied/1"
OWNER_SUPPLIED = _grant(
    "Owner-supplied document",
    ("rights.agentic-research-engine.invalid/owner-supplied/1",),
    {Use.DOWNLOAD, Use.STORE, Use.EXTRACT, Use.EMBED, Use.INDEX, Use.QUOTE},
    False,
    conditions=dict.fromkeys(
        (Use.DOWNLOAD, Use.STORE, Use.EXTRACT, Use.EMBED, Use.INDEX, Use.QUOTE),
        ("the person who supplied it stated that they may use it for their own research",),
    ),
    note="supplied by its owner for private use: not for redistribution, commercial use, external model "
    "processing or training",
    only_for=frozenset({"upload"}),
)

UPLOAD_TERMS = SourceTerms(
    source="upload",
    metadata_licence="the person who supplied the file",
    full_content="per-licence",
)

# PubMed Central Article Datasets on AWS: provided for text mining under each article's own licence.
# The dataset README asks that NLM be acknowledged clearly, forbids using the PMC name mark or
# logo to suggest endorsement, and allows redistribution only of data licensed for it.
PMC_TERMS = SourceTerms(
    source="pmc",
    metadata_licence="the licence of the article",
    full_content="per-licence",
    notice=(
        "Source: NIH NLM NCBI PubMed Central (PMC) Article Datasets, "
        "https://registry.opendata.aws/ncbi-pmc. Not endorsed by NLM, NIH or HHS."
    ),
)

ARXIV_TERMS = SourceTerms(
    source="arxiv",
    metadata_licence="creativecommons.org/publicdomain/zero/1.0",  # CC0, per the terms of use
    full_content="arrangement-required",  # "not permitted except by special arrangement"
    link_back_required=True,  # "links to download full-text should point back to arXiv.org"
    # The API page asks every product that uses arXiv data to show this statement, and not to brand
    # itself with arXiv's names or imply endorsement.
    notice="Thank you to arXiv for use of its open access interoperability.",
)


def normalise_uri(uri: str) -> str | None:
    """`host/path` without scheme, `www.`, query, fragment or trailing slash; None if not usable."""
    if not uri or len(uri) > MAX_URI_CHARS or any(ord(c) < 0x21 or ord(c) > 0x7E for c in uri):
        return None
    parts = urlsplit(uri.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return None
    host = parts.hostname.lower().removeprefix("www.")
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    return f"{host}{parts.path.rstrip('/')}".lower()


@dataclass(frozen=True)
class RightsDecision:
    source: str
    external_id: str
    revision: str | None
    status: EvidenceStatus
    licence_uri: str | None  # normalised, only when the evidence was known and recognised
    licence_name: str | None
    permissions: Mapping[Use, Permission]
    metadata: Permission  # keep and show descriptive metadata
    link: Permission  # keep and show the canonical link
    attribution: str | None
    link_back_required: bool
    provenance: str
    verified_at: datetime
    evaluated_at: datetime
    policy_version: str
    arrangement: str | None = None
    notice: str | None = None  # what the source requires to be shown with its data
    retracted: bool = False
    warnings: tuple[str, ...] = ()  # to show wherever the work is shown

    def allows(self, *uses: Use) -> bool:
        return all(self.permissions[use].allowed for use in uses)

    def require(self, *uses: Use) -> None:
        """Raise ContentRightsError naming each refused use and why."""
        refused = [use for use in uses if not self.permissions[use].allowed]
        if refused:
            reasons = "; ".join(f"{u.value}: {' '.join(self.permissions[u].reasons)}" for u in refused)
            raise ContentRightsError(f"the rights do not allow it ({reasons})")

    @property
    def fingerprint(self) -> str:
        """Changes when what is allowed, on what terms, or under which licence, changes."""
        body = {
            "status": self.status.value,
            "licence": self.licence_uri,
            "permissions": {
                u.value: [p.allowed, sorted(p.conditions)] for u, p in sorted(self.permissions.items())
            },
            "metadata": self.metadata.allowed,
            "link": self.link.allowed,
            "attribution": self.attribution,
            "notice": self.notice,
            "retracted": self.retracted,
            "policy": self.policy_version,
        }
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


class RightsPolicy:
    def __init__(
        self,
        terms: Collection[SourceTerms] = (ARXIV_TERMS, PMC_TERMS, UPLOAD_TERMS),
        licences: Collection[Grant] = (*LICENCES, OWNER_SUPPLIED),
        version: str = POLICY_VERSION,
    ) -> None:
        self.version = version
        self._licences = tuple(licences)
        self._terms = {t.source: t for t in terms}
        self._grants = {uri: grant for grant in self._licences for uri in grant.uris}

    def with_arrangement(self, source: str, reference: str) -> "RightsPolicy":
        """The operator records that an arrangement with the source allows harvesting its content."""
        if not reference.strip():
            raise InvalidInputError("name the arrangement")
        terms = self._terms[source]
        changed = SourceTerms(
            terms.source,
            terms.metadata_licence,
            terms.full_content,
            reference.strip(),
            terms.link_back_required,
            terms.notice,
        )
        others = [t for name, t in self._terms.items() if name != source]
        return RightsPolicy((*others, changed), self._licences, self.version)

    def evaluate(
        self, evidence: LicenceEvidence, now: datetime | None = None, revision_asked: str | None = None
    ) -> RightsDecision:
        now = now or datetime.now(UTC)
        terms = self._terms.get(evidence.source)
        status, reasons = self._status(evidence, revision_asked)
        grant = None
        uri = None
        if status is EvidenceStatus.KNOWN:
            uri = normalise_uri(evidence.licence_uris[0])
            grant = self._grants.get(uri or "")
            if grant is not None and grant.only_for and evidence.source not in grant.only_for:
                grant = None
            if grant is None:
                reasons = [f"the licence {evidence.licence_uris[0][:100]} is not recognised"]
        content_reasons = list(reasons)
        if terms is None:
            content_reasons.append(f"no terms are known for the source {evidence.source}")
        elif terms.full_content == "denied":
            content_reasons.append("the source does not allow its content to be harvested")
        elif terms.full_content == "arrangement-required" and not terms.arrangement:
            content_reasons.append(
                "the source allows harvesting its content only by special arrangement, and none is recorded"
            )
        permissions: dict[Use, Permission] = {}
        for use in Use:
            if content_reasons:
                permissions[use] = Permission(False, tuple(content_reasons))
            elif grant is None:
                permissions[use] = Permission(False, ("no usable licence",))
            elif use in grant.allowed:
                conditions = grant.conditions.get(use, ())
                if terms is not None and terms.arrangement:
                    conditions = (*conditions, f"under arrangement: {terms.arrangement}")
                permissions[use] = Permission(True, (f"allowed by {grant.name}",), conditions)
            else:
                why = grant.note or f"{grant.name} does not grant it"
                permissions[use] = Permission(False, (why,))
        warnings: tuple[str, ...] = ()
        if evidence.retracted:
            # Retraction is not a rights change: the content may be kept for controlled historical
            # access. It is kept out of retrieval, answers and any other use that presents it as
            # reliable, and the warning goes wherever the work is shown.
            for use in (
                Use.EMBED,
                Use.INDEX,
                Use.QUOTE,
                Use.REDISTRIBUTE,
                Use.EXTERNAL_PROCESSING,
                Use.TRAIN,
            ):
                if permissions[use].allowed:
                    permissions[use] = Permission(False, ("the work was retracted",))
            warnings = ("This work has been retracted. Do not present it as established evidence.",)
        metadata = self._metadata(terms, status)
        link = Permission(True, ("a link back to the source",))
        return RightsDecision(
            source=evidence.source,
            external_id=evidence.external_id,
            # The decision is about the revision that was asked for, which may differ from the one
            # the evidence describes. Keying it by the evidence's revision would let a denial for an
            # old revision overwrite the decision for the newer one.
            revision=revision_asked if revision_asked is not None else evidence.revision,
            status=status,
            licence_uri=uri if grant else None,
            licence_name=grant.name if grant else None,
            permissions=permissions,
            metadata=metadata,
            link=link,
            attribution=self._attribution(grant, evidence) if grant and grant.attribution else None,
            link_back_required=bool(terms and terms.link_back_required),
            provenance=evidence.provenance,
            verified_at=evidence.verified_at,
            evaluated_at=now,
            policy_version=self.version,
            arrangement=terms.arrangement if terms else None,
            notice=terms.notice if terms else None,
            retracted=evidence.retracted,
            warnings=warnings,
        )

    def _status(
        self, evidence: LicenceEvidence, revision_asked: str | None
    ) -> tuple[EvidenceStatus, list[str]]:
        if evidence.status is not EvidenceStatus.KNOWN:
            return evidence.status, [f"the licence evidence is {evidence.status.value}"]
        if revision_asked is not None and evidence.revision != revision_asked:
            return EvidenceStatus.UNVERIFIED_REVISION, [
                f"the licence was verified for {evidence.revision}, not {revision_asked}"
            ]
        uris = evidence.licence_uris
        normalised = {normalise_uri(u) for u in uris}
        if not uris:
            return EvidenceStatus.MISSING, ["the source states no licence"]
        if None in normalised:
            return EvidenceStatus.MALFORMED, ["the licence reference is not a usable URI"]
        if len(normalised) > 1:
            return EvidenceStatus.CONFLICTING, ["the source states more than one licence"]
        return EvidenceStatus.KNOWN, []

    @staticmethod
    def _metadata(terms: SourceTerms | None, status: EvidenceStatus) -> Permission:
        if terms is None or terms.metadata_licence is None:
            return Permission(False, ("the source grants no use of its metadata",))
        return Permission(True, (f"metadata is under {terms.metadata_licence}",))

    @staticmethod
    def _attribution(grant: Grant, evidence: LicenceEvidence) -> str:
        credit = evidence.credit
        who = ", ".join(credit.authors) if credit and credit.authors else "the authors"
        title = f"“{credit.title}”" if credit and credit.title else "the work"
        where = f", {credit.source_url}" if credit and credit.source_url else ""
        return (
            f"{who}, {title}{where}. Licensed under {grant.name}; "
            "changes, if any, are not endorsed by the authors."
        )


@dataclass(frozen=True)
class Key:
    """Which document revision a decision is about."""

    source: str
    external_id: str
    revision: str | None


class ChangeKind(StrEnum):
    NEW = "new"
    UNCHANGED = "unchanged"
    WIDENED = "widened"  # more is allowed than before
    NARROWED = "narrowed"  # something previously allowed no longer is
    CHANGED = "changed"  # the licence or terms differ, with no use lost
    WITHDRAWN = "withdrawn"  # the source removed it: the content must go
    RETRACTED = "retracted"  # the work was retracted: keep it out of retrieval, with a warning


class Action(StrEnum):
    """What must be undone downstream when a use is no longer allowed. Each is idempotent."""

    DELETE_STORED_CONTENT = "delete-stored-content"
    DELETE_EXTRACTED_TEXT = "delete-extracted-text"
    DELETE_DESCRIPTIVE_METADATA = "delete-descriptive-metadata"
    REMOVE_SOURCE_LINK = "remove-source-link"
    DELETE_EMBEDDINGS = "delete-embeddings"
    REMOVE_FROM_INDEX = "remove-from-index"
    STOP_QUOTING = "stop-quoting"  # also invalidate cached answers that quote it
    STOP_SERVING = "stop-serving"  # no redistribution of the content
    DISABLE_COMMERCIAL = "disable-commercial-use"
    STOP_EXTERNAL_PROCESSING = "stop-external-processing"
    EXCLUDE_FROM_TRAINING = "exclude-from-training"
    MARK_RETRACTED = "mark-retracted"  # annotate, and exclude from default retrieval; deletes nothing


_UNWIND = {
    Use.DOWNLOAD: (Action.DELETE_STORED_CONTENT,),
    Use.STORE: (Action.DELETE_STORED_CONTENT,),
    Use.EXTRACT: (Action.DELETE_EXTRACTED_TEXT, Action.DELETE_EMBEDDINGS, Action.REMOVE_FROM_INDEX),
    Use.EMBED: (Action.DELETE_EMBEDDINGS, Action.REMOVE_FROM_INDEX),
    Use.INDEX: (Action.REMOVE_FROM_INDEX,),
    Use.QUOTE: (Action.STOP_QUOTING,),
    Use.REDISTRIBUTE: (Action.STOP_SERVING,),
    Use.COMMERCIAL: (Action.DISABLE_COMMERCIAL,),
    Use.EXTERNAL_PROCESSING: (Action.STOP_EXTERNAL_PROCESSING,),
    Use.TRAIN: (Action.EXCLUDE_FROM_TRAINING,),
}


@dataclass(frozen=True)
class RightsChange:
    kind: ChangeKind
    revoked: frozenset[Use]
    granted: frozenset[Use]
    licence_before: str | None
    licence_after: str | None
    metadata_revoked: bool = False
    link_revoked: bool = False

    @property
    def actions(self) -> tuple[Action, ...]:
        """Everything to undo downstream, without repeats, most derived data first."""
        order = list(Action)
        wanted = {a for use in self.revoked for a in _UNWIND[use]}
        if self.metadata_revoked:
            wanted.add(Action.DELETE_DESCRIPTIVE_METADATA)
        if self.link_revoked:
            wanted.add(Action.REMOVE_SOURCE_LINK)
        if self.kind is ChangeKind.RETRACTED:
            wanted.add(Action.MARK_RETRACTED)
        return tuple(a for a in order if a in wanted)


@dataclass(frozen=True)
class Pending:
    """Downstream actions recorded with a decision and not yet applied."""

    source: str
    external_id: str
    revision: str | None
    actions: tuple[Action, ...]


def compare(before: RightsDecision | None, after: RightsDecision) -> RightsChange:
    allowed_after = frozenset(u for u, p in after.permissions.items() if p.allowed)
    if before is None:
        return RightsChange(ChangeKind.NEW, frozenset(), allowed_after, None, after.licence_uri)
    allowed_before = frozenset(u for u, p in before.permissions.items() if p.allowed)
    revoked, granted = allowed_before - allowed_after, allowed_after - allowed_before
    metadata_revoked = before.metadata.allowed and not after.metadata.allowed
    link_revoked = before.link.allowed and not after.link.allowed
    if after.status is EvidenceStatus.WITHDRAWN and before.status is not EvidenceStatus.WITHDRAWN:
        kind = ChangeKind.WITHDRAWN
    elif after.retracted and not before.retracted:
        kind = ChangeKind.RETRACTED
    elif revoked:
        kind = ChangeKind.NARROWED
    elif granted:
        kind = ChangeKind.WIDENED
    elif before.fingerprint != after.fingerprint:
        kind = ChangeKind.CHANGED
    else:
        kind = ChangeKind.UNCHANGED
    return RightsChange(
        kind,
        revoked,
        granted,
        before.licence_uri,
        after.licence_uri,
        metadata_revoked,
        link_revoked,
    )


def decision_to_dict(decision: RightsDecision) -> dict[str, object]:
    """JSON-compatible, for storing a decision exactly as it was made."""

    def permission(p: Permission) -> dict[str, object]:
        return {"allowed": p.allowed, "reasons": list(p.reasons), "conditions": list(p.conditions)}

    return {
        "source": decision.source,
        "external_id": decision.external_id,
        "revision": decision.revision,
        "status": decision.status.value,
        "licence_uri": decision.licence_uri,
        "licence_name": decision.licence_name,
        "permissions": {use.value: permission(p) for use, p in decision.permissions.items()},
        "metadata": permission(decision.metadata),
        "link": permission(decision.link),
        "attribution": decision.attribution,
        "link_back_required": decision.link_back_required,
        "provenance": decision.provenance,
        "verified_at": decision.verified_at.isoformat(),
        "evaluated_at": decision.evaluated_at.isoformat(),
        "policy_version": decision.policy_version,
        "arrangement": decision.arrangement,
        "notice": decision.notice,
        "retracted": decision.retracted,
        "warnings": list(decision.warnings),
    }


def decision_from_dict(data: Mapping[str, object]) -> RightsDecision:
    """The inverse of `decision_to_dict`. Raises InvalidInputError for anything it cannot read, so a
    damaged record is an error and never a more permissive decision."""

    def permission(raw: object) -> Permission:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("allowed"), bool):
            raise InvalidInputError("a stored permission is damaged")
        return Permission(
            raw["allowed"],
            tuple(map(str, raw.get("reasons", ()))),
            tuple(map(str, raw.get("conditions", ()))),
        )

    try:
        raw_permissions = data["permissions"]
        if not isinstance(raw_permissions, Mapping):
            raise InvalidInputError("a stored decision is damaged")
        permissions = {Use(name): permission(raw) for name, raw in raw_permissions.items()}
        if set(permissions) != set(Use):
            raise InvalidInputError("a stored decision does not cover every use")
        revision = data["revision"]
        raw_warnings = data.get("warnings", [])
        return RightsDecision(
            source=str(data["source"]),
            external_id=str(data["external_id"]),
            revision=None if revision is None else str(revision),
            status=EvidenceStatus(str(data["status"])),
            licence_uri=None if data["licence_uri"] is None else str(data["licence_uri"]),
            licence_name=None if data["licence_name"] is None else str(data["licence_name"]),
            permissions=permissions,
            metadata=permission(data["metadata"]),
            link=permission(data["link"]),
            attribution=None if data["attribution"] is None else str(data["attribution"]),
            link_back_required=bool(data["link_back_required"]),
            provenance=str(data["provenance"]),
            verified_at=datetime.fromisoformat(str(data["verified_at"])),
            evaluated_at=datetime.fromisoformat(str(data["evaluated_at"])),
            policy_version=str(data["policy_version"]),
            arrangement=None if data.get("arrangement") is None else str(data["arrangement"]),
            notice=None if data.get("notice") is None else str(data["notice"]),
            retracted=bool(data.get("retracted", False)),
            warnings=tuple(str(w) for w in raw_warnings) if isinstance(raw_warnings, list) else (),
        )
    except (KeyError, ValueError, TypeError) as error:
        raise InvalidInputError("a stored decision is damaged") from error
