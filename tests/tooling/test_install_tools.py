import hashlib
import io
import tarfile
from pathlib import Path

import pytest

import install_tools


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
    install_tools.extract_verified(archive, hashlib.sha256(archive).hexdigest(), target)
    assert target.read_bytes() == b"binary"
    assert target.stat().st_mode & 0o111


def test_rejects_wrong_checksum_without_writing(tmp_path: Path) -> None:
    target = tmp_path / "gitleaks"
    with pytest.raises(SystemExit, match="checksum mismatch"):
        install_tools.extract_verified(archive_with("gitleaks", b"tampered"), "0" * 64, target)
    assert not target.exists()


def test_rejects_unsupported_platform() -> None:
    with pytest.raises(SystemExit, match="unsupported platform Windows/AMD64"):
        install_tools.asset_for(install_tools.GITLEAKS, "Windows", "AMD64")


def test_interrupted_write_keeps_previous_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "gitleaks"
    target.write_bytes(b"previous")

    def interrupt(self: Path, destination: Path) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(KeyboardInterrupt):
        install_tools.write_executable(target, b"new")
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


def test_corrupt_binary_counts_as_not_installed(tmp_path: Path) -> None:
    target = tmp_path / "gitleaks"
    target.write_bytes(b"\x00truncated")
    target.chmod(0o755)
    assert install_tools.installed_version(target, "version") is None


def test_rejects_archive_without_the_named_binary(tmp_path: Path) -> None:
    archive = archive_with("other", b"binary")
    with pytest.raises(SystemExit, match="no 'actionlint' binary"):
        install_tools.extract_verified(archive, hashlib.sha256(archive).hexdigest(), tmp_path / "actionlint")


def test_optional_tools_are_installed_only_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[str] = []
    monkeypatch.setattr(install_tools, "install", lambda tool: installed.append(tool.name))
    install_tools.main([])
    assert installed == ["gitleaks", "actionlint"]
    installed.clear()
    install_tools.main(["trivy"])
    assert installed == ["trivy"]
    with pytest.raises(SystemExit, match="unknown tool: nope"):
        install_tools.main(["nope"])


def test_reads_a_labelled_version(tmp_path: Path) -> None:
    target = tmp_path / "trivy"
    target.write_text("#!/bin/sh\necho 'Version: 1.2.3'\n")
    target.chmod(0o755)
    assert install_tools.installed_version(target, "--version") == "1.2.3"


@pytest.mark.parametrize(
    "tool",
    [*install_tools.TOOLS, *install_tools.OPTIONAL_TOOLS.values()],
    ids=lambda tool: tool.name,
)
def test_every_tool_pins_a_checksum_for_each_supported_platform(tool: install_tools.Tool) -> None:
    assert set(tool.assets) == {("Darwin", "arm64"), ("Linux", "x86_64"), ("Linux", "aarch64")}
    assert all(len(digest) == 64 and int(digest, 16) >= 0 for _, digest in tool.assets.values())

    assert tool.url.startswith("https://")
