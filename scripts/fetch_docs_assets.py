"""Copy the Mermaid bundle into the docs, so the site loads no third-party script.

The version and hash come from the npm lockfile of the diagram validator, so both always match.
"""

import base64
import hashlib
import io
import json
import sys
import tarfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCKFILE = ROOT / "tools" / "mermaid" / "package-lock.json"
TARGET = ROOT / "docs" / "assets" / "vendor"  # ignored by git
# {archive member: file name in TARGET}
FILES = {"package/dist/mermaid.min.js": "mermaid.min.js", "package/LICENSE": "mermaid.LICENSE.txt"}


def locked_package(lockfile: Path) -> tuple[str, str]:
    """Return the download URL and integrity value npm locked for mermaid."""
    entry = json.loads(lockfile.read_text())["packages"]["node_modules/mermaid"]
    return entry["resolved"], entry["integrity"]


def extract_verified(archive: bytes, integrity: str, target: Path) -> None:
    """Write the wanted files only if the archive matches the locked SHA-512."""
    actual = "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()
    if actual != integrity:
        raise SystemExit(f"integrity mismatch: expected {integrity}, got {actual}")
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member, name in FILES.items():
            source = tar.extractfile(member)
            if source is None:
                raise SystemExit(f"the archive has no '{member}'")
            (target / name).write_bytes(source.read())
    # Written last, so an interrupted run is repeated.
    (target / "integrity.txt").write_text(integrity)


def is_current(integrity: str, target: Path) -> bool:
    marker = target / "integrity.txt"
    return (
        marker.is_file()
        and marker.read_text() == integrity
        and all((target / name).is_file() for name in FILES.values())
    )


def main() -> int:
    url, integrity = locked_package(LOCKFILE)
    if is_current(integrity, TARGET):
        return 0
    if not url.startswith("https://registry.npmjs.org/"):
        raise SystemExit(f"unexpected download location: {url}")
    try:
        # The location is checked above and the content against the locked hash.
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
            archive = response.read()
    except OSError as error:
        raise SystemExit(f"download failed for {url}: {error}") from error
    extract_verified(archive, integrity, TARGET)
    print(f"fetched documentation assets into {TARGET.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
