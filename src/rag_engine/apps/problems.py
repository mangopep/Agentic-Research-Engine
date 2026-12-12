"""Turn errors into RFC 9457 problem details. HTTP concerns stay out of the engine."""

from dataclasses import asdict
from typing import Any

from rag_engine.apps.logs import Redactor
from rag_engine.engine.core import errors
from rag_engine.engine.core.context import current_context

MEDIA_TYPE = "application/problem+json"
TYPE_PREFIX = "urn:rag-engine:error:"
STATUS: dict[type[errors.EngineError], int] = {
    errors.InvalidInputError: 422,
    errors.AuthenticationError: 401,
    errors.PermissionDeniedError: 403,
    errors.NotFoundError: 404,
    errors.ConflictError: 409,
    errors.PayloadTooLargeError: 413,
    errors.OverloadedError: 429,
    errors.IntegrityError: 500,
    errors.DependencyUnavailableError: 503,
    errors.DependencyFailedError: 502,
    errors.DeadlineExceededError: 504,
    errors.StorageNotConfiguredError: 409,
    errors.StorageCapacityError: 507,
    errors.StorageQuotaError: 507,
}


def problem_details(error: BaseException, redactor: Redactor | None = None) -> tuple[int, dict[str, Any]]:
    """Return the status and body. Anything unrecognised becomes a 500 that reveals nothing.

    The caller logs the exception; this function only describes it to the client. Messages must not
    contain secrets; redaction is applied as a safety net. Pass a redactor that knows the configured ones.
    """
    status = next((STATUS[kind] for kind in type(error).__mro__ if kind in STATUS), 500)
    # Only errors with a mapped status have messages meant for clients.
    mapped = any(kind in STATUS for kind in type(error).__mro__)
    known = error if isinstance(error, errors.EngineError) and mapped else errors.EngineError()
    redactor = redactor or Redactor()
    body: dict[str, Any] = {
        "type": TYPE_PREFIX + known.code,
        "title": known.title,
        "status": status,
        "detail": redactor.text(known.detail),
        "retryable": known.retryable,
    }
    if context := current_context():
        body["instance"] = f"urn:rag-engine:request:{context.request_id}"
        body["request_id"] = context.request_id
    if isinstance(known, errors.InvalidInputError) and known.errors:
        body["errors"] = [
            {name: redactor.text(text) for name, text in asdict(item).items()} for item in known.errors
        ]
    if isinstance(known, errors.OverloadedError) and known.retry_after_seconds is not None:
        body["retry_after_seconds"] = known.retry_after_seconds
    return status, body
