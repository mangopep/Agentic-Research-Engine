"""The configured contracts accept allowed imports and reject forbidden ones.

Each case adds modules to a copy of the package and runs Import Linter with the real configuration.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LINT_IMPORTS = Path(sys.executable).parent / "lint-imports"


def lint(tmp_path: Path, modules: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Lint a copy of the package with extra modules, given as {dotted name: source}."""
    source = tmp_path / "src"
    shutil.copytree(ROOT / "src", source, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "pyproject.toml", tmp_path)
    for name, code in modules.items():
        path = source.joinpath(*name.split(".")).with_suffix(".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        for package in path.parents:
            if package == source:
                break
            (package / "__init__.py").touch()
        path.write_text(code + "\n")
    return subprocess.run(
        [LINT_IMPORTS, "--no-cache"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
    )


# (importing module, imported module)
ALLOWED = [
    ("rag_engine.engine.services.use", "rag_engine.engine.core.model"),
    ("rag_engine.adapters.store.impl", "rag_engine.engine.core.model"),
    ("rag_engine.domains.alpha.pack", "rag_engine.engine.services.use"),
    ("rag_engine.domains.alpha.pack", "rag_engine.engine.core.model"),
    ("rag_engine.apps.api.main", "rag_engine.adapters.store.impl"),
    ("rag_engine.apps.api.main", "rag_engine.domains.alpha.pack"),
    ("rag_engine.apps.api.main", "rag_engine.engine.services.use"),
]

INWARD = "Dependencies point inward"
CORE = "Core does not depend on services"
ADAPTER_SERVICES = "Adapters use engine.core, not engine.services"
ADAPTERS = "Adapters are independent of each other"
DOMAINS = "Domain packs are independent of each other"

# (importing module, imported module, contract that must break)
FORBIDDEN = [
    ("rag_engine.engine.core.model", "rag_engine.engine.services.use", CORE),
    ("rag_engine.engine.core.model", "rag_engine.adapters.store.impl", INWARD),
    ("rag_engine.engine.core.model", "rag_engine.domains.alpha.pack", INWARD),
    ("rag_engine.engine.services.use", "rag_engine.adapters.store.impl", INWARD),
    ("rag_engine.engine.services.use", "rag_engine.domains.alpha.pack", INWARD),
    ("rag_engine.engine.services.use", "rag_engine.apps.api.main", INWARD),
    ("rag_engine.adapters.store.impl", "rag_engine.domains.alpha.pack", INWARD),
    ("rag_engine.domains.alpha.pack", "rag_engine.adapters.store.impl", INWARD),
    ("rag_engine.domains.alpha.pack", "rag_engine.apps.api.main", INWARD),
    ("rag_engine.adapters.store.impl", "rag_engine.apps.api.main", INWARD),
    ("rag_engine.adapters.store.impl", "rag_engine.engine.services.use", ADAPTER_SERVICES),
    ("rag_engine.adapters.store.impl", "rag_engine.adapters.model.impl", ADAPTERS),
    ("rag_engine.domains.alpha.pack", "rag_engine.domains.beta.pack", DOMAINS),
]


def test_allowed_imports_pass(tmp_path: Path) -> None:
    modules: dict[str, str] = {imported: "" for _, imported in ALLOWED}
    for importer, imported in ALLOWED:
        modules[importer] = modules.get(importer, "") + f"import {imported}\n"
    result = lint(tmp_path, modules)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(("importer", "imported", "contract"), FORBIDDEN)
def test_forbidden_import_breaks_its_contract(
    tmp_path: Path, importer: str, imported: str, contract: str
) -> None:
    result = lint(tmp_path, {imported: "", importer: f"import {imported}"})
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{contract} BROKEN" in result.stdout


@pytest.mark.parametrize(
    "code",
    [
        "from rag_engine.adapters import store",
        "from ...adapters import store",
        "def late() -> None:\n    import rag_engine.adapters.store",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import rag_engine.adapters.store",
    ],
    ids=["from-import", "relative", "inside-function", "type-checking-only"],
)
def test_other_import_forms_are_caught(tmp_path: Path, code: str) -> None:
    result = lint(tmp_path, {"rag_engine.adapters.store": "", "rag_engine.engine.core.model": code})
    assert result.returncode == 1, result.stdout + result.stderr


def test_undeclared_top_level_package_is_rejected(tmp_path: Path) -> None:
    result = lint(tmp_path, {"rag_engine.helpers.misc": ""})
    assert result.returncode == 1, result.stdout + result.stderr
    assert "helpers" in result.stdout + result.stderr
