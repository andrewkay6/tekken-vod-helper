"""The integration API: what is configured, and the two ways to authorize YouTube.

Seven routes and one question behind all of them - "can this application talk to
start.gg and YouTube yet?" ``GET /api/v1/integrations/credentials`` answers that with
three booleans and the kind of provider in use, and the rest of the family is how an
operator changes them. Nothing here can read a stored value back: a screen that paints
a tick does not need the token, and a response that carried one would be a credential
in every browser cache, access log and screenshot between here and the operator.

YouTube authorization is the interesting part, and it deliberately has two doors.

* The browser callback (``GET .../callback``) is where Google sends the browser when
  the browser can reach this server. It answers a plain HTML page, because a page is
  what a browser that has just finished signing in should show, and it says only
  whether the connection worked - no value, no script, no redirect onward.
* The paste route (``POST .../authorize/complete``) is the same completion for the case
  the legacy script always supported: the browser lands on an address it cannot reach,
  and the operator copies that address out of the address bar. It answers the status,
  because the caller is the application's own UI.

Both doors are the same ``YouTubeAuthorizer.complete``, so the state rules cannot
diverge between them: the state is required, matched before anything is exchanged,
single use, and bounded by the timeout the start was given.

Checks and shapes are the existing ones: every route runs packet 03's four checks as a
dependency before a body is read, bodies are validated by hand for the reason packets
03, 09 and 22a state, errors are the frozen ``ErrorBody``, and the two calls that can
block - the token exchange and the system browser - are run off the event loop in a
worker thread.

``AuthorizationError`` and ``CredentialStoreError`` are answered by the handlers
registered here; ``AccessDenied`` and the validation errors stay with ``create_app``.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from ..services.credentials import CredentialStore, CredentialStoreError
from ..services.youtube_auth import AuthorizationError, YouTubeAuthorizer
from .schemas import (
    CredentialStatusView,
    ErrorBody,
    StartggTokenRequest,
    YouTubeAuthorization,
    YouTubeAuthorizeRequest,
    YouTubeClientRequest,
    YouTubeCompleteRequest,
)
from .security import redact, require_session

#: The paths this packet owns. ``/api/v1/integrations/obs`` is not one of them: packet
#: 16's OBS work owns that family and still has no routes.
CREDENTIALS_PATH = "/api/v1/integrations/credentials"
STARTGG_TOKEN_PATH = "/api/v1/integrations/startgg/token"
YOUTUBE_CLIENT_PATH = "/api/v1/integrations/youtube/client"
YOUTUBE_AUTHORIZE_PATH = "/api/v1/integrations/youtube/authorize"
YOUTUBE_AUTHORIZE_COMPLETE_PATH = YOUTUBE_AUTHORIZE_PATH + "/complete"
YOUTUBE_CALLBACK_PATH = "/api/v1/integrations/youtube/callback"
YOUTUBE_AUTHORIZATION_PATH = "/api/v1/integrations/youtube/authorization"

#: Fixed text for the answers this module owns. None of it quotes a value, a provider
#: message or a path, and none of it distinguishes "nothing stored" from "refused" in a
#: way that would tell a caller more than it needs.
_CREDENTIALS_MESSAGE = "The credential store is unavailable."
_CLIENT_INVALID_MESSAGE = "That is not a usable Google OAuth client."

#: The whole of the callback page. Two fixed strings: the success copy the contract
#: names, and one plain failure line. No script, no style, no value, no link.
_CALLBACK_SUCCESS_HTML = (
    "<!doctype html><html><head><title>Tekken VOD Helper</title>"
    '<meta charset="utf-8"></head><body>'
    "<p>YouTube is connected. You can close this tab.</p>"
    "</body></html>"
)
_CALLBACK_FAILURE_HTML = (
    "<!doctype html><html><head><title>Tekken VOD Helper</title>"
    '<meta charset="utf-8"></head><body>'
    "<p>YouTube sign-in did not complete. You can close this tab.</p>"
    "</body></html>"
)


class ClientJsonRejected(Exception):
    """A client document this server will not store; the reason is never quoted."""


def _answer(model: BaseModel, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=model.model_dump())


def _error(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    """The frozen ``ErrorBody``, with every detail run through redaction first."""
    body = ErrorBody(
        code=code,
        message=message,
        details=redact(dict(details or {})),
        retryable=False,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _store(request: Request) -> CredentialStore:
    return request.app.state.credentials


def _authorizer(request: Request) -> YouTubeAuthorizer:
    return request.app.state.youtube_auth


def _host(request: Request) -> str:
    """The host this request arrived on, which is the host the callback must answer on.

    Packet 03's first check has already refused any Host header that is not a loopback
    name by the time a handler runs, so this is a hand-off rather than a decision: the
    authorizer re-checks it, because the rule "this server only authorizes locally"
    belongs to the service and not to whichever route remembered to ask.
    """
    return request.headers.get("host") or ""


def _status_view(status: Any) -> CredentialStatusView:
    return CredentialStatusView(
        provider_kind=status.provider_kind,
        startgg_token=status.startgg_token,
        youtube_client=status.youtube_client,
        youtube_authorized=status.youtube_authorized,
    )


async def _status_response(request: Request) -> JSONResponse:
    """The store's own answer, read after the mutation this route just made.

    Read from the store rather than remembered from the request, so what a caller sees
    is what is stored - including when a provider wrote only half of a YouTube client
    before refusing.
    """
    store = _store(request)
    status = await run_in_threadpool(store.status)
    return _answer(_status_view(status))


def _json_decode_error(exc: Exception) -> dict[str, Any]:
    return {
        "type": "json_invalid",
        "loc": ("body", getattr(exc, "pos", 0)),
        "msg": "JSON decode error",
        "input": {},
        "ctx": {"error": str(exc)},
    }


def _body_field_error(error: dict[str, Any]) -> dict[str, Any]:
    """One pydantic error, re-based onto ``body`` the way a declared model would be."""
    return {**error, "loc": ("body", *error.get("loc", ()))}


async def _body(request: Request, model: type[BaseModel], *, allow_empty: bool = False) -> Any:
    """The request's JSON, validated by ``model``, after the access checks have run.

    ``allow_empty`` is for the one route in this family whose every field is optional: a
    caller that sends no body at all is asking for the defaults, which is a different
    thing from a caller that sends a document this server refused to read.
    """
    try:
        raw = await request.body()
    except (ValueError, UnicodeDecodeError) as exc:
        raise RequestValidationError([_json_decode_error(exc)]) from exc
    if allow_empty and not raw.strip():
        payload: Any = {}
    else:
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise RequestValidationError([_json_decode_error(exc)]) from exc
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(
            [_body_field_error(error) for error in exc.errors()]
        ) from exc


def _pair(client_id: str | None, client_secret: str | None, client_json: str | None) -> tuple[str, str]:
    """The two halves of a client, from either shape the route accepts.

    Exactly one shape per request: a document that carries both an inline pair and a
    downloaded file is two different answers to the same question, and this server does
    not guess which one the operator meant.
    """
    if client_json is not None:
        if client_id is not None or client_secret is not None:
            raise ClientJsonRejected()
        return _parse_client_json(client_json)
    if client_id is None or client_secret is None:
        raise ClientJsonRejected()
    return client_id.strip(), client_secret.strip()


def _parse_client_json(text: str) -> tuple[str, str]:
    """``client_secret_*.json`` as Google Cloud downloads it, or a refusal.

    The two accepted blocks are the two a desktop or web application is issued. The
    values are taken without being echoed anywhere: this function's failure has no
    message, because the document it is refusing contains the client secret.
    """
    try:
        document = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ClientJsonRejected() from exc
    if not isinstance(document, dict):
        raise ClientJsonRejected()
    block = document.get("installed") or document.get("web")
    if not isinstance(block, dict):
        raise ClientJsonRejected()
    client_id = block.get("client_id")
    client_secret = block.get("client_secret")
    if not isinstance(client_id, str) or not isinstance(client_secret, str):
        raise ClientJsonRejected()
    if not client_id.strip() or not client_secret.strip():
        raise ClientJsonRejected()
    return client_id.strip(), client_secret.strip()


async def _read_credentials(request: Request) -> Response:
    """Three booleans and a provider kind; see :class:`CredentialStatusView`."""
    return await _status_response(request)


async def _startgg_token(request: Request) -> Response:
    """Stores or clears the start.gg token, in one route on one path.

    ``PUT`` and ``DELETE`` share a handler the way packet 06's media route shares one
    between ``GET`` and ``HEAD``, for a reason outside this file: the frozen route
    inventory in ``tests/server/test_boot.py`` lists ``route.path`` once per registered
    route, so a second route object on this path would name the path twice in a list
    that has been one-line-per-path since packet 02. One path, one entry, two methods -
    and both of them are unsafe, so both pay the CSRF check like everything else here.
    """
    store = _store(request)
    if request.method == "DELETE":
        await run_in_threadpool(store.delete_startgg_token)
        return await _status_response(request)
    body = await _body(request, StartggTokenRequest)
    await run_in_threadpool(store.write_startgg_token, body.token)
    return await _status_response(request)


async def _write_youtube_client(request: Request) -> Response:
    body = await _body(request, YouTubeClientRequest)
    client_id, client_secret = _pair(body.client_id, body.client_secret, body.client_json)
    if not client_id or not client_secret:
        raise ClientJsonRejected()
    store = _store(request)
    await run_in_threadpool(store.write_youtube_client, client_id, client_secret)
    return await _status_response(request)


async def _start_youtube_authorization(request: Request) -> Response:
    """Starts one local consent, and hands back the link and its deadline.

    The browser is opened only when the caller asks: this server may be running on a
    machine with no desktop, and a UI that renders the link itself has already done the
    one thing opening a browser would have done.
    """
    body = await _body(request, YouTubeAuthorizeRequest, allow_empty=True)
    authorizer = _authorizer(request)
    started = await run_in_threadpool(
        authorizer.start, _host(request), open_browser=body.open_system_browser
    )
    return _answer(
        YouTubeAuthorization(
            authorization_url=started.authorization_url,
            expires_at=started.expires_at,
        )
    )


async def _complete_youtube_authorization(request: Request) -> Response:
    """Completes from a pasted callback address, for when the browser cannot reach us."""
    body = await _body(request, YouTubeCompleteRequest)
    authorizer = _authorizer(request)
    await run_in_threadpool(authorizer.complete_redirect_url, body.redirect_url)
    return await _status_response(request)


async def _youtube_callback(request: Request) -> Response:
    """The page Google lands the browser on. Success or one plain failure line.

    Every refusal is the same two words, whatever the reason: this page is a browser
    artifact, and a state that says why the callback failed is a detail an attacker
    probing the route gets to read while the operator gets nothing more useful. The
    JSON error envelope is deliberately not used here - a browser navigating to a
    redirect target should see a page, and that page should not be a stack of braces.
    """
    query = request.query_params
    authorizer = _authorizer(request)
    try:
        await run_in_threadpool(
            authorizer.complete,
            query.get("state"),
            query.get("code"),
            error=query.get("error"),
        )
    except (AuthorizationError, CredentialStoreError):
        return Response(content=_CALLBACK_FAILURE_HTML, media_type="text/html", status_code=400)
    return Response(content=_CALLBACK_SUCCESS_HTML, media_type="text/html", status_code=200)


async def _forget_youtube_authorization(request: Request) -> Response:
    """Forgets the refresh token and any pending consent. Idempotent."""
    authorizer = _authorizer(request)
    await run_in_threadpool(authorizer.forget)
    return await _status_response(request)


async def _authorization_error_handler(request: Request, exc: AuthorizationError) -> Response:
    """A refused authorization, in the shape its code and status already name."""
    return _error(exc.status, exc.code, exc.message)


async def _store_error_handler(request: Request, exc: CredentialStoreError) -> Response:
    """The store refused: 503, and the provider's own words are not repeated."""
    return _error(503, "credentials_unavailable", _CREDENTIALS_MESSAGE)


async def _client_json_handler(request: Request, exc: ClientJsonRejected) -> Response:
    return _error(400, "youtube_client_invalid", _CLIENT_INVALID_MESSAGE)


def add_integration_routes(app: FastAPI) -> None:
    """Attaches the integration routes behind the local session checks.

    ``require_session`` covers all seven, including the callback: it is a read of this
    application's own authorization state, and a route that any other process on the
    machine could hit to burn a pending state would be a way to deny the operator their
    own sign-in. Reads therefore need the session and nothing more, while the five
    mutations need the CSRF header ``require_session`` demands of an unsafe method.
    """
    access = (Depends(require_session),)
    app.add_api_route(
        CREDENTIALS_PATH, _read_credentials, methods=["GET"], dependencies=access
    )
    app.add_api_route(
        STARTGG_TOKEN_PATH,
        _startgg_token,
        methods=["PUT", "DELETE"],
        dependencies=access,
    )
    app.add_api_route(
        YOUTUBE_CLIENT_PATH, _write_youtube_client, methods=["PUT"], dependencies=access
    )
    app.add_api_route(
        YOUTUBE_AUTHORIZE_PATH,
        _start_youtube_authorization,
        methods=["POST"],
        dependencies=access,
    )
    app.add_api_route(
        YOUTUBE_AUTHORIZE_COMPLETE_PATH,
        _complete_youtube_authorization,
        methods=["POST"],
        dependencies=access,
    )
    app.add_api_route(
        YOUTUBE_CALLBACK_PATH, _youtube_callback, methods=["GET"], dependencies=access
    )
    app.add_api_route(
        YOUTUBE_AUTHORIZATION_PATH,
        _forget_youtube_authorization,
        methods=["DELETE"],
        dependencies=access,
    )
    app.add_exception_handler(AuthorizationError, _authorization_error_handler)
    app.add_exception_handler(CredentialStoreError, _store_error_handler)
    app.add_exception_handler(ClientJsonRejected, _client_json_handler)


__all__ = [
    "CREDENTIALS_PATH",
    "STARTGG_TOKEN_PATH",
    "YOUTUBE_AUTHORIZATION_PATH",
    "YOUTUBE_AUTHORIZE_COMPLETE_PATH",
    "YOUTUBE_AUTHORIZE_PATH",
    "YOUTUBE_CALLBACK_PATH",
    "YOUTUBE_CLIENT_PATH",
    "add_integration_routes",
]
