"""Diagnose the developer environment. Read-only: it never installs or changes anything.

Runs with any Python 3.12 and the standard library only, so it works before and
after setup, and when the project configuration itself is broken.
"""

import argparse
import importlib.metadata
import json
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import install_tools

ROOT = Path(__file__).resolve().parent.parent
PLATFORMS = {("Darwin", "arm64"), ("Linux", "x86_64"), ("Linux", "aarch64")}
MINIMUM_GIT = (2, 30)
MINIMUM_FREE_GB = 2.0
RECOMMENDED_FREE_GB = 15.0
TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class Result:
    status: str  # "ok", "warn" or "fail"
    name: str
    detail: str
    fix: str = ""


@dataclass(frozen=True)
class Output:
    code: int
    text: str


Run = Callable[..., Output]


def run(*command: str, cwd: Path = ROOT) -> Output:
    """Run a command and report failure as data instead of raising."""
    try:
        done = subprocess.run(
            command, cwd=cwd, check=False, capture_output=True, text=True, timeout=TIMEOUT_SECONDS
        )
    except FileNotFoundError:
        return Output(127, f"{command[0]}: not found")
    except subprocess.TimeoutExpired:
        return Output(124, f"{command[0]}: no answer after {TIMEOUT_SECONDS}s")
    except OSError as error:
        return Output(126, f"{command[0]}: {error}")
    return Output(done.returncode, (done.stdout + done.stderr).strip())


def last_line(text: str) -> str:
    return text.splitlines()[-1] if text else "no output"


def version_tuple(text: str) -> tuple[int, ...]:
    found = re.search(r"\d+(?:\.\d+)+", text)
    return tuple(int(part) for part in found.group().split(".")) if found else ()


def satisfies(version: tuple[int, ...], specifier: str) -> bool:
    """Evaluate the '>=' and '<' clauses used by this project's version ranges."""
    for clause in specifier.split(","):
        match = re.fullmatch(r"\s*(>=|<)\s*([\d.]+)\s*", clause)
        if not match:
            raise ValueError(f"unsupported version clause: {clause!r}")
        operator, bound = match.group(1), version_tuple(match.group(2) + ".0")
        padded = version + (0,) * (len(bound) - len(version))
        if (operator == ">=" and padded < bound) or (operator == "<" and padded >= bound):
            return False
    return True


def check_platform(system: str, machine: str) -> Result:
    if (system, machine) in PLATFORMS:
        return Result("ok", "platform", f"{system} {machine}")
    return Result("fail", "platform", f"{system} {machine} is not supported", "use macOS ARM64 or Linux")


def check_git(run: Run) -> Result:
    out = run("git", "--version")
    needed = ".".join(map(str, MINIMUM_GIT))
    if out.code != 0 or version_tuple(out.text) < MINIMUM_GIT:
        return Result("fail", "git", last_line(out.text), f"install Git {needed} or later")
    return Result("ok", "git", last_line(out.text))


def check_git_config(run: Run) -> list[Result]:
    results = []
    missing = [key for key in ("user.name", "user.email") if run("git", "config", key).code != 0]
    if missing:
        results.append(
            Result("warn", "git identity", f"{', '.join(missing)} not set", "needed for 'git commit -s'")
        )
    hooks_path = run("git", "config", "core.hooksPath")
    if hooks_path.code == 0:
        results.append(
            Result(
                "fail",
                "git hooks path",
                f"core.hooksPath is '{hooks_path.text}', so pre-commit cannot install hooks",
                "review it with 'git config --show-origin core.hooksPath' and unset it if unwanted",
            )
        )
    return results


def check_uv(run: Run, root: Path) -> Result:
    out = run("uv", "--version")
    if out.code != 0:
        return Result("fail", "uv", out.text, "install uv: https://docs.astral.sh/uv/")
    try:
        config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        required = config["tool"]["uv"]["required-version"]
        compatible = satisfies(version_tuple(out.text), required)
    except (OSError, KeyError, ValueError) as error:
        return Result("fail", "uv", f"cannot read the required version: {error}", "repair pyproject.toml")
    if not compatible:
        return Result("fail", "uv", f"{out.text}; need {required}", "install a uv release in that range")
    return Result("ok", "uv", f"{out.text.split(' (')[0]} (need {required})")


def check_python(current: str, root: Path) -> Result:
    try:
        wanted = (root / ".python-version").read_text(encoding="utf-8").strip()
    except OSError as error:
        return Result("fail", "python", str(error), "restore .python-version")
    if current == wanted or current.startswith(f"{wanted}."):
        return Result("ok", "python", current)
    return Result("fail", "python", f"{current}; need {wanted}", f"run 'uv python install {wanted}'")


def check_disk(free_bytes: int) -> Result:
    free = free_bytes / 1024**3
    detail = f"{free:.1f} GB free"
    if free < MINIMUM_FREE_GB:
        return Result("fail", "disk", detail, f"free at least {MINIMUM_FREE_GB:.0f} GB")
    if free < RECOMMENDED_FREE_GB:
        return Result("warn", "disk", detail, f"{RECOMMENDED_FREE_GB:.0f} GB is advised for local services")
    return Result("ok", "disk", detail)


def check_docker(run: Run) -> Result:
    """Docker is not needed yet, so every problem here is a warning."""
    out = run("docker", "version", "--format", "{{.Server.Version}}")
    if out.code == 127:
        return Result("warn", "docker", "not installed", "needed only for container work")
    if out.code != 0:
        return Result("warn", "docker", "daemon not reachable", "start Docker before container work")
    if run("docker", "compose", "version").code != 0:
        return Result("warn", "docker", "Compose plugin missing", "install Docker Compose v2")
    return Result("ok", "docker", f"server {last_line(out.text)}, with Compose")


def check_project(run: Run) -> list[Result]:
    """Checks that only make sense once uv works."""
    commands = [
        ("lockfile", ("uv", "lock", "--check"), "run 'make lock' and review the diff"),
        # Third-party packages only. Including the project would make uv compare file
        # timestamps; check_installed_project compares its content instead.
        ("dependencies", ("uv", "sync", "--locked", "--check", "--no-install-project", "--inexact"),
         "run 'make bootstrap'"),
        # The installed binary, not 'uv run', which would create .venv as a side effect.
        ("hook config",
         (str(ROOT / ".venv" / "bin" / "pre-commit"), "validate-config", ".pre-commit-config.yaml"),
         "repair .pre-commit-config.yaml, or run 'make bootstrap' if pre-commit is missing"),
    ]  # fmt: skip
    results = []
    for name, command, fix in commands:
        out = run(*command)
        if out.code == 0:
            results.append(Result("ok", name, "valid"))
        else:
            results.append(Result("fail", name, last_line(out.text), fix))
    return results


def installed_problem(root: Path) -> str | None:
    """Compare the installed project with pyproject.toml by content, not by timestamp."""
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    site_packages = [str(path) for path in (root / ".venv").glob("lib/python*/site-packages")]
    found = importlib.metadata.distributions(name=project["name"], path=site_packages)
    installed = next(iter(found), None)
    if installed is None:
        return "the project is not installed"
    if installed.version != project["version"]:
        return f"installed version {installed.version}, pyproject.toml has {project['version']}"
    declared = set(project.get("scripts", {}).items())
    present = {(e.name, e.value) for e in installed.entry_points if e.group == "console_scripts"}
    if declared != present:
        return "installed commands differ from [project.scripts]"
    origin = json.loads(installed.read_text("direct_url.json") or "{}").get("url", "")
    if Path(url2pathname(urlsplit(origin).path)).resolve() != root.resolve():
        return "installed from a different folder"
    return None


def check_installed_project(root: Path) -> Result:
    try:
        problem = installed_problem(root)
    except (OSError, KeyError, ValueError) as error:
        problem = f"cannot compare: {error}"
    if problem:
        return Result("fail", "project install", problem, "run 'make bootstrap'")
    return Result("ok", "project install", "matches pyproject.toml")


def check_tool(tool: install_tools.Tool, binary: Path) -> Result:
    found = install_tools.installed_version(binary, tool.version_argument)
    if found == tool.version:
        return Result("ok", tool.name, found)
    detail = f"found {found}, need {tool.version}" if found else "missing or not runnable"
    return Result("fail", tool.name, detail, "run 'make bootstrap'")


def check_hooks(run: Run, root: Path) -> Result:
    out = run("git", "rev-parse", "--git-path", "hooks", cwd=root)
    if out.code != 0:
        return Result("fail", "git hooks", "not a git repository", "clone the repository with git")
    hooks = root / out.text
    missing = []
    for name in ("pre-commit", "commit-msg"):
        hook = hooks / name
        if not hook.is_file() or "pre-commit" not in hook.read_text(encoding="utf-8", errors="replace"):
            missing.append(name)
    if missing:
        return Result("fail", "git hooks", f"not installed: {', '.join(missing)}", "run 'make bootstrap'")
    return Result("ok", "git hooks", "pre-commit and commit-msg installed")


def diagnose(prerequisites_only: bool, run: Run = run) -> list[Result]:
    git = check_git(run)
    has_git = git.status == "ok"
    results = [
        check_platform(platform.system(), platform.machine()),
        git,
        *(check_git_config(run) if has_git else []),
        check_uv(run, ROOT),
        check_python(platform.python_version(), ROOT),
        check_disk(shutil.disk_usage(ROOT).free),
    ]
    if not prerequisites_only:
        results += [
            *check_project(run),
            check_installed_project(ROOT),
            *(check_tool(tool, tool.target) for tool in install_tools.TOOLS),
            *([check_hooks(run, ROOT)] if has_git else []),
            check_docker(run),
        ]
    return results


def report(results: list[Result]) -> int:
    for result in results:
        print(f"{result.status.upper():4}  {result.name:14} {result.detail}")
        if result.fix and result.status != "ok":
            print(f"      fix: {result.fix}")
    failures = sum(result.status == "fail" for result in results)
    warnings = sum(result.status == "warn" for result in results)
    print(f"\n{failures} failed, {warnings} warnings")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prerequisites", action="store_true", help="only what setup itself needs")
    return report(diagnose(parser.parse_args(argv).prerequisites))


if __name__ == "__main__":
    sys.exit(main())
