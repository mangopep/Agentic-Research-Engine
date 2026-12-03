import hashlib
import io
import tarfile
from pathlib import Path

import pytest

import install_gitleaks


def archive_with(name: str, content: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def test_installs_binary_when_checksum_matches(tmp_path: Path) -> None:
    archive = archive_with("gitleaks", b"binary")
    target = tmp_path / "bin" / "gitleaks"
    install_gitleaks.extract_verified(archive, hashlib.sha256(archive).hexdigest(), target)
    assert target.read_bytes() == b"binary"
    assert target.stat().st_mode & 0o111


def test_rejects_wrong_checksum_without_writing(tmp_path: Path) -> None:
    target = tmp_path / "gitleaks"
    with pytest.raises(SystemExit, match="checksum mismatch"):
        install_gitleaks.extract_verified(archive_with("gitleaks", b"tampered"), "0" * 64, target)
    assert not target.exists()


def test_rejects_unsupported_platform() -> None:
    with pytest.raises(SystemExit, match="unsupported platform Windows/AMD64"):
        install_gitleaks.asset_for("Windows", "AMD64")


def test_interrupted_write_keeps_previous_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "gitleaks"
    target.write_bytes(b"previous")

    def interrupt(self: Path, destination: Path) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(KeyboardInterrupt):
        install_gitleaks.write_executable(target, b"new")
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


def test_corrupt_binary_counts_as_not_installed(tmp_path: Path) -> None:
    target = tmp_path / "gitleaks"
    target.write_bytes(b"\x00truncated")
    target.chmod(0o755)
    assert install_gitleaks.installed_version(target) is None
