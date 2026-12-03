from pathlib import Path

from local_secrets import NAMES, create


def test_creates_missing_secrets_and_never_overwrites(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"
    assert create(directory) == list(NAMES)
    first = {name: (directory / name).read_text() for name in NAMES}
    assert all(len(value) >= 32 for value in first.values())
    assert len(set(first.values())) == len(NAMES)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert create(directory) == []
    assert {name: (directory / name).read_text() for name in NAMES} == first
