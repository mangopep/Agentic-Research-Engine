"""The object store's start script, run with a stand-in for the server."""

import json
import os
import subprocess
from pathlib import Path

import pytest

import trust_groups
from local_secrets import create

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "objectstore" / "start.sh"


def start(
    secrets: Path, identities: Path, groups: Path | None = None, locale: str | None = None
) -> subprocess.CompletedProcess[str]:
    environment = (
        os.environ
        | ({"LC_ALL": locale} if locale else {})
        | {
            "GROUPS_DIR": str(groups or secrets / "groups"),
            "SECRETS_DIR": str(secrets),
            "IDENTITIES_FILE": str(identities),
            "WEED": "/bin/echo",
        }
    )
    return subprocess.run(["/bin/sh", str(SCRIPT)], env=environment, capture_output=True, text=True)


def test_credentials_are_private_and_no_identity_covers_the_whole_bucket(tmp_path: Path) -> None:
    create(tmp_path / "secrets")
    identities = tmp_path / "identities.json"
    done = start(tmp_path / "secrets", identities)
    assert done.returncode == 0, done.stderr
    assert identities.stat().st_mode & 0o777 == 0o600
    found = {item["name"]: item for item in json.loads(identities.read_text())["identities"]}
    assert set(found) == {"rag-admin"}  # no application identity until a group is added
    assert found["rag-admin"]["actions"] == ["Admin"]
    for name, file in (("rag-admin", "rag_s3_admin_secret_key"),):
        secret = (tmp_path / "secrets" / file).read_text()
        assert found[name]["credentials"] == [{"accessKey": name, "secretKey": secret}]
        assert secret not in done.stdout + done.stderr
    assert "-s3.iam=false" in done.stdout
    assert "-s3.cert.file=" in done.stdout
    assert (tmp_path / "secrets" / "objectstore_encryption_key").read_text() not in done.stdout


@pytest.mark.parametrize("value", ["", 'x", "actions": ["Admin"], "y": "', "two words"])
@pytest.mark.parametrize("name", ["rag_s3_admin_secret_key", "objectstore_signing_key"])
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


def test_each_group_identity_is_limited_to_its_prefix(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    trust_groups.add(directory, "red")
    identities = tmp_path / "identities.json"
    done = start(directory, identities, directory / "groups")
    assert done.returncode == 0, done.stderr
    found = {item["name"]: item for item in json.loads(identities.read_text())["identities"]}
    scope = "rag-documents/red/*"
    assert found["red-rw"]["actions"] == [f"Read:{scope}", f"List:{scope}", f"Write:{scope}"]
    assert found["red-maint"]["actions"] == found["red-rw"]["actions"]
    assert found["red-ro"]["actions"] == [f"Read:{scope}", f"List:{scope}"]
    secret = (directory / "groups" / "rw" / "red").read_text()
    assert found["red-rw"]["credentials"] == [{"accessKey": "red-rw", "secretKey": secret}]
    assert secret not in done.stdout + done.stderr


@pytest.mark.parametrize("locale", [None, "en_US.UTF-8"])  # in some shells a-z matches capitals here
@pytest.mark.parametrize(("name", "value"), [("Red", "x" * 32), ('a"b', "x" * 32), ("red", 'x", "y')])
def test_a_name_or_key_that_could_alter_the_file_stops_the_start(
    tmp_path: Path, name: str, value: str, locale: str | None
) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    (directory / "groups" / "rw" / name).write_text(value)
    done = start(directory, tmp_path / "identities.json", directory / "groups", locale)
    assert done.returncode != 0
    assert not (tmp_path / "identities.json").exists()


def test_profiling_is_off_unless_asked_for(tmp_path: Path) -> None:
    create(tmp_path / "secrets")
    quiet = start(tmp_path / "secrets", tmp_path / "identities.json")
    assert quiet.returncode == 0, quiet.stderr
    assert "-debug" not in quiet.stdout
    environment = os.environ | {
        "GROUPS_DIR": str(tmp_path / "secrets" / "groups"),
        "SECRETS_DIR": str(tmp_path / "secrets"),
        "IDENTITIES_FILE": str(tmp_path / "identities.json"),
        "WEED": "/bin/echo",
        "WEED_PROFILE": "1",
    }
    asked = subprocess.run(["/bin/sh", str(SCRIPT)], env=environment, capture_output=True, text=True)
    assert asked.returncode == 0, asked.stderr
    assert "-debug -debug.port=6060" in asked.stdout
    assert asked.stdout.index("server") < asked.stdout.index("-debug")  # a flag of the server command
