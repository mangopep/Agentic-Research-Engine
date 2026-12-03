"""Identifiers that follow one request or job through logs and errors.

Context variables are local to each asyncio task and thread, so concurrent requests do not mix.
"""

import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

# Incoming identifiers are written to logs, so only a safe, bounded form is accepted.
_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")


@dataclass(frozen=True)
class RequestContext:
    request_id: str  # one attempt at one operation
    correlation_id: str  # shared by everything caused by the same original request


_current: ContextVar[RequestContext | None] = ContextVar("request_context", default=None)


def current_context() -> RequestContext | None:
    return _current.get()


def _accept(value: str | None) -> str | None:
    return value if value and _SAFE_ID.fullmatch(value) else None


@contextmanager
def request_context(
    request_id: str | None = None, correlation_id: str | None = None
) -> Iterator[RequestContext]:
    """Bind identifiers for the enclosed block, replacing missing or unsafe ones."""
    request = _accept(request_id) or uuid.uuid4().hex
    context = RequestContext(request, _accept(correlation_id) or request)
    token = _current.set(context)
    try:
        yield context
    finally:
        _current.reset(token)
