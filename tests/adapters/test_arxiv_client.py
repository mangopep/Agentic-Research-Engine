"""The HTTP client: pacing, retries, Retry-After, redirects and failure classes."""

import asyncio
import random
import time
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import pytest
from arxiv_support import FakeArxiv, Paper, error_feed, make_client

from rag_engine.adapters.arxiv.client import ArxivClient, ClientConfig, RateLimiter, _retry_after
from rag_engine.adapters.arxiv.net import ForbiddenDestinationError, UrlPolicy
from rag_engine.engine.core.errors import (
    DeadlineExceededError,
    DependencyFailedError,
    DependencyUnavailableError,
    PayloadTooLargeError,
    RateLimitedError,
)

URL = "https://export.arxiv.org/api/query"


class Observed:
    def __init__(self) -> None:
        self.events: list[tuple[str, ...]] = []

    def request(self, kind: str, status_class: str, seconds: float) -> None:
        self.events.append(("request", kind, status_class))

    def retry(self, kind: str, reason: str) -> None:
        self.events.append(("retry", kind, reason))

    def rate_limited(self, kind: str) -> None:
        self.events.append(("rate_limited", kind))

    def discovery(self, outcome: str, seconds: float, yielded: int, duplicates: int, rejected: int) -> None:
        self.events.append(("discovery", outcome))

    def download(self, outcome: str, seconds: float, size: int) -> None:
        self.events.append(("download", outcome))


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def client_for(handler: Callable[[httpx.Request], Any], **config: Any) -> ArxivClient:
    settings = {
        "min_interval_seconds": 0.0,
        "backoff_base_seconds": 0.001,
        "backoff_cap_seconds": 0.005,
        "attempts": 3,
    }
    return ArxivClient(
        ClientConfig(**(settings | config)),
        transport=httpx.MockTransport(handler),
        limiter=RateLimiter(0),
        observer=config.pop("observer", None),
        rng=random.Random(1),  # noqa: S311
    )


def test_a_good_response_is_returned_and_observed() -> None:
    observer = Observed()
    client = ArxivClient(
        ClientConfig(min_interval_seconds=0),
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"ok")),
        limiter=RateLimiter(0), observer=observer,
    )  # fmt: skip
    assert run(client.get_bytes(URL)) == b"ok"
    assert observer.events == [("request", "api", "2xx")]


def test_transient_statuses_are_retried_within_the_budget_then_raised() -> None:
    answers = iter([503, 502, 200])
    client = client_for(lambda r: httpx.Response(next(answers), content=b"done"))
    assert run(client.get_bytes(URL)) == b"done"
    calls: list[int] = []

    def failing(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500)

    with pytest.raises(DependencyUnavailableError):
        run(client_for(failing).get_bytes(URL))
    assert len(calls) == 3  # the attempt budget, not an endless loop


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 418])
def test_permanent_statuses_are_not_retried(status: int) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status)

    with pytest.raises(DependencyFailedError):
        run(client_for(handler).get_bytes(URL))
    assert len(calls) == 1


def test_429_honours_retry_after_and_never_retries_earlier() -> None:
    times: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        times.append(time.monotonic())
        return (
            httpx.Response(429, headers={"retry-after": "1"})
            if len(times) == 1
            else httpx.Response(200, content=b"ok")
        )

    assert run(client_for(handler, deadline_seconds=10).get_bytes(URL)) == b"ok"
    assert times[1] - times[0] >= 0.99


def test_a_retry_after_beyond_the_deadline_is_reported_not_waited_for() -> None:
    client = client_for(lambda r: httpx.Response(429, headers={"retry-after": "3600"}), deadline_seconds=5)
    with pytest.raises(RateLimitedError) as error:
        run(client.get_bytes(URL))
    assert error.value.retry_after_seconds == 3600
    assert error.value.retryable


def test_503_with_retry_after_counts_as_rate_limiting() -> None:
    observer = Observed()
    client = ArxivClient(
        ClientConfig(min_interval_seconds=0, attempts=1),
        transport=httpx.MockTransport(lambda r: httpx.Response(503, headers={"retry-after": "7"})),
        limiter=RateLimiter(0), observer=observer,
    )  # fmt: skip
    with pytest.raises(RateLimitedError):
        run(client.get_bytes(URL))
    assert ("rate_limited", "api") in observer.events


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("5", 5.0),
        (" 12 ", 12.0),
        ("-3", None),
        ("abc", None),
        (None, None),
        ("999999999", 86_400.0),
        ("", None),
    ],
)
def test_retry_after_is_parsed_defensively(value: str | None, expected: float | None) -> None:
    assert _retry_after(value) == expected


def test_retry_after_accepts_an_http_date_in_the_past() -> None:
    assert _retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


def test_network_failures_are_transient_and_certificate_failures_are_not() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with pytest.raises(DependencyUnavailableError):
        run(client_for(refuse).get_bytes(URL))

    import ssl

    def bad_certificate(request: httpx.Request) -> httpx.Response:
        error = httpx.ConnectError("tls")
        error.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
        raise error

    calls: list[int] = []

    def counted(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return bad_certificate(request)

    with pytest.raises(DependencyFailedError):
        run(client_for(counted).get_bytes(URL))
    assert len(calls) == 1


def test_a_slow_server_hits_the_deadline() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    with pytest.raises((DeadlineExceededError, DependencyUnavailableError)):
        run(client_for(slow, deadline_seconds=0.3, attempts=2).get_bytes(URL))


def test_redirects_are_followed_only_where_the_policy_allows() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/final"})
        return httpx.Response(200, content=b"arrived")

    assert run(client_for(handler).get_bytes("https://arxiv.org/start")) == b"arrived"


@pytest.mark.parametrize(
    "location",
    [
        "http://arxiv.org/final",  # downgrade
        "https://evil.example/final",
        "https://169.254.169.254/latest/meta-data/",
        "https://arxiv.org@evil.example/",
        "file:///etc/passwd",
    ],
)
def test_a_redirect_to_anywhere_else_is_refused(location: str) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": location})

    with pytest.raises(ForbiddenDestinationError):
        run(client_for(handler).get_bytes("https://arxiv.org/start"))
    assert calls == ["https://arxiv.org/start"]  # the second request was never made


def test_a_redirect_loop_ends() -> None:
    client = client_for(lambda r: httpx.Response(302, headers={"location": "/again"}))
    with pytest.raises(DependencyFailedError, match="redirects"):
        run(client.get_bytes("https://arxiv.org/again"))


def test_an_oversized_api_response_is_cut_off() -> None:
    client = client_for(lambda r: httpx.Response(200, content=b"x" * 5000), max_api_bytes=1000)
    with pytest.raises(PayloadTooLargeError):
        run(client.get_bytes(URL))


def test_requests_are_spaced_and_one_at_a_time() -> None:
    clock = [0.0]
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    limiter = RateLimiter(3.0, clock=lambda: clock[0], sleep=sleep)
    running = 0
    peak = 0

    async def use() -> None:
        nonlocal running, peak
        await limiter.acquire()
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        limiter.release()

    async def many() -> None:
        await asyncio.gather(*(use() for _ in range(4)))

    run(many())
    assert peak == 1
    assert sleeps == [3.0, 3.0, 3.0]  # four starts, each three seconds after the one before


def test_a_cancelled_waiter_does_not_block_the_line() -> None:
    async def scenario() -> None:
        limiter = RateLimiter(0.05)
        await limiter.acquire()
        limiter.release()
        waiting = asyncio.create_task(limiter.acquire())
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        async with asyncio.timeout(1):
            await limiter.acquire()  # not stuck behind the cancelled one
        limiter.release()

    run(scenario())


def test_deferring_pushes_the_next_start_out() -> None:
    clock = [0.0]
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        clock[0] += seconds

    async def scenario() -> None:
        limiter = RateLimiter(3.0, clock=lambda: clock[0], sleep=sleep)
        await limiter.acquire()
        limiter.release()
        limiter.defer(30)
        await limiter.acquire()

    run(scenario())
    assert waited == [30.0]


def test_an_error_feed_is_a_permanent_failure_through_the_whole_stack() -> None:
    from rag_engine.adapters.arxiv.atom import parse_page

    fake = FakeArxiv(
        [Paper("2412.00001")], intercept=lambda n, r: httpx.Response(200, content=error_feed("bad"))
    )
    with pytest.raises(DependencyFailedError):
        parse_page(run(make_client(fake).get_bytes(URL)))


def test_urls_outside_the_policy_are_never_requested() -> None:
    fake = FakeArxiv()
    client = ArxivClient(
        ClientConfig(min_interval_seconds=0),
        policy=UrlPolicy(),
        transport=httpx.MockTransport(fake.handler),
        limiter=RateLimiter(0),
    )
    with pytest.raises(ForbiddenDestinationError):
        run(client.get_bytes("https://127.0.0.1/api/query"))
    assert fake.calls == []
