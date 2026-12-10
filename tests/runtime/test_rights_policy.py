"""Rights decisions: nothing is allowed unless the evidence and the policy both say so."""

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from rag_engine.engine.core.errors import ContentRightsError, InvalidInputError
from rag_engine.engine.core.rights import (
    ARXIV_TERMS,
    FULL_INGESTION,
    LICENCES,
    Action,
    ChangeKind,
    Credit,
    EvidenceStatus,
    LicenceEvidence,
    RightsPolicy,
    SourceTerms,
    Use,
    compare,
    normalise_uri,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
CREDIT = Credit("A Study", ("Ada Lovelace", "Alan Turing"), "https://arxiv.org/abs/2412.00001v1")
CC = "http://creativecommons.org/licenses/"
ARRANGED = RightsPolicy().with_arrangement("arxiv", "agreement 2026-11-30")


def evidence(
    *uris: str,
    status: EvidenceStatus = EvidenceStatus.KNOWN,
    source: str = "arxiv",
    revision: str | None = "v1",
) -> LicenceEvidence:
    return LicenceEvidence(
        source, "2412.00001", revision, status, uris, "test", NOW - timedelta(hours=1), CREDIT
    )


def allowed(decision: object) -> set[Use]:
    return {u for u, p in decision.permissions.items() if p.allowed}  # type: ignore[attr-defined]


EVERYTHING = set(Use)
# What a licence that does not mention external model providers or training grants.
BASE = EVERYTHING - {Use.EXTERNAL_PROCESSING, Use.TRAIN}
# A withdrawal undoes these: everything that could have been allowed under such a licence.
UNDONE_BY_WITHDRAWAL = set(Action) - {
    Action.STOP_EXTERNAL_PROCESSING,
    Action.EXCLUDE_FROM_TRAINING,
    Action.MARK_RETRACTED,
    Action.DELETE_DESCRIPTIVE_METADATA,  # only when the right to keep metadata ends
    Action.REMOVE_SOURCE_LINK,  # only when the right to keep the link ends
}


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("http://creativecommons.org/publicdomain/zero/1.0/", EVERYTHING),
        (f"{CC}by/4.0/", BASE),
        (f"{CC}by/3.0/", BASE),
        (f"{CC}by-sa/4.0/", BASE),
        (f"{CC}by-nc-sa/4.0/", BASE - {Use.COMMERCIAL}),
        (f"{CC}by-nc-nd/4.0/", {Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE}),
        ("http://arxiv.org/licenses/nonexclusive-distrib/1.0/", set()),
        ("https://arxiv.org/licenses/assumed-1991-2003/", set()),
    ],
)
def test_each_licence_grants_exactly_what_its_terms_grant_when_the_source_allows_content(
    uri: str, expected: set[Use]
) -> None:
    decision = ARRANGED.evaluate(evidence(uri), NOW)
    assert allowed(decision) == expected
    assert decision.status is EvidenceStatus.KNOWN


def test_every_licence_in_the_table_is_exercised() -> None:
    for grant in LICENCES:
        decision = ARRANGED.evaluate(evidence(f"https://{grant.uris[0]}"), NOW)
        assert decision.licence_name == grant.name
        assert allowed(decision) == set(grant.allowed)


@pytest.mark.parametrize(
    "uri",
    [
        f"{CC}by-nc/4.0/",  # not an arXiv option and not in the table
        f"{CC}by-nd/4.0/",
        f"{CC}by/2.0/",
        "https://example.org/licence",
        "https://creativecommons.org/licenses/by/4.0/extra",
        "https://evil.example/creativecommons.org/licenses/by/4.0",
    ],
)
def test_a_licence_that_is_not_recognised_allows_no_content(uri: str) -> None:
    decision = ARRANGED.evaluate(evidence(uri), NOW)
    assert allowed(decision) == set()
    assert decision.licence_uri is None
    assert "not recognised" in decision.permissions[Use.STORE].reasons[0]


@pytest.mark.parametrize(
    ("uris", "status", "reason"),
    [
        ((), EvidenceStatus.KNOWN, "no licence"),  # claimed known but empty: treated as missing
        (("",), EvidenceStatus.KNOWN, "not a usable"),
        (("not a uri",), EvidenceStatus.KNOWN, "not a usable"),
        (("javascript:alert(1)",), EvidenceStatus.KNOWN, "not a usable"),
        (("ftp://creativecommons.org/licenses/by/4.0/",), EvidenceStatus.KNOWN, "not a usable"),
        (("https://user:pw@creativecommons.org/licenses/by/4.0/",), EvidenceStatus.KNOWN, "not a usable"),
        ((f"{CC}by/4.0/", f"{CC}by-nc-nd/4.0/"), EvidenceStatus.KNOWN, "more than one"),
        ((), EvidenceStatus.MISSING, "missing"),
        ((), EvidenceStatus.MALFORMED, "malformed"),
        ((f"{CC}by/4.0/",), EvidenceStatus.CONFLICTING, "conflicting"),
        ((f"{CC}by/4.0/",), EvidenceStatus.WITHDRAWN, "withdrawn"),
        ((f"{CC}by/4.0/",), EvidenceStatus.UNVERIFIED_REVISION, "unverified"),
    ],
)
def test_missing_malformed_conflicting_or_withdrawn_evidence_denies_everything(
    uris: tuple[str, ...], status: EvidenceStatus, reason: str
) -> None:
    decision = ARRANGED.evaluate(evidence(*uris, status=status), NOW)
    assert allowed(decision) == set()
    assert reason in " ".join(decision.permissions[Use.DOWNLOAD].reasons).lower()
    with pytest.raises(ContentRightsError):
        decision.require(*FULL_INGESTION)


def test_the_same_licence_written_two_ways_is_not_a_conflict() -> None:
    both = (f"{CC}by/4.0/", "https://www.creativecommons.org/licenses/by/4.0")
    assert allowed(ARRANGED.evaluate(evidence(*both), NOW)) == BASE


def test_evidence_for_another_revision_does_not_carry_over() -> None:
    decision = ARRANGED.evaluate(evidence(f"{CC}by/4.0/", revision="v2"), NOW, revision_asked="v1")
    assert decision.status is EvidenceStatus.UNVERIFIED_REVISION
    assert allowed(decision) == set()
    assert allowed(ARRANGED.evaluate(evidence(f"{CC}by/4.0/", revision="v2"), NOW, revision_asked="v2"))


def test_the_arxiv_default_denies_content_even_under_a_permissive_licence() -> None:
    """arXiv forbids harvesting its content except by special arrangement; none is recorded."""
    decision = RightsPolicy().evaluate(evidence(f"{CC}by/4.0/"), NOW)
    assert allowed(decision) == set()
    assert "special arrangement" in decision.permissions[Use.STORE].reasons[0]
    assert decision.metadata.allowed  # the metadata is CC0
    assert decision.link.allowed
    assert decision.link_back_required


def test_recording_an_arrangement_lifts_only_that_block_and_is_kept_with_the_decision() -> None:
    decision = ARRANGED.evaluate(evidence(f"{CC}by/4.0/"), NOW)
    assert decision.allows(*FULL_INGESTION)
    assert decision.arrangement == "agreement 2026-11-30"
    assert "under arrangement: agreement 2026-11-30" in decision.permissions[Use.STORE].conditions
    with pytest.raises(InvalidInputError):
        RightsPolicy().with_arrangement("arxiv", "  ")


def test_an_arrangement_does_not_lift_a_restrictive_licence() -> None:
    assert (
        allowed(ARRANGED.evaluate(evidence("https://arxiv.org/licenses/nonexclusive-distrib/1.0/"), NOW))
        == set()
    )


def test_an_unknown_source_gets_nothing_and_no_metadata() -> None:
    decision = RightsPolicy().evaluate(evidence(f"{CC}by/4.0/", source="mystery"), NOW)
    assert allowed(decision) == set()
    assert not decision.metadata.allowed
    assert decision.link.allowed  # a link back to the source is not a copy of its content


def test_a_source_that_denies_content_outright_is_obeyed() -> None:
    policy = RightsPolicy(
        (SourceTerms("web", "creativecommons.org/publicdomain/zero/1.0", full_content="denied"),)
    )
    assert allowed(policy.evaluate(evidence(f"{CC}by/4.0/", source="web"), NOW)) == set()


def test_conditions_and_attribution_are_carried_with_the_decision() -> None:
    sa = ARRANGED.evaluate(evidence(f"{CC}by-sa/4.0/"), NOW)
    assert any("ShareAlike" in c for c in sa.permissions[Use.REDISTRIBUTE].conditions)
    assert sa.attribution is not None
    for needle in ("Ada Lovelace, Alan Turing", "A Study", "arxiv.org/abs/2412.00001v1", "CC BY-SA 4.0"):
        assert needle in sa.attribution
    nc = ARRANGED.evaluate(evidence(f"{CC}by-nc-sa/4.0/"), NOW)
    assert "non-commercial purposes only" in nc.permissions[Use.EMBED].conditions
    assert (
        ARRANGED.evaluate(evidence("http://creativecommons.org/publicdomain/zero/1.0/"), NOW).attribution
        is None
    )


def test_the_decision_records_provenance_times_and_the_policy_version() -> None:
    decision = ARRANGED.evaluate(evidence(f"{CC}by/4.0/"), NOW)
    assert decision.provenance == "test"
    assert decision.verified_at == NOW - timedelta(hours=1)
    assert decision.evaluated_at == NOW
    assert decision.policy_version == ARRANGED.version
    assert decision.licence_uri == "creativecommons.org/licenses/by/4.0"


def test_require_names_what_is_refused_and_why() -> None:
    decision = ARRANGED.evaluate(evidence(f"{CC}by-nc-nd/4.0/"), NOW)
    decision.require(Use.DOWNLOAD, Use.STORE)
    with pytest.raises(ContentRightsError, match=r"extract.*embed"):
        decision.require(Use.EXTRACT, Use.EMBED)
    assert not decision.allows(*FULL_INGESTION)


def test_a_naive_verification_time_is_refused() -> None:
    with pytest.raises(InvalidInputError):
        LicenceEvidence("arxiv", "x", None, EvidenceStatus.KNOWN, (), "t", datetime(2026, 1, 1))


# --- address normalisation -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://creativecommons.org/licenses/by/4.0/", "creativecommons.org/licenses/by/4.0"),
        ("https://www.CreativeCommons.org/licenses/BY/4.0", "creativecommons.org/licenses/by/4.0"),
        ("https://creativecommons.org/licenses/by/4.0/?x=1#frag", "creativecommons.org/licenses/by/4.0"),
    ],
)
def test_equivalent_spellings_normalise_alike(raw: str, expected: str) -> None:
    assert normalise_uri(raw) == expected


@pytest.mark.parametrize(
    "raw", ["", " ", "x", "ftp://a.org/x", "https:///x", "https://a b.org/x", "https://a.org/x\n", "a" * 400]
)
def test_unusable_references_are_rejected(raw: str) -> None:
    assert normalise_uri(raw) is None


@given(st.text(max_size=80))
def test_normalising_never_raises_and_only_returns_plain_text(raw: str) -> None:
    result = normalise_uri(raw)
    assert result is None or (result == result.lower() and "://" not in result and " " not in result)


@given(st.text(max_size=60))
def test_nothing_unrecognised_is_ever_allowed(raw: str) -> None:
    decision = ARRANGED.evaluate(evidence(raw), NOW)
    if decision.licence_uri is None:
        assert allowed(decision) == set()


# --- change and deletion propagation ---------------------------------------------------------


def decide(uri: str, status: EvidenceStatus = EvidenceStatus.KNOWN, policy: RightsPolicy = ARRANGED):  # type: ignore[no-untyped-def]
    return policy.evaluate(evidence(uri, status=status), NOW)


def test_the_first_decision_is_new_and_a_repeat_is_unchanged() -> None:
    first = decide(f"{CC}by/4.0/")
    assert compare(None, first).kind is ChangeKind.NEW
    assert compare(first, decide(f"{CC}by/4.0/")).kind is ChangeKind.UNCHANGED


def test_a_licence_that_grants_less_narrows_and_names_what_to_undo() -> None:
    change = compare(decide(f"{CC}by/4.0/"), decide(f"{CC}by-nc-nd/4.0/"))
    assert change.kind is ChangeKind.NARROWED
    assert change.revoked == {Use.EXTRACT, Use.EMBED, Use.INDEX, Use.QUOTE, Use.COMMERCIAL}
    assert change.actions == (
        Action.DELETE_EXTRACTED_TEXT,
        Action.DELETE_EMBEDDINGS,
        Action.REMOVE_FROM_INDEX,
        Action.STOP_QUOTING,
        Action.DISABLE_COMMERCIAL,
    )
    assert change.licence_before == "creativecommons.org/licenses/by/4.0"


def test_a_withdrawal_undoes_everything_derived_from_the_content() -> None:
    change = compare(decide(f"{CC}by/4.0/"), decide(f"{CC}by/4.0/", EvidenceStatus.WITHDRAWN))
    assert change.kind is ChangeKind.WITHDRAWN
    assert set(change.actions) == UNDONE_BY_WITHDRAWAL


def test_a_licence_that_grants_more_widens_and_undoes_nothing() -> None:
    change = compare(decide(f"{CC}by-nc-nd/4.0/"), decide(f"{CC}by/4.0/"))
    assert change.kind is ChangeKind.WIDENED
    assert change.actions == ()


def test_a_change_without_a_lost_use_is_reported_but_undoes_nothing() -> None:
    change = compare(decide(f"{CC}by/4.0/"), decide(f"{CC}by/3.0/"))
    assert change.kind is ChangeKind.CHANGED
    assert change.actions == ()


def test_losing_the_arrangement_undoes_stored_content() -> None:
    change = compare(decide(f"{CC}by/4.0/"), decide(f"{CC}by/4.0/", policy=RightsPolicy()))
    assert change.kind is ChangeKind.NARROWED
    assert Action.DELETE_STORED_CONTENT in change.actions


def test_a_new_policy_version_changes_the_fingerprint() -> None:
    a = ARRANGED.evaluate(evidence(f"{CC}by/4.0/"), NOW)
    b = (
        RightsPolicy((ARXIV_TERMS,), LICENCES, "next")
        .with_arrangement("arxiv", "x")
        .evaluate(evidence(f"{CC}by/4.0/"), NOW)
    )
    assert a.fingerprint != b.fingerprint


def test_a_source_with_open_terms_works_the_same_way() -> None:
    policy = RightsPolicy((SourceTerms("web", "creativecommons.org/publicdomain/zero/1.0"),))
    assert policy.evaluate(evidence(f"{CC}by/4.0/", source="web"), NOW).allows(*FULL_INGESTION)


def test_a_decision_is_about_the_revision_asked_for_not_the_one_the_evidence_describes() -> None:
    decision = ARRANGED.evaluate(evidence(f"{CC}by/4.0/", revision="v2"), NOW, revision_asked="v1")
    assert decision.revision == "v1"  # it must not be stored over the decision for v2
    assert ARRANGED.evaluate(evidence(f"{CC}by/4.0/", revision="v2"), NOW).revision == "v2"


# --- storing a decision ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [f"{CC}by/4.0/", f"{CC}by-nc-nd/4.0/", "https://arxiv.org/licenses/nonexclusive-distrib/1.0/", "junk"],
)
def test_a_decision_survives_storage_unchanged(uri: str) -> None:
    import json

    from rag_engine.engine.core.rights import decision_from_dict, decision_to_dict

    decision = ARRANGED.evaluate(evidence(uri), NOW)
    restored = decision_from_dict(json.loads(json.dumps(decision_to_dict(decision))))
    assert restored == decision
    assert restored.fingerprint == decision.fingerprint


@pytest.mark.parametrize(
    "damage",
    [
        lambda d: d.pop("permissions"),
        lambda d: d["permissions"].pop("embed"),
        lambda d: d["permissions"]["store"].update(allowed="yes"),
        lambda d: d.update(status="mostly-fine"),
        lambda d: d.update(verified_at="yesterday"),
        lambda d: d.update(permissions=[]),
        lambda d: d["permissions"].update(teleport={"allowed": True}),
    ],
)
def test_a_damaged_stored_decision_is_an_error_never_a_more_permissive_one(damage: object) -> None:
    from rag_engine.engine.core.rights import decision_from_dict, decision_to_dict

    data = decision_to_dict(ARRANGED.evaluate(evidence(f"{CC}by/4.0/"), NOW))
    damage(data)  # type: ignore[operator]
    with pytest.raises(InvalidInputError):
        decision_from_dict(data)


# --- sources that name a licence without a version, and sources that require a notice -----------

PMC_ALLOWED = {
    "CC0": ("https://creativecommons.org/publicdomain/zero/1.0/", EVERYTHING),
    "CC BY": ("https://creativecommons.org/licenses/by/", BASE),
    "CC BY-SA": ("https://creativecommons.org/licenses/by-sa/", BASE),
    "CC BY-NC": ("https://creativecommons.org/licenses/by-nc/", BASE - {Use.COMMERCIAL}),
    "CC BY-NC-SA": ("https://creativecommons.org/licenses/by-nc-sa/", BASE - {Use.COMMERCIAL}),
    "CC BY-ND": (
        "https://creativecommons.org/licenses/by-nd/",
        {Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE, Use.COMMERCIAL},
    ),
    "CC BY-NC-ND": (
        "https://creativecommons.org/licenses/by-nc-nd/",
        {Use.DOWNLOAD, Use.STORE, Use.REDISTRIBUTE},
    ),
    "TDM": ("https://pmc.ncbi.nlm.nih.gov/tools/textmining/tdm", {Use.DOWNLOAD, Use.STORE, Use.EXTRACT}),
}


@pytest.mark.parametrize("code", sorted(PMC_ALLOWED))
def test_a_source_that_names_the_licence_without_a_version_gets_the_same_terms(code: str) -> None:
    uri, expected = PMC_ALLOWED[code]
    decision = RightsPolicy().evaluate(evidence(uri, source="pmc"), NOW)
    assert allowed(decision) == expected  # no arrangement is needed: PMC provides it for mining


def test_a_source_notice_travels_with_every_decision_and_survives_storage() -> None:
    import json

    from rag_engine.engine.core.rights import decision_from_dict, decision_to_dict

    decision = RightsPolicy().evaluate(evidence(f"{CC}by/4.0/", source="pmc"), NOW)
    assert decision.notice is not None
    assert "Not endorsed by NLM" in decision.notice
    assert decision_from_dict(json.loads(json.dumps(decision_to_dict(decision)))) == decision
    arxiv = RightsPolicy().evaluate(evidence(f"{CC}by/4.0/"), NOW)
    assert arxiv.notice == "Thank you to arXiv for use of its open access interoperability."


def test_the_notice_is_kept_when_an_arrangement_is_recorded_and_changes_the_fingerprint_if_it_changes() -> (
    None
):
    policy = RightsPolicy().with_arrangement("pmc", "agreement")
    assert policy.evaluate(evidence(f"{CC}by/4.0/", source="pmc"), NOW).notice is not None
    one = RightsPolicy().evaluate(evidence(f"{CC}by/4.0/", source="pmc"), NOW)
    other = RightsPolicy((SourceTerms("pmc", "x", notice="a different notice"),)).evaluate(
        evidence(f"{CC}by/4.0/", source="pmc"), NOW
    )
    assert one.fingerprint != other.fingerprint


# --- external model providers, training and retraction ------------------------------------------


@pytest.mark.parametrize(
    ("uri", "granted"),
    [
        ("http://creativecommons.org/publicdomain/zero/1.0/", True),
        (f"{CC}by/4.0/", False),
        (f"{CC}by-sa/4.0/", False),
        (f"{CC}by-nc-sa/4.0/", False),
        (f"{CC}by-nc-nd/4.0/", False),
        ("https://arxiv.org/licenses/nonexclusive-distrib/1.0/", False),
    ],
)
def test_external_processing_and_training_are_granted_only_by_a_public_domain_dedication(
    uri: str, granted: bool
) -> None:
    decision = ARRANGED.evaluate(evidence(uri), NOW)
    assert decision.allows(Use.EXTERNAL_PROCESSING) is granted
    assert decision.allows(Use.TRAIN) is granted


def test_nothing_that_is_not_recognised_may_go_to_a_provider_or_into_a_model() -> None:
    for status in (EvidenceStatus.MISSING, EvidenceStatus.CONFLICTING, EvidenceStatus.WITHDRAWN):
        decision = ARRANGED.evaluate(evidence(f"{CC}by/4.0/", status=status), NOW)
        assert not decision.allows(Use.EXTERNAL_PROCESSING)
        assert not decision.allows(Use.TRAIN)


def retracted(uri: str = f"{CC}by/4.0/") -> LicenceEvidence:
    return LicenceEvidence(
        "arxiv", "2412.00001", "v1", EvidenceStatus.KNOWN, (uri,), "t", NOW, CREDIT, retracted=True
    )


def test_a_retracted_work_keeps_its_rights_but_is_kept_out_of_retrieval_and_carries_a_warning() -> None:
    decision = ARRANGED.evaluate(retracted(), NOW)
    assert decision.retracted
    assert decision.status is EvidenceStatus.KNOWN  # its rights are intact
    assert decision.warnings
    assert decision.allows(Use.DOWNLOAD, Use.STORE, Use.EXTRACT)  # preserved for controlled historical access
    for use in (Use.EMBED, Use.INDEX, Use.QUOTE, Use.REDISTRIBUTE, Use.EXTERNAL_PROCESSING, Use.TRAIN):
        assert not decision.allows(use)
    for use in (Use.EMBED, Use.INDEX, Use.QUOTE, Use.REDISTRIBUTE):  # the licence allowed these
        assert "retracted" in decision.permissions[use].reasons[0]
    with pytest.raises(ContentRightsError):
        decision.require(*FULL_INGESTION)  # it is not ingested for retrieval


def test_a_retraction_is_not_a_withdrawal_and_deletes_nothing_that_is_stored() -> None:
    change = compare(decide(f"{CC}by/4.0/"), ARRANGED.evaluate(retracted(), NOW))
    assert change.kind is ChangeKind.RETRACTED
    assert Action.MARK_RETRACTED in change.actions
    assert Action.DELETE_STORED_CONTENT not in change.actions
    assert Action.DELETE_EXTRACTED_TEXT not in change.actions
    assert {Action.DELETE_EMBEDDINGS, Action.REMOVE_FROM_INDEX, Action.STOP_QUOTING} <= set(change.actions)


def test_withdrawal_still_wins_over_retraction() -> None:
    both = LicenceEvidence(
        "arxiv",
        "2412.00001",
        "v1",
        EvidenceStatus.WITHDRAWN,
        (f"{CC}by/4.0/",),
        "t",
        NOW,
        CREDIT,
        retracted=True,
    )
    change = compare(decide(f"{CC}by/4.0/"), ARRANGED.evaluate(both, NOW))
    assert change.kind is ChangeKind.WITHDRAWN
    assert Action.DELETE_STORED_CONTENT in change.actions


def test_retraction_is_part_of_the_fingerprint_and_survives_storage() -> None:
    import json

    from rag_engine.engine.core.rights import decision_from_dict, decision_to_dict

    plain, flagged = decide(f"{CC}by/4.0/"), ARRANGED.evaluate(retracted(), NOW)
    assert plain.fingerprint != flagged.fingerprint
    assert decision_from_dict(json.loads(json.dumps(decision_to_dict(flagged)))) == flagged
