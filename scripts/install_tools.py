"""Install the pinned developer binaries into .tools/, verifying their checksums."""

import hashlib
import io
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent / ".tools"


@dataclass(frozen=True)
class Tool:
    name: str
    version: str
    version_argument: str
    url: str  # formatted with version and asset
    # (system, machine) -> (asset, SHA-256 from the release's checksums file)
    assets: dict[tuple[str, str], tuple[str, str]]

    @property
    def target(self) -> Path:
        return TOOLS_DIR / self.name


GITLEAKS = Tool(
    name="gitleaks",
    version="8.30.1",
    version_argument="version",
    url="https://github.com/gitleaks/gitleaks/releases/download/v{version}/gitleaks_{version}_{asset}.tar.gz",
    assets={
        ("Darwin", "arm64"): (
            "darwin_arm64",
            "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
        ),
        ("Linux", "x86_64"): (
            "linux_x64",
            "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
        ),
        ("Linux", "aarch64"): (
            "linux_arm64",
            "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
        ),
    },
)
ACTIONLINT = Tool(
    name="actionlint",
    version="1.7.12",
    version_argument="-version",
    url="https://github.com/rhysd/actionlint/releases/download/v{version}/actionlint_{version}_{asset}.tar.gz",
    assets={
        ("Darwin", "arm64"): (
            "darwin_arm64",
            "aba9ced2dee8d27fecca3dc7feb1a7f9a52caefa1eb46f3271ea66b6e0e6953f",
        ),
        ("Linux", "x86_64"): (
            "linux_amd64",
            "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8",
        ),
        ("Linux", "aarch64"): (
            "linux_arm64",
            "325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6",
        ),
    },
)
TOOLS = (GITLEAKS, ACTIONLINT)
# Scans release images. Installed only on request, by the release workflow.
# Trivy 0.69.4 was malicious (GHSA-69fq-xp46-6x23). Before changing the version, verify the
# release's Sigstore bundles as docs/development/ci.md describes.
TRIVY = Tool(
    name="trivy",
    version="0.76.2",
    version_argument="--version",
    url="https://github.com/aquasecurity/trivy/releases/download/v{version}/trivy_{version}_{asset}.tar.gz",
    assets={
        ("Darwin", "arm64"): (
            "macOS-ARM64",
            "ae7ea358326960406b703c77b2ac490190797d80b306b5b50c2a27221da0a5b8",
        ),
        ("Linux", "x86_64"): (
            "Linux-64bit",
            "bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf",
        ),
        ("Linux", "aarch64"): (
            "Linux-ARM64",
            "ab9d51f86e6a5fb936f605faff6b593ac51bc378fff4d3e8b9d58358b9c367c3",
        ),
    },
)
OPTIONAL_TOOLS = {TRIVY.name: TRIVY}


def asset_for(tool: Tool, system: str, machine: str) -> tuple[str, str]:
    try:
        return tool.assets[(system, machine)]
    except KeyError:
        supported = ", ".join(f"{s}/{m}" for s, m in tool.assets)
        raise SystemExit(f"unsupported platform {system}/{machine}; supported: {supported}") from None


def extract_verified(archive: bytes, expected_sha256: str, target: Path) -> None:
    """Write the binary named like target only if the archive checksum matches."""
    actual = hashlib.sha256(archive).hexdigest()
    if actual != expected_sha256:
        raise SystemExit(f"checksum mismatch: expected {expected_sha256}, got {actual}")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        try:
            member = tar.extractfile(target.name)
        except KeyError:
            member = None
        if member is None:
            raise SystemExit(f"the archive has no '{target.name}' binary")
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


def installed_version(target: Path, version_argument: str) -> str | None:
    if not target.is_file():
        return None
    try:
        result = subprocess.run(
            [target, version_argument], check=False, capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):  # truncated, wrong architecture or hung
        return None
    lines = result.stdout.removeprefix("Version:").split()  # Trivy labels its version
    return lines[0] if result.returncode == 0 and lines else None


def install(tool: Tool) -> None:
    if installed_version(tool.target, tool.version_argument) == tool.version:
        print(f"{tool.name} {tool.version} already installed")
        return
    asset, checksum = asset_for(tool, platform.system(), platform.machine())
    url = tool.url.format(version=tool.version, asset=asset)
    try:
        # The URL comes from the https constants above, and the content is checksum-verified.
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
            archive = response.read()
    except OSError as error:
        raise SystemExit(f"download failed for {url}: {error}") from error
    extract_verified(archive, checksum, tool.target)
    print(f"installed {tool.name} {tool.version} to {tool.target}")


def main(argv: list[str] | None = None) -> int:
    """Install the developer tools, or only the optional tools named as arguments."""
    names = sys.argv[1:] if argv is None else argv
    unknown = [name for name in names if name not in OPTIONAL_TOOLS]
    if unknown:
        raise SystemExit(f"unknown tool: {', '.join(unknown)}; optional: {', '.join(OPTIONAL_TOOLS)}")
    for tool in [OPTIONAL_TOOLS[name] for name in names] or TOOLS:
        install(tool)
    return 0


if __name__ == "__main__":
    sys.exit(main())
