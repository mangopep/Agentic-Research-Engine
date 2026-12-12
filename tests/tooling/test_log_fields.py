"""No log call passes a field Python's logging reserves for itself.

`extra={"created": 5}` raises KeyError ("Attempt to overwrite 'created' in LogRecord") as soon as the
logger is enabled for that level. Tests run quiet, so it hid in the discovery command until the real
scheduler ran it: the work was done and committed, then the command died on its own log line."""

import ast
import logging
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RESERVED = set(logging.LogRecord("x", 0, "x", 0, "m", (), None).__dict__) | {"message", "asctime", "taskName"}


def offences() -> list[str]:
    found = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg == "extra":
                        for part in ast.walk(keyword.value):
                            if isinstance(part, ast.Dict):
                                found += [
                                    f"{path.relative_to(ROOT)}:{node.lineno} {key.value}"
                                    for key in part.keys
                                    if isinstance(key, ast.Constant) and key.value in RESERVED
                                ]
    return found


def test_no_log_call_uses_a_reserved_field_name() -> None:
    assert offences() == []


def test_logging_really_rejects_the_field_so_the_rule_is_needed() -> None:
    logger = logging.getLogger("rag_engine.probe")
    logger.setLevel(logging.INFO)
    with pytest.raises(KeyError, match="created"):
        logger.info("x", extra={"created": 1})
