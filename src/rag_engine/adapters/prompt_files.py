"""Prompt templates from TOML files in a directory (`prompts/ID-VERSION.toml`).

The file name must agree with the id and version inside it, so a copied file cannot silently become another
version. A file that does not parse or does not validate stops the process at start, with its name.
"""

import tomllib
from pathlib import Path

from rag_engine.engine.core.errors import InvalidInputError
from rag_engine.engine.core.prompts import PromptRegistry, PromptTemplate, Variable

MAX_FILE_BYTES = 64 * 1024


def load_file(path: Path) -> PromptTemplate:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise InvalidInputError(f"{path.name}: larger than {MAX_FILE_BYTES} bytes")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise InvalidInputError(f"{path.name}: {error}") from error
    try:
        template = PromptTemplate(
            id=str(data["id"]),
            version=int(data["version"]),
            purpose=str(data["purpose"]),
            system=str(data["system"]),
            user=str(data["user"]),
            variables=tuple(
                Variable(str(v["name"]), int(v["max_chars"]), bool(v.get("untrusted", False)))
                for v in data.get("variables", [])
            ),
            max_tokens=int(data.get("max_tokens", 512)),
            temperature=float(data.get("temperature", 0.0)),
            notes=str(data.get("notes", "")),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidInputError(f"{path.name}: missing or invalid field ({error})") from error
    if path.stem != f"{template.id}-{template.version}":
        raise InvalidInputError(f"{path.name}: the file name must be {template.id}-{template.version}.toml")
    return template


def load_directory(directory: Path) -> PromptRegistry:
    registry = PromptRegistry()
    for path in sorted(directory.glob("*.toml")):
        registry.add(load_file(path))
    return registry
