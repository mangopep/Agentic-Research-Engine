"""Resource limits every entry point must apply. This is the contract; it enforces nothing itself."""

from dataclasses import dataclass, fields
from typing import ClassVar

_MAXIMUM = {
    "max_request_bytes": 100 * 1024 * 1024,
    "request_timeout_seconds": 3600,
    "connect_timeout_seconds": 60,
    "shutdown_timeout_seconds": 600,
    "max_concurrent_requests": 1000,
    "max_concurrent_model_calls": 64,
    "max_upload_bytes": 100 * 1024 * 1024,
    "answer_timeout_seconds": 3600,
    "requests_per_minute": 100_000,
    "answers_per_minute": 10_000,
}


@dataclass(frozen=True)
class Limits:
    # Read by Pydantic when these are configured: a misspelt key is an error.
    __pydantic_config__: ClassVar[dict[str, str]] = {"extra": "forbid"}

    max_request_bytes: int = 1024 * 1024
    request_timeout_seconds: float = 60
    connect_timeout_seconds: float = 5
    shutdown_timeout_seconds: float = 30
    max_concurrent_requests: int = 16
    max_concurrent_model_calls: int = 2
    # Routes that take a document, and routes that wait for a model, need more than the general limits.
    max_upload_bytes: int = 52 * 1024 * 1024
    answer_timeout_seconds: float = 240
    # Per signed-in client: all requests, and the questions that wait for a model.
    requests_per_minute: int = 300
    answers_per_minute: int = 12

    def __post_init__(self) -> None:
        for item in fields(self):
            value, maximum = getattr(self, item.name), _MAXIMUM[item.name]
            if not 0 < value <= maximum:
                raise ValueError(f"{item.name} must be greater than 0 and at most {maximum}")
        if self.connect_timeout_seconds > self.request_timeout_seconds:
            raise ValueError("connect_timeout_seconds cannot exceed request_timeout_seconds")
        if self.max_concurrent_model_calls > self.max_concurrent_requests:
            raise ValueError("max_concurrent_model_calls cannot exceed max_concurrent_requests")
