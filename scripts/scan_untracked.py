"""Scan untracked, non-ignored files for secrets with Gitleaks.

Gitleaks' git modes cannot see untracked files, so they are copied into a private
temporary directory and scanned there. Ignored files such as .env are left out.
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import install_tools


def untracked_files(root: Path) -> list[Path]:
    listing = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=root, check=True, capture_output=True,
    ).stdout  # fmt: skip
    return [Path(name.decode()) for name in listing.split(b"\0") if name]


def scan(root: Path, gitleaks: Path) -> int:
    """Return 0 when clean; non-zero when a secret is found or the scan cannot run."""
    if not gitleaks.is_file():
        print("gitleaks is missing: run 'make bootstrap'", file=sys.stderr)
        return 2
    # Symlinks are skipped so that nothing outside the repository is read.
    files = [f for f in untracked_files(root) if (root / f).is_file() and not (root / f).is_symlink()]
    if not files:
        print("no untracked files to scan")
        return 0
    with tempfile.TemporaryDirectory(prefix="secret-scan-") as staging:
        for file in files:
            copy = Path(staging) / file
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / file, copy)
        print(f"scanning {len(files)} untracked file(s)", flush=True)
        command = [str(gitleaks), "dir", "--redact", "--verbose", "--no-banner", "."]
        return subprocess.run(command, cwd=staging, check=False).returncode


if __name__ == "__main__":
    sys.exit(scan(Path.cwd(), install_tools.GITLEAKS.target))
