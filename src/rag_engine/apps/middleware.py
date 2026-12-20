"""The checks every HTTP request passes through, as one plain ASGI middleware.

Order: request identifiers, authentication, concurrency, body size, deadline. Health endpoints
skip all but the first, so that an overloaded or locked-down service can still be probed.
"""

import asyncio
import json
import logging
import re
import time

from opentelemetry.trace import StatusCode
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rag_engine.apps.config import Settings
from rag_engine.apps.logs import Redactor
from rag_engine.apps.principals import LOCAL, Directory, FailureThrottle, Principal, RateLimiter
from rag_engine.apps.problems import MEDIA_TYPE, problem_details
from rag_engine.apps.telemetry import Telemetry
from rag_engine.engine.core import errors
from rag_engine.engine.core.context import current_context, request_context

log = logging.getLogger("rag_engine.http")

PUBLIC_PATHS = frozenset({"/health/live", "/health/ready"})
PERMISSIONS = "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()"
PUBLIC_PREFIXES = ("/ui/",)  # the interface's own files; every call it makes needs the token
UPLOAD_ROUTE = re.compile(r"^/v1/collections/[0-9a-fA-F-]{36}/documents$")
ANSWER_ROUTES = frozenset({"/v1/answers", "/v1/compare"})
RETRY_AFTER_SECONDS = 1


async def send_problem(send: Send, error: BaseException, redactor: Redactor) -> None:
    status, body = problem_details(error, redactor)
    payload = json.dumps(body).encode()
    headers = [(b"content-type", MEDIA_TYPE.encode()), (b"content-length", str(len(payload)).encode())]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    if "retry_after_seconds" in body:
        headers.append((b"retry-after", str(body["retry_after_seconds"]).encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


def _route(scope: Scope) -> str:
    """The route template, so that identifiers in paths do not multiply metric series."""
    return str(getattr(scope.get("route"), "path", "unmatched"))


class RequestGuard:
    def __init__(self, app: ASGIApp, settings: Settings, telemetry: Telemetry) -> None:
        self._app = app
        self._telemetry = telemetry
        self._limits = settings.limits
        self._directory = Directory.build(
            settings.api_token.get_secret_value() if settings.api_token else None, settings.principals_file
        )
        self._rates = RateLimiter(self._limits.requests_per_minute, self._limits.answers_per_minute)
        self._failures = FailureThrottle()
        self._redactor = Redactor(settings.secret_values())
        self._active = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":  # no other protocol is served, so none bypasses the checks
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)
        with request_context(headers.get("x-request-id"), headers.get("x-correlation-id")):
            if scope["path"] in PUBLIC_PATHS:  # probes are measured, not traced
                await self._observe(scope, headers, receive, send)
                return
            with self._telemetry.span("http.request") as span:
                status = await self._observe(scope, headers, receive, send)
                route = _route(scope)
                span.update_name(f"{scope['method']} {route}")
                span.set_attribute("http.route", route)
                if status is not None:
                    span.set_attribute("http.response.status_code", status)
                    if status >= 500:
                        span.set_status(StatusCode.ERROR)

    async def _observe(self, scope: Scope, headers: Headers, receive: Receive, send: Send) -> int | None:
        context = current_context()
        assert context is not None  # noqa: S101  bound by the caller
        started = time.monotonic()
        status: int | None = None

        async def tracked_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                outgoing = MutableHeaders(scope=message)
                outgoing["x-request-id"] = context.request_id
                outgoing["x-correlation-id"] = context.correlation_id
                outgoing["x-content-type-options"] = "nosniff"
                outgoing["cache-control"] = "no-store"
                outgoing["permissions-policy"] = PERMISSIONS
            await send(message)

        try:
            await self._guard(scope, headers, receive, tracked_send)
        except Exception as error:
            if not isinstance(error, errors.EngineError):
                log.exception("request failed")
            if status is not None:  # too late to replace the response
                raise
            await send_problem(tracked_send, error, self._redactor)
        finally:
            elapsed = time.monotonic() - started
            # An unanswered request means the client left or the server failed.
            self._telemetry.request_finished(scope["method"], _route(scope), status or 500, elapsed)
            # The path only: a query string can carry sensitive values.
            log.info(
                "request",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status,
                    "duration_ms": round(elapsed * 1000, 1),
                },
            )
        return status

    async def _guard(self, scope: Scope, headers: Headers, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES) or path == "/":
            await self._app(scope, receive, send)
            return
        principal = self._authenticate(headers, scope)
        scope.setdefault("state", {})["principal"] = principal
        self._rates.check(principal.name, answer=scope["method"] == "POST" and path in ANSWER_ROUTES)
        if self._active >= self._limits.max_concurrent_requests:
            raise errors.OverloadedError("too many concurrent requests", RETRY_AFTER_SECONDS)
        self._active += 1
        try:
            waiting_for_a_model = scope["method"] == "POST" and path in ANSWER_ROUTES
            deadline = (
                self._limits.answer_timeout_seconds
                if waiting_for_a_model
                else self._limits.request_timeout_seconds
            )
            maximum = (
                self._limits.max_upload_bytes
                if scope["method"] == "POST" and UPLOAD_ROUTE.match(path)
                else self._limits.max_request_bytes
            )
            async with asyncio.timeout(deadline):
                await self._app(scope, await self._limited(headers, receive, maximum), send)
        except TimeoutError:
            raise errors.DeadlineExceededError("the request took too long") from None
        finally:
            self._active -= 1

    def _authenticate(self, headers: Headers, scope: Scope) -> Principal:
        if not self._directory.required:  # settings allow this only on a loopback address
            return LOCAL
        client = scope.get("client")
        address = client[0] if client else "unknown"
        self._failures.check(address)
        scheme, _, supplied = headers.get("authorization", "").partition(" ")
        # Hashed and compared in constant time: header text may hold any Latin-1 character.
        principal = (
            self._directory.identify(supplied.encode("latin-1")) if scheme.lower() == "bearer" else None
        )
        if principal is None:
            self._failures.failed(address)
            raise errors.AuthenticationError("a valid bearer token is required")
        return principal

    async def _limited(self, headers: Headers, receive: Receive, maximum: int) -> Receive:
        """Read the whole body within the size limit, then replay it to the application."""
        too_large = errors.PayloadTooLargeError(f"the request body exceeds {maximum} bytes")
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > maximum:
            raise too_large
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] != "http.request":  # the client went away
                break
            body += message.get("body", b"")
            if len(body) > maximum:
                raise too_large
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        return replay
