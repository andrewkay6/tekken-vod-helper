"""The loopback identity of one application: bootstrap, session, CSRF, redaction.

Even on loopback, a random web page must not be able to make this server read local
files or start FFmpeg. So every route that owns a capability is checked in one fixed
order: the Host header names this machine (which is what defeats DNS rebinding), the
Origin matches it when a browser sent one, the request carries the session cookie that
one use of the bootstrap credential minted, and a mutation repeats that session's CSRF
token in a header a cross-origin form cannot set.

Nothing here is module level. The credential, its spent flag and the sessions belong
to one ``SessionStore`` held on ``app.state``, so two applications built by
``create_app`` cannot see each other's access. The bootstrap credential, the cookie
value and the CSRF token are three separate random strings, and only the third is ever
named in a response body - which is why :func:`redact` is applied to error details on
the way out, and why this module never logs a request line.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request

#: The session cookie. HttpOnly, so no script can read back what authenticates it.
SESSION_COOKIE_NAME = "tvh_session"

#: The header a mutation must repeat the session's CSRF token in.
CSRF_HEADER_NAME = "X-TVH-CSRF"

#: Every secret this packet mints: the credential, the cookie, the CSRF token.
TOKEN_BYTES = 32

#: The value :func:`redact` substitutes for anything named like a secret.
REDACTED = "[redacted]"

#: The only hostnames this server answers on. The port is not part of the identity: a
#: launcher allocates a free one per run, and the operator may choose another.
_ALLOWED_HOSTNAMES = ("127.0.0.1", "localhost")

#: Methods that change something, so an Origin and a CSRF token are both required.
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Methods a browser may send with no Origin at all: a navigation or a plain read.
_ORIGIN_OPTIONAL_METHODS = frozenset({"GET", "HEAD"})

#: Key fragments that mean "never show this value", matched case-insensitively so a
#: provider's own spelling (``clientSecret``, ``API_KEY``) is caught too.
_REDACT_KEY_MARKERS = ("password", "secret", "token", "credential", "api_key")

_FORBIDDEN_HOST = "This server answers only on the local loopback address."
_FORBIDDEN_ORIGIN = "The request came from a different origin."
_UNAUTHENTICATED = "This request needs the local session cookie."
_CSRF_FAILED = "The CSRF header did not match this session."

#: The bootstrap route lives in the HTTP layer, so this one has to be public. Every
#: bootstrap failure names this same text: distinguishing a wrong credential from a
#: spent one would tell an attacker when they have guessed right.
BOOTSTRAP_INVALID_MESSAGE = "The bootstrap credential is missing, wrong, or already used."


class AccessDenied(Exception):
    """A request this application will not serve, and the code that says why."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = dict(details or {})


@dataclass(frozen=True)
class BrowserSession:
    """One local session. The cookie value that names it is deliberately not here."""

    csrf_token: str


class SessionStore:
    """The one-use bootstrap credential and the sessions of one application."""

    def __init__(self, bootstrap_token: str | None = None) -> None:
        # Only ``None`` means "generate one", which is what the contract freezes. An
        # empty string is a configured value: rewriting it here would hand the launcher
        # a credential it never asked for, so ``create_app`` refuses it loudly instead.
        self.bootstrap_token = (
            secrets.token_urlsafe(TOKEN_BYTES)
            if bootstrap_token is None
            else bootstrap_token
        )
        self._spent = False
        self._cookie: str | None = None
        self._session: BrowserSession | None = None

    def bootstrap(self, token: str | None) -> tuple[str, BrowserSession] | None:
        """Spend the credential on one session, or refuse without spending anything.

        Packet 03 gives an application exactly one session, so a second call - with
        the same token or any other - can only fail.
        """
        if self._spent or token is None:
            return None
        if not compare_secret(token, self.bootstrap_token):
            return None
        self._spent = True
        self._cookie = secrets.token_urlsafe(TOKEN_BYTES)
        self._session = BrowserSession(csrf_token=secrets.token_urlsafe(TOKEN_BYTES))
        return self._cookie, self._session

    def session(self, cookie: str | None) -> BrowserSession | None:
        """The session a cookie value names, or ``None`` for anything else."""
        if cookie is None or self._session is None or self._cookie is None:
            return None
        if not compare_secret(cookie, self._cookie):
            return None
        return self._session


def compare_secret(supplied: str, expected: str) -> bool:
    """``secrets.compare_digest`` over bytes, because a str is not enough.

    ``compare_digest`` raises ``TypeError`` when either str argument holds a non-ASCII
    character, and all three of these values arrive from a client that can send
    anything: a percent-encoded query token, and headers Starlette decodes as latin-1.
    Left to propagate, a non-ASCII credential would be a 500 with a logged traceback
    instead of the refusal the checks promise, and a configured non-ASCII token could
    never authenticate at all. Encoding both sides keeps the comparison constant-time,
    keeps it about the same secret, and cannot raise.
    """
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def redact(value: Any) -> Any:
    """A deep copy of a dict/list structure with every secret-named value hidden."""
    if isinstance(value, dict):
        return {
            key: (
                REDACTED
                if isinstance(key, str)
                and any(marker in key.lower() for marker in _REDACT_KEY_MARKERS)
                else redact(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def _hostname(host_header: str) -> str:
    """The hostname part of a Host header: bracketed IPv6 kept, a real port removed.

    The port is dropped only when what follows the last colon is all digits, so a
    malformed header cannot be read as loopback by an attacker choosing the split.
    """
    if host_header.startswith("["):
        return host_header.split("]")[0] + "]"
    if ":" in host_header:
        name, _, port = host_header.rpartition(":")
        if port.isdigit():
            return name
    return host_header


def _store(request: Request) -> SessionStore:
    return request.app.state.session_store


def require_loopback_host(request: Request) -> None:
    """Check 1: the Host header has to name the machine this server runs on."""
    host = request.headers.get("host")
    if host is None or _hostname(host).lower() not in _ALLOWED_HOSTNAMES:
        raise AccessDenied(403, "forbidden_host", _FORBIDDEN_HOST)


def require_session(request: Request) -> BrowserSession:
    """Checks 1 to 4 in the frozen order; the first failure is the answer."""
    require_loopback_host(request)
    _require_same_origin(request)
    session = _store(request).session(request.cookies.get(SESSION_COOKIE_NAME))
    if session is None:
        raise AccessDenied(401, "unauthenticated", _UNAUTHENTICATED)
    if request.method in _UNSAFE_METHODS:
        supplied = request.headers.get(CSRF_HEADER_NAME)
        if supplied is None or not compare_secret(supplied, session.csrf_token):
            raise AccessDenied(403, "csrf_failed", _CSRF_FAILED)
    return session


def _require_same_origin(request: Request) -> None:
    """Check 2: a request that carries an Origin has to carry this one.

    UI and API are same-origin by construction, so the answer is the literal
    ``http://`` plus the Host header the request just claimed. A missing Origin is a
    read; a missing Origin on a mutation is the shape of a form post, and refused.
    """
    origin = request.headers.get("origin")
    if origin is None:
        if request.method in _ORIGIN_OPTIONAL_METHODS:
            return
        raise AccessDenied(403, "forbidden_origin", _FORBIDDEN_ORIGIN)
    if origin == f"http://{request.headers.get('host', '')}":
        return
    raise AccessDenied(403, "forbidden_origin", _FORBIDDEN_ORIGIN)


__all__ = [
    "AccessDenied",
    "BOOTSTRAP_INVALID_MESSAGE",
    "BrowserSession",
    "CSRF_HEADER_NAME",
    "SESSION_COOKIE_NAME",
    "SessionStore",
    "compare_secret",
    "redact",
    "require_loopback_host",
    "require_session",
]
