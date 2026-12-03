"""Install the pinned Gitleaks release into .tools/, verifying its checksum."""

import hashlib
import io
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

VERSION = "8.30.1"
# From gitleaks_<version>_checksums.txt on the GitHub release.
ASSETS = {
    ("Darwin", "arm64"): ("darwin_arm64", "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5"),
    ("Linux", "x86_64"): ("linux_x64", "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"),
    ("Linux", "aarch64"): ("linux_arm64", "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080"),
}
TARGET = Path(__file__).resolve().parent.parent / ".tools" / "gitleaks"


def asset_for(system: str, machine: str) -> tuple[str, str]:
    try:
        return ASSETS[(system, machine)]
    except KeyError:
        supported = ", ".join(f"{s}/{m}" for s, m in ASSETS)
        raise SystemExit(f"unsupported platform {system}/{machine}; supported: {supported}") from None


def extract_verified(archive: bytes, expected_sha256: str, target: Path) -> None:
    """Write the gitleaks binary to target only if the archive checksum matches."""
    actual = hashlib.sha256(archive).hexdigest()
    if actual != expected_sha256:
        raise SystemExit(f"checksum mismatch: expected {expected_sha256}, got {actual}")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        member = tar.extractfile("gitleaks")
        if member is None:
            raise SystemExit("the archive has no 'gitleaks' binary")
        write_executable(target, member.read())


def write_executable(target: Path, content: bytes) -> None:
    """Replace target in one step, so an interrupted install leaves no partial binary."""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}-")
    partial = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        partial.chmod(0o755)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def installed_version(target: Path) -> str | None:
    if not target.is_file():
        return None
    try:
        result = subprocess.run([target, "version"], check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):  # truncated, wrong architecture or hung
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def main() -> int:
    if installed_version(TARGET) == VERSION:
        print(f"gitleaks {VERSION} already installed")
        return 0
    name, checksum = asset_for(platform.system(), platform.machine())
    url = (
        f"https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}/gitleaks_{VERSION}_{name}.tar.gz"
    )
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            archive = response.read()
    except OSError as error:
        raise SystemExit(f"download failed for {url}: {error}") from error
    extract_verified(archive, checksum, TARGET)
    print(f"installed gitleaks {VERSION} to {TARGET}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
