"""Packet 20 - the integration API: the status answer, and both YouTube doors.

A real ``create_app`` over its own data directory, driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8745``. Nothing in it reaches a network or a
credential file: the provider is an injected ``MemoryCredentialProvider``, the code
exchange is a fake callable, the system browser is a fake opener, and the expiry clock is
a list. The default exchanger, the default opener and the legacy file store are each
covered by their own contract elsewhere; this file is about the routes.

What is pinned, in the order the packet's rules matter:

* **The state gates everything.** No exchange happens for a missing, wrong, unknown,
  already-used or expired state, and none of those refusals stores anything. The deadline
  is the one the start was given, and the deadline itself is already too late.
* **Both doors are the same completion.** The browser callback answers a scriptless HTML
  page (200 or 400) and the paste route answers the status (200) or the JSON envelope
  (409); a state spent at one door is spent at the other.
* **Local only.** The redirect URI is this server's own callback on the host the request
  arrived on, a non-loopback base is refused by the service, and a foreign Host header
  never reaches the service at all.
* **The browser is opened on request and nothing else**, and the two calls that can block
  - the exchange and the opener - provably do not run on the event loop.
* **Access is packet 03's**: all seven routes need the session, the six mutations need
  the CSRF header, and the error envelope is the frozen one.
* **Nothing leaks.** Every planted client secret, refresh token, authorization code,
  state value, path and target name is searched for in every body this packet can produce
  and in the captured log. A state is allowed to appear in exactly one place: inside
  ``authorization_url``.
"""

import asyncio
import dataclasses
import json
import logging
import urllib.parse
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from tekken_vod_helper import windows_credentials as wc
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.services.credentials import (
    CredentialStore,
    MemoryCredentialProvider,
)
from tekken_vod_helper.services.youtube_auth import (
    CALLBACK_PATH,
    AuthorizationError,
    YouTubeAuthorizer,
)
from tekken_vod_helper.youtube_client import AUTH_URL, MANAGE_SCOPE

HOST = "127.0.0.1:8745"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
BOOTSTRAP_TOKEN = "packet-20-bootstrap-3Kd8Qw2Lr5Zt7Ym1"
SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"

BAD_HOST = "example.com:8745"

CREDENTIALS_PATH = "/api/v1/integrations/credentials"
STARTGG_TOKEN_PATH = "/api/v1/integrations/startgg/token"
YOUTUBE_CLIENT_PATH = "/api/v1/integrations/youtube/client"
YOUTUBE_AUTHORIZE_PATH = "/api/v1/integrations/youtube/authorize"
YOUTUBE_COMPLETE_PATH = YOUTUBE_AUTHORIZE_PATH + "/complete"
YOUTUBE_CALLBACK_PATH = "/api/v1/integrations/youtube/callback"
YOUTUBE_AUTHORIZATION_PATH = "/api/v1/integrations/youtube/authorization"

#: Distinctive planted values: each one is searched for in every body and in the log.
CLIENT_ID = "SECRET-CLIENT-ID-7a8b9c.apps.googleusercontent.com"
CLIENT_SECRET = "SECRET-CLIENT-SECRET-1d2e3f"
REFRESH_TOKEN = "SECRET-REFRESH-TOKEN-6b5a4c"
AUTH_CODE = "SECRET-AUTH-CODE-9z8y7x"
STARTGG = "SECRET-STARTGG-TOKEN-4f3e2d"
CSRF_PROBE = "csrf-probe-value"
GOOGLE_ERROR = "access_denied"

#: Banned from every answer, whatever it is.
BANNED_EVERYWHERE = (
    CLIENT_SECRET,
    REFRESH_TOKEN,
    AUTH_CODE,
    STARTGG,
    BOOTSTRAP_TOKEN,
    "TekkenVodHelper:",
    "/tmp/",
)
#: Every mutation in the family: unsafe, so each one owes a CSRF header.
MUTATIONS = (
    ("PUT", STARTGG_TOKEN_PATH, {"token": CSRF_PROBE}),
    ("DELETE", STARTGG_TOKEN_PATH, None),
    ("PUT", YOUTUBE_CLIENT_PATH, {"client_id": CSRF_PROBE, "client_secret": CSRF_PROBE}),
    ("POST", YOUTUBE_AUTHORIZE_PATH, {}),
    ("POST", YOUTUBE_COMPLETE_PATH, {"redirect_url": f"{BASE_URL}/?state={CSRF_PROBE}"}),
    ("DELETE", YOUTUBE_AUTHORIZATION_PATH, None),
)

#: The two reads, which need a session and no CSRF header.
READS = (("GET", CREDENTIALS_PATH), ("GET", YOUTUBE_CALLBACK_PATH))

CLIENT_DOCUMENT = {
    "installed": {
        "client_id": CLIENT_ID,
        "project_id": "kwtekken-1",
        "auth_uri": AUTH_URL,
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_secret": CLIENT_SECRET,
    }
}

SUCCESS_LINE = "YouTube is connected. You can close this tab."
FAILURE_LINE = "YouTube sign-in did not complete. You can close this tab."

NOW = 1_700_000_000.0


def page(line: str) -> str:
    """The whole of a callback answer, so a test compares the page and not a substring."""
    return (
        "<!doctype html><html><head><title>Tekken VOD Helper</title>"
        '<meta charset="utf-8"></head><body>'
        f"<p>{line}</p>"
        "</body></html>"
    )


def loop_running() -> bool:
    """Whether the calling thread is an event loop thread - the off-loop check's eye."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class FakeExchanger:
    """A code exchange that answers instantly and remembers where and how it ran."""

    def __init__(self, token=REFRESH_TOKEN):
        self.token = token
        self.calls = []
        self.on_loop = []

    def __call__(self, code, redirect_uri, client):
        self.calls.append((code, redirect_uri, client.client_id, client.client_secret))
        self.on_loop.append(loop_running())
        return self.token

    @property
    def count(self):
        return len(self.calls)


class RecordingOpener:
    def __init__(self):
        self.urls = []
        self.on_loop = []

    def __call__(self, url):
        self.urls.append(url)
        self.on_loop.append(loop_running())


@dataclasses.dataclass
class Access:
    """A bootstrapped client, the application it drives, and the fakes it was built with."""

    app: FastAPI
    client: TestClient
    csrf: str
    data_dir: Path
    provider: MemoryCredentialProvider
    store: CredentialStore
    authorizer: YouTubeAuthorizer
    exchanger: FakeExchanger
    opener: RecordingOpener
    clock: list

    def call(self, method, path, *, headers=None, origin=True, csrf=True, host=None, **kwargs):
        """One request with exactly the credentials this test asks for.

        ``origin=False``/``csrf=False`` mean send no such header; a string means send that
        string instead of this session's own value.
        """
        sent = dict(headers or {})
        if origin is True:
            sent.setdefault("Origin", ORIGIN)
        elif origin is not False:
            sent["Origin"] = str(origin)
        if csrf is True:
            sent.setdefault(CSRF_HEADER, self.csrf)
        elif csrf is not False:
            sent[CSRF_HEADER] = str(csrf)
        if host is not None:
            sent["host"] = host
        return self.client.request(method, path, headers=sent or None, **kwargs)

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    def put(self, path, **kwargs):
        return self.call("PUT", path, **kwargs)

    def delete(self, path, **kwargs):
        return self.call("DELETE", path, **kwargs)

    def anon(self, method, path, **kwargs):
        """The same request from a client that never bootstrapped a session."""
        bare = TestClient(self.app, base_url=BASE_URL, follow_redirects=False)
        return bare.request(
            method, path, headers={"Origin": ORIGIN, CSRF_HEADER: self.csrf}, **kwargs
        )

    # --- the family, in the calls these tests make ------------------------------------

    def status(self, **kwargs):
        return self.get(CREDENTIALS_PATH, **kwargs)

    def stored_status(self):
        return self.status().json()

    def set_client(self, **body):
        return self.put(YOUTUBE_CLIENT_PATH, json=body)

    def set_document(self, document=None):
        return self.set_client(client_json=json.dumps(document or CLIENT_DOCUMENT))

    def authorize(self, body=None, **kwargs):
        return self.post(
            YOUTUBE_AUTHORIZE_PATH, json={} if body is None else body, **kwargs
        )

    def callback(self, params=None, **query):
        return self.get(YOUTUBE_CALLBACK_PATH, params=dict(query if params is None else params))

    def paste(self, redirect_url):
        return self.post(YOUTUBE_COMPLETE_PATH, json={"redirect_url": redirect_url})

    def forget(self):
        return self.delete(YOUTUBE_AUTHORIZATION_PATH)

    def started(self, body=None):
        """Starts an authorization, returning the answer and the state inside its URL."""
        response = self.authorize(body)
        assert response.status_code == 200, response.text
        url = response.json()["authorization_url"]
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
        return url, state, response.json()["expires_at"]

    def pasted(self, state, code=AUTH_CODE):
        """A browser address of the shape the legacy script asks an operator to paste."""
        return "{}/?code={}&state={}".format(
            BASE_URL, urllib.parse.quote(code), urllib.parse.quote(state)
        )

    def stored(self, target):
        return self.provider.read(target)


def open_session(tmp_path: Path) -> Access:
    """A real application over an injected provider, with every blocker faked."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    provider = MemoryCredentialProvider()
    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            bootstrap_token=BOOTSTRAP_TOKEN,
            credential_provider=provider,
        )
    )
    authorizer = app.state.youtube_auth
    exchanger = FakeExchanger()
    opener = RecordingOpener()
    clock = [NOW]
    # Swapped on the service the application built, so nothing here drives a second app.
    authorizer.token_exchanger = exchanger
    authorizer.browser_opener = opener
    authorizer.clock = lambda: clock[0]
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    started = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert started.status_code == 303, started.text
    assert client.cookies.get(SESSION_COOKIE), "the cookie is the credential"
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(
        app=app,
        client=client,
        csrf=session.json()["csrf_token"],
        data_dir=data_dir,
        provider=provider,
        store=app.state.credentials,
        authorizer=authorizer,
        exchanger=exchanger,
        opener=opener,
        clock=clock,
    )


@pytest.fixture
def access(tmp_path: Path) -> Access:
    return open_session(tmp_path)


@pytest.fixture
def configured(tmp_path: Path) -> Access:
    """An application that already holds a YouTube client."""
    started = open_session(tmp_path)
    assert started.set_document().status_code == 200
    return started


def assert_json_error(response, status_code: int, code: str) -> dict:
    """Right status, JSON, never HTML, and the frozen ``ErrorBody`` shape."""
    assert response.status_code == status_code, (response.status_code, response.text)
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text.lower()
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"]
    assert isinstance(body["details"], dict)
    assert body["retryable"] is False
    return body


def assert_quiet(label: str, text: str, access: Access, *, allows_client_id=False) -> None:
    """No planted value, no path, no target name and no credential survives one answer."""
    banned = list(BANNED_EVERYWHERE)
    if not allows_client_id:
        banned.append(CLIENT_ID)
    for marker in banned:
        assert marker not in text, (label, marker, text[:400])
    assert str(access.data_dir) not in text, (label, text[:400])
    assert str(access.data_dir.parent) not in text, (label, text[:400])


# ---------------------------------------------------------------- the status answer


def test_the_status_answer_is_four_fields_and_three_booleans(access):
    response = access.status()
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "provider_kind",
        "startgg_token",
        "youtube_client",
        "youtube_authorized",
    }
    assert body == {
        "provider_kind": "injected",
        "startgg_token": False,
        "youtube_client": False,
        "youtube_authorized": False,
    }
    assert all(isinstance(body[name], bool) for name in set(body) - {"provider_kind"})


def test_the_status_route_never_answers_a_value(access):
    access.put(STARTGG_TOKEN_PATH, json={"token": STARTGG})
    access.set_client(client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
    response = access.status()
    assert_quiet("status", response.text, access)
    assert response.json()["startgg_token"] is True
    assert response.json()["youtube_client"] is True


def test_the_status_route_reads_the_store_on_every_request(access):
    assert access.stored_status()["startgg_token"] is False
    access.put(STARTGG_TOKEN_PATH, json={"token": STARTGG})
    assert access.stored_status()["startgg_token"] is True


# ------------------------------------------------------------------ start.gg slot


def test_the_startgg_token_is_set_and_cleared_and_both_answers_are_the_status(access):
    stored = access.put(STARTGG_TOKEN_PATH, json={"token": STARTGG})
    assert stored.status_code == 200, stored.text
    assert stored.json() == {
        "provider_kind": "injected",
        "startgg_token": True,
        "youtube_client": False,
        "youtube_authorized": False,
    }
    assert access.stored(wc.TARGET_STARTGG_TOKEN) == STARTGG
    assert_quiet("token set", stored.text, access)

    cleared = access.delete(STARTGG_TOKEN_PATH)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["startgg_token"] is False
    assert access.stored(wc.TARGET_STARTGG_TOKEN) is None


def test_the_token_is_trimmed_and_a_blank_one_is_refused_without_storing_it(access):
    assert access.put(STARTGG_TOKEN_PATH, json={"token": f"  {STARTGG}  "}).status_code == 200
    assert access.stored(wc.TARGET_STARTGG_TOKEN) == STARTGG
    access.delete(STARTGG_TOKEN_PATH)
    for blank in ("", "   ", "\n\t"):
        assert_json_error(
            access.put(STARTGG_TOKEN_PATH, json={"token": blank}), 422, "invalid_request"
        )
        assert access.stored(wc.TARGET_STARTGG_TOKEN) is None


def test_a_missing_or_wrongly_typed_token_is_422_that_quotes_no_value(access):
    body = assert_json_error(access.put(STARTGG_TOKEN_PATH, json={}), 422, "invalid_request")
    assert body["details"]["errors"] == [{"loc": ["body", "token"], "type": "missing"}]
    leaky = access.put(STARTGG_TOKEN_PATH, json={"token": {"secret": STARTGG}})
    assert_json_error(leaky, 422, "invalid_request")
    assert_quiet("bad token type", leaky.text, access)
    assert access.put(STARTGG_TOKEN_PATH, content=b"not json").status_code == 422
    assert access.put(STARTGG_TOKEN_PATH, json={"token": STARTGG * 2000}).status_code == 422


def test_clearing_an_unset_token_is_a_nothing_to_do_success(access):
    response = access.delete(STARTGG_TOKEN_PATH)
    assert response.status_code == 200, response.text
    assert response.json()["startgg_token"] is False


# --------------------------------------------------------------------- client import


def test_a_downloaded_client_document_reaches_both_legacy_targets(access):
    response = access.set_document()
    assert response.status_code == 200, response.text
    assert response.json()["youtube_client"] is True
    assert access.stored(wc.TARGET_YOUTUBE_CLIENT_ID) == CLIENT_ID
    assert access.stored(wc.TARGET_YOUTUBE_CLIENT_SECRET) == CLIENT_SECRET
    assert_quiet("client import", response.text, access)


def test_a_web_block_document_is_accepted_the_same_way(access):
    document = {"web": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}}
    assert access.set_document(document).status_code == 200
    assert access.stored(wc.TARGET_YOUTUBE_CLIENT_SECRET) == CLIENT_SECRET


def test_the_two_inline_halves_are_accepted_and_stripped(access):
    response = access.set_client(client_id=f" {CLIENT_ID} ", client_secret=CLIENT_SECRET)
    assert response.status_code == 200, response.text
    assert access.stored(wc.TARGET_YOUTUBE_CLIENT_ID) == CLIENT_ID
    assert access.stored(wc.TARGET_YOUTUBE_CLIENT_SECRET) == CLIENT_SECRET


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"client_id": CLIENT_ID},
        {"client_secret": CLIENT_SECRET},
        {"client_id": CLIENT_ID, "client_secret": "   "},
        {"client_id": "", "client_secret": CLIENT_SECRET},
        {"client_json": "not json at all"},
        {"client_json": "[1, 2, 3]"},
        {"client_json": "{}"},
        {"client_json": json.dumps({"installed": {}})},
        {"client_json": json.dumps({"installed": {"client_id": CLIENT_ID}})},
        {"client_json": json.dumps({"installed": {"client_id": 7, "client_secret": 8}})},
        {"client_json": json.dumps({"nope": CLIENT_DOCUMENT["installed"]})},
        {"client_json": json.dumps(CLIENT_DOCUMENT), "client_id": CLIENT_ID},
        {"client_json": json.dumps(CLIENT_DOCUMENT), "client_secret": CLIENT_SECRET},
    ],
)
def test_every_unusable_client_document_is_400_and_stored_nothing(access, body):
    response = access.set_client(**body)
    assert_json_error(response, 400, "youtube_client_invalid")
    assert response.json()["message"] == "That is not a usable Google OAuth client."
    assert access.stored(wc.TARGET_YOUTUBE_CLIENT_ID) is None
    assert access.stored(wc.TARGET_YOUTUBE_CLIENT_SECRET) is None
    assert access.stored_status()["youtube_client"] is False
    assert_quiet("bad client", response.text, access)


def test_a_client_document_that_is_not_even_a_string_is_422_not_a_parse_failure(access):
    """The shape of the body is packet 02's answer; only a real document can be invalid."""
    assert_json_error(access.set_client(client_json=4), 422, "invalid_request")
    assert_json_error(access.set_client(client_id=7), 422, "invalid_request")
    assert access.stored_status()["youtube_client"] is False


# ---------------------------------------------------------------- starting consent


def test_starting_without_a_stored_client_is_refused_and_stores_nothing(access):
    response = access.authorize()
    body = assert_json_error(response, 409, "youtube_client_missing")
    assert body["message"] == "Store a YouTube OAuth client first."
    assert access.exchanger.count == 0
    assert_quiet("no client", response.text, access)


def test_the_authorization_url_is_a_loopback_consent_link(configured):
    url, state, expires_at = configured.started()
    assert url.startswith(f"{AUTH_URL}?")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [f"{BASE_URL}{CALLBACK_PATH}"]
    assert query["scope"] == [MANAGE_SCOPE]
    assert query["response_type"] == ["code"]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["state"] == [state]
    assert expires_at == NOW + 600


def test_the_state_is_at_least_128_bits_and_new_every_time(configured):
    states = set()
    for _ in range(5):
        _, state, _ = configured.started()
        # 128 bits of base64url is 22 characters; this provider mints 256 bits of it.
        assert len(state) >= 22, state
        assert all(character not in "+/=" for character in state), state
        states.add(state)
    assert len(states) == 5


def test_the_redirect_uri_follows_the_host_the_browser_used(configured):
    # A matching Origin on every one: packet 03's second check compares the two, so a
    # test that changed only the Host header would be refused before the route ran.
    for host in ("localhost:8745", "127.0.0.1:8745"):
        response = configured.authorize(host=host, origin=f"http://{host}")
        assert response.status_code == 200, response.text
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(response.json()["authorization_url"]).query
        )
        assert query["redirect_uri"] == [f"http://{host}{CALLBACK_PATH}"]


def test_the_service_also_accepts_the_bare_ipv6_loopback(configured):
    """``[::1]`` is a loopback name to this packet even though packet 03's allowlist is.

    The access layer froze its own two names and this packet may not widen it, so a
    ``[::1]`` Host header is refused before any route runs; the service rule is the one
    that says which redirect bases are local, and it accepts all three spellings.
    """
    for base in ("[::1]:8745", "http://[::1]:8745"):
        assert configured.authorizer.redirect_uri(base) == (
            f"http://[::1]:8745{CALLBACK_PATH}"
        ), base
    assert configured.authorizer.redirect_uri("[::1]") == f"http://[::1]{CALLBACK_PATH}"


def test_a_non_loopback_redirect_base_is_refused(configured):
    for base in ("example.com:8745", "10.0.0.5:8745", "http://evil.example/", "tvh.local"):
        with pytest.raises(AuthorizationError) as refused:
            configured.authorizer.start(base)
        assert refused.value.status == 409
        assert refused.value.code == "remote_authorization_unavailable"
        assert refused.value.message == (
            "This server authorizes YouTube only over the local loopback address."
        )
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None


def test_a_foreign_host_header_never_reaches_the_service(configured):
    assert_json_error(configured.authorize(host=BAD_HOST), 403, "forbidden_host")
    assert_json_error(configured.status(host=BAD_HOST), 403, "forbidden_host")
    assert_json_error(
        configured.get(YOUTUBE_CALLBACK_PATH, params={"state": "anything"}, host=BAD_HOST),
        403,
        "forbidden_host",
    )
    assert_json_error(
        configured.delete(YOUTUBE_AUTHORIZATION_PATH, host=BAD_HOST), 403, "forbidden_host"
    )
    assert configured.exchanger.count == 0


def test_the_browser_is_opened_only_when_the_request_asks(configured):
    url, _, _ = configured.started()
    assert configured.opener.urls == [], "the default never opens anything"
    asked = configured.authorize({"open_system_browser": True})
    assert asked.status_code == 200, asked.text
    assert len(configured.opener.urls) == 1
    assert configured.opener.urls[0] == asked.json()["authorization_url"]
    configured.authorize({"open_system_browser": False})
    assert len(configured.opener.urls) == 1, "an explicit no is still no"


def test_an_opener_that_fails_is_reported_without_a_reason(configured):
    def boom(url):
        raise OSError(f"{CLIENT_SECRET} could not be launched at {configured.data_dir}")

    configured.authorizer.browser_opener = boom
    response = configured.authorize({"open_system_browser": True})
    assert_json_error(response, 409, "authorization_failed")
    assert_quiet("opener failure", response.text, configured, allows_client_id=True)
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None


# ------------------------------------------------------------------ the two doors


def test_the_callback_success_answers_the_page_and_stores_the_token(configured):
    _, state, _ = configured.started()
    response = configured.callback(state=state, code=AUTH_CODE)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")
    assert response.text == page(SUCCESS_LINE)
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN
    assert configured.stored_status()["youtube_authorized"] is True
    assert configured.exchanger.calls == [
        (AUTH_CODE, f"{BASE_URL}{CALLBACK_PATH}", CLIENT_ID, CLIENT_SECRET)
    ]


def test_the_pasted_address_completes_the_same_way(configured):
    _, state, _ = configured.started()
    response = configured.paste(configured.pasted(state))
    assert response.status_code == 200, response.text
    assert response.json()["youtube_authorized"] is True
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN
    assert configured.exchanger.count == 1


def test_the_callback_is_a_read_and_needs_no_csrf_header(configured):
    _, state, _ = configured.started()
    response = configured.get(
        YOUTUBE_CALLBACK_PATH, params={"state": state, "code": AUTH_CODE}, csrf=False
    )
    assert response.status_code == 200, response.text
    assert response.text == page(SUCCESS_LINE)


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"state": "guessed"},
        {"state": "guessed", "code": AUTH_CODE},
        {"code": AUTH_CODE},
        {"state": "", "code": AUTH_CODE},
    ],
)
def test_a_wrong_or_missing_state_is_refused_at_both_doors_before_any_exchange(
    configured, params
):
    configured.started()
    callback = configured.callback(**params)
    assert callback.status_code == 400, callback.text
    assert callback.text == page(FAILURE_LINE)
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None

    pasted = configured.paste(configured.pasted(params.get("state", "guessed")))
    assert_json_error(pasted, 409, "authorization_state_invalid")
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    assert configured.stored_status()["youtube_authorized"] is False


def test_a_state_is_spent_by_its_first_success(configured):
    _, state, _ = configured.started()
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 200
    assert configured.exchanger.count == 1

    replay = configured.callback(state=state, code=AUTH_CODE)
    assert replay.status_code == 400, replay.text
    assert replay.text == page(FAILURE_LINE)
    assert configured.exchanger.count == 1, "a replay must not reach Google twice"

    also = configured.paste(configured.pasted(state, code="SECOND-" + AUTH_CODE))
    assert_json_error(also, 409, "authorization_state_invalid")
    assert configured.exchanger.count == 1
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN


def test_a_refused_completion_changes_nothing_about_the_pending_state(configured):
    _, state, _ = configured.started()
    assert configured.callback(state="other-" + state, code=AUTH_CODE).status_code == 400
    # The real state still works: a wrong guess cannot cancel an operator's own consent.
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 200
    assert configured.exchanger.count == 1


def test_the_deadline_the_start_answered_is_the_one_that_binds(configured):
    _, state, expires_at = configured.started()
    configured.clock[0] = expires_at - 1.0
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 200

    _, state, expires_at = configured.started()
    configured.clock[0] = expires_at
    late = configured.callback(state=state, code=AUTH_CODE)
    assert late.status_code == 400, late.text
    assert configured.exchanger.count == 1, "only the completion before the deadline"


def test_an_expired_state_is_refused_at_both_doors_and_stores_nothing(configured):
    _, state, expires_at = configured.started()
    configured.clock[0] = expires_at + 1.0
    callback = configured.callback(state=state, code=AUTH_CODE)
    assert callback.status_code == 400, callback.text
    assert callback.text == page(FAILURE_LINE)
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None

    _, second_state, second_expiry = configured.started()
    configured.clock[0] = second_expiry + 1.0
    pasted = configured.paste(configured.pasted(second_state))
    assert_json_error(pasted, 409, "authorization_expired")
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None


def test_the_timeout_is_the_one_the_service_was_given(configured):
    configured.authorizer.pending_seconds = 30.0
    _, state, expires_at = configured.started()
    assert expires_at == NOW + 30
    configured.clock[0] = NOW + 31
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 400
    assert configured.exchanger.count == 0


def test_a_new_start_replaces_the_pending_authorization(configured):
    _, first, _ = configured.started()
    _, second, _ = configured.started()
    assert first != second
    assert configured.callback(state=first, code=AUTH_CODE).status_code == 400
    assert configured.exchanger.count == 0
    assert configured.callback(state=second, code=AUTH_CODE).status_code == 200
    assert configured.exchanger.count == 1


@pytest.mark.parametrize("error", [GOOGLE_ERROR, "consent_required", "invalid_scope"])
def test_a_google_error_consumes_the_state_and_stores_nothing(configured, error):
    _, state, _ = configured.started()
    response = configured.callback(state=state, error=error)
    assert response.status_code == 400, response.text
    assert response.text == page(FAILURE_LINE)
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    assert configured.stored_status()["youtube_authorized"] is False
    # Spent: the same state arriving with a code is now just another invalid state.
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 400
    assert configured.paste(configured.pasted(state)).json()["code"] == (
        "authorization_state_invalid"
    )


def test_a_matched_state_with_neither_code_nor_error_is_a_failure(configured):
    _, state, _ = configured.started()
    response = configured.callback(state=state)
    assert response.status_code == 400, response.text
    assert response.text == page(FAILURE_LINE)
    assert configured.exchanger.count == 0


def test_an_exchange_refusal_is_authorization_failed_with_fixed_text(configured):
    def refused(code, redirect_uri, client):
        raise RuntimeError(f"Google said no for {redirect_uri} and {client.client_secret}")

    configured.authorizer.token_exchanger = refused
    _, state, _ = configured.started()
    response = configured.paste(configured.pasted(state))
    body = assert_json_error(response, 409, "authorization_failed")
    assert body["message"] == "YouTube did not complete the authorization."
    assert_quiet("exchange refusal", response.text, configured, allows_client_id=True)
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None

    callback = configured.callback(state="whatever", code=AUTH_CODE)
    assert callback.status_code == 400 and callback.text == page(FAILURE_LINE)


def test_an_empty_refresh_token_authorizes_nothing(configured):
    configured.authorizer.token_exchanger = lambda *args: "   "
    _, state, _ = configured.started()
    response = configured.paste(configured.pasted(state))
    assert_json_error(response, 409, "authorization_failed")
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    assert configured.stored_status()["youtube_authorized"] is False


def test_completing_without_a_stored_client_after_the_state_is_spent(configured):
    """The state is spent first, and a client that vanished is named afterwards."""
    _, state, _ = configured.started()
    configured.store.delete_youtube_client()
    response = configured.paste(configured.pasted(state))
    assert_json_error(response, 409, "youtube_client_missing")
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    # Spent either way: the same state no longer matches anything.
    assert_json_error(
        configured.paste(configured.pasted(state)), 409, "authorization_state_invalid"
    )


# --------------------------------------------------------------------- forgetting


def test_forgetting_drops_the_token_and_the_pending_state(configured):
    _, state, _ = configured.started()
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 200
    response = configured.forget()
    assert response.status_code == 200, response.text
    assert response.json()["youtube_authorized"] is False
    assert response.json()["youtube_client"] is True, "the client is not an authorization"
    assert configured.stored(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None

    _, state, _ = configured.started()
    configured.forget()
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 400
    assert configured.exchanger.count == 1, "the pending state went before its code did"


def test_forgetting_without_ever_having_authorized_is_a_success(configured):
    response = configured.forget()
    assert response.status_code == 200, response.text
    assert response.json() == {
        "provider_kind": "injected",
        "startgg_token": False,
        "youtube_client": True,
        "youtube_authorized": False,
    }


# ---------------------------------------------------------------- access and shape


def test_every_mutation_needs_the_csrf_header_and_a_matching_origin(configured):
    for method, path, body in MUTATIONS:
        kwargs = {"json": body} if body is not None else {}
        assert_json_error(
            configured.call(method, path, csrf=False, **kwargs), 403, "csrf_failed"
        )
        assert_json_error(
            configured.call(method, path, csrf="wrong-" + configured.csrf, **kwargs),
            403,
            "csrf_failed",
        )
        assert_json_error(
            configured.call(method, path, origin=False, **kwargs),
            403,
            "forbidden_origin",
        )
    assert configured.exchanger.count == 0
    assert configured.stored(wc.TARGET_STARTGG_TOKEN) is None


def test_every_route_in_the_family_needs_the_session(access):
    for method, path, body in MUTATIONS:
        kwargs = {"json": body} if body is not None else {}
        assert_json_error(access.anon(method, path, **kwargs), 401, "unauthenticated")
    for method, path in READS:
        assert_json_error(access.anon(method, path), 401, "unauthenticated")


def test_the_callback_answers_json_401_without_a_session(configured):
    """The session check is packet 03's, and the callback is not exempt from it."""
    response = configured.anon("GET", YOUTUBE_CALLBACK_PATH, params={"state": "x"})
    assert_json_error(response, 401, "unauthenticated")
    assert configured.exchanger.count == 0


def test_unlisted_methods_on_these_paths_stay_json_405(configured):
    assert_json_error(configured.post(STARTGG_TOKEN_PATH, json={}), 405, "method_not_allowed")
    assert_json_error(configured.post(CREDENTIALS_PATH, json={}), 405, "method_not_allowed")
    assert_json_error(
        configured.put(YOUTUBE_AUTHORIZE_PATH, json={}), 405, "method_not_allowed"
    )


def test_siblings_of_the_registered_paths_are_still_json_404(configured):
    for path in (
        "/api/v1/integrations/obs",
        "/api/v1/integrations/youtube",
        "/api/v1/integrations/youtube/authorize/complete/extra",
        "/api/v1/integrations/credentials/status",
    ):
        assert_json_error(configured.get(path), 404, "not_found")


def test_the_callback_page_carries_no_value_and_no_script(configured):
    _, state, _ = configured.started()
    for response in (
        configured.callback(state=state, code=AUTH_CODE),
        configured.callback(state="nope", code=AUTH_CODE),
    ):
        assert "<script" not in response.text.lower()
        assert "<a " not in response.text
        assert "http" not in response.text
        assert response.text in (page(SUCCESS_LINE), page(FAILURE_LINE))
        for marker in BANNED_EVERYWHERE + (state, AUTH_CODE, CALLBACK_PATH, CLIENT_ID):
            assert marker not in response.text, (marker, response.text)


def test_no_blocking_call_happens_on_the_event_loop(configured):
    _, state, _ = configured.started({"open_system_browser": True})
    assert configured.opener.on_loop and not any(configured.opener.on_loop)
    assert configured.callback(state=state, code=AUTH_CODE).status_code == 200
    assert configured.exchanger.on_loop and not any(configured.exchanger.on_loop)


# ------------------------------------------------------------------- sweeping leaks


def test_a_flow_of_every_answer_leaks_nothing_anywhere(tmp_path, caplog):
    """One session, every route exercised, every body and every log line searched."""
    access = open_session(tmp_path)
    answers = []
    states = []

    def note(label, response, *, allows_client_id=False, allows_state=False):
        answers.append((label, response.text, allows_client_id, allows_state))
        return response

    def start(body=None):
        response = access.authorize(body)
        assert response.status_code == 200, response.text
        url = response.json()["authorization_url"]
        states.append(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0])
        note("authorize", response, allows_client_id=True, allows_state=True)
        return states[-1]

    with caplog.at_level(logging.DEBUG):
        note("status", access.status())
        note("no-client", access.authorize())
        note("bad-json", access.set_client(client_json="{{"))
        note("client", access.set_document())
        first = start()
        access.clock[0] += 601
        note("expired", access.callback(state=first, code=AUTH_CODE))
        # This start doubles as the flow's one browser-opening request.
        second = start({"open_system_browser": True})
        note("wrong-state", access.callback(state="wrong", code=AUTH_CODE))
        note("callback", access.callback(state=second, code=AUTH_CODE))
        note("replay", access.callback(state=second, code=AUTH_CODE))
        note("status-on", access.status())
        third = start()
        note("paste", access.paste(access.pasted(third)))
        note("paste-bad", access.paste(access.pasted("wrong")))
        fourth = start()
        note("error-param", access.callback(state=fourth, error=GOOGLE_ERROR))
        note("token", access.put(STARTGG_TOKEN_PATH, json={"token": STARTGG}))
        note("token-clear", access.delete(STARTGG_TOKEN_PATH))
        note("forget", access.forget())
        note("csrf", access.put(STARTGG_TOKEN_PATH, json={"token": STARTGG}, csrf=False))
        note("anon", access.anon("GET", CREDENTIALS_PATH))
        note("404", access.get("/api/v1/integrations/obs"))
        note("405", access.post(CREDENTIALS_PATH, json={}))
        note("422", access.post(YOUTUBE_COMPLETE_PATH, json={}))
        note("huge", access.put(STARTGG_TOKEN_PATH, json={"token": STARTGG * 2000}))

    assert len(states) == 4, "one recorded state per authorization started"
    assert access.exchanger.count == 2, "the two completions that reached a code"
    assert len(access.opener.urls) == 1, "the one start that asked for a browser"
    for label, text, allows_client_id, allows_state in answers:
        for marker in BANNED_EVERYWHERE:
            assert marker not in text, (label, marker, text[:300])
        if not allows_client_id:
            assert CLIENT_ID not in text, (label, text[:300])
        if not allows_state:
            for state in states:
                assert state not in text, (label, state[:8], text[:300])
        assert str(access.data_dir) not in text, (label, text[:300])

    # Only this application's own loggers. ``httpx`` logs one INFO line per request the
    # test client makes, and a request line is a client-library artifact rather than a
    # sentence this packet wrote; what is checkable - and what this packet promises - is
    # that the server itself says nothing at all about a flow whose values are secrets.
    # The access-log exposure that line demonstrates is recorded in the packet ledger.
    ours = [
        record
        for record in caplog.records
        if record.name == "tekken_vod_helper"
        or record.name.startswith("tekken_vod_helper.")
    ]
    assert ours == [], [record.getMessage() for record in ours]
    log = "\n".join(record.getMessage() for record in ours)
    for marker in BANNED_EVERYWHERE + (CLIENT_ID,):
        assert marker not in log, marker
    for state in states:
        assert state not in log, state[:8]
    assert str(access.data_dir) not in log
