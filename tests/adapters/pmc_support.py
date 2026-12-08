"""An in-memory stand-in for the PMC Article Datasets bucket, shaped like the real one."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

T0 = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)
JATS = (
    b'<?xml version="1.0"?><article><front><article-title>A study</article-title></front>'
    b"<body><p>Text.</p></body></article>"
)


def error(code: str, status: int) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "op")


class Body:
    def __init__(self, data: bytes, fail_after: int | None = None) -> None:
        self._data, self._at, self._fail_after = data, 0, fail_after
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        if self._fail_after is not None and self._at >= self._fail_after:
            raise ConnectionResetError("reset")
        end = len(self._data) if size < 0 else self._at + size
        piece = self._data[self._at : end]
        self._at += len(piece)
        return piece

    def close(self) -> None:
        self.closed = True


@dataclass
class Article:
    number: int
    version: int = 1
    title: str = "A study"
    license_code: str | None = "CC BY"
    retracted: bool = False
    manuscript: bool = False
    xml: bytes = JATS
    modified: datetime = T0
    lie_about_md5: bool = False

    @property
    def pmcid(self) -> str:
        return f"PMC{self.number}"

    @property
    def versioned(self) -> str:
        return f"{self.pmcid}.{self.version}"

    def record(self) -> bytes:
        md5 = "0" * 32 if self.lie_about_md5 else hashlib.md5(self.xml, usedforsecurity=False).hexdigest()
        body = {
            "pmcid": self.pmcid, "version": self.version, "pmid": None, "doi": f"10.1/{self.number}",
            "title": self.title, "citation": "J Test. 2026;1(1).", "is_pmc_openaccess": True,
            "is_manuscript": self.manuscript, "is_historical_ocr": False, "is_retracted": self.retracted,
            "license_code": self.license_code,
            "xml_url": f"s3://pmc-oa-opendata/{self.versioned}/{self.versioned}.xml?md5={md5}",
        }  # fmt: skip
        return json.dumps(body).encode()


@dataclass
class FakeS3:
    articles: list[Article] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    fail_listing_from: int | None = None  # fail every listing call from this call number on
    raw: dict[str, bytes] = field(default_factory=dict)  # extra or damaged objects by key
    body_fail_after: int | None = None
    closed = False

    def _objects(self) -> dict[str, tuple[bytes, datetime]]:
        found: dict[str, tuple[bytes, datetime]] = {}
        for a in self.articles:
            found[f"metadata/{a.versioned}.json"] = (a.record(), a.modified)
            found[f"{a.versioned}/{a.versioned}.xml"] = (a.xml, a.modified)
        for key, data in self.raw.items():
            found[key] = (data, T0)
        return found

    def list_objects_v2(self, **options: Any) -> dict[str, Any]:
        self.calls.append(("list", options))
        if (
            self.fail_listing_from is not None
            and sum(c[0] == "list" for c in self.calls) >= self.fail_listing_from
        ):
            raise error("InternalError", 500)
        prefix, after = options.get("Prefix", ""), options.get("StartAfter", "")
        keys = sorted(k for k in self._objects() if k.startswith(prefix) and k > after)
        size = options.get("MaxKeys", 1000)
        page = keys[:size]
        objects = self._objects()
        return {
            "Contents": [{"Key": k, "LastModified": objects[k][1], "Size": len(objects[k][0])} for k in page],
            "IsTruncated": len(keys) > size,
        }

    def get_object(self, **options: Any) -> dict[str, Any]:
        self.calls.append(("get", options))
        found = self._objects().get(options["Key"])
        if found is None:
            raise error("NoSuchKey", 404)
        return {"Body": Body(found[0], self.body_fail_after), "ContentLength": len(found[0])}

    def close(self) -> None:
        self.closed = True


def later(days: int) -> datetime:
    return T0 + timedelta(days=days)
