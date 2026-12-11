"""The application factory: one API prefix, the built frontend, the local access layer.

``create_app`` is the only way to obtain an application. There is deliberately no
module-level instance and no process-wide mutable state, so a test (or the launcher
in packet 05) can build an arbitrary number of isolated applications from injected
paths and know exactly which one answers. Packet 03 keeps that rule: the bootstrap
credential, the sessions, the CSRF tokens and the file grants all live on one
instance's ``app.state``.

Two deliberate modes share the code: with a ``static_dir`` the same process serves
the built frontend and the API, and without one it is API-only and every frontend
path says so. Either way ``/api`` is JSON in and JSON out: an unowned API path, a
wrong method, an invalid request or a crash inside a route never reaches the SPA
fallback, because a browser parsing an error page as HTML is how a broken local API
gets mistaken for a live one. Readiness, the frontend and its assets stay public;
everything that owns a capability is behind the checks in :mod:`.security`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import InitVar, dataclass
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from ..models import ObsSettings
from ..obs_client import ObsClient
from ..overlay_server import OverlayServer
from ..runtime.jobs import JobContext, JobService, JobStore
from ..runtime.playback import MediaProbe, PlaybackCache
from ..services.brackets import BracketService
from ..services.credentials import CredentialProvider, CredentialStore
from ..services.detection import DetectionService
from ..services.files import FileGrantError, FileGrants
from ..services.live import LiveService
from ..services.projects import ProjectRepository
from ..services.youtube_auth import YouTubeAuthorizer
from ..startgg_client import fetch_bracket_sets, fetch_owned_tournaments
from .detection_routes import add_detection_routes
from .export_routes import ExportMedia, ExportService, add_export_routes
from .integration_routes import add_integration_routes
from .job_routes import add_job_routes
from .live_routes import add_live_routes
from .media_routes import add_media_routes
from .native_grant_routes import add_native_grant_routes
from .playback_routes import (
    CACHE_DIRECTORY_NAME,
    DEFAULT_CACHE_BYTES,
    PlaybackService,
    add_playback_routes,
)
from .project_routes import PROJECT_RECOVERY_FILENAME, ProjectWorkspace, add_project_routes
from .schemas import ErrorBody, Grant, GrantRequest, Health, Root, Session
from .security import (
    BOOTSTRAP_INVALID_MESSAGE,
    SESSION_COOKIE_NAME,
    AccessDenied,
    BrowserSession,
    SessionStore,
    redact,
    require_loopback_host,
    require_session,
)
from .upload_routes import (
    UploadService,
    YouTubeReadClient,
    YouTubeWriteClient,
    add_upload_routes,
)

logger = logging.getLogger(__name__)

#: Everything the API owns. Also the boundary the SPA fallback refuses to serve.
API_PREFIX = "/api"

HEALTH_PATH = "/api/v1/health"

#: The access surface packet 03 adds. Everything here except bootstrap sits behind
#: the host/origin/session/CSRF order in :mod:`.security`.
BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
FILE_ROOTS_PATH = "/api/v1/files/roots"
FILE_GRANTS_PATH = "/api/v1/files/grants"
FILE_GRANT_PATH = "/api/v1/files/grants/{grant_id}"

#: The job surface packet 10 adds: reads of the lane, its log, and one cancellation.
#: There is no submission route until a feature packet knows what a job is for.
JOB_WORKER_TIMEOUT_SECONDS = 5.0

STATIC_INDEX_FILENAME = "index.html"
BUILD_ID_FILENAME = "build.json"
ASSETS_DIRECTORY = "assets"
ASSETS_URL_PATH = "/assets"

#: Shutdown hook signature, as exposed through ``app.state.add_cleanup``.
CleanupCallback = Callable[[], Any]

#: The port the overlay listener has always answered on, and the URL every existing OBS
#: browser source was pointed at. Kept as a named constant rather than trusting
#: ``LiveService``'s own default, because "the same port the desktop app used" is a
#: promise to the operator's saved scene and this is the line that makes it.
OVERLAY_PORT = 1337

#: The package directory the overlay's own read-only listener serves: the scoreboard's
#: HTML, CSS and JS, plus the published ``state.json``. Resolved from this file's own
#: location, the same rule :mod:`tekken_vod_helper.resources` applies to every packaged
#: directory, so an installed wheel and a checkout agree.
OVERLAY_STATIC_DIRECTORY = "overlay_static"
OVERLAY_STATIC_DIR = Path(__file__).resolve().parent.parent / OVERLAY_STATIC_DIRECTORY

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
    """The injected runtime paths and identity of one application instance.

    ``credential_provider`` is an ``InitVar`` pseudo-field rather than a sixth field, and
    so are the wiring seams below it: each is accepted by the constructor and readable
    on the instance like any other setting, but ``dataclasses.fields()`` keeps naming
    exactly the five fields packets 02 and 03 froze, which is what
    :mod:`tekken_vod_helper.server.integration_routes` and the two route inventories depend
    on. They are wiring, not identity: two settings that differ only in a factory describe
    the same application. Every seam but one is a factory or a switch whose ``None`` means
    the real one and whose value is never a credential; the exception is
    ``shell_grant_key``, the desktop shell's per-launch native-grant key, which is a
    credential in the same way the bootstrap token is — it decides whether the
    native-grant route exists at all, it lives on this instance and in the route's own
    closure, and like the bootstrap token it never reaches a response, a log line or the
    renderer. A blank key is no key: the route stays absent rather than answering to a
    blank.
    """

    data_dir: Path
    static_dir: Path | None = None
    instance_id: str | None = None
    allowed_roots: tuple[Path, ...] = ()
    bootstrap_token: str | None = None
    credential_provider: InitVar[CredentialProvider | None] = None
    overlay_server_factory: InitVar[Callable[..., OverlayServer] | None] = None
    obs_client_factory: InitVar[Callable[[ObsSettings], ObsClient] | None] = None
    startgg_tournaments_fetcher: InitVar[Callable[[str], list[Any]] | None] = None
    startgg_sets_fetcher: InitVar[Callable[[str, str], list[Any]] | None] = None
    export_media: InitVar[ExportMedia | None] = None
    export_executor: InitVar[Callable[[JobContext], None] | None] = None
    youtube_client_factory: InitVar[Callable[[CredentialStore], YouTubeReadClient] | None] = (
        None
    )
    youtube_uploader_factory: InitVar[
        Callable[[CredentialStore], YouTubeWriteClient] | None
    ] = None
    playback_probe: InitVar[Callable[[Path], MediaProbe] | None] = None
    playback_runner: InitVar[Any | None] = None
    playback_cache_bytes: InitVar[int | None] = None
    shell_grant_key: InitVar[str | None] = None

    def __post_init__(
        self,
        credential_provider: CredentialProvider | None,
        overlay_server_factory: Callable[..., OverlayServer] | None,
        obs_client_factory: Callable[[ObsSettings], ObsClient] | None,
        startgg_tournaments_fetcher: Callable[[str], list[Any]] | None,
        startgg_sets_fetcher: Callable[[str, str], list[Any]] | None,
        export_media: ExportMedia | None,
        export_executor: Callable[[JobContext], None] | None,
        youtube_client_factory: Callable[[CredentialStore], YouTubeReadClient] | None,
        youtube_uploader_factory: Callable[[CredentialStore], YouTubeWriteClient] | None,
        playback_probe: Callable[[Path], MediaProbe] | None,
        playback_runner: Any | None,
        playback_cache_bytes: int | None,
        shell_grant_key: str | None,
    ) -> None:
        # Frozen, so the assignment has to bypass ``__setattr__``; this is the documented
        # way an InitVar keeps a value the application reads back off the settings.
        object.__setattr__(self, "credential_provider", credential_provider)
        object.__setattr__(self, "overlay_server_factory", overlay_server_factory)
        object.__setattr__(self, "obs_client_factory", obs_client_factory)
        object.__setattr__(
            self, "startgg_tournaments_fetcher", startgg_tournaments_fetcher
        )
        object.__setattr__(self, "startgg_sets_fetcher", startgg_sets_fetcher)
        object.__setattr__(self, "export_media", export_media)
        object.__setattr__(self, "export_executor", export_executor)
        object.__setattr__(self, "youtube_client_factory", youtube_client_factory)
        object.__setattr__(self, "youtube_uploader_factory", youtube_uploader_factory)
        object.__setattr__(self, "playback_probe", playback_probe)
        object.__setattr__(self, "playback_runner", playback_runner)
        object.__setattr__(self, "playback_cache_bytes", playback_cache_bytes)
        object.__setattr__(self, "shell_grant_key", shell_grant_key)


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
        details=redact(dict(details or {})),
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


def _validate_allowed_root(path: Path) -> None:
    """An allowed root is a promise about a directory, so it has to name one."""
    if not path.is_dir():
        raise StartupError(f"An allowed file root is not an existing directory: {path}")


def _validate_bootstrap_token(token: str | None) -> None:
    """Refuse a configured credential that is blank instead of quietly replacing it.

    The contract freezes ``None`` as the only value that means "generate one", so an
    empty string cannot be silently rewritten: whoever started the process would be
    handed a token that no request can use. It is not a usable secret either, so it
    fails the same way a bad root does - before anything is listening.
    """
    if token is not None and not token.strip():
        raise StartupError(
            "The bootstrap token is configured but blank; omit it to have one generated"
        )


async def _denied_error_handler(request: Request, exc: Exception) -> Response:
    """Answers an :class:`AccessDenied` or a :class:`FileGrantError` as an ErrorBody.

    Both carry their own status and stable code, so the packet's error codes are
    raised explicitly where they happen instead of widening the status table: 401 and
    403 cannot share one row of it. ``details`` goes through :func:`redact` on the way
    out in ``_error_response``.
    """
    return _error_response(exc.status_code, exc.code, exc.message, exc.details)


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


async def _bootstrap_session(request: Request, token: str | None = None) -> Response:
    """Spend the one-use credential on this application's only session.

    The answer is a 303 to ``/`` rather than a body: the credential arrived in a query
    string, and a redirect is what keeps it out of the address bar, the history and any
    later Referer. It is also the only answer that carries the cookie and no data, so
    the token never appears in a response the frontend has to parse.
    """
    store: SessionStore = request.app.state.session_store
    started = store.bootstrap(token)
    if started is None:
        raise AccessDenied(403, "bootstrap_invalid", BOOTSTRAP_INVALID_MESSAGE)
    cookie_value, _session = started
    response = Response(status_code=303, headers={"Location": "/"})
    response.set_cookie(
        SESSION_COOKIE_NAME, cookie_value, httponly=True, samesite="strict", path="/"
    )
    return response


async def _read_session(session: BrowserSession = Depends(require_session)) -> Session:
    return Session(csrf_token=session.csrf_token)


async def _list_file_roots(request: Request) -> list[Root]:
    grants: FileGrants = request.app.state.file_grants
    return [Root(root_id=root.root_id, label=root.label) for root in grants.roots()]


async def _create_file_grant(request: Request) -> Grant:
    grants: FileGrants = request.app.state.file_grants
    body = await _grant_request(request)
    return _grant_model(grants.register(body.root_id, body.path))


def _body_field_error(error: dict[str, Any]) -> dict[str, Any]:
    """One pydantic error, re-based onto ``body`` the way a declared model would be."""
    return {**error, "loc": ("body", *error.get("loc", ()))}


async def _grant_request(request: Request) -> GrantRequest:
    """Reads and validates the body only after the four checks have run.

    FastAPI parses a declared body argument inside its request handler, which is
    *before* it solves route dependencies. Declaring ``GrantRequest`` here would
    therefore let an unauthenticated caller trade a malformed document for a 422
    instead of the ``unauthenticated`` 401 the frozen order requires, and would make
    this server parse attacker input it was never supposed to reach. The answers stay
    packet 02's: ``invalid_request`` 422 naming the field location and error type, and
    never echoing the rejected value.
    """
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        decode_error = {
            "type": "json_invalid",
            "loc": ("body", getattr(exc, "pos", 0)),
            "msg": "JSON decode error",
            "input": {},
            "ctx": {"error": str(exc)},
        }
        raise RequestValidationError([decode_error]) from exc
    try:
        return GrantRequest.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(
            [_body_field_error(error) for error in exc.errors()]
        ) from exc


async def _read_file_grant(grant_id: str, request: Request) -> Grant:
    grants: FileGrants = request.app.state.file_grants
    return _grant_model(grants.grant(grant_id))


def _grant_model(grant: Any) -> Grant:
    """The service's grant as the one shape the API is allowed to answer with."""
    return Grant(
        grant_id=grant.grant_id, name=grant.name, kind=grant.kind, size=grant.size
    )


def _add_access_routes(app: FastAPI) -> None:
    """Attach packet 03's routes, each with the checks that guard it.

    Protection is a route dependency, never a middleware over every request:
    ``/api/v1/health``, ``/assets`` and the SPA fallback have to stay public exactly as
    packet 02 left them, and an unowned ``/api`` path has to keep answering the
    ``not_found`` 404 rather than an authentication question it cannot answer. Bootstrap
    takes check 1 only; every capability takes the whole order.
    """
    app.add_api_route(
        BOOTSTRAP_PATH,
        _bootstrap_session,
        methods=["GET"],
        dependencies=(Depends(require_loopback_host),),
    )
    access = (Depends(require_session),)
    app.add_api_route(SESSION_PATH, _read_session, methods=["GET"], dependencies=access)
    app.add_api_route(FILE_ROOTS_PATH, _list_file_roots, methods=["GET"], dependencies=access)
    app.add_api_route(
        FILE_GRANTS_PATH,
        _create_file_grant,
        methods=["POST"],
        status_code=201,
        dependencies=access,
    )
    app.add_api_route(FILE_GRANT_PATH, _read_file_grant, methods=["GET"], dependencies=access)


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

    for root in settings.allowed_roots:
        _validate_allowed_root(Path(root))
    _validate_bootstrap_token(settings.bootstrap_token)

    instance_id = settings.instance_id or uuid.uuid4().hex
    cleanups = _CleanupRegistry()
    store = SessionStore(settings.bootstrap_token)

    # The job lane opens its database here, with the application that owns it. A data
    # directory that cannot hold the file is a startup failure like any other unusable
    # path: better to refuse the socket than to serve an API that forgets its jobs.
    try:
        job_store = JobStore(data_dir)
    except OSError as exc:
        raise StartupError(
            f"The job database cannot be opened under {data_dir}: {exc}"
        ) from exc
    jobs = JobService(job_store)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # The lane belongs to the running application, not to the object: a TestClient
        # used without a context manager starts no worker and runs no job, which is
        # what lets an in-process caller drive ``run_next`` by hand in a test.
        jobs.start_worker()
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
    # Per-application, never module-level: the launcher in packet 05 reads the
    # credential off the instance it just built, and no HTTP response ever does.
    app.state.session_store = store
    app.state.bootstrap_token = store.bootstrap_token
    app.state.file_grants = FileGrants(settings.allowed_roots)
    # One active project per application, holding the working state, its revision and
    # its runtime match ids; the unsaved-work copy lives in this application's own data
    # directory so a second instance can never offer a second project's recovery.
    app.state.project_workspace = ProjectWorkspace(
        ProjectRepository(data_dir / PROJECT_RECOVERY_FILENAME)
    )
    # The lane, and the store behind it, so a feature packet can reach the service it
    # was given rather than one it imported. Registered cleanups run last-registered
    # first, so the order here is the shutdown order the contract asks for: stop the
    # worker with a bounded wait, then close the file it was writing.
    app.state.jobs = jobs
    app.state.job_store = job_store
    app.state.add_cleanup(job_store.close)
    app.state.add_cleanup(lambda: jobs.stop_worker(JOB_WORKER_TIMEOUT_SECONDS))

    # Packet 22a: the detection lane. Built over the same data directory, the same grant
    # policy and the same lane as everything else above, and with the detector this service
    # runs by default - an owned worker process, so a cancelled detection really stops.
    # Its executor is registered here rather than inside the route module, because a route
    # must not be the only way a job can ever run.
    detection = DetectionService(jobs, app.state.file_grants, data_dir)
    detection.register()
    app.state.detection = detection

    # Packet 15a: the export lane, over the same data directory, the same grant policy and
    # the same job lane, so an export's progress, log, cancellation and restart recovery all
    # answer on packet 10's routes rather than on a second set. Its media seam arrives on the
    # settings because a cut is FFmpeg: an application built with no injection behaves exactly
    # as the desktop app did, and one built by a test never spawns it. The executor is
    # registered here for the reason packet 22a states -- a route must not be the only way a
    # job can ever run.
    export = ExportService(
        jobs,
        app.state.file_grants,
        data_dir,
        media=settings.export_media,
        executor=settings.export_executor,
    )
    export.register()
    app.state.export = export

    # Packet 12b: the playback preparation lane, over the same data directory, the same
    # grant policy and the same job lane as everything else above. The artifact cache lives
    # under the data directory and keeps within its budget; the probe and the media tool are
    # seams because a preparation is FFmpeg over the operator's own recording: an application
    # built with no injection prepares playback exactly as the desktop app always could, and
    # one built by a test never spawns it. The executor is registered here for the reason
    # packets 22a and 15a state -- a route must not be the only way a job can ever run.
    playback_cache = PlaybackCache(
        data_dir / CACHE_DIRECTORY_NAME,
        max_bytes=(
            DEFAULT_CACHE_BYTES
            if settings.playback_cache_bytes is None
            else int(settings.playback_cache_bytes)
        ),
    )
    # Debris an earlier process's crash or refusal left behind is swept before the first
    # request, so it cannot eat into this process's budget from the start.
    playback_cache.purge_incomplete()
    playback = PlaybackService(
        jobs,
        app.state.file_grants,
        playback_cache,
        probe=settings.playback_probe,
        runner=settings.playback_runner,
    )
    playback.register()
    app.state.playback = playback
    app.state.add_cleanup(playback_cache.purge_incomplete)

    # Packet 20: the credentials. One store over the injected provider - ``None`` being
    # the legacy one, which is the Windows Credential Manager on Windows and the mode-600
    # JSON file elsewhere, so a token saved by the desktop app is read here and vice
    # versa - and the local YouTube authorization that writes through it. Both live on
    # this instance, so an application started with an injected provider in a test never
    # opens the operator's real credential file.
    credentials = CredentialStore(settings.credential_provider)
    app.state.credentials = credentials
    app.state.youtube_auth = YouTubeAuthorizer(credentials)

    # Packet 21a: the upload review lane and its YouTube submission job, over the same data
    # directory, the same grant policy, the same credential store and the same job lane as
    # everything else. The two provider seams arrive on the settings because a channel read and
    # a metadata write are both network calls against a public account: an application built
    # with no injection talks to YouTube exactly as the desktop app always did, and one built by
    # a test never reaches it at all. The executor is registered inside the service
    # constructor's call to ``register`` here for the reason packets 22a and 15a state -- a route
    # must not be the only way a job can ever run.
    uploads = UploadService(
        jobs,
        app.state.file_grants,
        data_dir,
        credentials,
        read_client_factory=settings.youtube_client_factory,
        write_client_factory=settings.youtube_uploader_factory,
    )
    app.state.upload = uploads

    # Packet 18a: the live half. One overlay listener and one bracket view per application,
    # both built over the injected seams so a test of those routes binds no socket on 1337
    # and reaches no provider. Constructing the service binds nothing -- the listener starts
    # only when the Overlay Control mode asks for it, because a server that never went on air
    # has no business holding the port every OBS browser source on the machine names. It is
    # released by shutdown whether or not it was ever taken, which is what stops a crashed
    # run from freezing the next one out of its own overlay.
    live = LiveService(
        OVERLAY_STATIC_DIR,
        port=OVERLAY_PORT,
        overlay_server_factory=settings.overlay_server_factory or OverlayServer,
        obs_client_factory=settings.obs_client_factory or ObsClient,
    )
    app.state.live = live
    app.state.add_cleanup(live.stop_overlay)

    # The token is read through the store at the moment a provider call needs it: that is
    # what lets a token the desktop app saved be seen by this process without a restart, and
    # it is why no token ever lives on the service, a response or a log line. A store that
    # cannot answer is not a blank token either -- the store's own error is what the route
    # answers, and pretending otherwise would say "enter a token" about a working one.
    def startgg_token() -> str:
        return credentials.read_startgg_token() or ""

    app.state.brackets = BracketService(
        startgg_token,
        tournaments_fetcher=(
            settings.startgg_tournaments_fetcher or fetch_owned_tournaments
        ),
        sets_fetcher=settings.startgg_sets_fetcher or fetch_bracket_sets,
    )

    @app.get(HEALTH_PATH)
    async def health() -> Health:
        return Health(instance_id=instance_id, build_id=build_id)

    _add_access_routes(app)
    add_job_routes(app)
    add_media_routes(app)
    add_project_routes(app)
    add_detection_routes(app)
    add_export_routes(app)
    add_playback_routes(app)
    add_integration_routes(app)
    add_live_routes(app)
    add_upload_routes(app)

    # The native grant route exists only when a shell key is configured: the desktop shell
    # generates a fresh key on every launch and hands it over only through the spawn
    # environment, and the launcher pops it into this seam before anything is built (see
    # desktop/README.md). With no key — ``tvh`` in a browser, a headless ``serve`` — the
    # path stays unowned and answers the frozen ``not_found`` 404 like any other.
    if settings.shell_grant_key:
        add_native_grant_routes(app, settings.shell_grant_key)

    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(AccessDenied, _denied_error_handler)
    app.add_exception_handler(FileGrantError, _denied_error_handler)
    app.add_middleware(_UnhandledErrorMiddleware)
    app.router.default = _unmatched_handler(static_dir)

    if static_dir is not None:
        app.mount(
            ASSETS_URL_PATH,
            _AssetFiles(directory=str(static_dir / ASSETS_DIRECTORY), check_dir=False),
        )

    return app


__all__ = ["ServerSettings", "StartupError", "create_app"]
