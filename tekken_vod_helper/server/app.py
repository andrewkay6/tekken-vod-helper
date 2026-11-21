"""The application factory: one API prefix, the built frontend, no feature routes yet.

``create_app`` is the only way to obtain an application. There is deliberately no
module-level instance and no process-wide mutable state, so a test (or the launcher
in packet 05) can build an arbitrary number of isolated applications from injected
paths and know exactly which one answers.

Two deliberate modes share the code: with a ``static_dir`` the same process serves
the built frontend and the API, and without one it is API-only and every frontend
path says so. Either way ``/api`` is JSON in and JSON out: an unowned API path, a
wrong method, an invalid request or a crash inside a route never reaches the SPA
fallback, because a browser parsing an error page as HTML is how a broken local API
gets mistaken for a live one.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from .schemas import ErrorBody, Health

logger = logging.getLogger(__name__)

#: Everything the API owns. Also the boundary the SPA fallback refuses to serve.
API_PREFIX = "/api"

HEALTH_PATH = "/api/v1/health"

STATIC_INDEX_FILENAME = "index.html"
BUILD_ID_FILENAME = "build.json"
ASSETS_DIRECTORY = "assets"
ASSETS_URL_PATH = "/assets"

#: Shutdown hook signature, as exposed through ``app.state.add_cleanup``.
CleanupCallback = Callable[[], Any]

#: A frontend build id is the short identifier the bundler writes for itself.
_BUILD_ID_PATTERN = re.compile(r"\A[A-Za-z0-9._-]{1,64}\Z")

_NO_CACHE = {"Cache-Control": "no-cache"}

#: Packet 02 only owns these statuses; the packets that introduce feature routes
#: extend the table (or raise their own errors) instead of adding status codes here.
_ERROR_BY_STATUS: dict[int, tuple[str, str, bool]] = {
    404: ("not_found", "No route owns this path.", False),
    405: ("method_not_allowed", "This path does not accept that method.", False),
    422: ("invalid_request", "The request was not valid.", False),
    500: ("internal_error", "The server failed to handle the request.", False),
    503: ("frontend_not_built", "The frontend build is not available.", True),
}


class StartupError(Exception):
    """These settings cannot produce a serving application; says which path failed."""


@dataclass(frozen=True)
class ServerSettings:
    """The injected runtime paths and identity of one application instance."""

    data_dir: Path
    static_dir: Path | None = None
    instance_id: str | None = None


class _CleanupRegistry:
    """The shutdown callbacks of one application, run last-registered-first."""

    def __init__(self) -> None:
        self._callbacks: list[CleanupCallback] = []

    def add(self, callback: CleanupCallback) -> None:
        self._callbacks.append(callback)

    def run(self) -> None:
        # Cleared first: a shutdown that runs twice must not clean up twice.
        callbacks, self._callbacks = self._callbacks, []
        for callback in reversed(callbacks):
            try:
                callback()
            except Exception:
                logger.exception("shutdown cleanup failed; continuing with the rest")


def _is_api_path(path: str) -> bool:
    return path == API_PREFIX or path.startswith(f"{API_PREFIX}/")


def _error_response(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    retryable: bool = False,
) -> JSONResponse:
    body = ErrorBody(
        code=code,
        message=message,
        details=dict(details or {}),
        retryable=retryable,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _error_for_status(status_code: int, details: dict[str, Any] | None = None) -> JSONResponse:
    code, message, retryable = _ERROR_BY_STATUS.get(status_code) or _generic_error(status_code)
    return _error_response(status_code, code, message, details, retryable)


def _generic_error(status_code: int) -> tuple[str, str, bool]:
    if status_code >= 500:
        return _ERROR_BY_STATUS[500]
    return _ERROR_BY_STATUS[422]


def _brief_validation_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    """Field location and error type only: never the rejected value itself."""
    return [
        {
            "loc": [str(part) for part in error.get("loc", ())],
            "type": str(error.get("type", "invalid")),
        }
        for error in exc.errors()
    ]


async def _http_error_handler(request: Request, exc: StarletteHTTPException) -> Response:
    details = {"method": request.method} if exc.status_code == 405 else None
    return _error_for_status(exc.status_code, details)


async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> Response:
    return _error_for_status(422, {"errors": _brief_validation_errors(exc)})


class _UnhandledErrorMiddleware:
    """Turns an exception no handler owned into the JSON ``internal_error`` body.

    It sits outside Starlette's ``ExceptionMiddleware``, which is where handled
    errors are already answered, so this only ever sees genuine bugs. The traceback
    goes to the log, never to the client.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, guarded_send)
        except Exception:
            if started:
                # Half a response is already on the wire; only the server can end it.
                raise
            logger.exception("unhandled error while serving %s", scope.get("path", ""))
            await _error_for_status(500)(scope, receive, send)


class _AssetFiles(StaticFiles):
    """``<static_dir>/assets``, read-only.

    ``check_config`` is disabled on purpose: the startup contract validates
    ``index.html`` and the asset layout, but a build may legitimately contain no
    ``assets`` directory at all, and that has to stay a 404 rather than a crash.
    ``StaticFiles`` itself keeps the containment guarantees (normalised relative
    paths, rejected absolute paths, no escaping the served directory).
    """

    async def check_config(self) -> None:
        return None


def _validate_data_dir(path: Path) -> None:
    if not path.is_dir():
        raise StartupError(f"The application data directory is not a directory: {path}")
    if not os.access(path, os.W_OK | os.X_OK):
        raise StartupError(f"The application data directory is not writable: {path}")


def _validate_static_dir(path: Path) -> None:
    if not path.is_dir():
        raise StartupError(f"The frontend build directory is not a directory: {path}")
    index = path / STATIC_INDEX_FILENAME
    if not index.is_file():
        raise StartupError(f"The frontend build has no index file: {index}")


def _read_build_id(static_dir: Path) -> str | None:
    """The id from ``build.json``, or ``None`` when the build carries no manifest."""
    path = static_dir / BUILD_ID_FILENAME
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StartupError(f"The frontend build manifest cannot be read: {path}") from exc
    build_id = manifest.get("build_id") if isinstance(manifest, dict) else None
    if not isinstance(build_id, str) or not _BUILD_ID_PATTERN.match(build_id):
        raise StartupError(
            f"The frontend build manifest has no usable build_id: {path}"
        )
    return build_id


def _unmatched_handler(static_dir: Path | None) -> Callable[[Scope, Receive, Send], Any]:
    """The ASGI answer for every path no route matched.

    The frontend is served for the app itself, so a deep link such as
    ``/live/scoreboard`` has to refresh back to ``index.html`` (and must not be
    cached, or a rebuild would stay invisible after a reload) while ``/api`` stays
    JSON. Anything that is not HTTP is closed the way Starlette's own not-found
    handler closes it, so a stray WebSocket cannot hang a client.
    """
    index_path = None if static_dir is None else static_dir / STATIC_INDEX_FILENAME

    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await WebSocketClose()(scope, receive, send)
            return
        if scope["type"] != "http":
            raise StarletteHTTPException(status_code=404)

        if _is_api_path(scope.get("path", "")):
            response = _error_for_status(404)
        elif index_path is None:
            response = _error_for_status(503)
        elif scope.get("method") in ("GET", "HEAD"):
            response = FileResponse(index_path, headers=dict(_NO_CACHE))
        else:
            response = _error_for_status(404)
        await response(scope, receive, send)

    return handle


def create_app(settings: ServerSettings) -> FastAPI:
    """Build one isolated application from injected paths, or refuse to start."""
    data_dir = Path(settings.data_dir)
    _validate_data_dir(data_dir)

    static_dir: Path | None = None
    build_id: str | None = None
    if settings.static_dir is not None:
        static_dir = Path(settings.static_dir)
        _validate_static_dir(static_dir)
        build_id = _read_build_id(static_dir)

    instance_id = settings.instance_id or uuid.uuid4().hex
    cleanups = _CleanupRegistry()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        cleanups.run()

    # The docs URLs are switched off because they answer non-/api paths with their
    # own HTML, which the frontend routing contract forbids. OpenAPI generation is
    # pointless with no feature routes and would only add a schema endpoint.
    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.add_cleanup = cleanups.add

    @app.get(HEALTH_PATH)
    async def health() -> Health:
        return Health(instance_id=instance_id, build_id=build_id)

    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_middleware(_UnhandledErrorMiddleware)
    app.router.default = _unmatched_handler(static_dir)

    if static_dir is not None:
        app.mount(
            ASSETS_URL_PATH,
            _AssetFiles(directory=str(static_dir / ASSETS_DIRECTORY), check_dir=False),
        )

    return app


__all__ = ["ServerSettings", "StartupError", "create_app"]
