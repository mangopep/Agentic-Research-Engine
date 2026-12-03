"""The object store's start script, run with a stand-in for the server."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from local_secrets import create

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "objectstore" / "start.sh"


def start(secrets: Path, identities: Path) -> subprocess.CompletedProcess[str]:
    environment = os.environ | {
        "SECRETS_DIR": str(secrets),
        "IDENTITIES_FILE": str(identities),
        "WEED": "/bin/echo",
    }
    return subprocess.run(["/bin/sh", str(SCRIPT)], env=environment, capture_output=True, text=True)


def test_credentials_are_private_and_the_engine_is_limited_to_its_bucket(tmp_path: Path) -> None:
    create(tmp_path / "secrets")
    identities = tmp_path / "identities.json"
    done = start(tmp_path / "secrets", identities)
    assert done.returncode == 0, done.stderr
    assert identities.stat().st_mode & 0o777 == 0o600
    found = {item["name"]: item for item in json.loads(identities.read_text())["identities"]}
    assert found["rag-engine"]["actions"] == [f"{a}:rag-documents" for a in ("Read", "Write", "List")]
    assert found["rag-admin"]["actions"] == ["Admin"]
    for name, file in (("rag-engine", "rag_s3_secret_key"), ("rag-admin", "rag_s3_admin_secret_key")):
        secret = (tmp_path / "secrets" / file).read_text()
        assert found[name]["credentials"] == [{"accessKey": name, "secretKey": secret}]
        assert secret not in done.stdout + done.stderr
    assert "-s3.iam=false" in done.stdout
    assert "-s3.cert.file=" in done.stdout
    assert (tmp_path / "secrets" / "objectstore_encryption_key").read_text() not in done.stdout


@pytest.mark.parametrize("value", ["", 'x", "actions": ["Admin"], "y": "', "two words"])
@pytest.mark.parametrize("name", ["rag_s3_secret_key", "objectstore_signing_key"])
def test_a_key_that_could_alter_the_file_stops_the_start(tmp_path: Path, value: str, name: str) -> None:
    create(tmp_path / "secrets")
    target = tmp_path / "secrets" / name
    target.write_text(value)
    done = start(tmp_path / "secrets", tmp_path / "identities.json")
    assert done.returncode != 0
    assert not (tmp_path / "identities.json").exists()
    assert "-s3" not in done.stdout


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("objectstore_encryption_key", None),
        ("objectstore_encryption_key", "ab" * 31),
        ("objectstore_encryption_key", "Z" * 64),
        ("objectstore_tls_cert", None),
        ("objectstore_tls_key", ""),
    ],
)
def test_the_store_does_not_start_without_encryption_and_tls(
    tmp_path: Path, name: str, value: str | None
) -> None:
    create(tmp_path / "secrets")
    target = tmp_path / "secrets" / name
    if value is None:
        target.unlink()
    else:
        target.write_text(value)
    done = start(tmp_path / "secrets", tmp_path / "identities.json")
    assert done.returncode != 0
    assert "-s3" not in done.stdout
