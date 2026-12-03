"""JSON-lines logging with request identifiers and redaction.

Redaction is a safety net for mistakes. Code must still not log secrets or document content.
"""

import json
import logging
import re
import sys
import threading
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, TextIO, override

from opentelemetry import trace

from rag_engine.engine.core.context import current_context

REDACTED = "[REDACTED]"
UNPRINTABLE = "[UNPRINTABLE]"
_MAX_DEPTH = 8
# Field names whose values are hidden. Anchored at the end so that `max_tokens` stays visible.
_SECRET_KEY = re.compile(
    r"(password|passwd|secret|token|authorization|api_?key|cookie|credentials?|private_key|dsn)$", re.I
)
_PATTERNS = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), rf"\1 {REDACTED}"),
    (re.compile(r"([a-z][a-z0-9+.-]*://[^/\s:@]*:)[^/\s@]+@", re.I), rf"\1{REDACTED}@"),
    # `name=value`, `name: value` and their quoted forms, as in JSON or a printed dictionary.
    (
        re.compile(
            r"(?i)((?:password|passwd|secret|token|api[_-]?key|authorization|cookie|credentials?"
            r"|private[_-]key|dsn)[\"']?\s*[=:]\s*)"
            r"(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;&\"'{}\[\]()]+)"
        ),
        rf"\1{REDACTED}",
    ),
)
# Attributes every LogRecord has; anything else was passed with `extra=`.
_STANDARD = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}


class Redactor:
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        # A secret can appear as itself or escaped by repr() or JSON.
        forms = {
            form
            for secret in secrets
            if secret
            for form in (
                secret,
                repr(secret)[1:-1],
                json.dumps(secret)[1:-1],
                json.dumps(secret, ensure_ascii=False)[1:-1],
            )
        }
        # Longest first, so a secret containing another is removed whole.
        self._secrets = sorted(forms, key=len, reverse=True)

    def known(self, value: str) -> str:
        """Remove configured secrets only."""
        for secret in self._secrets:
            value = value.replace(secret, REDACTED)
        return value

    def text(self, value: str) -> str:
        value = self.known(value)
        for pattern, replacement in _PATTERNS:
            value = pattern.sub(replacement, value)
        return value

    def value(self, value: Any, key: str = "", depth: int = 0) -> Any:
        if value is not None and _SECRET_KEY.search(key.replace("-", "_")):
            return REDACTED
        if value is None or isinstance(value, bool | int | float):
            return value
        if depth >= _MAX_DEPTH:  # also ends self-referencing structures
            return UNPRINTABLE
        try:
            if isinstance(value, Mapping):
                return {
                    self.text(str(name)): self.value(item, str(name), depth + 1)
                    for name, item in value.items()
                }
            if isinstance(value, list | tuple | set):
                return [self.value(item, depth=depth + 1) for item in value]
            return self.text(str(value))
        except Exception:  # a broken __str__ must not lose the whole record
            return UNPRINTABLE


class JsonFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        # Nothing may escape: the standard library's error report prints the raw message and arguments.
        try:
            line = json.dumps(self._entry(record), ensure_ascii=False)
        except Exception as error:
            line = json.dumps(
                {
                    "level": record.levelname,
                    "logger": str(record.name),
                    "message": "log record could not be formatted",
                    "error_type": type(error).__name__,
                    "location": f"{record.pathname}:{record.lineno}",
                }
            )
        return self._redactor.known(line)  # last pass over everything that will be written

    def _entry(self, record: logging.LogRecord) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": self._redactor.text(record.getMessage()),
        }
        for key, value in vars(record).items():
            if key not in _STANDARD and key not in entry:
                entry[self._redactor.text(key)] = self._redactor.value(value, key)
        if context := current_context():
            entry["request_id"] = context.request_id
            entry["correlation_id"] = context.correlation_id
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            entry["trace_id"] = trace.format_trace_id(span.trace_id)
        if record.exc_info:
            entry["exception"] = self._redactor.text(self.formatException(record.exc_info))
        return entry


class _Handler(logging.StreamHandler[TextIO]):
    @override
    def handleError(self, record: logging.LogRecord) -> None:
        # The default report includes the unredacted message and arguments.
        if sys.__stderr__:
            sys.__stderr__.write("logging failed: a record could not be written\n")


def _log_uncaught(kind: type[BaseException], error: BaseException, traceback: TracebackType | None) -> None:
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, error, traceback)
        return
    logging.getLogger("rag_engine").critical("uncaught exception", exc_info=(kind, error, traceback))


def _log_uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is not None:
        _log_uncaught(args.exc_type, args.exc_value, args.exc_traceback)


def configure_logging(level: str = "INFO", secrets: Iterable[str] = (), stream: TextIO | None = None) -> None:
    """Send logging, warnings and uncaught exceptions to one JSON handler. Call once, at process start."""
    handler = _Handler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter(Redactor(secrets)))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    logging.captureWarnings(True)
    sys.excepthook = _log_uncaught
    threading.excepthook = _log_uncaught_in_thread
