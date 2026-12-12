"""Historical backfill: reading a source's past in bounded windows, apart from normal discovery.

Normal (incremental) discovery follows a source's newest changes from one checkpoint. A backfill
reads a fixed range of the past. The two never share a checkpoint: each window of a backfill has
its own, so a backfill cannot move, reset or corrupt the incremental one, and stopping or repeating
a backfill changes nothing else. Both create the same jobs, one per document revision, so a
revision found twice, by either, by overlapping windows or by two runs, is made once.

Rules:

* A window is `[start, end)` in UTC and holds at most `max_days` days, so a window stays inside what
  the source can page. The same window of the same source, collection and categories is the same
  run: repeating the command continues it, never starts a second one.
* A run is `running` until its window is read to the end (`completed`), someone cancels it
  (`cancelled`), or a pass fails (`failed`). Cancelled and failed runs continue when started again.
* Historical documents go through the same rights check and the same handler as new ones. A backfill
  grants nothing: content the policy denies stays denied.
* Resetting a checkpoint is a different thing, an audited administrative act, never part of a backfill.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from rag_engine.engine.core.errors import InvalidInputError

MAX_WINDOW_DAYS = 92
MAX_WINDOWS = 400  # one command plans at most this many windows: about 33 years of monthly ones
_CATEGORY = re.compile(r"[a-z][a-z-]{1,19}(\.[A-Za-z-]{1,19})?")


class RunState(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class Window:
    start: datetime  # inclusive, UTC
    end: datetime  # exclusive, UTC

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise InvalidInputError("window times need a time zone")
        if self.end <= self.start:
            raise InvalidInputError("the window is empty")


@dataclass(frozen=True)
class BackfillPlan:
    source: str
    collection_id: UUID
    categories: tuple[str, ...]
    windows: tuple[Window, ...]

    def __post_init__(self) -> None:
        if not self.categories:
            raise InvalidInputError("name at least one category")
        for category in self.categories:
            if not _CATEGORY.fullmatch(category):
                raise InvalidInputError("a category looks like cs.AI or hep-th")
        if not self.windows:
            raise InvalidInputError("a backfill needs at least one window")


def split_windows(start: datetime, end: datetime, days: int = 31) -> tuple[Window, ...]:
    """Cut `[start, end)` into consecutive windows of at most `days` days, oldest first."""
    if not 1 <= days <= MAX_WINDOW_DAYS:
        raise InvalidInputError(f"a window is 1 to {MAX_WINDOW_DAYS} days")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end <= start:
        raise InvalidInputError("the range is empty")
    windows: list[Window] = []
    low = start
    while low < end:
        high = min(low + timedelta(days=days), end)
        windows.append(Window(low, high))
        low = high
    if len(windows) > MAX_WINDOWS:
        raise InvalidInputError(
            f"the range makes {len(windows)} windows; at most {MAX_WINDOWS}. Run it in parts"
        )
    return tuple(windows)


def window_key(source: str, categories: tuple[str, ...], window: Window) -> str:
    """Names one window of one query. The same inputs always give the same key, in any category order."""
    text = json.dumps([source, sorted(categories), window.start.isoformat(), window.end.isoformat()])
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def checkpoint_key(source: str, key: str) -> str:
    """Where a window's checkpoint is kept: never the key incremental discovery uses, which is the
    source's own name."""
    return f"{source}.backfill.{key}"


@dataclass(frozen=True)
class BackfillRun:
    id: UUID
    source: str
    collection_id: UUID
    key: str
    categories: tuple[str, ...]
    window: Window
    state: RunState
    cancel_requested: bool
    passes: int
    created: int
    existing: int
    rejected: int
    last_error: str
    requested_by: str
    updated_at: datetime


class BackfillRuns(Protocol):
    """What the runner needs of the record of runs."""

    async def start(
        self,
        source: str,
        collection_id: UUID,
        key: str,
        categories: tuple[str, ...],
        window: Window,
        actor: str,
    ) -> BackfillRun: ...

    async def record_pass(self, run_id: UUID, created: int, existing: int, rejected: int) -> None: ...

    async def finish(self, run_id: UUID, state: RunState, error: str = "") -> None: ...

    async def cancel_requested(self, run_id: UUID) -> bool: ...

    async def queue_depth(self) -> int: ...
