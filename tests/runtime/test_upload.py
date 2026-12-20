"""A person's own file: what is required before anything is stored, and what the rights then allow."""

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest

from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import InvalidInputError, PayloadTooLargeError
from rag_engine.engine.core.rights import (
    OWNER_SUPPLIED_URI,
    Action,
    EvidenceStatus,
    LicenceEvidence,
    RightsDecision,
    RightsPolicy,
    Use,
)
from rag_engine.engine.core.storage import ObjectRef
from rag_engine.engine.services.rights import ContentRights
from rag_engine.engine.services.upload import (
    MAX_UPLOAD_BYTES,
    UploadService,
    UploadSource,
    clean_title,
)

COLLECTION = UUID(int=1)
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n" + b"x" * 100
JATS = b"<?xml version='1.0'?><article><front/></article>"


class Registry:
    def __init__(self) -> None:
        self.decisions: dict[tuple[str, str, str | None], RightsDecision] = {}

    async def get(self, source: str, external_id: str, revision: str | None) -> RightsDecision | None:
        return self.decisions.get((source, external_id, revision))

    async def record(self, decision: RightsDecision, change: Any) -> None:
        self.decisions[(decision.source, decision.external_id, decision.revision)] = decision

    async def pending(self, limit: int = 100) -> list[Any]:
        return []

    async def complete(self, pending: Any) -> None: ...

    async def due(self, source: str, verified_before: Any, limit: int) -> list[Any]:
        return []


class Sink:
    async def apply(
        self, source: str, external_id: str, revision: str | None, actions: tuple[Action, ...]
    ) -> None: ...


class Vault:
    def __init__(self) -> None:
        self.saved: list[tuple[UUID, bytes, NewVersion]] = []

    async def save(
        self, collection_id: UUID, content: Any, describe: Callable[[ObjectRef], NewVersion]
    ) -> Any:
        data = b"".join([piece async for piece in content])
        ref = ObjectRef(collection_id, content.sha256)
        self.saved.append((collection_id, data, describe(ref)))
        return ref, None


class Metadata:
    def __init__(self) -> None:
        self.kept: list[Any] = []

    async def keep(self, job: Any, decision: RightsDecision) -> None:
        self.kept.append((job, decision))


def parts() -> tuple[UploadService, Registry, Vault, Metadata]:
    registry, vault, metadata = Registry(), Vault(), Metadata()
    rights = ContentRights(RightsPolicy(), registry, Sink())
    return UploadService(rights, vault, metadata, UploadSource()), registry, vault, metadata


def accept(service: UploadService, name: str, content: bytes, **options: Any) -> Any:
    return asyncio.run(service.accept(COLLECTION, name, content, **{"may_use": True, **options}))


def test_a_pdf_the_person_may_use_is_stored_recorded_and_named_by_its_own_hash() -> None:
    service, registry, vault, metadata = parts()
    result = accept(service, "My Paper (final).pdf", PDF, note="my own thesis")
    assert result.title == "My Paper (final)"
    assert result.external_id.startswith("upload-")
    ((_, stored, version),) = vault.saved
    assert stored == PDF
    assert (version.source, version.parser_version, version.title) == (
        "upload",
        "pending",
        "My Paper (final)",
    )
    decision = next(iter(registry.decisions.values()))
    assert decision.licence_uri is not None
    assert decision.licence_name == "Owner-supplied document"
    assert "my own thesis" in decision.provenance
    assert metadata.kept


def test_the_grant_covers_reading_and_quoting_at_home_and_nothing_that_leaves() -> None:
    service, registry, _, _ = parts()
    accept(service, "a.pdf", PDF)
    decision = next(iter(registry.decisions.values()))
    for use in (Use.STORE, Use.EXTRACT, Use.EMBED, Use.INDEX, Use.QUOTE):
        assert decision.permissions[use].allowed, use
    for use in (Use.REDISTRIBUTE, Use.COMMERCIAL, Use.EXTERNAL_PROCESSING, Use.TRAIN):
        assert not decision.permissions[use].allowed, use


def test_without_the_statement_nothing_is_stored_and_no_right_is_recorded() -> None:
    service, registry, vault, _ = parts()
    with pytest.raises(InvalidInputError, match="nothing was stored"):
        accept(service, "a.pdf", PDF, may_use=False)
    assert (vault.saved, registry.decisions) == ([], {})


def test_the_same_file_twice_is_the_same_document() -> None:
    service, _, vault, _ = parts()
    first, second = accept(service, "a.pdf", PDF), accept(service, "copy of a.pdf", PDF)
    assert first.external_id == second.external_id
    assert len(vault.saved) == 2  # the vault itself stores identical content once; the version is the same


def test_only_pdf_and_pmc_xml_by_what_the_bytes_are_not_by_the_name() -> None:
    service, _, vault, _ = parts()
    assert accept(service, "paper.txt", PDF).media_type == "application/pdf"  # the name does not decide
    assert accept(service, "paper.pdf", JATS).media_type == "application/xml"
    with pytest.raises(InvalidInputError, match="only PDF"):
        accept(service, "paper.pdf", b"MZ\x90\x00 an executable named paper.pdf")
    with pytest.raises(InvalidInputError, match="empty"):
        accept(service, "empty.pdf", b"")
    with pytest.raises(PayloadTooLargeError):
        accept(service, "big.pdf", PDF + b"x" * MAX_UPLOAD_BYTES)
    assert len(vault.saved) == 2


def test_the_owner_supplied_licence_is_honoured_only_when_the_upload_source_names_it() -> None:
    evidence = LicenceEvidence(
        "pmc",
        "PMC1",
        None,
        EvidenceStatus.KNOWN,
        (OWNER_SUPPLIED_URI,),
        "a published source",
        UploadSource_now(),
    )
    decision = RightsPolicy().evaluate(evidence)
    assert not decision.allows(Use.STORE)
    assert "not recognised" in " ".join(decision.permissions[Use.STORE].reasons)


def UploadSource_now() -> Any:  # noqa: N802
    from datetime import UTC, datetime

    return datetime.now(UTC)


@pytest.mark.parametrize(
    ("name", "title"),
    [
        ("C:\\Users\\me\\Desktop\\Results v2.PDF", "Results v2"),
        ("../../etc/passwd.pdf", "passwd"),
        ("<script>alert(1)</script>.pdf", "script"),
        ("", "Untitled upload"),
        ("x" * 500 + ".pdf", "x" * 300),
    ],
)
def test_a_filename_becomes_a_plain_title(name: str, title: str) -> None:
    assert clean_title(name) == title
