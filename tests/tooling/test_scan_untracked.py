import secrets
import string
import subprocess
from pathlib import Path

import pytest

import install_tools
import scan_untracked


def fake_token() -> str:
    """Built at run time so that no token-shaped text exists in the repository."""
    alphabet = string.ascii_letters + string.digits
    return "ghp_" + "".join(secrets.choice(alphabet) for _ in range(36))


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".gitignore").write_text(".env\n")
    return root


def scan(root: Path) -> int:
    assert install_tools.GITLEAKS.target.is_file(), "run 'make bootstrap' first"
    return scan_untracked.scan(root, install_tools.GITLEAKS.target)


def test_clean_untracked_files_pass(repository: Path) -> None:
    (repository / "notes.txt").write_text("nothing to see\n")
    assert scan(repository) == 0


def test_untracked_secret_fails_and_is_redacted(repository: Path, capfd: pytest.CaptureFixture[str]) -> None:
    token = fake_token()
    (repository / "nested dir").mkdir()
    (repository / "nested dir" / "config.txt").write_text(f'token = "{token}"\n')
    assert scan(repository) == 1
    output = "".join(capfd.readouterr())
    assert "config.txt" in output
    assert "REDACTED" in output
    assert token not in output


def test_ignored_files_and_symlinks_are_not_read(repository: Path, tmp_path: Path) -> None:
    (repository / ".env").write_text(f'token = "{fake_token()}"\n')
    outside = tmp_path / "outside.txt"
    outside.write_text(f'token = "{fake_token()}"\n')
    (repository / "link.txt").symlink_to(outside)
    assert scan(repository) == 0


def test_missing_gitleaks_fails(repository: Path, tmp_path: Path) -> None:
    assert scan_untracked.scan(repository, tmp_path / "absent") == 2
