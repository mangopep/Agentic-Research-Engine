"""The HTTP contract, against the real application with a stand-in dependency."""

import asyncio
import string
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from rag_engine.apps import worker
from rag_engine.apps.api import create_app
from rag_engine.apps.config import Settings
from rag_engine.engine.core.errors import DependencyUnavailableError
from rag_engine.engine.core.limits import Limits

TOKEN = "".join(string.ascii_letters[(i * 11) % 52] for i in range(40))  # varied, but not a secret
AUTH = {"authorization": f"Bearer {TOKEN}"}


class FakeDependency:
    name = "database"

    def __init__(self) -> None:
        self.up = True
        self.events: list[str] = []

    async def open(self) -> None:
        self.events.append("open")

    async def check(self) -> None:
        if not self.up:
            raise DependencyUnavailableError("database is unavailable")

    async def close(self) -> None:
        self.events.append("close")


def make_app(dependency: FakeDependency | None = None, **limits: Any) -> FastAPI:
    settings = Settings(api_token=SecretStr(TOKEN), limits=Limits(**limits))
    return create_app(settings, [dependency or FakeDependency()])


def call(app: FastAPI, scenario: Callable[[httpx.AsyncClient], Awaitable[Any]]) -> Any:
    async def run() -> Any:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await scenario(client)

    return asyncio.run(run())


def get(app: FastAPI, path: str, **headers: str) -> httpx.Response:
    response: httpx.Response = call(app, lambda client: client.get(path, headers=headers))
    return response


def test_liveness_ignores_dependencies_and_readiness_reports_them() -> None:
    dependency = FakeDependency()
    app = make_app(dependency)
    assert get(app, "/health/ready").json() == {"status": "ok", "checks": {"database": "ok"}}
    dependency.up = False
    assert get(app, "/health/live").status_code == 200
    response = get(app, "/health/ready")
    assert (response.status_code, response.json()["checks"]) == (503, {"database": "unavailable"})
    dependency.up = True
    assert get(app, "/health/ready").status_code == 200


def test_everything_but_health_needs_the_token() -> None:
    app = make_app()
    for headers in ({}, {"authorization": "Bearer wrong"}, {"authorization": TOKEN}):
        for path in ("/version", "/unknown"):
            response = get(app, path, **headers)
            assert (response.status_code, response.headers["www-authenticate"]) == (401, "Bearer")
            assert TOKEN not in response.text
    assert get(app, "/version", **AUTH).json().keys() == {"version", "commit"}


def test_errors_are_problem_details_with_request_identifiers() -> None:
    response = get(make_app(), "/unknown", **AUTH, **{"x-request-id": "abc", "x-correlation-id": "chain"})
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["request_id"] == response.headers["x-request-id"] == "abc"
    assert response.headers["x-correlation-id"] == "chain"
    assert get(make_app(), "/health/live", **{"x-request-id": "bad id!"}).headers["x-request-id"] != "bad id!"


def test_wrong_method_is_rejected() -> None:
    response = call(make_app(), lambda client: client.post("/version", headers=AUTH))
    assert response.status_code == 405


def test_interactive_documentation_is_off_outside_development() -> None:
    assert get(make_app(), "/openapi.json", **AUTH).status_code == 404


def test_declared_and_streamed_bodies_are_limited() -> None:
    app = make_app(max_request_bytes=10)

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(4):
            yield b"abcd"

    def send(content: bytes | AsyncIterator[bytes]) -> int:
        async def scenario(client: httpx.AsyncClient) -> int:
            return (await client.request("GET", "/version", content=content, headers=AUTH)).status_code

        status: int = call(app, scenario)
        return status

    assert [send(b"x" * 11), send(chunks()), send(b"x" * 10)] == [413, 413, 200]


def test_excess_and_slow_requests_are_rejected_but_health_still_answers() -> None:
    app = make_app(
        max_concurrent_requests=1,
        max_concurrent_model_calls=1,
        request_timeout_seconds=0.3,
        connect_timeout_seconds=0.2,
    )

    async def scenario(client: httpx.AsyncClient) -> list[httpx.Response]:
        started = asyncio.Event()

        @app.get("/slow")
        async def slow() -> None:
            started.set()
            await asyncio.sleep(5)

        first = asyncio.create_task(client.get("/slow", headers=AUTH))
        await started.wait()
        busy = await client.get("/version", headers=AUTH)
        health = await client.get("/health/live")
        late = await first
        after = await client.get("/version", headers=AUTH)
        return [busy, health, late, after]

    busy, health, late, after = call(app, scenario)
    assert (busy.status_code, busy.headers["retry-after"]) == (429, "1")
    assert (health.status_code, late.status_code, after.status_code) == (200, 504, 200)


def test_unexpected_failures_reveal_nothing() -> None:
    app = make_app()

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail")

    response = get(app, "/boom", **AUTH)
    assert response.status_code == 500
    assert "internal detail" not in response.text


def test_worker_beats_only_while_dependencies_answer(tmp_path: Path) -> None:
    dependency, heartbeat = FakeDependency(), tmp_path / "beat"

    async def scenario() -> list[bool]:
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run([dependency], stop, heartbeat, interval=0.01))
        seen = []
        for up in (True, False, True):
            dependency.up = up
            await asyncio.sleep(0.05)
            seen.append(worker.is_healthy(heartbeat, 1))
        stop.set()
        await task
        return seen

    assert asyncio.run(scenario()) == [True, False, True]
    assert not heartbeat.exists()
    assert dependency.events == ["open", "close"]
