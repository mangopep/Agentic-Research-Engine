"""Durable background work, as the engine sees it."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    DEAD = "dead"


@dataclass(frozen=True)
class Job:
    """One claimed unit of work. `lease_token` proves that the holder is the current owner."""

    id: UUID
    kind: str
    payload: Mapping[str, Any]
    attempts: int
    max_attempts: int
    lease_token: UUID
