"""Fixtures shared by all tests."""

import io
import json
import logging
import os
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from rag_engine.apps.logs import configure_logging


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never see the developer's own settings."""
    for name in list(os.environ):
        if name.upper().startswith("RAG_"):
            monkeypatch.delenv(name)


class CapturedLogs:
    def __init__(self) -> None:
        self.stream = io.StringIO()

    @property
    def text(self) -> str:
        return self.stream.getvalue()

    @property
    def entries(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.text.splitlines()]


@pytest.fixture
def json_logs() -> Iterator[Callable[..., CapturedLogs]]:
    """Configure JSON logging into memory, restoring the previous handlers afterwards."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level

    def configure(*secrets: str) -> CapturedLogs:
        captured = CapturedLogs()
        configure_logging("DEBUG", secrets, captured.stream)
        return captured

    hooks = sys.excepthook, threading.excepthook
    yield configure
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.captureWarnings(False)
    sys.excepthook, threading.excepthook = hooks
