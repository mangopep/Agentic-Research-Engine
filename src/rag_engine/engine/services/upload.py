"""A file a person gives to their own installation: checked, stored, recorded with who vouched for it.

The same path as any ingested document (rights decision, vault, metadata), with one difference in where the
rights come from: the person who uploads must say they may use the file for their own research, and that
statement is recorded with the time. Without it nothing is stored. The grant it leads to allows reading,
indexing, embedding and quoting inside this installation and nothing that leaves it (see `OWNER_SUPPLIED`).

What is stored is named by the file's own hash, so uploading the same file twice is one document.
Processing and indexing then happen as for every other document; the upload only makes it ready for them.
"""

import hashlib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.errors import InvalidInputError, PayloadTooLargeError
from rag_engine.engine.core.ingestion import IngestJob
from rag_engine.engine.core.rights import (
    FULL_INGESTION,
    OWNER_SUPPLIED_URI,
    EvidenceStatus,
    LicenceEvidence,
)
from rag_engine.engine.core.sources import DocumentRef
from rag_engine.engine.core.storage import ObjectRef
from rag_engine.engine.services.ingestion import PARSER_PENDING, MetadataSink, Vault
from rag_engine.engine.services.processing import sniff
from rag_engine.engine.services.rights import ContentRights

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MEDIA_TYPES = {"pdf": "application/pdf", "jats": "application/xml"}
TITLE_CHARS = 300
_UNSAFE = re.compile(r"[^\w .,()\-]+")


class UploadSource:
    """The 'source' of an uploaded file: it vouches only that the person said they may use it."""

    name = "upload"

    def __init__(self, vouched: dict[str, tuple[datetime, str]] | None = None) -> None:
        self._vouched: dict[str, tuple[datetime, str]] = vouched if vouched is not None else {}

    def vouch(self, external_id: str, note: str) -> None:
        self._vouched[external_id] = (datetime.now(UTC), note[:300])

    async def licence_evidence(self, external_id: str, revision: str | None = None) -> LicenceEvidence:
        when, note = self._vouched.get(external_id, (datetime.now(UTC), ""))
        known = external_id in self._vouched
        return LicenceEvidence(
            source=self.name,
            external_id=external_id,
            revision=revision,
            status=EvidenceStatus.KNOWN if known else EvidenceStatus.MISSING,
            licence_uris=(OWNER_SUPPLIED_URI,) if known else (),
            provenance=(
                f"the person who uploaded the file stated on {when:%Y-%m-%d %H:%M} UTC that they may use it "
                f"for their own research{f' ({note})' if note else ''}"
            ),
            verified_at=when,
        )


class BytesDownload:
    """In-memory content in the shape the vault takes: a stream of bytes with its hash and size."""

    def __init__(self, content: bytes, media_type: str) -> None:
        self._content = content
        self.media_type = media_type
        self.observed_at = datetime.now(UTC)
        self.sha256 = hashlib.sha256(content).hexdigest()
        self.size = len(content)

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._pieces()

    async def _pieces(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._content), 1024 * 1024):
            yield self._content[start : start + 1024 * 1024]

    async def aclose(self) -> None:
        return None


@dataclass(frozen=True)
class Uploaded:
    external_id: str
    title: str
    media_type: str
    size: int
    sha256: str


def clean_title(filename: str) -> str:
    stem = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = re.sub(r"\.(pdf|xml|nxml)$", "", stem, flags=re.I)
    return _UNSAFE.sub(" ", stem).strip()[:TITLE_CHARS] or "Untitled upload"


class UploadService:
    def __init__(
        self, rights: ContentRights, vault: Vault, metadata: MetadataSink, source: UploadSource
    ) -> None:
        self._rights, self._vault, self._metadata, self._source = rights, vault, metadata, source

    async def accept(
        self, collection_id: UUID, filename: str, content: bytes, *, may_use: bool, note: str = ""
    ) -> Uploaded:
        if not may_use:
            raise InvalidInputError(
                "say that you may use this file for your own research; nothing was stored"
            )
        if not content:
            raise InvalidInputError("the file is empty")
        if len(content) > MAX_UPLOAD_BYTES:
            raise PayloadTooLargeError(f"the file is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        kind = sniff(content)
        if kind is None:
            raise InvalidInputError("only PDF files and PubMed Central XML articles are accepted")
        media_type = MEDIA_TYPES[kind]
        digest = hashlib.sha256(content).hexdigest()
        external_id = f"upload-{digest[:24]}"
        title = clean_title(filename)
        self._source.vouch(external_id, note)
        ref = DocumentRef(external_id=external_id, title=title, media_type=media_type)
        # The vouching is recorded before anything is stored: if the rights refuse, nothing is kept.
        decision = await self._rights.authorize(self._source, ref, FULL_INGESTION)
        job = IngestJob.from_ref(self._source.name, collection_id, ref)
        download = BytesDownload(content, media_type)

        def describe(stored: ObjectRef) -> NewVersion:
            return NewVersion(
                collection_id=collection_id,
                source=self._source.name,
                external_id=external_id,
                content_hash=stored.sha256,
                parser_version=PARSER_PENDING,
                chunker_version=PARSER_PENDING,
                observed_at=download.observed_at,
                title=title,
                object_key=stored.key,
                source_revision=None,
            )

        await self._vault.save(collection_id, download, describe)
        await self._metadata.keep(job, decision)
        return Uploaded(external_id, title, media_type, len(content), digest)
