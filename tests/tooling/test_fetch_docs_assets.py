import base64
import hashlib
import io
import tarfile
from pathlib import Path

import pytest

import fetch_docs_assets


def archive() -> tuple[bytes, str]:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for member in fetch_docs_assets.FILES:
            info = tarfile.TarInfo(member)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    data = buffer.getvalue()
    return data, "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def test_matching_archive_is_extracted_once(tmp_path: Path) -> None:
    data, integrity = archive()
    assert not fetch_docs_assets.is_current(integrity, tmp_path)
    fetch_docs_assets.extract_verified(data, integrity, tmp_path)
    assert fetch_docs_assets.is_current(integrity, tmp_path)
    assert not fetch_docs_assets.is_current("sha512-newer-version", tmp_path)


def test_wrong_hash_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "vendor"
    with pytest.raises(SystemExit, match="integrity mismatch"):
        fetch_docs_assets.extract_verified(archive()[0], "sha512-wrong", target)
    assert not target.exists()


def test_lockfile_provides_a_registry_download_and_hash() -> None:
    url, integrity = fetch_docs_assets.locked_package(fetch_docs_assets.LOCKFILE)
    assert url.startswith("https://registry.npmjs.org/mermaid/")
    assert integrity.startswith("sha512-")
