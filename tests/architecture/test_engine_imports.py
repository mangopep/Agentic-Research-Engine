"""The engine imports only itself, the standard library and explicitly approved packages.

Import Linter can forbid named packages but cannot express an allow-list.
"""

import ast
import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[2] / "src" / "rag_engine" / "engine"
# {import name: why it is domain- and infrastructure-independent}. Criteria: docs/architecture/modules.md.
# Add an entry only in the change that first imports the library.
APPROVED_THIRD_PARTY: dict[str, str] = {}
# Standard library modules that are concrete infrastructure.
INFRASTRUCTURE = frozenset({"dbm", "sqlite3"})


def disallowed(code: str, approved: dict[str, str] = APPROVED_THIRD_PARTY) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
    allowed = (sys.stdlib_module_names - INFRASTRUCTURE) | approved.keys() | {"rag_engine"}
    # Imports within rag_engine are governed by the Import Linter contracts.
    return [name for name in names if name.split(".")[0] not in allowed]


def test_engine_has_no_unapproved_imports() -> None:
    files = sorted(ENGINE.rglob("*.py"))
    assert files
    found = {str(path.relative_to(ENGINE)): disallowed(path.read_text()) for path in files}
    assert {path: names for path, names in found.items() if names} == {}


@pytest.mark.parametrize(
    "code", ["import pathlib", "from . import model", "from rag_engine.engine import core"]
)
def test_allowed_import(code: str) -> None:
    assert disallowed(code) == []


@pytest.mark.parametrize(
    "code",
    ["import fastapi", "from sqlalchemy.orm import Session", "import sqlite3", "def f():\n    import openai"],
)
def test_disallowed_import(code: str) -> None:
    assert disallowed(code) != []


def test_approval_allows_only_that_library() -> None:
    approved = {"pydantic": "data validation with no I/O"}
    assert disallowed("from pydantic import BaseModel", approved) == []
    assert disallowed("import fastapi", approved) == ["fastapi"]


def test_every_approval_is_justified_and_is_not_infrastructure() -> None:
    assert all(reason.strip() for reason in APPROVED_THIRD_PARTY.values())
    assert not INFRASTRUCTURE & APPROVED_THIRD_PARTY.keys()
