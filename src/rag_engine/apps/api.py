"""The HTTP API process."""

import logging
import signal
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from rag_engine.apps import runtime, telemetry
from rag_engine.apps.config import Settings
from rag_engine.apps.logs import Redactor
from rag_engine.apps.middleware import PERMISSIONS, RequestGuard
from rag_engine.apps.problems import MEDIA_TYPE, problem_details
from rag_engine.apps.research import Research
from rag_engine.apps.research_api import router as research_router
from rag_engine.engine.core import errors

log = logging.getLogger("rag_engine.api")

# The interface loads nothing from another host and runs no inline script or style: the policy can be strict.
UI_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": PERMISSIONS,
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-cache",
}


class SecureStaticFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.update(UI_HEADERS)
        return response


def create_app(
    settings: Settings,
    dependencies: Sequence[runtime.Dependency],
    instruments: telemetry.Telemetry | None = None,
    research: Research | None = None,
) -> FastAPI:
    instruments = instruments or telemetry.Telemetry()
    redactor = Redactor(settings.secret_values())

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        for dependency in dependencies:
            await dependency.open()
        if research is not None:
            await research.open()  # not a readiness dependency: the API is useful without it
        log.info("started", extra={"version": runtime.VERSION, "commit": settings.build_commit})
        try:
            yield
        finally:
            if research is not None:
                await research.close()
            for dependency in reversed(dependencies):
                await dependency.close()
            await instruments.close()
            log.info("shutdown complete")

    # The interactive documentation is a development aid, not part of the service.
    development = settings.environment == "development"
    app = FastAPI(
        title="Agentic Research Engine",
        version=runtime.VERSION,
        lifespan=lifespan,
        docs_url="/docs" if development else None,
        redoc_url=None,
        openapi_url="/openapi.json" if development else None,
    )
    app.add_middleware(RequestGuard, settings=settings, telemetry=instruments)

    def problem(error: BaseException) -> JSONResponse:
        status, body = problem_details(error, redactor)
        headers = {"Retry-After": str(body["retry_after_seconds"])} if "retry_after_seconds" in body else None
        return JSONResponse(body, status_code=status, media_type=MEDIA_TYPE, headers=headers)

    @app.exception_handler(errors.EngineError)
    async def engine_error(_: Request, error: errors.EngineError) -> Response:
        return problem(error)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, error: RequestValidationError) -> Response:
        # Field names and messages only: the rejected input may be sensitive.
        fields = [
            errors.FieldError(".".join(map(str, item["loc"])), str(item["msg"])) for item in error.errors()
        ]
        return problem(errors.InvalidInputError(errors=fields))

    @app.exception_handler(HTTPException)
    async def routing_error(_: Request, error: HTTPException) -> Response:
        if error.status_code == 404:
            return problem(errors.NotFoundError())
        return JSONResponse(
            {"type": "about:blank", "title": str(error.detail), "status": error.status_code},
            status_code=error.status_code,
            headers=error.headers,
            media_type=MEDIA_TYPE,
        )

    app.mount("/ui", SecureStaticFiles(directory=Path(__file__).parent / "ui", html=True), name="ui")

    @app.get("/", include_in_schema=False)
    async def home() -> RedirectResponse:
        return RedirectResponse("/ui/", status_code=307)

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready() -> JSONResponse:
        checks: dict[str, str] = {}
        for dependency in dependencies:
            try:
                await instruments.check(dependency)
                checks[dependency.name] = "ok"
            except errors.DependencyUnavailableError:
                log.warning("dependency unavailable", extra={"dependency": dependency.name}, exc_info=True)
                checks[dependency.name] = "unavailable"
        healthy = all(state == "ok" for state in checks.values())
        return JSONResponse(
            {"status": "ok" if healthy else "unavailable", "checks": checks},
            status_code=200 if healthy else 503,
        )

    if research is not None:
        app.include_router(research_router(research))

    @app.get("/version")
    async def version() -> dict[str, str]:
        return {"version": runtime.VERSION, "commit": settings.build_commit}

    return app


def main(argv: Sequence[str] | None = None) -> None:
    settings = runtime.start(runtime.argument_parser("Run the HTTP API.").parse_args(argv))
    database = runtime.database_from(settings)
    # After a graceful shutdown uvicorn raises the signal again. Absorb it, so that a requested
    # stop exits with status 0 instead of looking like a crash.
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: None)
    instruments = telemetry.configure(settings.otlp_endpoint, "rag-api")
    uvicorn.run(
        create_app(settings, [database], instruments, Research(settings, database, instruments)),
        host=settings.bind_host,
        port=settings.port,
        log_config=None,  # keep the redacting JSON handler
        access_log=False,  # the request guard logs requests without query strings
        server_header=False,
        proxy_headers=False,
        ws="none",
        timeout_graceful_shutdown=int(settings.limits.shutdown_timeout_seconds),
    )


if __name__ == "__main__":
    main()
