"""Who is calling, what they may do, which collections they may touch, and how often.

A **principal** has a name, a role and a list of collections (by name; none listed means all):

* `viewer`: search, ask, compare, read passages, rate answers;
* `editor`: a viewer who may also add documents;
* `admin`: an editor who may also read everyone's feedback.

Tokens are never stored: the principals file holds each token's SHA-256, so the file can sit next to the
configuration without being a credential. That holds for the random tokens `scripts/principals.py add` makes
(256 bits); a hand-made digest of a chosen word is not supported. A fast hash is right for tokens like these
and wrong for passwords: see "Reviewed code-scanning findings" in docs/production/security.md (CodeQL
alert 9). The single `RAG_API_TOKEN` of earlier versions still works and is an admin for every collection.
The application checks the principal on every route; the search index is only ever asked about the
collections the principal may use.

Rate limits are per principal (a token bucket for all requests and a smaller one for questions that wait for a
model), and failed sign-ins are throttled per address so a token cannot be guessed at speed. All of this is
held in this process: one API process per installation, as documented; a second process would need a shared
store (see the delivery plan).
"""

import hashlib
import hmac
import json
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from rag_engine.engine.core import errors


class Role(IntEnum):
    VIEWER = 1
    EDITOR = 2
    ADMIN = 3


@dataclass(frozen=True)
class Principal:
    name: str
    role: Role
    collections: frozenset[str] | None = None  # None: every collection

    def can_use(self, collection_name: str) -> bool:
        return self.collections is None or collection_name in self.collections

    def require(self, role: Role) -> None:
        if self.role < role:
            raise errors.PermissionDeniedError(f"this needs the {role.name.lower()} role")


LOCAL = Principal("local", Role.ADMIN)  # no token configured: allowed only on a loopback address


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9._-]+$")]
    token_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    role: Literal["viewer", "editor", "admin"]
    collections: list[str] | Literal["*"] = "*"


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Directory:
    def __init__(self, entries: Sequence[tuple[bytes, Principal]]) -> None:
        names = [p.name for _, p in entries]
        if len(set(names)) != len(names) or len({d for d, _ in entries}) != len(entries):
            raise ValueError("principal names and tokens must each be unique")
        self._entries = list(entries)

    @property
    def required(self) -> bool:
        return bool(self._entries)

    def identify(self, supplied: bytes) -> Principal | None:
        digest = hashlib.sha256(supplied).digest()
        found: Principal | None = None
        for (
            stored,
            principal,
        ) in self._entries:  # every entry is compared, so timing does not say which matched
            if hmac.compare_digest(stored, digest):
                found = principal
        return found

    @classmethod
    def build(cls, api_token: str | None, principals_file: Path | None) -> "Directory":
        entries: list[tuple[bytes, Principal]] = []
        if api_token:
            # SHA-256 of a long random bearer token, kept in memory only: not password hashing
            # (docs/production/security.md, "Reviewed code-scanning findings").
            entries.append((hashlib.sha256(api_token.encode()).digest(), Principal("admin", Role.ADMIN)))
        if principals_file is not None:
            raw = TypeAdapter(list[_Entry]).validate_json(principals_file.read_text())
            for item in raw:
                names = None if item.collections == "*" else frozenset(item.collections)
                entries.append(
                    (bytes.fromhex(item.token_sha256), Principal(item.name, Role[item.role.upper()], names))
                )
        return cls(entries)


class RateLimiter:
    """A token bucket per principal and kind of request; only authenticated names ever get one."""

    def __init__(
        self, per_minute: int, answers_per_minute: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._rates = {"request": per_minute / 60, "answer": answers_per_minute / 60}
        self._capacity = {"request": float(per_minute), "answer": float(max(answers_per_minute, 1))}
        self._clock = clock
        self._buckets: dict[tuple[str, str], tuple[float, float]] = {}

    def check(self, principal: str, *, answer: bool) -> None:
        for kind in ("request", "answer") if answer else ("request",):
            self._take(principal, kind)

    def _take(self, principal: str, kind: str) -> None:
        now = self._clock()
        tokens, then = self._buckets.get((principal, kind), (self._capacity[kind], now))
        tokens = min(self._capacity[kind], tokens + (now - then) * self._rates[kind])
        if tokens < 1:
            wait = math.ceil((1 - tokens) / self._rates[kind])
            raise errors.OverloadedError("the request rate for this client is exceeded", wait)
        self._buckets[(principal, kind)] = (tokens - 1, now)


class FailureThrottle:
    """Refuses an address for a while after too many failed sign-ins. At most `tracked` addresses are kept."""

    def __init__(
        self,
        allowed: int = 20,
        window: float = 60.0,
        tracked: int = 2000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._allowed, self._window, self._tracked, self._clock = allowed, window, tracked, clock
        self._failures: dict[str, list[float]] = {}

    def check(self, address: str) -> None:
        recent = self._recent(address)
        if len(recent) >= self._allowed:
            wait = max(1, math.ceil(recent[0] + self._window - self._clock()))
            raise errors.OverloadedError("too many failed sign-ins from this address", wait)

    def failed(self, address: str) -> None:
        if address not in self._failures and len(self._failures) >= self._tracked:
            now = self._clock()
            self._failures = {a: t for a, t in self._failures.items() if t and now - t[-1] < self._window}
            if len(self._failures) >= self._tracked:
                self._failures.pop(next(iter(self._failures)))
        self._failures.setdefault(address, []).append(self._clock())

    def _recent(self, address: str) -> list[float]:
        now = self._clock()
        recent = [t for t in self._failures.get(address, []) if now - t < self._window]
        if recent:
            self._failures[address] = recent
        else:
            self._failures.pop(address, None)
        return recent


def load_json(path: Path) -> list[dict[str, object]]:  # for the management script
    data = json.loads(path.read_text()) if path.exists() else []
    return list(data)
