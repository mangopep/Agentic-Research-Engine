import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

import release

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
AMD64 = "sha256:" + "a" * 64
ARM64 = "sha256:" + "b" * 64


def manifest(digest: str, os: str, architecture: str) -> dict[str, Any]:
    return {"digest": digest, "platform": {"os": os, "architecture": architecture}}


ATTESTATION = manifest("sha256:" + "c" * 64, "unknown", "unknown")


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        (None, "0.0.0", None),
        (None, "1.0.0", None),
        ("0.0.0", "0.1.0", "0.1.0"),
        ("0.9.0", "0.10.0", "0.10.0"),
        ("0.1.0", "0.1.0", None),
        ("0.2.0", "0.1.0", None),
    ],
)
def test_only_a_raised_version_is_released(previous: str | None, current: str, expected: str | None) -> None:
    assert release.new_version(previous, current) == expected


@pytest.mark.parametrize("version", ["1.0", "v1.0.0", "1.0.0-rc.1", "01.0.0", "1.0.0\nx=y"])
def test_rejects_a_version_that_is_not_plain_semver(version: str) -> None:
    with pytest.raises(release.ReleaseError):
        release.new_version("0.1.0", version)


def commit(repository: Path, version: str, project_version: str) -> str:
    (repository / release.MANIFEST).write_text(json.dumps({".": version}))
    (repository / "pyproject.toml").write_text(f'[project]\nversion = "{project_version}"\n')
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    for command in (["add", "."], [*identity, "commit", "-qm", "c", "--allow-empty"]):
        subprocess.run(["git", *command], cwd=repository, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, capture_output=True, text=True)
    return head.stdout.strip()


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_detects_the_release_between_two_commits(repository: Path) -> None:
    before = commit(repository, "0.0.0", "0.1.0.dev0")
    after = commit(repository, "0.1.0", "0.1.0")
    assert release.detect(before, after) == "0.1.0"


def test_detect_rejects_a_project_version_that_disagrees(repository: Path) -> None:
    before = commit(repository, "0.0.0", "0.1.0.dev0")
    after = commit(repository, "0.1.0", "0.1.0.dev0")
    with pytest.raises(release.ReleaseError, match="pyproject"):
        release.detect(before, after)


def test_detect_fails_when_the_previous_commit_is_unknown(repository: Path) -> None:
    after = commit(repository, "0.1.0", "0.1.0")
    assert release.main(["detect", "0" * 40, after]) == 1


def environment(rules: list[dict[str, Any]], policy: dict[str, bool] | None) -> dict[str, Any]:
    return {"protection_rules": rules, "deployment_branch_policy": policy}


REVIEWERS = [{"type": "required_reviewers", "reviewers": [{"type": "User"}]}]


def test_accepts_a_reviewed_and_branch_restricted_environment() -> None:
    release.require_environment(environment(REVIEWERS, {"custom_branch_policies": True}))


@pytest.mark.parametrize(
    "unprotected",
    [
        {},
        environment([], {"protected_branches": True}),
        environment([{"type": "wait_timer"}], {"protected_branches": True}),
        environment([{"type": "required_reviewers", "reviewers": []}], {"protected_branches": True}),
        environment(REVIEWERS, None),
    ],
)
def test_rejects_an_unprotected_environment(unprotected: dict[str, Any]) -> None:
    with pytest.raises(release.ReleaseError):
        release.require_environment(unprotected)


def check_runs(conclusion: str | None = "success", app: str = "github-actions") -> dict[str, Any]:
    return {
        "check_runs": [
            {"name": name, "conclusion": conclusion, "app": {"slug": app}} for name in release.REQUIRED_CHECKS
        ]
    }


def test_accepts_successful_checks() -> None:
    release.require_checks(check_runs())


@pytest.mark.parametrize(
    "response",
    [
        {"check_runs": []},
        check_runs("failure"),
        check_runs("cancelled"),
        check_runs(None),  # still running
        check_runs(app="some-other-app"),
    ],
)
def test_rejects_checks_that_did_not_succeed(response: dict[str, Any]) -> None:
    with pytest.raises(release.ReleaseError):
        release.require_checks(response)


def test_required_check_names_match_the_workflows() -> None:
    ci = (WORKFLOWS / "ci.yml").read_text()
    codeql = (WORKFLOWS / "codeql.yml").read_text()
    runners, container_runners = re.findall(r"runner: \[(.+)\]", ci)
    languages = re.search(r"language: \[(.+)\]", codeql)
    assert languages
    expected = [f"check ({runner})" for runner in runners.split(", ")]
    expected += [f"container ({runner})" for runner in container_runners.split(", ")]
    expected += [f"analyze ({language})" for language in languages.group(1).split(", ")]
    assert sorted(release.REQUIRED_CHECKS) == sorted(expected)


def test_platform_digest_skips_the_attestation_manifest() -> None:
    index = {"manifests": [manifest(AMD64, "linux", "amd64"), ATTESTATION]}
    assert release.platform_digest(index, "linux/amd64") == AMD64


@pytest.mark.parametrize(
    "index",
    [
        {},
        {"manifests": [manifest(ARM64, "linux", "arm64")]},
        {"manifests": [manifest(AMD64, "linux", "amd64"), manifest(ARM64, "linux", "arm64")]},
        {"manifests": [manifest("latest", "linux", "amd64")]},
    ],
)
def test_platform_digest_rejects_anything_else(index: dict[str, Any]) -> None:
    with pytest.raises(release.ReleaseError):
        release.platform_digest(index, "linux/amd64")


def test_index_must_hold_exactly_the_verified_images(tmp_path: Path) -> None:
    path = tmp_path / "index.json"
    images = [manifest(AMD64, "linux", "amd64"), manifest(ARM64, "linux", "arm64"), ATTESTATION]
    path.write_text(json.dumps({"manifests": images}))
    arguments = ["check-index", str(path), f"linux/amd64={AMD64}"]
    assert release.main([*arguments, f"linux/arm64={ARM64}"]) == 0
    assert release.main([*arguments, f"linux/arm64={AMD64}"]) == 1
    assert release.main(arguments) == 1


def report(user: str | None) -> dict[str, Any]:
    config = {} if user is None else {"User": user}
    return {"Metadata": {"ImageConfig": {"config": config}}}


@pytest.mark.parametrize("user", ["app", "10001", "10001:0"])
def test_accepts_a_non_root_user(user: str) -> None:
    assert release.require_non_root(report(user)) == user


@pytest.mark.parametrize("user", [None, "", "root", "0", "0:0", "root:app"])
def test_rejects_a_root_user(user: str | None) -> None:
    with pytest.raises(release.ReleaseError):
        release.require_non_root(report(user))


def test_unreadable_report_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "report.json"
    path.write_text("{}")
    assert release.main(["require-non-root", str(path)]) == 1


@pytest.mark.parametrize("name", ["release.yml", "release-please.yml"])
def test_release_workflows_never_run_for_pull_requests(name: str) -> None:
    triggers = (WORKFLOWS / name).read_text().split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "branches: [main]" in triggers
    assert "pull_request" not in triggers


def test_publishing_waits_for_the_protected_environment() -> None:
    jobs = (WORKFLOWS / "release.yml").read_text().split("\n  publish:\n", 1)
    assert "\n    environment: release " in jobs[1]
    for privilege in ("contents: write", "id-token: write", "attestations: write"):
        assert privilege not in jobs[0]
        assert privilege in jobs[1]
