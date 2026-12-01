"""Local YouTube consent: an unguessable state, one use, a bounded lifetime.

The legacy path (``scripts/youtube_auth.py``) prints a consent link, the operator
signs in, the browser lands on a dead ``127.0.0.1`` address, and the operator pastes
that address into a terminal. This module is the same flow with the server in place of
the terminal: this server owns the callback, so the paste box is one route rather than
a prompt, and the same route answers the browser directly when the browser can reach
this machine at all.

Four rules are the packet, and each one is a test.

*The redirect target is this server, on loopback, or nothing.* Google sends the
browser to ``http://<the host the browser is already using>/api/v1/integrations/youtube
/callback``. A base that is not a loopback name is refused with
``remote_authorization_unavailable``: remote (hosted) server authorization would need a
configured public redirect and a provider the operator trusts, and this packet does not
implement it.

*The state is a secret.* It comes from ``secrets`` at 256 bits, it is compared with
``compare_digest``, it is checked before a code is exchanged, and it is single use: the
record is consumed once it has matched and not expired, so neither a replay nor a
second delivery of the same callback authorizes anything twice. A mismatch or an
unknown state changes nothing at all, including leaving the operator's own pending
authorization alone - guessing wrong must not cost them their in-flight consent.

*Nothing is written except through the store.* The refresh token reaches the world only
by ``CredentialStore.write_youtube_refresh_token``, which is why the default exchanger
here is not ``youtube_client.exchange_code_for_refresh_token``: that legacy function
writes through ``windows_credentials`` itself, around whatever provider this
application was started with. It stays exactly where it is for the desktop app.

*No answer names a secret.* Every message is fixed text written here. Not a token, a
code, a state, a client value or a file path appears in any of them, and the errors
from Google and from the provider are swallowed into that text with their causes
suppressed, because a Google token-endpoint error body quotes the redirect URI back and
a provider error quotes a path.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from typing import Callable, Optional

from .. import youtube_client
from .credentials import CredentialStore, YouTubeClient

#: The one path Google may send a browser to, and the path packet 20 registers.
CALLBACK_PATH = "/api/v1/integrations/youtube/callback"

#: 256 bits, which clears the contract's 128-bit floor with room for the encoding.
STATE_BYTES = 32

#: How long a started authorization stays completable.
PENDING_SECONDS = 600.0

#: The token endpoint is given a bounded timeout, like every other network call here.
TOKEN_TIMEOUT_SECONDS = 15.0

#: The hostnames a local redirect may name. ``::1`` is bracketed in a URL authority.
_LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})

#: Stable error codes. 409 for all of them: the request was well-formed, and the state
#: of this authorization (or of Google's answer) is what refused it.
STATE_INVALID = "authorization_state_invalid"
EXPIRED = "authorization_expired"
FAILED = "authorization_failed"
CLIENT_MISSING = "youtube_client_missing"
REMOTE_UNAVAILABLE = "remote_authorization_unavailable"

#: Fixed text. None of it quotes a value, a provider message or a path.
_STATE_MESSAGE = "That sign-in link does not match the one this server started."
_EXPIRED_MESSAGE = "That sign-in link has expired. Start the authorization again."
_FAILED_MESSAGE = "YouTube did not complete the authorization."
_CLIENT_MESSAGE = "Store a YouTube OAuth client first."
_REMOTE_MESSAGE = (
    "This server authorizes YouTube only over the local loopback address."
)


class AuthorizationError(Exception):
    """A refused authorization, by a stable code and an HTTP status.

    ``code`` and ``status`` are what the route answers with. The message is fixed text
    from this module, so an error can be logged or shown without repeating a code, a
    state, a token or the redirect URI a provider error body might quote back.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AuthorizationStart:
    """What a caller needs to consent: the link, and when it stops working."""

    authorization_url: str
    expires_at: float


@dataclass(frozen=True)
class _Pending:
    """One started authorization. The state is a secret and never leaves this object."""

    redirect_uri: str
    state: str
    expires_at: float


TokenExchanger = Callable[[str, str, YouTubeClient], str]
BrowserOpener = Callable[[str], None]
Clock = Callable[[], float]


def _authority(value: str) -> str:
    """The ``host[:port]`` of a base URL or a bare authority, or ``""`` for nonsense.

    Accepted: ``127.0.0.1:8734``, ``http://localhost:8734``, ``http://[::1]:8734/``.
    Anything with a path, a query or credentials in it is not a base this module can
    turn into a redirect URI, so it comes back empty and is refused.
    """
    text = (value or "").strip()
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text if "//" in text else "//" + text)
        if parts.username or parts.password:
            return ""
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            return ""
        netloc = parts.netloc
    except ValueError:
        return ""
    return netloc.lower()


def _hostname(authority: str) -> str:
    """The lowercase hostname of an authority: bracketed IPv6 kept, a real port removed.

    The port is dropped only when what follows the last colon is all digits, so a
    malformed authority cannot be read as loopback by an arbitrary split. ``""`` means
    "not a hostname", which the loopback check then refuses.
    """
    if authority.startswith("["):
        name, _, rest = authority.partition("]")
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return ""
        return name[1:].lower()
    name, _, port = authority.rpartition(":")
    if not name:
        return authority.lower()
    return name.lower() if port.isdigit() else ""


def _states_match(supplied: Optional[str], expected: str) -> bool:
    """``compare_digest`` over bytes: a non-ASCII state must not raise, and a long
    wrong guess must not be answered faster than a short one that shares a prefix."""
    if supplied is None:
        return False
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def open_in_browser(url: str) -> None:
    """The default browser opener: ask the operating system, ignore its opinion."""
    webbrowser.open(url)


def exchange_code(code: str, redirect_uri: str, client: YouTubeClient) -> str:
    """The default exchanger: one bounded POST to Google's token endpoint.

    This is ``youtube_client.exchange_code_for_refresh_token`` minus the write, which is
    the whole reason it is duplicated here: that function stores the refresh token
    through ``windows_credentials`` directly, around the provider this application was
    started with. The response body and the exception text are never quoted, because a
    token-endpoint error repeats the redirect URI and the client id.
    """
    payload = {
        "code": code,
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    request = urllib.request.Request(
        youtube_client.TOKEN_URL,
        data=urllib.parse.urlencode(payload).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TOKEN_TIMEOUT_SECONDS) as answer:
            document = json.loads(answer.read().decode("utf-8"))
    except Exception:
        raise AuthorizationError(409, FAILED, _FAILED_MESSAGE) from None
    token = document.get("refresh_token") if isinstance(document, dict) else None
    token = str(token or "")
    if not token.strip():
        # Google answers a consent that was never completed with an access token and no
        # refresh token at all; storing an empty string would look authorized forever.
        raise AuthorizationError(409, FAILED, _FAILED_MESSAGE)
    return token


class YouTubeAuthorizer:
    """Started authorizations and their completion, over one ``CredentialStore``.

    ``token_exchanger``, ``browser_opener`` and ``clock`` are public attributes as well
    as constructor arguments, for the same reason packet 22a's detector is: the
    application builds this service with the real defaults, and a test drives the
    application it built by swapping one collaborator rather than by building a second
    application.
    """

    def __init__(
        self,
        store: CredentialStore,
        *,
        token_exchanger: Optional[TokenExchanger] = None,
        browser_opener: Optional[BrowserOpener] = None,
        clock: Optional[Clock] = None,
        pending_seconds: float = PENDING_SECONDS,
    ) -> None:
        self.store = store
        self.token_exchanger: TokenExchanger = token_exchanger or exchange_code
        self.browser_opener: BrowserOpener = browser_opener or open_in_browser
        self.clock: Clock = clock or time.time
        self.pending_seconds = pending_seconds
        self._pending: Optional[_Pending] = None
        self._lock = threading.Lock()

    def redirect_uri(self, base: str) -> str:
        """This server's own callback on ``base``, or a refusal to be remote.

        ``base`` is the host the browser is using - an authority, or the request's base
        URL. Only a loopback hostname is accepted, because this is installed-app
        authorization over a callback this process itself serves.
        """
        authority = _authority(base)
        if not authority or _hostname(authority) not in _LOOPBACK_NAMES:
            raise AuthorizationError(409, REMOTE_UNAVAILABLE, _REMOTE_MESSAGE)
        return f"http://{authority}{CALLBACK_PATH}"

    def start(self, base: str, *, open_browser: bool = False) -> AuthorizationStart:
        """Begins one authorization, replacing whatever was already pending.

        The pending record is stored before the browser is asked, so the callback can
        arrive before this call returns. One record only: a second start is an operator
        trying again, and the first link stops working, which is what bounds how long a
        guessed state has to be valid for.
        """
        redirect_uri = self.redirect_uri(base)
        client = self.store.read_youtube_client()
        if client is None:
            raise AuthorizationError(409, CLIENT_MISSING, _CLIENT_MESSAGE)
        state = secrets.token_urlsafe(STATE_BYTES)
        authorization_url = youtube_client.authorization_url(
            client.client_id, redirect_uri, state, scope=youtube_client.MANAGE_SCOPE
        )
        expires_at = float(self.clock()) + self.pending_seconds
        with self._lock:
            self._pending = _Pending(redirect_uri, state, expires_at)
        if open_browser:
            try:
                self.browser_opener(authorization_url)
            except Exception:
                raise AuthorizationError(409, FAILED, _FAILED_MESSAGE) from None
        return AuthorizationStart(authorization_url=authorization_url, expires_at=expires_at)

    def complete(
        self, state: Optional[str], code: Optional[str], *, error: Optional[str] = None
    ) -> None:
        """Validates the state, then exchanges the code, then stores the token.

        The order is the contract: nothing is exchanged before the state has matched and
        been found unexpired, and nothing is stored before the exchange returned a token.
        A Google ``error`` parameter (``access_denied`` and friends) consumes the state
        exactly like a success would and stores nothing - the operator has to start again,
        and a link that could be retried forever is not a single-use link.

        Every failure of the store or the provider on this path is ``authorization_failed``
        with fixed text: the operator's question is "did I connect YouTube?", and a
        provider error would answer it no better while risking a path in its own text.
        """
        pending = self._consume(state)
        if error is not None:
            raise AuthorizationError(409, FAILED, _FAILED_MESSAGE)
        if not code:
            raise AuthorizationError(409, FAILED, _FAILED_MESSAGE)
        try:
            client = self.store.read_youtube_client()
        except Exception:
            raise AuthorizationError(409, FAILED, _FAILED_MESSAGE) from None
        if client is None:
            raise AuthorizationError(409, CLIENT_MISSING, _CLIENT_MESSAGE)
        try:
            refresh_token = self.token_exchanger(code, pending.redirect_uri, client)
        except AuthorizationError:
            raise
        except Exception:
            raise AuthorizationError(409, FAILED, _FAILED_MESSAGE) from None
        if not isinstance(refresh_token, str) or not refresh_token.strip():
            raise AuthorizationError(409, FAILED, _FAILED_MESSAGE)
        try:
            self.store.write_youtube_refresh_token(refresh_token)
        except Exception:
            raise AuthorizationError(409, FAILED, _FAILED_MESSAGE) from None

    def complete_redirect_url(self, url: str) -> None:
        """Completes from the whole 127.0.0.1 address, pasted or followed.

        The legacy script asks for exactly this string, because the browser's own page
        is an unreachable address bar. Anything the URL does not carry arrives as
        ``None`` and is refused by :meth:`complete`, so a paste of the wrong address is
        a state error rather than a crash.
        """
        state, code, error = parse_redirect_url(url)
        self.complete(state, code, error=error)

    def forget(self) -> None:
        """Drops any pending authorization and the refresh token.

        The pending state goes first and unconditionally: "not authorized" has to be
        true even when the store refuses the delete, and an operator who asks to be
        disconnected must not have a live consent link left behind.
        """
        with self._lock:
            self._pending = None
        self.store.delete_youtube_refresh_token()

    def _consume(self, state: Optional[str]) -> _Pending:
        """The one place the pending record is checked, and the one place it is spent."""
        with self._lock:
            pending = self._pending
            if pending is None or not _states_match(state, pending.state):
                # Nothing was spent: a wrong guess may not cancel an in-flight consent.
                raise AuthorizationError(409, STATE_INVALID, _STATE_MESSAGE)
            if float(self.clock()) >= pending.expires_at:
                raise AuthorizationError(409, EXPIRED, _EXPIRED_MESSAGE)
            self._pending = None
            return pending


def parse_redirect_url(url: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """The ``(state, code, error)`` of a callback URL, without judging any of them.

    Only the query is read; the host is not checked here, because the values are not
    trusted for anything and the state check is what authorizes. A URL with no query at
    all yields three ``None``s, which :meth:`YouTubeAuthorizer.complete` refuses as a
    state error.
    """
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url or "").query)
    except ValueError:
        return (None, None, None)

    def one(name: str) -> Optional[str]:
        values = query.get(name) or []
        return values[0] if values else None

    return one("state"), one("code"), one("error")


__all__ = [
    "AuthorizationError",
    "AuthorizationStart",
    "CALLBACK_PATH",
    "CLIENT_MISSING",
    "EXPIRED",
    "FAILED",
    "PENDING_SECONDS",
    "REMOTE_UNAVAILABLE",
    "STATE_INVALID",
    "TokenExchanger",
    "YouTubeAuthorizer",
    "exchange_code",
    "open_in_browser",
    "parse_redirect_url",
]
