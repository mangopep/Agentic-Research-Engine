import subprocess
from pathlib import Path

import pytest

from local_secrets import CERTIFICATES, ENCRYPTION_KEY, NAMES, SecretsError, create


def test_creates_missing_secrets_and_never_overwrites(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    assert create(directory) == [*NAMES, ENCRYPTION_KEY, *CERTIFICATES]
    first = {name: (directory / name).read_text() for name in NAMES}
    assert all(len(value) >= 32 for value in first.values())
    assert len(set(first.values())) == len(NAMES)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert create(directory) == []
    assert {name: (directory / name).read_text() for name in NAMES} == first


def test_the_certificate_verifies_for_the_store_and_a_partial_set_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    verify = ["openssl", "verify", "-CAfile", str(directory / "objectstore_ca")]
    subprocess.run([*verify, str(directory / "objectstore_tls_cert")], check=True, capture_output=True)
    assert len(bytes.fromhex((directory / ENCRYPTION_KEY).read_text())) == 32
    (directory / "objectstore_ca").unlink()
    with pytest.raises(SecretsError):
        create(directory)
