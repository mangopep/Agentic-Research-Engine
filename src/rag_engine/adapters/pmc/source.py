"""PMC Open Access articles as an `IncrementalSource`, `StreamingSource` and `LicensedSource`.

The dataset is published for text mining under each article's own licence, as one prefix per
article *version* (`PMC123.1/`) holding JATS XML, text and a JSON record that names the licence,
says whether the version was retracted, and carries the MD5 of every object. A copy of each JSON
record is under `metadata/`, which is what discovery walks. Everything is read anonymously over
HTTPS from one fixed bucket; no URL is ever taken from the data, only keys that match a strict
pattern are built into requests, and every download is checked against the MD5 the record states.

Discovery scans `metadata/` in key order, which is stable, so a scan can stop and resume where it
stopped. A finished pass records the newest modification time it saw; later passes read what
changed since, inclusive of that moment and with an overlap, so nothing modified at the same
instant is missed and a quiet bucket still returns the newest few. A version removed from the
bucket is gone without notice, so a document that can no longer be read is reported as
withdrawn when its rights are checked again.
"""

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from rag_engine.engine.core.errors import (
    DeadlineExceededError,
    DependencyFailedError,
    DependencyUnavailableError,
    IntegrityError,
    InvalidInputError,
    NotFoundError,
    PayloadTooLargeError,
)
from rag_engine.engine.core.rights import Credit, EvidenceStatus, LicenceEvidence
from rag_engine.engine.core.sources import Checkpoint, Discovery, DiscoveryReport, DocumentRef

log = logging.getLogger("rag_engine.sources.pmc")

BUCKET = "pmc-oa-opendata"
PROVENANCE = "PMC Article Datasets on AWS, version record"
SOURCE_URL = "https://pmc.ncbi.nlm.nih.gov/articles/"
_ID = re.compile(r"PMC[0-9]{1,10}")
_REVISION = re.compile(r"v[1-9][0-9]{0,2}")
_VERSIONED = re.compile(r"(PMC[0-9]{1,10})\.([1-9][0-9]{0,2})")
_MD5 = re.compile(r"[0-9a-f]{32}")
MAX_RECORD_BYTES = 1024 * 1024
CHUNK = 1024 * 1024
XML_STARTS = (b"<?xml", b"<!DOCTYPE", b"<article")

# The README says the code "corresponds to the Creative Commons license codes" or is TDM.
LICENCE_URIS = {
    "CC0": "https://creativecommons.org/publicdomain/zero/1.0/",
    "CC BY": "https://creativecommons.org/licenses/by/",
    "CC BY-SA": "https://creativecommons.org/licenses/by-sa/",
    "CC BY-NC": "https://creativecommons.org/licenses/by-nc/",
    "CC BY-NC-SA": "https://creativecommons.org/licenses/by-nc-sa/",
    "CC BY-ND": "https://creativecommons.org/licenses/by-nd/",
    "CC BY-NC-ND": "https://creativecommons.org/licenses/by-nc-nd/",
    "TDM": "https://pmc.ncbi.nlm.nih.gov/tools/textmining/tdm",
}


class Observer(Protocol):
    def request(self, kind: str, status_class: str, seconds: float) -> None: ...

    def retry(self, kind: str, reason: str) -> None: ...

    def rate_limited(self, kind: str) -> None: ...

    def discovery(
        self, outcome: str, seconds: float, yielded: int, duplicates: int, rejected: int
    ) -> None: ...

    def download(self, outcome: str, seconds: float, size: int) -> None: ...


class NullObserver:
    def request(self, kind: str, status_class: str, seconds: float) -> None: ...

    def retry(self, kind: str, reason: str) -> None: ...

    def rate_limited(self, kind: str) -> None: ...

    def discovery(
        self, outcome: str, seconds: float, yielded: int, duplicates: int, rejected: int
    ) -> None: ...

    def download(self, outcome: str, seconds: float, size: int) -> None: ...


@dataclass(frozen=True)
class PmcConfig:
    max_documents: int = 1000  # references yielded per run
    max_scan_keys: int = 50_000  # keys read per run, so a quiet pass cannot run for ever
    page_size: int = 1000  # S3 lists at most 1000 keys per call
    overlap: timedelta = timedelta(days=1)
    max_bytes: int = 100 * 1024 * 1024
    timeout_seconds: float = 20.0
    attempts: int = 4
    concurrency: int = 4
    deadline_seconds: float = 300.0

    def __post_init__(self) -> None:
        if not 1 <= self.page_size <= 1000 or self.max_documents < 1 or self.max_scan_keys < 1:
            raise InvalidInputError("page_size is 1 to 1000; the run limits are positive")
        if self.max_bytes < 1 or self.overlap < timedelta(0) or self.concurrency < 1 or self.attempts < 1:
            raise InvalidInputError("limits must be positive")

    @property
    def fingerprint(self) -> str:
        return "pmc-metadata-v1"  # one scan definition; a different one would change this


@dataclass
class _Run:
    yielded: int = 0
    scanned: int = 0
    rejected: list[str] = field(default_factory=list)
    cursor: str = ""  # the last key examined
    pass_newest: datetime | None = None  # newest modification seen in this pass, across runs
    exhausted: bool = False
    truncated: bool = False


class PmcSource:
    name = "pmc"

    def __init__(
        self,
        config: PmcConfig = PmcConfig(),
        *,
        client: Any = None,
        observer: Observer | None = None,
        now: type[datetime] = datetime,
    ) -> None:
        self._config = config
        self._observer: Observer = observer or NullObserver()
        self._now = now
        self._slots = asyncio.Semaphore(config.concurrency)
        self._client: Any = client or boto3.session.Session().client(
            "s3",
            region_name="us-east-1",
            config=Config(
                signature_version=UNSIGNED,
                connect_timeout=config.timeout_seconds,
                read_timeout=config.timeout_seconds,
                retries={"total_max_attempts": config.attempts, "mode": "standard"},
                max_pool_connections=config.concurrency * 2,
            ),
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._client.close)

    async def aclose(self) -> None:
        """The name the ingest command closes a source by."""
        await self.close()

    # --- discovery -------------------------------------------------------------------------

    def discover_since(self, checkpoint: Checkpoint | None) -> Discovery:
        state = self._read_checkpoint(checkpoint)
        run = _Run(cursor=state.get("cursor", ""))
        if state.get("pass_newest"):
            run.pass_newest = datetime.fromisoformat(state["pass_newest"])

        def finish() -> tuple[Checkpoint | None, DiscoveryReport]:
            report = DiscoveryReport(run.yielded, 0, tuple(run.rejected), run.truncated)
            return self._next_checkpoint(checkpoint, state, run), report

        return Discovery(self._observed(state, run), finish)

    async def _observed(self, state: dict[str, str], run: _Run) -> AsyncGenerator[DocumentRef, None]:
        started = time.monotonic()
        outcome = "cancelled"
        try:
            async for ref in self._scan(state, run):
                yield ref
            outcome = "truncated" if run.truncated else "ok"
        except Exception:
            outcome = "error"
            raise
        finally:
            self._observer.discovery(outcome, time.monotonic() - started, run.yielded, 0, len(run.rejected))
            log.info(
                "discovery finished",
                extra={"outcome": outcome, "yielded": run.yielded, "scanned": run.scanned},
            )

    async def _scan(self, state: dict[str, str], run: _Run) -> AsyncGenerator[DocumentRef, None]:
        config = self._config
        watermark = state.get("watermark")
        cutoff = datetime.fromisoformat(watermark) - config.overlap if watermark else None
        after = f"metadata/{run.cursor}" if run.cursor else "metadata/"
        while True:
            page = await self._call(
                "list",
                self._client.list_objects_v2,
                Bucket=BUCKET,
                Prefix="metadata/",
                StartAfter=after,
                MaxKeys=config.page_size,
            )
            items = page.get("Contents", [])
            for item in items:
                key = str(item["Key"])
                name = key.removeprefix("metadata/").removesuffix(".json")
                modified: datetime = item["LastModified"]
                if run.scanned >= config.max_scan_keys or run.yielded >= config.max_documents:
                    run.truncated = True
                    return
                run.scanned += 1
                run.cursor = key.removeprefix("metadata/")
                run.pass_newest = max(run.pass_newest or modified, modified)
                if (cutoff is not None and modified < cutoff) or not _VERSIONED.fullmatch(name):
                    continue
                try:
                    record = await self._record(name)
                    ref = _ref(name, record, modified)
                except _UnusableError as problem:
                    run.rejected.append(f"{name}: {problem}")
                    continue
                run.yielded += 1
                yield ref
            if not page.get("IsTruncated"):
                run.exhausted = True
                return
            after = str(items[-1]["Key"]) if items else after

    def _read_checkpoint(self, checkpoint: Checkpoint | None) -> dict[str, str]:
        if checkpoint is None:
            return {}
        if checkpoint.source != self.name:
            raise InvalidInputError("the checkpoint belongs to another source")
        try:
            state = json.loads(checkpoint.value)
            if not isinstance(state, dict) or state["v"] != 1 or state["scan"] != self._config.fingerprint:
                raise InvalidInputError("the checkpoint is not one this source wrote")
            return {k: v for k, v in state.items() if isinstance(v, str)}
        except (ValueError, KeyError, TypeError):
            raise InvalidInputError("the checkpoint is not one this source wrote") from None

    def _next_checkpoint(
        self, previous: Checkpoint | None, state: dict[str, str], run: _Run
    ) -> Checkpoint | None:
        """The scan is in key order, so everything before the cursor was seen even if the run was
        cut short. A finished pass starts the next one from the beginning with its newest time."""
        new: dict[str, object] = {"v": 1, "scan": self._config.fingerprint}
        if run.exhausted:
            watermark = run.pass_newest.isoformat() if run.pass_newest else state.get("watermark")
            if watermark:
                new["watermark"] = watermark
            new["cursor"] = ""
        else:
            if run.cursor:
                new["cursor"] = run.cursor
            if run.pass_newest:
                new["pass_newest"] = run.pass_newest.isoformat()
            if state.get("watermark"):
                new["watermark"] = state["watermark"]
        if len(new) <= 2:
            return previous
        return Checkpoint(self.name, json.dumps(new, sort_keys=True))

    # --- records ---------------------------------------------------------------------------

    async def _record(self, versioned: str) -> dict[str, Any]:
        """One version's JSON record, from the `metadata/` copy."""
        try:
            response = await self._call(
                "record", self._client.get_object, Bucket=BUCKET, Key=f"metadata/{versioned}.json"
            )
        except NotFoundError:
            raise _UnusableError("the record is gone") from None
        data = await asyncio.to_thread(response["Body"].read, MAX_RECORD_BYTES + 1)
        if len(data) > MAX_RECORD_BYTES:
            raise _UnusableError("the record is larger than allowed")
        try:
            record = json.loads(data)
        except ValueError:
            raise _UnusableError("the record is not JSON") from None
        if not isinstance(record, dict):
            raise _UnusableError("the record is not an object")
        return record

    # --- rights ----------------------------------------------------------------------------

    async def licence_evidence(self, external_id: str, revision: str | None = None) -> LicenceEvidence:
        """What the version's own record states. The record is per version, so the evidence is
        about exactly the revision asked for. One request."""
        versioned = await self._versioned(external_id, revision)
        verified_at = datetime.now(UTC)
        number = f"v{versioned.rsplit('.', 1)[1]}"

        def make(
            status: EvidenceStatus,
            uris: tuple[str, ...] = (),
            credit: Credit | None = None,
            retracted: bool = False,
        ) -> LicenceEvidence:
            return LicenceEvidence(
                "pmc", external_id, number, status, uris, PROVENANCE, verified_at, credit, retracted=retracted
            )

        try:
            record = await self._record(versioned)
        except _UnusableError as problem:
            # A version removed from the bucket disappears without notice: that is a withdrawal.
            return make(EvidenceStatus.WITHDRAWN if "gone" in str(problem) else EvidenceStatus.MALFORMED)
        credit = Credit(
            str(record.get("title") or ""),
            (),
            f"{SOURCE_URL}{external_id}/",
        )
        retracted = record.get("is_retracted") is True  # a judgement on the work, not on its rights
        code = record.get("license_code")
        if code is None or code == "":
            return make(EvidenceStatus.MISSING, (), credit, retracted)
        if not isinstance(code, str) or code not in LICENCE_URIS:
            return make(EvidenceStatus.MALFORMED, (str(code)[:80],), credit, retracted)
        return make(EvidenceStatus.KNOWN, (LICENCE_URIS[code],), credit, retracted)

    # --- download --------------------------------------------------------------------------

    async def open(self, external_id: str, revision: str | None = None) -> "ObjectDownload":
        versioned = await self._versioned(external_id, revision)
        observed_at = datetime.now(UTC)  # before reading, as the contract says
        try:
            record = await self._record(versioned)
        except _UnusableError as problem:
            raise NotFoundError(f"the article version cannot be read: {problem}") from None
        xml_url = record.get("xml_url")
        md5 = (parse_qs(urlsplit(xml_url).query).get("md5") or [""])[0] if isinstance(xml_url, str) else ""
        if not _MD5.fullmatch(md5):
            raise DependencyFailedError("the record gives no checksum for the XML")
        key = f"{versioned}/{versioned}.xml"
        response = await self._call("xml", self._client.get_object, Bucket=BUCKET, Key=key)
        length = response.get("ContentLength")
        if isinstance(length, int) and length > self._config.max_bytes:
            await asyncio.to_thread(response["Body"].close)
            raise PayloadTooLargeError("the document is larger than allowed")
        return ObjectDownload(response, md5, observed_at, self._config, self._observer, length)

    async def _versioned(self, external_id: str, revision: str | None) -> str:
        if not _ID.fullmatch(external_id) or (revision is not None and not _REVISION.fullmatch(revision)):
            raise InvalidInputError("not a PMC identifier and revision")
        if revision is not None:
            return f"{external_id}.{revision[1:]}"
        page = await self._call(
            "list",
            self._client.list_objects_v2,
            Bucket=BUCKET,
            Prefix=f"metadata/{external_id}.",
            MaxKeys=100,
        )
        versions = [
            int(match[2])
            for item in page.get("Contents", [])
            if (
                match := _VERSIONED.fullmatch(
                    str(item["Key"]).removeprefix("metadata/").removesuffix(".json")
                )
            )
            and match[1] == external_id
        ]
        if not versions:
            raise NotFoundError("no such article")
        return f"{external_id}.{max(versions)}"

    # --- the one place that talks to S3 ----------------------------------------------------

    async def _call(self, kind: str, function: Callable[..., Any], **options: Any) -> Any:
        async with self._slots:
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(function, **options), timeout=self._config.deadline_seconds
                )
            except TimeoutError as error:
                raise DeadlineExceededError("the request took too long") from error
            except ClientError as error:
                self._observer.request(kind, "error", time.monotonic() - started)
                raise _translate(error) from error
            except (BotoCoreError, OSError) as error:
                self._observer.request(kind, "error", time.monotonic() - started)
                raise DependencyUnavailableError("PMC could not be reached") from error
            self._observer.request(kind, "2xx", time.monotonic() - started)
            return result


class _UnusableError(Exception):
    pass


def _translate(error: ClientError) -> Exception:
    code = str(error.response.get("Error", {}).get("Code", ""))
    status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 500))
    if code in {"NoSuchKey", "404", "NotFound"}:
        return NotFoundError("not found")
    if status >= 500 or status == 429 or code in {"SlowDown", "RequestTimeout", "Throttling"}:
        return DependencyUnavailableError("PMC answered with a temporary failure")
    return DependencyFailedError("PMC refused the request")


def _ref(versioned: str, record: dict[str, Any], modified: datetime) -> DocumentRef:
    match = _VERSIONED.fullmatch(versioned)
    if match is None:
        raise _UnusableError("not a versioned PMC identifier")
    pmcid = record.get("pmcid")
    if pmcid != match[1] or record.get("version") != int(match[2]):
        raise _UnusableError("the record does not describe the version it is stored under")
    title = " ".join(str(record.get("title") or "").split())
    if not title:
        raise _UnusableError("no title")
    metadata: dict[str, object] = {
        "pmid": record.get("pmid"),
        "doi": record.get("doi"),
        "citation": record.get("citation"),
        "license_code": record.get("license_code"),
        "is_pmc_openaccess": record.get("is_pmc_openaccess"),
        "is_manuscript": record.get("is_manuscript"),
        "is_historical_ocr": record.get("is_historical_ocr"),
        "is_retracted": record.get("is_retracted"),
    }
    return DocumentRef(
        external_id=match[1],
        title=title[:1000],
        media_type="application/xml",
        revision=f"v{match[2]}",
        updated_at=modified,
        source_url=f"{SOURCE_URL}{match[1]}/",
        metadata=metadata,
    )


class ObjectDownload:
    """One XML object as a stream, checked against the MD5 its record states."""

    media_type = "application/xml"

    def __init__(
        self,
        response: dict[str, Any],
        md5: str,
        observed_at: datetime,
        config: PmcConfig,
        observer: Observer,
        length: int | None,
    ) -> None:
        self._body = response["Body"]
        self._expected = md5
        self.observed_at = observed_at
        self._config = config
        self._observer = observer
        self._announced = length
        self._sha = hashlib.sha256()
        self._md5 = hashlib.md5(usedforsecurity=False)
        self._size = 0
        self._started = time.monotonic()
        self._outcome = "cancelled"
        self._closed = False
        self._iterated = False
        self._head = b""

    @property
    def sha256(self) -> str:
        return self._sha.hexdigest()

    @property
    def size(self) -> int:
        return self._size

    def __aiter__(self) -> AsyncIterator[bytes]:
        if self._iterated:
            raise InvalidInputError("a download can be read only once")
        self._iterated = True
        return self._chunks()

    async def _chunks(self) -> AsyncIterator[bytes]:
        try:
            async with asyncio.timeout(self._config.deadline_seconds):
                while True:
                    piece: bytes = await asyncio.to_thread(self._body.read, CHUNK)
                    if not piece:
                        break
                    if len(self._head) < 16:
                        self._head += piece[: 16 - len(self._head)]
                        start = self._head.lstrip(b"\xef\xbb\xbf \t\r\n")
                        if len(start) >= 5 and not start.startswith(XML_STARTS):
                            raise InvalidInputError("the content is not XML")
                    self._size += len(piece)
                    if self._size > self._config.max_bytes:
                        raise PayloadTooLargeError("the document is larger than allowed")
                    self._sha.update(piece)
                    self._md5.update(piece)
                    yield piece
            if self._announced is not None and self._announced != self._size:
                raise IntegrityError("the download is shorter than announced")
            if self._md5.hexdigest() != self._expected:
                raise IntegrityError("the content does not match the checksum in its record")
            self._outcome = "ok"
        except TimeoutError as error:
            self._outcome = "error"
            raise DeadlineExceededError("the download took too long") from error
        except (BotoCoreError, OSError) as error:
            self._outcome = "error"
            raise DependencyUnavailableError("the download was interrupted") from error
        except Exception:
            self._outcome = "error"
            raise
        finally:
            await self.aclose()

    async def __aenter__(self) -> "ObjectDownload":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            self._observer.download(self._outcome, time.monotonic() - self._started, self._size)
            await asyncio.to_thread(self._body.close)
