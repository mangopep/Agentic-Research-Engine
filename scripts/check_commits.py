"""Check commit messages for Conventional Commits and DCO sign-off.

Used by the commit-msg hook (one message file) and by CI (a revision range).
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

TYPES = ("build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test")
SUBJECT = re.compile(rf"(?:{'|'.join(TYPES)})(?:\([a-z0-9._/-]+\))?!?: \S.*")
SIGN_OFF = re.compile(r"^Signed-off-by: .+ <([^<>\s]+)>$", re.MULTILINE)
MAX_SUBJECT = 72
# Dependabot authors with one address and signs off with another. Only this exact pair is accepted.
# Author addresses can be forged, so review, not this check, establishes who made a change.
SIGNS_AS = {"49699333+dependabot[bot]@users.noreply.github.com": "support@github.com"}


def check_message(message: str, author_email: str) -> list[str]:
    """Return one human-readable problem per broken rule."""
    lines = message.strip().splitlines()
    if not lines:
        return ["the commit message is empty"]
    subject = lines[0]
    problems = []
    if not SUBJECT.fullmatch(subject):
        problems.append(f"subject must look like 'type(scope): summary'; types: {', '.join(TYPES)}")
    signers = {email.lower() for email in SIGN_OFF.findall(message)}
    author = author_email.lower()
    expected = SIGNS_AS.get(author, author)
    # Dependabot builds subjects from package names and versions, which cannot be shortened.
    generated = author in SIGNS_AS and expected in signers
    if len(subject) > MAX_SUBJECT and not generated:
        problems.append(f"subject is {len(subject)} characters; the limit is {MAX_SUBJECT}")
    if len(lines) > 1 and lines[1]:
        problems.append("leave a blank line between the subject and the body")
    if expected not in signers:
        problems.append(f"missing 'Signed-off-by' for {author_email}; commit with 'git commit -s'")
    return problems


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def author_email_from_git() -> str:
    # GIT_AUTHOR_IDENT is 'Name <email> timestamp zone' and honours --author overrides.
    return git("var", "GIT_AUTHOR_IDENT").rsplit("<", 1)[1].split(">", 1)[0]


def strip_comments(message: str) -> str:
    """Drop what git itself removes: comment lines and the verbose-mode diff."""
    message = message.split("\n# ------------------------ >8 ------------------------", 1)[0]
    return "\n".join(line for line in message.splitlines() if not line.startswith("#"))


def check_range(revisions: str) -> list[str]:
    """Check every non-merge commit selected by a git revision or range."""
    problems: list[str] = []
    shas = git("rev-list", "--no-merges", revisions, "--").split()
    if not shas:
        return [f"no commits found in '{revisions}'"]
    for sha in shas:
        email, message = git("show", "-s", "--format=%ae%x00%B", sha, "--").split("\0", 1)
        problems += [f"{sha[:9]}: {problem}" for problem in check_message(message, email)]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("message_file", nargs="?", type=Path, help="commit message file")
    target.add_argument("--range", dest="revisions", help="revision or range, e.g. origin/main..HEAD")
    args = parser.parse_args(argv)

    try:
        if args.revisions is not None:
            if args.revisions.startswith("-"):
                parser.error("a revision cannot start with '-'")
            problems = check_range(args.revisions)
        else:
            message = strip_comments(args.message_file.read_text(encoding="utf-8"))
            problems = check_message(message, author_email_from_git())
    except subprocess.CalledProcessError as error:
        problems = [f"git failed: {error.stderr.strip()}"]

    for problem in problems:
        print(f"commit check: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
