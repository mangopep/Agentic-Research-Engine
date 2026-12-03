"""Decisions the release workflow makes. Every command fails closed.

Standard library only: the workflow runs this with the runner's Python.
The workflow fetches data with git, gh and docker; this module only judges it.
"""

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

MANIFEST = ".release-please-manifest.json"
VERSION = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# Check runs that must have succeeded on the released commit. Names come from ci.yml and codeql.yml.
REQUIRED_CHECKS = (
    "check (ubuntu-24.04)",
    "check (ubuntu-24.04-arm)",
    "check (macos-15)",
    "container (ubuntu-24.04)",
    "container (ubuntu-24.04-arm)",
    "analyze (actions)",
    "analyze (python)",
)
ROOT_USERS = {"", "root", "0"}


class ReleaseError(Exception):
    pass


def version_tuple(version: str) -> tuple[int, ...]:
    match = VERSION.fullmatch(version)
    if not match:
        raise ReleaseError(f"'{version}' is not MAJOR.MINOR.PATCH")
    return tuple(int(part) for part in match.groups())


def new_version(previous: str | None, current: str) -> str | None:
    """Return the version to release, or None when this change releases nothing."""
    # A manifest that has just been added records a starting point, not a release.
    if previous is None or previous == current:
        return None
    # A lower version means a release commit was reverted. Published versions are never reused.
    if version_tuple(current) <= version_tuple(previous):
        return None
    return current


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def file_at(commit: str, path: str) -> str | None:
    """Return a file's content at a commit, or None if that commit does not have it."""
    git("cat-file", "-e", f"{commit}^{{commit}}")  # an unknown commit is an error, not "no file"
    if not git("ls-tree", "--name-only", commit, "--", path).strip():
        return None
    return git("show", f"{commit}:{path}")


def detect(before: str, after: str) -> str | None:
    old = file_at(before, MANIFEST)
    new = file_at(after, MANIFEST)
    if new is None:
        raise ReleaseError(f"{MANIFEST} is missing")
    previous = None if old is None else json.loads(old)["."]
    version = new_version(previous, json.loads(new)["."])
    if version is not None:
        project = file_at(after, "pyproject.toml")
        if project is None or tomllib.loads(project)["project"]["version"] != version:
            raise ReleaseError(f"pyproject.toml does not declare version {version}")
    return version


def require_environment(environment: dict[str, Any]) -> None:
    """GitHub creates a missing environment without any protection, so check before relying on it."""
    reviewed = any(
        rule.get("type") == "required_reviewers" and rule.get("reviewers")
        for rule in environment.get("protection_rules", [])
    )
    if not reviewed:
        raise ReleaseError("the environment has no required reviewers")
    if not environment.get("deployment_branch_policy"):
        raise ReleaseError("the environment does not restrict which branches may deploy")


def require_checks(response: dict[str, Any]) -> None:
    runs: dict[str, list[str | None]] = {}
    for run in response["check_runs"]:
        if run["app"]["slug"] in {"github-actions", "github-advanced-security"}:
            runs.setdefault(run["name"], []).append(run["conclusion"])
    failed = [
        name for name in REQUIRED_CHECKS if not runs.get(name) or any(c != "success" for c in runs[name])
    ]
    if failed:
        raise ReleaseError(f"checks missing or not successful on this commit: {', '.join(failed)}")


def platform_manifests(index: dict[str, Any]) -> dict[str, str]:
    """Map 'os/arch' to digest for the images in an index, ignoring attestation manifests."""
    found: dict[str, str] = {}
    for manifest in index.get("manifests", []):
        platform = manifest.get("platform", {})
        name = f"{platform.get('os')}/{platform.get('architecture')}"
        if name == "unknown/unknown":
            continue
        if name in found or not DIGEST.fullmatch(manifest.get("digest", "")):
            raise ReleaseError(f"unexpected manifest for {name}")
        found[name] = manifest["digest"]
    return found


def platform_digest(index: dict[str, Any], platform: str) -> str:
    manifests = platform_manifests(index)
    if list(manifests) != [platform]:
        raise ReleaseError(f"expected only {platform}, found: {', '.join(manifests) or 'nothing'}")
    return manifests[platform]


def check_index(index: dict[str, Any], expected: dict[str, str]) -> None:
    """The index to be released must hold exactly the images that were scanned."""
    actual = platform_manifests(index)
    if actual != expected:
        raise ReleaseError(f"index holds {actual}, but the verified images are {expected}")


def require_non_root(report: dict[str, Any]) -> str:
    """Read the configured user from a Trivy JSON report."""
    config = report["Metadata"]["ImageConfig"].get("config", {})
    user = str(config.get("User", ""))
    if user.split(":", 1)[0] in ROOT_USERS:
        raise ReleaseError(f"the image runs as root (USER is '{user}')")
    return user


def read_json(path: Path) -> dict[str, Any]:
    content = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(content, dict):
        raise ReleaseError(f"{path} does not hold a JSON object")
    return content


def platform_pair(value: str) -> tuple[str, str]:
    platform, separator, digest = value.partition("=")
    if not separator or not DIGEST.fullmatch(digest):
        raise argparse.ArgumentTypeError("expected os/arch=sha256:<digest>")
    return platform, digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("detect", help="print version=X if the change releases X")
    command.add_argument("before")
    command.add_argument("after")
    for name in ("require-environment", "require-checks", "require-non-root"):
        commands.add_parser(name).add_argument("file", type=Path)
    command = commands.add_parser("platform-digest")
    command.add_argument("file", type=Path)
    command.add_argument("platform")
    command = commands.add_parser("check-index")
    command.add_argument("file", type=Path)
    command.add_argument("images", nargs="+", type=platform_pair)
    args = parser.parse_args(argv)

    try:
        if args.command == "detect":
            print(f"version={detect(args.before, args.after) or ''}")
        elif args.command == "require-environment":
            require_environment(read_json(args.file))
        elif args.command == "require-checks":
            require_checks(read_json(args.file))
        elif args.command == "require-non-root":
            require_non_root(read_json(args.file))
        elif args.command == "platform-digest":
            print(platform_digest(read_json(args.file), args.platform))
        else:
            check_index(read_json(args.file), dict(args.images))
    except subprocess.CalledProcessError as error:
        print(f"release: git failed: {error.stderr.strip()}", file=sys.stderr)
        return 1
    except (ReleaseError, OSError, KeyError, ValueError) as error:
        print(f"release: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
