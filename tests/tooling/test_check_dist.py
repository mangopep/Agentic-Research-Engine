import hashlib
from pathlib import Path

import pytest

from check_dist import DistError, check_names, checksums


def test_accepts_only_the_expected_entries() -> None:
    check_names(["rag_engine/__init__.py", "rag_engine/py.typed"], {"rag_engine"}, "wheel")


@pytest.mark.parametrize(
    "name",
    ["PROGRESS.md", ".env", "rag_engine/.secrets/token", "rag_engine/__pycache__/x.pyc"],
)
def test_refuses_private_and_stray_files(name: str) -> None:
    with pytest.raises(DistError):
        check_names([name], {"rag_engine"}, "wheel")


def test_checksums_use_the_sha256sum_format(tmp_path: Path) -> None:
    first, second = tmp_path / "b", tmp_path / "a"
    first.write_bytes(b"1")
    second.write_bytes(b"2")
    assert checksums([first, second]) == (
        f"{hashlib.sha256(b'2').hexdigest()}  a\n{hashlib.sha256(b'1').hexdigest()}  b\n"
    )
