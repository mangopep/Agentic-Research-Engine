import subprocess
from pathlib import Path

import pytest

import doctor
import install_tools


def fake_run(**answers: doctor.Output) -> doctor.Run:
    """Answer by the first two words of a command; unknown commands are 'not found'."""

    def run(*command: str, cwd: Path = doctor.ROOT) -> doctor.Output:
        return answers.get("_".join(command[:2]).replace("-", ""), doctor.Output(127, "not found"))

    return run


def ok(text: str = "") -> doctor.Output:
    return doctor.Output(0, text)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text('[tool.uv]\nrequired-version = ">=0.11.6,<0.12"\n')
    (tmp_path / ".python-version").write_text("3.12\n")
    return tmp_path


@pytest.mark.parametrize(
    ("version", "expected"),
    [("0.11.6", True), ("0.11.20", True), ("0.11.5", False), ("0.12", False), ("1.0.0", False)],
)
def test_version_range(version: str, expected: bool) -> None:
    assert doctor.satisfies(doctor.version_tuple(version), ">=0.11.6,<0.12") is expected


def test_unsupported_version_clause_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported version clause"):
        doctor.satisfies((1, 0), "~=1.0")


@pytest.mark.parametrize(
    ("answer", "status", "text"),
    [
        (ok("uv 0.11.9 (abc)"), "ok", "uv 0.11.9"),
        (ok("uv 0.9.0"), "fail", "need >=0.11.6,<0.12"),
        (doctor.Output(127, "uv: not found"), "fail", "not found"),
    ],
)
def test_uv_check(project: Path, answer: doctor.Output, status: str, text: str) -> None:
    result = doctor.check_uv(fake_run(uv_version=answer), project)
    assert result.status == status
    assert text in result.detail


def test_broken_pyproject_is_reported_not_raised(project: Path) -> None:
    (project / "pyproject.toml").write_text("broken = [")
    result = doctor.check_uv(fake_run(uv_version=ok("uv 0.11.9")), project)
    assert (result.status, result.fix) == ("fail", "repair pyproject.toml")


@pytest.mark.parametrize(("current", "status"), [("3.12.9", "ok"), ("3.13.1", "fail"), ("3.1", "fail")])
def test_python_version(project: Path, current: str, status: str) -> None:
    assert doctor.check_python(current, project).status == status


@pytest.mark.parametrize(
    ("answer", "status"),
    [(ok("git version 2.50.1"), "ok"), (ok("git version 2.20.0"), "fail"), (doctor.Output(127, ""), "fail")],
)
def test_git_version(answer: doctor.Output, status: str) -> None:
    assert doctor.check_git(fake_run(git_version=answer)).status == status


def test_custom_hooks_path_fails_and_missing_identity_warns() -> None:
    def run(*command: str, cwd: Path = doctor.ROOT) -> doctor.Output:
        return ok("/elsewhere") if command[-1] == "core.hooksPath" else doctor.Output(1, "")

    assert [result.status for result in doctor.check_git_config(run)] == ["warn", "fail"]


@pytest.mark.parametrize(("gigabytes", "status"), [(50, "ok"), (10, "warn"), (1, "fail")])
def test_disk_thresholds(gigabytes: int, status: str) -> None:
    assert doctor.check_disk(gigabytes * 1024**3).status == status


@pytest.mark.parametrize(
    ("system", "machine", "status"), [("Linux", "x86_64", "ok"), ("Darwin", "x86_64", "fail")]
)
def test_platform(system: str, machine: str, status: str) -> None:
    assert doctor.check_platform(system, machine).status == status


@pytest.mark.parametrize(
    ("answers", "status", "detail"),
    [
        ({}, "warn", "not installed"),
        ({"docker_version": doctor.Output(1, "cannot connect")}, "warn", "daemon not reachable"),
        ({"docker_version": ok("29.0"), "docker_compose": doctor.Output(1, "")}, "warn", "Compose"),
        ({"docker_version": ok("29.0"), "docker_compose": ok()}, "ok", "29.0"),
    ],
)
def test_docker_is_optional(answers: dict[str, doctor.Output], status: str, detail: str) -> None:
    result = doctor.check_docker(fake_run(**answers))
    assert result.status == status
    assert detail in result.detail


def test_project_failures_carry_a_fix() -> None:
    results = doctor.check_project(fake_run(uv_lock=doctor.Output(1, "lockfile needs to be updated")))
    assert [result.status for result in results] == ["fail"] * 3
    assert results[0].fix.startswith("run 'make lock'")


@pytest.mark.parametrize("tool", install_tools.TOOLS, ids=lambda tool: tool.name)
def test_missing_tool(tmp_path: Path, tool: install_tools.Tool) -> None:
    assert doctor.check_tool(tool, tmp_path / tool.name).status == "fail"


@pytest.mark.parametrize("tool", install_tools.TOOLS, ids=lambda tool: tool.name)
def test_installed_tool_matches_pin(tool: install_tools.Tool) -> None:
    assert doctor.check_tool(tool, tool.target).status == "ok", "run 'make bootstrap' first"


def test_hooks_must_be_installed_by_pre_commit(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert doctor.check_hooks(doctor.run, tmp_path).status == "fail"
    for name in ("pre-commit", "commit-msg"):
        (tmp_path / ".git" / "hooks" / name).write_text("# generated by pre-commit\n")
    assert doctor.check_hooks(doctor.run, tmp_path).status == "ok"


def test_run_reports_missing_command_without_raising() -> None:
    assert doctor.run("no-such-command-zz9").code == 127


def test_report_exit_code_and_fix_text(capsys: pytest.CaptureFixture[str]) -> None:
    assert doctor.report([doctor.Result("ok", "a", "fine"), doctor.Result("warn", "b", "low", "tidy")]) == 0
    assert doctor.report([doctor.Result("fail", "c", "broken", "repair it")]) == 1
    assert "fix: repair it" in capsys.readouterr().out


def test_missing_git_reports_one_cause_only() -> None:
    names = [result.name for result in doctor.diagnose(False, run=fake_run())]
    assert "git" in names
    assert "git identity" not in names
    assert "git hooks" not in names


@pytest.mark.parametrize(("config", "status"), [("repos: []\n", "ok"), ("repos: [\n", "fail")])
def test_hook_config_is_really_validated(tmp_path: Path, config: str, status: str) -> None:
    (tmp_path / ".pre-commit-config.yaml").write_text(config)

    def run(*command: str, cwd: Path = doctor.ROOT) -> doctor.Output:
        # Run the real validator on the fixture; answer the uv commands as healthy.
        return doctor.run(*command, cwd=tmp_path) if command[0] != "uv" else ok()

    assert doctor.check_project(run)[-1].status == status, "run 'make bootstrap' first"
