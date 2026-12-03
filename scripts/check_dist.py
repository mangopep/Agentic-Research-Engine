"""Build the wheel and source distribution, check them, and write their checksums.

Each is installed into a new virtual environment, where every module must import. Dependencies
are resolved as an installing user would get them, so this needs the package index.
"""

import hashlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "rag_engine"
# Top-level entries a source distribution may hold, beside the metadata the build adds.
SDIST_ENTRIES = {"PKG-INFO", "LICENSE", "README.md", "pyproject.toml", "pyproject.toml.orig", "src"}
IMPORT_EVERYTHING = """
import importlib, importlib.metadata, pkgutil, rag_engine
names = [m.name for m in pkgutil.walk_packages(rag_engine.__path__, "rag_engine.")]
for name in names:
    importlib.import_module(name)
print(importlib.metadata.version("agentic-research-engine"))
"""


class DistError(Exception):
    pass


def check_names(names: list[str], allowed: set[str], archive: str) -> None:
    """Refuse anything outside the expected entries: hidden files, caches and stray data."""
    for name in names:
        parts = Path(name).parts
        if parts[0] not in allowed or any(p.startswith(".") or p == "__pycache__" for p in parts):
            raise DistError(f"{archive} holds an unexpected file: {name}")


def check_contents(wheel: Path, sdist: Path, version: str) -> None:
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
    info = f"agentic_research_engine-{version}.dist-info"
    check_names(names, {PACKAGE, info}, wheel.name)
    if f"{info}/licenses/LICENSE" not in names:
        raise DistError(f"{wheel.name} holds no license")
    with tarfile.open(sdist) as source:
        members = [m.name.split("/", 1)[1] for m in source.getmembers() if m.isfile()]
    check_names(members, SDIST_ENTRIES, sdist.name)
    if "LICENSE" not in members:
        raise DistError(f"{sdist.name} holds no license")


def install_and_import(artifact: Path, version: str, uv: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        environment = Path(directory) / "venv"
        python = environment / "bin" / "python"
        subprocess.run([uv, "venv", "--quiet", "--python", sys.executable, environment], check=True)
        subprocess.run([uv, "pip", "install", "--quiet", "--python", python, artifact], check=True)
        # From the temporary directory and isolated, so the source tree cannot answer.
        done = subprocess.run(
            [python, "-I", "-c", IMPORT_EVERYTHING],
            cwd=directory,
            check=True,
            capture_output=True,
            text=True,
        )
    if done.stdout.strip() != version:
        raise DistError(f"{artifact.name} installed version {done.stdout.strip()}, not {version}")


def checksums(files: list[Path]) -> str:
    return "".join(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}\n" for f in sorted(files))


def main() -> int:
    uv = shutil.which("uv")
    if not uv:
        print("check-dist: uv is missing", file=sys.stderr)
        return 1
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    out = ROOT / "dist"
    shutil.rmtree(out, ignore_errors=True)
    try:
        subprocess.run([uv, "build", "--quiet", "--out-dir", out], cwd=ROOT, check=True)
        (wheel,) = out.glob("*.whl")
        (sdist,) = out.glob("*.tar.gz")
        check_contents(wheel, sdist, version)
        for artifact in (wheel, sdist):
            install_and_import(artifact, version, uv)
        (out / "SHA256SUMS").write_text(checksums([wheel, sdist]))
    except (DistError, subprocess.CalledProcessError, ValueError) as error:
        print(f"check-dist: {error}", file=sys.stderr)
        return 1
    print(f"check-dist: {wheel.name} and {sdist.name} install and import")
    return 0


if __name__ == "__main__":
    sys.exit(main())
