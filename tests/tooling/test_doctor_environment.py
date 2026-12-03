"""Environment checks against a real, synced copy of this project.

Tests run uv offline, from the cache that `make setup` fills. Only those marked `network` may reach the index.
"""

import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

import doctor

FILES = (".python-version", "LICENSE", "README.md", "pyproject.toml", "uv.lock")


def uv(root: Path, *args: str) -> None:
    subprocess.run(["uv", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Path:
    if request.node.get_closest_marker("network") is None:
        monkeypatch.setenv("UV_OFFLINE", "1")
    else:
        monkeypatch.delenv("UV_OFFLINE", raising=False)
    for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "project"
    shutil.copytree(doctor.ROOT / "src", root / "src")
    for name in FILES:
        shutil.copy(doctor.ROOT / name, root / name)
    uv(root, "sync", "--locked")
    return root


def statuses(root: Path) -> dict[str, str]:
    def run(*command: str, cwd: Path = root) -> doctor.Output:
        return doctor.run(*command, cwd=cwd)

    results = [*doctor.check_project(run)[:2], doctor.check_installed_project(root)]
    return {result.name: result.status for result in results}


HEALTHY = {"lockfile": "ok", "dependencies": "ok", "project install": "ok"}


def edit(root: Path, old: str, new: str) -> None:
    path = root / "pyproject.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))


def change_version(root: Path) -> None:
    """Change the version whatever it currently is: every release raises it."""
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    edit(root, f'version = "{version}"', 'version = "999.0.0"')


def test_fresh_environment_is_healthy(project: Path) -> None:
    assert statuses(project) == HEALTHY


def test_touching_pyproject_without_changes_stays_healthy(project: Path) -> None:
    path = project / "pyproject.toml"
    later = path.stat().st_mtime + 3600
    os.utime(path, (later, later))
    assert statuses(project) == HEALTHY


def test_new_dependency_is_detected_until_synced(project: Path) -> None:
    edit(project, "dependencies = [", 'dependencies = ["idna-absent-from-lock",')
    assert statuses(project)["lockfile"] == "fail"
    assert statuses(project)["dependencies"] == "fail"


def test_missing_package_is_detected(project: Path) -> None:
    uv(project, "pip", "uninstall", "--python", ".venv/bin/python", "pytest")
    assert statuses(project)["dependencies"] == "fail"
    uv(project, "sync", "--locked")
    assert statuses(project) == HEALTHY


def test_version_change_is_detected(project: Path) -> None:
    change_version(project)
    assert doctor.check_installed_project(project).status == "fail"


# Re-locking needs index metadata for every supported platform, not only the one installed here.
@pytest.mark.network
def test_version_change_is_detected_until_synced(project: Path) -> None:
    change_version(project)
    uv(project, "lock")
    assert statuses(project) == {**HEALTHY, "project install": "fail"}
    uv(project, "sync", "--locked")
    assert statuses(project) == HEALTHY


def test_new_command_is_detected_until_synced(project: Path) -> None:
    edit(project, "[project.urls]", '[project.scripts]\ndemo = "rag_engine:main"\n\n[project.urls]')
    assert statuses(project)["project install"] == "fail"
    uv(project, "sync", "--locked")
    assert statuses(project) == HEALTHY


def test_uninstalled_project_is_detected(project: Path) -> None:
    uv(project, "pip", "uninstall", "--python", ".venv/bin/python", "agentic-research-engine")
    assert statuses(project)["project install"] == "fail"


def test_moved_project_is_detected(project: Path, tmp_path: Path) -> None:
    moved = project.rename(tmp_path / "moved")
    assert doctor.check_installed_project(moved).status == "fail"
