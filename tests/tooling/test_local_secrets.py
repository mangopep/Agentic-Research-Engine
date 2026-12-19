import subprocess
from pathlib import Path

import bcrypt
import pytest

from local_secrets import (
    CERTIFICATES,
    ENCRYPTION_KEY,
    NAMES,
    OPENSEARCH_ACCOUNTS,
    OPENSEARCH_CERTIFICATES,
    OPENSEARCH_HEALTH,
    OPENSEARCH_USERS,
    SecretsError,
    create,
)


def test_creates_missing_secrets_and_never_overwrites(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    assert create(directory) == [
        *NAMES, ENCRYPTION_KEY, *CERTIFICATES, *OPENSEARCH_CERTIFICATES, OPENSEARCH_HEALTH, OPENSEARCH_USERS
    ]  # fmt: skip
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


def test_the_search_certificate_verifies_its_key_is_pkcs8_and_each_account_hash_matches_its_password(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "secrets"
    create(directory)
    verify = ["openssl", "verify", "-CAfile", str(directory / "opensearch_ca")]
    subprocess.run([*verify, str(directory / "opensearch_tls_cert")], check=True, capture_output=True)
    assert (
        (directory / "opensearch_tls_key").read_text().startswith("-----BEGIN " + "PRIVATE KEY-----")
    )  # PKCS#8, as the search server requires
    users = (directory / OPENSEARCH_USERS).read_text()
    for user, secret, _ in OPENSEARCH_ACCOUNTS:
        password = (directory / secret).read_text().strip().encode()
        block = users.split(f"{user}:", 1)[1].split("hash:", 1)[1].split("\n", 1)[0].strip().strip('"')
        assert bcrypt.checkpw(password, block.encode()), user
    assert not any((directory / name).read_text().strip() in users for _, name, _ in OPENSEARCH_ACCOUNTS)
    assert (directory / OPENSEARCH_HEALTH).read_text().startswith('user = "rag-searcher:')
