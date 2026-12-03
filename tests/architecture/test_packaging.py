"""The built wheel contains every package, and importing the engine loads nothing outside it."""

import pkgutil
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import rag_engine

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "rag_engine"


def module_names() -> list[str]:
    return sorted(info.name for info in pkgutil.walk_packages(rag_engine.__path__, "rag_engine."))


def python(code: str, *paths: Path) -> str:
    """Run code in an isolated interpreter, optionally with extra import paths first."""
    prelude = f"import sys; sys.path[:0] = {[str(path) for path in paths]!r}\n"
    return subprocess.run(
        [sys.executable, "-I", "-c", prelude + code], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture(scope="module")
def wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("dist")
    uv = shutil.which("uv")
    assert uv
    subprocess.run(
        [uv, "build", "--offline", "--wheel", "--out-dir", out], cwd=ROOT, check=True, capture_output=True
    )
    (built,) = out.glob("*.whl")
    return built


def test_every_module_is_discovered_and_importable() -> None:
    names = module_names()
    assert {"rag_engine.engine.core", "rag_engine.engine.services", "rag_engine.apps"} <= set(names)
    python("import importlib\n" + "".join(f"importlib.import_module({name!r})\n" for name in names))


def test_wheel_contains_the_source_package(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        packaged = {name for name in archive.namelist() if name.startswith("rag_engine/")}
    expected = {
        path.relative_to(SOURCE.parent).as_posix()
        for path in SOURCE.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    assert "rag_engine/py.typed" in expected
    assert {name for name in packaged if not name.endswith("/")} == expected


def test_wheel_modules_import_without_the_source_tree(wheel: Path) -> None:
    code = "import importlib\n" + "".join(
        f"assert '.whl' in importlib.import_module({name!r}).__file__\n" for name in module_names()
    )
    python(code, wheel)


def test_importing_the_engine_loads_no_outer_layer() -> None:
    engine = [name for name in module_names() if name.startswith("rag_engine.engine")]
    code = "import importlib\n" + "".join(f"importlib.import_module({name!r})\n" for name in engine)
    loaded = python(code + "print(*(m for m in sys.modules if m.startswith('rag_engine')))").split()
    outer = ("rag_engine.adapters", "rag_engine.domains", "rag_engine.apps")
    assert [name for name in loaded if name.startswith(outer)] == []
