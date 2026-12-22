"""The shell-only native grant route: the desktop shell's key, and nothing a browser can use.

``FileGrants.register_native`` grants the result of a native file picker without a root
check, and packet 03 deliberately left it without an HTTP door. This module is that door,
and it is built to be unusable by anything but the desktop shell's own main process:

* It does not exist unless a key is configured. ``create_app`` registers the route only
  when the launcher hands it ``shell_grant_key`` — the per-launch key the shell generates
  and passes through its spawn environment — so ``tvh`` in a browser and a headless
  ``serve`` answer the frozen ``not_found`` 404 for the path, with no hint that anything
  else was ever meant to answer there.
* Authentication is the ``X-TVH-Shell-Key`` header and nothing else: no session cookie,
  no CSRF token, compared in constant time. A wrong key and a missing key are the same
  indistinguishable 403, because telling them apart would say which guess to refine.
* Any request that carries an ``Origin`` header is refused. The shell's main process sends
  none — it is not a browser — and every browser ``fetch`` sends one, so a page cannot use
  the route even if it learned the key. The existing Host allowlist still applies first.
* The path policy is the frozen one: absolute, an existing regular file, and one of
  ``.mp4``/``.mkv``/``.mov``/``.tvh.json`` (case-insensitive, ``.tvh.json`` as a whole
  suffix, so a plain ``.json`` is refused). Every refusal is a 422 ``invalid_path`` with
  fixed text: the path is the operator's file location, and no error body, log line or
  answer of this route ever carries it.

A success answers exactly what ``POST /api/v1/files/grants`` answers for a grant — the
same :class:`~tekken_vod_helper.server.schemas.Grant` model at status 201 — because the
grant is the same kind of object: an opaque id, a base name, a kind and a size, and the
path stays here.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from ..services.files import FileGrantError, FileGrants
from .schemas import Grant, NativeGrantRequest
from .security import AccessDenied, require_loopback_host

#: The one path this module owns. ``create_app`` registers it only with a key.
NATIVE_GRANTS_PATH = "/api/v1/files/native-grants"

#: The header the shell's main process authenticates with, and nothing else does.
SHELL_KEY_HEADER = "X-TVH-Shell-Key"

#: The extensions the shell's native picker offers, as whole lowercase suffixes. A plain
#: ``.json`` is not on the list: ``.tvh.json`` is matched as one suffix, never as ``json``.
VIDEO_SUFFIXES = (".mp4", ".mkv", ".mov")
PROJECT_SUFFIX = ".tvh.json"

#: The refusal codes and their fixed text. None of them quotes a path, a key or a guess
#: about which check failed: a 403 says only that this route is the shell's, and a 422
#: says only that the picked path is not grantable.
SHELL_KEY_DENIED_CODE = "shell_key_denied"
_SHELL_KEY_MESSAGE = "This route is reserved for the desktop shell."
_FORBIDDEN_ORIGIN = "The request came from a different origin."
_INVALID_NATIVE_PATH = (
    "A native pick has to be an absolute path to an existing file with an allowed "
    "extension."
)


def _key_matches(supplied: str | None, key: str) -> bool:
    """The constant-time comparison the key check runs, over bytes.

    A header arrives decoded as latin-1 and a configured key is whatever the shell put in
    its environment, so both sides are encoded before :func:`hmac.compare_digest` sees
    them: the comparison stays about the same secret and cannot raise on a non-ASCII
    value either side happens to hold.
    """
    if supplied is None:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8"))


def _shell_only(key: str) -> Callable[..., None]:
    """The route's three checks, in order: loopback host, no Origin, then the key.

    The checks are a route dependency, the way every capability route in packet 03 is:
    the first failure is the answer, and nothing about the body is read before them.
    """

    async def require_shell(request: Request) -> None:
        require_loopback_host(request)
        if request.headers.get("origin") is not None:
            raise AccessDenied(403, "forbidden_origin", _FORBIDDEN_ORIGIN)
        if not _key_matches(request.headers.get(SHELL_KEY_HEADER), key):
            raise AccessDenied(403, SHELL_KEY_DENIED_CODE, _SHELL_KEY_MESSAGE)

    return require_shell


def _reject_path() -> FileGrantError:
    return FileGrantError(422, "invalid_path", _INVALID_NATIVE_PATH)


def _checked_path(value: str) -> Path:
    """The picked path as a grantable file, or the frozen ``invalid_path`` refusal.

    Cheap checks first and the filesystem last: empty and NUL never reach the resolver,
    a path that is not absolute is not this route's business, a suffix outside the four
    the picker offers is refused before the file is even asked about, and only then does
    the path have to name an existing regular file. A directory, a missing file and a
    broken symlink are all the same 422, with no text naming any of them.
    """
    if not value or "\x00" in value:
        raise _reject_path()
    candidate = Path(value)
    if not candidate.is_absolute():
        raise _reject_path()
    lower = value.lower()
    if not (lower.endswith(VIDEO_SUFFIXES) or lower.endswith(PROJECT_SUFFIX)):
        raise _reject_path()
    if not candidate.is_file():
        raise _reject_path()
    return candidate


async def _native_grant_request(request: Request) -> NativeGrantRequest:
    """Reads and validates the body, the way the file family's own grant route does.

    The body is parsed here rather than declared on the route so the access checks run
    first: a refused caller never gets to trade a malformed document for a 422. The
    answers stay packet 02's — ``invalid_request`` 422 naming the field location and
    error type, and never echoing the rejected value.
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
        return NativeGrantRequest.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(
            [{**error, "loc": ("body", *error.get("loc", ()))} for error in exc.errors()]
        ) from exc


async def _create_native_grant(request: Request) -> Grant:
    """Grants the exact path the shell's own native picker chose.

    The grant goes through ``FileGrants.register_native`` — the service is the policy,
    and this route adds nothing to it beyond the shape checks above. A file that existed
    a moment ago and is gone by the time the grant is issued answers the service's own
    fixed ``file_not_found``, which names no path either.
    """
    grants: FileGrants = request.app.state.file_grants
    body = await _native_grant_request(request)
    grant = grants.register_native(_checked_path(body.path))
    return Grant(
        grant_id=grant.grant_id, name=grant.name, kind=grant.kind, size=grant.size
    )


def add_native_grant_routes(app: FastAPI, key: str) -> None:
    """Registers the route beside the file family, behind the shell's own checks.

    ``create_app`` calls this only when a non-empty key is configured; the key lives in
    the closure below and nowhere else — not on ``app.state``, not in a response, not in
    a log line — because a route secret is worth exactly as much as the places it leaks
    to.
    """
    app.add_api_route(
        NATIVE_GRANTS_PATH,
        _create_native_grant,
        methods=["POST"],
        status_code=201,
        dependencies=(Depends(_shell_only(key)),),
    )


__all__ = [
    "NATIVE_GRANTS_PATH",
    "SHELL_KEY_HEADER",
    "add_native_grant_routes",
]