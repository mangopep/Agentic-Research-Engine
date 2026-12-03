import json
from pathlib import Path

from local_secrets import BUCKET, IDENTITIES, NAMES, create


def test_creates_missing_secrets_and_never_overwrites(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    assert create(directory) == [*NAMES, IDENTITIES]
    first = {name: (directory / name).read_text() for name in NAMES}
    assert all(len(value) >= 32 for value in first.values())
    assert len(set(first.values())) == len(NAMES)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert create(directory) == []
    assert {name: (directory / name).read_text() for name in NAMES} == first


def test_the_engine_identity_is_limited_to_its_bucket(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    identities = {i["name"]: i for i in json.loads((directory / IDENTITIES).read_text())["identities"]}
    assert identities["rag-engine"]["actions"] == [f"{a}:{BUCKET}" for a in ("Read", "Write", "List")]
    assert (
        identities["rag-engine"]["credentials"][0]["secretKey"]
        == (directory / "rag_s3_secret_key").read_text()
    )
    assert identities["rag-admin"]["actions"] == ["Admin"]
