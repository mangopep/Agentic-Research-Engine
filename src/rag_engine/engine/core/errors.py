"""Errors shared by every layer.

An error message is shown to API clients, so it must never contain secrets or internal details.
Put diagnostic detail in the logs, chaining the original exception with `raise ... from`.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar


class EngineError(Exception):
    """Base class. `code` is stable and safe to match on."""

    code: ClassVar[str] = "internal-error"
    title: ClassVar[str] = "Internal error"
    retryable: ClassVar[bool] = False

    def __init__(self, detail: str | None = None) -> None:
        self.detail = detail or self.title
        super().__init__(self.detail)


@dataclass(frozen=True)
class FieldError:
    field: str
    message: str


class InvalidInputError(EngineError):
    code = "invalid-input"
    title = "Invalid input"

    def __init__(self, detail: str | None = None, errors: Sequence[FieldError] = ()) -> None:
        super().__init__(detail)
        self.errors = tuple(errors)


class AuthenticationError(EngineError):
    code = "authentication-required"
    title = "Authentication required"


class PermissionDeniedError(EngineError):
    code = "permission-denied"
    title = "Permission denied"


class ContentRightsError(PermissionDeniedError):
    """The rights to the content do not allow this use. Not retried: only new facts change it."""

    code = "content-rights-denied"
    title = "Content rights do not allow this use"


class NotFoundError(EngineError):
    code = "not-found"
    title = "Not found"


class ConflictError(EngineError):
    code = "conflict"
    title = "Conflict"


class PayloadTooLargeError(EngineError):
    code = "payload-too-large"
    title = "Payload too large"


class IntegrityError(EngineError):
    """Stored data is not what it should be. Retrying will not repair it."""

    code = "integrity-error"
    title = "Data integrity error"


class OverloadedError(EngineError):
    """Rejected to protect the service. The caller may retry later."""

    code = "overloaded"
    title = "Service overloaded"
    retryable = True

    def __init__(self, detail: str | None = None, retry_after_seconds: int | None = None) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds


class DependencyUnavailableError(EngineError):
    """A transient failure of something the engine relies on."""

    code = "dependency-unavailable"
    title = "Dependency unavailable"
    retryable = True


class RateLimitedError(DependencyUnavailableError):
    """An outside service asked us to slow down. Retry after the stated time, not before."""

    code = "rate-limited"
    title = "Rate limited by an upstream service"

    def __init__(self, detail: str | None = None, retry_after_seconds: int | None = None) -> None:
        super().__init__(detail)
        self.retry_after_seconds = retry_after_seconds


class DependencyFailedError(EngineError):
    """A dependency failed in a way that retrying will not fix."""

    code = "dependency-failed"
    title = "Dependency failed"


class StorageCapacityError(EngineError):
    """The store has no room left. Retrying cannot help until space is freed or capacity is added."""

    code = "storage-capacity"
    title = "Storage capacity exhausted"


class StorageQuotaError(EngineError):
    """The collection has reached the byte quota an operator set for it. Retrying cannot help until
    content is removed or the quota is raised."""

    code = "storage-quota"
    title = "Storage quota reached"


class StorageNotConfiguredError(EngineError):
    """The collection has not been given access to storage. Only an operator can change that."""

    code = "storage-not-configured"
    title = "Storage not configured"


class DeadlineExceededError(EngineError):
    code = "deadline-exceeded"
    title = "Deadline exceeded"
    retryable = True
