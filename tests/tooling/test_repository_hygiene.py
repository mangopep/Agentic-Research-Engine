"""Things that must never be in the repository, whatever branch they came from.

`.tools` holds the downloaded lint and scan programs. Worktrees often link it to one shared copy, and a
link added with `git add -A` once broke CI four times, because CI needs to create the directory itself.
The ignore rule and the pre-commit hook stop it locally; this test stops it on any branch that reaches CI."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def tracked() -> list[tuple[str, str]]:
    out = subprocess.run(
        ["git", "ls-files", "-s"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    return [(line.split()[0], line.split("\t", 1)[1]) for line in out]


def test_the_tools_directory_is_not_tracked() -> None:
    assert [path for _, path in tracked() if path == ".tools" or path.startswith(".tools/")] == []


def test_no_symbolic_link_is_tracked() -> None:
    assert [path for mode, path in tracked() if mode == "120000"] == []


def test_the_tools_path_is_ignored_whether_it_is_a_directory_or_a_link() -> None:
    ignore = (ROOT / ".gitignore").read_text().splitlines()
    assert ".tools" in ignore  # not ".tools/", which does not match a link
