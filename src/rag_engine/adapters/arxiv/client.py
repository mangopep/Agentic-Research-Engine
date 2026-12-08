"""One polite, bounded HTTP client for arXiv.

arXiv's terms ask for at most one request every three seconds and one connection at a time, for
all of an operator's machines together. This client enforces both inside one process; running
several processes needs one shared limiter (the scheduler, not this adapter, owns that).

Every call has an overall deadline that includes waiting and retrying. Retries are bounded, use
exponential backoff with full jitter, honour Retry-After, and happen only before any body byte
has been handed to the caller. A failure is never turned into an empty success.
"""

import asyncio
import email.utils
import random
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import httpx

from rag_engine.adapters.arxiv.net import ForbiddenDestinationError, UrlPolicy, safe_transport
from rag_engine.engine.core.errors import (
    DeadlineExceededError,
    DependencyFailedError,
    DependencyUnavailableError,
    PayloadTooLargeError,
    RateLimitedError,
)

MAX_REDIRECTS = 3
TRANSIENT_STATUSES = frozenset({408, 425, 500, 502, 503, 504})


class Observer(Protocol):
    """What the adapter reports. Labels are few and fixed, so metrics stay low-cardinality."""

    def request(self, kind: str, status_class: str, seconds: float) -> None: ...

    def retry(self, kind: str, reason: str) -> None: ...

    def rate_limited(self, kind: str) -> None: ...

    def discovery(
        self, outcome: str, seconds: float, yielded: int, duplicates: int, rejected: int
    ) -> None: ...

    def download(self, outcome: str, seconds: float, size: int) -> None: ...


class NullObserver:
    def request(self, kind: str, status_class: str, seconds: float) -> None: ...

    def retry(self, kind: str, reason: str) -> None: ...

    def rate_limited(self, kind: str) -> None: ...

    def discovery(
        self, outcome: str, seconds: float, yielded: int, duplicates: int, rejected: int
    ) -> None: ...

    def download(self, outcome: str, seconds: float, size: int) -> None: ...


@dataclass(frozen=True)
class ClientConfig:
    min_interval_seconds: float = 3.0
    connect_timeout_seconds: float = 10.0
    read_timeout_seconds: float = 30.0
    deadline_seconds: float = 120.0  # per call, waits and retries included
    attempts: int = 4
    backoff_base_seconds: float = 3.0
    backoff_cap_seconds: float = 60.0
    max_api_bytes: int = 20 * 1024 * 1024
    user_agent: str = "agentic-research-engine"

    def __post_init__(self) -> None:
        if self.attempts < 1 or self.min_interval_seconds < 0 or self.deadline_seconds <= 0:
            raise ValueError("attempts, interval and deadline must be positive")


class RateLimiter:
    """At most one holder at a time, and a start at least `interval` after the previous start."""

    def __init__(
        self,
        interval: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._not_before = 0.0

    async def acquire(self) -> None:
        await self._lock.acquire()
        try:
            wait = self._not_before - self._clock()
            if wait > 0:
                await self._sleep(wait)
            self._not_before = self._clock() + self._interval
        except BaseException:  # cancelled or deadline: do not keep the line blocked
            self._lock.release()
            raise

    def release(self) -> None:
        self._lock.release()

    def defer(self, seconds: float) -> None:
        """The server asked for quiet: no start before this long from now."""
        self._not_before = max(self._not_before, self._clock() + seconds)


@dataclass(frozen=True)
class Opened:
    response: httpx.Response
    deadline: float  # on the event loop's clock; the caller applies it to the body


class ArxivClient:
    def __init__(
        self,
        config: ClientConfig = ClientConfig(),
        *,
        policy: UrlPolicy = UrlPolicy(),  # noqa: B008  frozen
        transport: httpx.AsyncBaseTransport | None = None,
        limiter: RateLimiter | None = None,
        observer: Observer | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._config = config
        self._policy = policy
        self._limiter = limiter or RateLimiter(config.min_interval_seconds)
        self._observer: Observer = observer or NullObserver()
        self._rng = rng or random.Random()  # noqa: S311  jitter, not security
        self._http = httpx.AsyncClient(
            transport=transport or safe_transport(),
            timeout=httpx.Timeout(
                config.read_timeout_seconds,
                connect=config.connect_timeout_seconds,
            ),
            follow_redirects=False,  # every hop is checked by the policy below
            headers={"User-Agent": config.user_agent},
            trust_env=False,
        )

    @property
    def observer(self) -> Observer:
        return self._observer

    async def close(self) -> None:
        await self._http.aclose()

    async def get_bytes(
        self,
        url: str,
        params: Mapping[str, str] | None = None,
        *,
        kind: str = "api",
        accept: str = "application/atom+xml",
    ) -> bytes:
        """A small response, read whole, within `max_api_bytes`."""
        async with self.stream(url, params, kind=kind, accept=accept) as opened:
            body = bytearray()
            try:
                async with asyncio.timeout_at(opened.deadline):
                    async for piece in opened.response.aiter_bytes():
                        body += piece
                        if len(body) > self._config.max_api_bytes:
                            raise PayloadTooLargeError("the response is larger than allowed")
            except TimeoutError as error:
                raise DeadlineExceededError("the response was too slow") from error
            except httpx.TransportError as error:
                raise _transient(error) from error
        return bytes(body)

    @asynccontextmanager
    async def stream(
        self, url: str, params: Mapping[str, str] | None = None, *, kind: str, accept: str
    ) -> AsyncIterator[Opened]:
        """Open a response with its headers checked. The line stays held until the block ends."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.deadline_seconds
        failure: Exception | None = None
        for attempt in range(self._config.attempts):
            if attempt:
                assert failure is not None  # noqa: S101  set by the previous pass
                await self._pause(attempt, failure, deadline, kind)
            try:
                async with asyncio.timeout_at(deadline):
                    await self._limiter.acquire()
            except TimeoutError as error:
                raise DeadlineExceededError("waiting for the request line took too long") from error
            try:
                opened = await self._attempt(url, params, accept, kind, deadline)
            except (DependencyUnavailableError, DeadlineExceededError) as error:
                self._limiter.release()
                if isinstance(error, DeadlineExceededError | RateLimitedError) and _expired(deadline):
                    raise
                failure = error
                continue
            except BaseException:
                self._limiter.release()
                raise
            try:
                yield opened
            finally:
                await opened.response.aclose()
                self._limiter.release()
            return
        assert failure is not None  # noqa: S101
        raise failure

    async def _pause(self, attempt: int, failure: Exception, deadline: float, kind: str) -> None:
        reason = getattr(failure, "code", "error")
        self._observer.retry(kind, reason)
        ceiling = min(
            self._config.backoff_cap_seconds, self._config.backoff_base_seconds * 2 ** (attempt - 1)
        )
        delay = self._rng.uniform(0, ceiling)  # full jitter
        if isinstance(failure, RateLimitedError) and failure.retry_after_seconds is not None:
            delay = max(delay, float(failure.retry_after_seconds))  # never earlier than asked
        remaining = deadline - asyncio.get_running_loop().time()
        if delay >= remaining:
            if isinstance(failure, RateLimitedError):
                raise failure
            raise DeadlineExceededError("no time is left to retry") from failure
        self._limiter.defer(delay)
        await asyncio.sleep(delay)

    async def _attempt(
        self, url: str, params: Mapping[str, str] | None, accept: str, kind: str, deadline: float
    ) -> Opened:
        target = self._policy.check(url)
        if params:
            target = target.copy_merge_params(params)
        for _ in range(MAX_REDIRECTS + 1):
            started = time.monotonic()
            try:
                async with asyncio.timeout_at(deadline):
                    request = self._http.build_request("GET", target, headers={"Accept": accept})
                    response = await self._http.send(request, stream=True)
            except TimeoutError as error:
                raise DeadlineExceededError("the request was too slow") from error
            except ForbiddenDestinationError:
                raise
            except httpx.TransportError as error:
                self._observer.request(kind, "error", time.monotonic() - started)
                raise _transient(error) from error
            self._observer.request(kind, f"{response.status_code // 100}xx", time.monotonic() - started)
            if response.is_redirect:
                location = response.headers.get("location")
                await response.aclose()
                if not location:
                    raise DependencyFailedError("a redirect without a location")
                target = self._policy.check(str(target.join(location)))  # each hop is checked again
                continue
            try:
                self._check_status(response, kind)
            except BaseException:
                await response.aclose()
                raise
            return Opened(response, deadline)
        raise DependencyFailedError("too many redirects")

    def _check_status(self, response: httpx.Response, kind: str) -> None:
        status = response.status_code
        if status == 429 or (status == 503 and "retry-after" in response.headers):
            seconds = _retry_after(response.headers.get("retry-after"))
            self._observer.rate_limited(kind)
            if seconds is not None:
                self._limiter.defer(seconds)
            raise RateLimitedError("arXiv asked to slow down", None if seconds is None else int(seconds))
        if status in TRANSIENT_STATUSES:
            raise DependencyUnavailableError(f"arXiv answered {status}")
        if status == 403:
            raise DependencyFailedError("arXiv refused access (403); stop and check the usage policy")
        if status == 404:
            raise DependencyFailedError("arXiv has no such document (404)")
        if status >= 400 or status < 200 or status >= 300:
            raise DependencyFailedError(f"arXiv answered {status}")


def _expired(deadline: float) -> bool:
    return asyncio.get_running_loop().time() >= deadline


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(min(int(value), 86_400))
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, min((moment - datetime.now(UTC)).total_seconds(), 86_400.0))


def _transient(error: httpx.TransportError) -> Exception:
    """A network failure: retryable, except a certificate problem, which no retry fixes."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return DependencyFailedError("the certificate of the server could not be verified")
        cause = cause.__cause__ or cause.__context__
    return DependencyUnavailableError("arXiv could not be reached")
