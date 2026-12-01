"""Packet 20 - the authorizer itself: the state machine, and the two real collaborators.

``tests/server/test_youtube_auth.py`` drives the same object through HTTP. This file drives
it directly, because three things can only be checked that way: the redirect-base rule on
bases no route can produce (packet 03 refuses a foreign Host header before any route runs),
the *default* code exchanger, which the route tests fake so that no test reaches a network,
and the exact refusal order inside ``complete`` - the state is matched and timed before a
client is read, before anything is exchanged, and before anything is written.

The default exchanger is exercised against a stand-in ``urlopen`` only. Nothing here opens a
socket, and no test writes a credential file: the provider is always the in-memory one, and
the legacy target names come from ``windows_credentials`` rather than being retyped.
"""

import ast
import inspect
import json
import urllib.error
import urllib.parse
import urllib.request

import pytest

from tekken_vod_helper import windows_credentials as wc
from tekken_vod_helper import youtube_client as yc
from tekken_vod_helper.services import youtube_auth as auth
from tekken_vod_helper.services.credentials import (
    CredentialStore,
    CredentialStoreError,
    MemoryCredentialProvider,
)

CLIENT_ID = "SECRET-CLIENT-ID-7a8b9c.apps.googleusercontent.com"
CLIENT_SECRET = "SECRET-CLIENT-SECRET-1d2e3f"
REFRESH_TOKEN = "SECRET-REFRESH-TOKEN-6b5a4c"
AUTH_CODE = "SECRET-AUTH-CODE-9z8y7x"
CREDENTIAL_PATH = "/home/operator/.config/tvh/credentials.json"
NOW = 1_700_000_000.0

TARGETS = (
    wc.TARGET_STARTGG_TOKEN,
    wc.TARGET_YOUTUBE_CLIENT_ID,
    wc.TARGET_YOUTUBE_CLIENT_SECRET,
    wc.TARGET_YOUTUBE_REFRESH_TOKEN,
)

BANNED = (CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, AUTH_CODE, CREDENTIAL_PATH)

CLIENT_ONLY = {
    wc.TARGET_YOUTUBE_CLIENT_ID: CLIENT_ID,
    wc.TARGET_YOUTUBE_CLIENT_SECRET: CLIENT_SECRET,
}


class RecordingExchanger:
    def __init__(self, token=REFRESH_TOKEN):
        self.token = token
        self.calls = []

    def __call__(self, code, redirect_uri, client):
        self.calls.append((code, redirect_uri, client.client_id, client.client_secret))
        return self.token


def built(provider_values=None, **kwargs):
    """An authorizer over a store that already holds a client, with a fake clock."""
    provider = MemoryCredentialProvider(dict(CLIENT_ONLY, **(provider_values or {})))
    store = CredentialStore(provider)
    clock = kwargs.pop("clock", [NOW])
    kwargs.setdefault("token_exchanger", RecordingExchanger())
    authorizer = auth.YouTubeAuthorizer(
        store, clock=(lambda: clock[0]) if isinstance(clock, list) else clock, **kwargs
    )
    return authorizer, store, provider, clock


def started_state(authorizer, base="127.0.0.1:8745"):
    """Starts one authorization and returns ``(state, AuthorizationStart)``."""
    started = authorizer.start(base)
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(started.authorization_url).query)
    return query["state"][0], started


def pasted_url(state, **params):
    query = urllib.parse.urlencode(dict({"state": state}, **params))
    return f"http://127.0.0.1:8745/?{query}"


# ---------------------------------------------------------------- the redirect base


@pytest.mark.parametrize(
    "base,expected_authority",
    [
        ("127.0.0.1:8745", "http://127.0.0.1:8745"),
        ("localhost:8745", "http://localhost:8745"),
        ("LOCALHOST:8745", "http://localhost:8745"),
        ("[::1]:8745", "http://[::1]:8745"),
        ("[::1]", "http://[::1]"),
        ("http://127.0.0.1:8745", "http://127.0.0.1:8745"),
        ("http://127.0.0.1:8745/", "http://127.0.0.1:8745"),
        ("http://localhost:8745/", "http://localhost:8745"),
        ("127.0.0.1", "http://127.0.0.1"),
    ],
)
def test_every_loopback_spelling_answers_with_this_servers_own_callback(base, expected_authority):
    authorizer, _, _, _ = built()
    assert authorizer.redirect_uri(base) == expected_authority + auth.CALLBACK_PATH


@pytest.mark.parametrize(
    "base",
    [
        "example.com:8745",
        "10.0.0.5:8745",
        "192.168.0.9:8745",
        "0.0.0.0:8745",
        "tvh.local",
        "127.0.0.1.evil.example",
        "evil.127.0.0.1",
        "http://evil.example/",
        "http://127.0.0.1:8745/api/v1",
        "http://127.0.0.1:8745/?state=x",
        "http://127.0.0.1:8745#x",
        "http://u:p@127.0.0.1:8745",
        "127.0.0.1:87x",
        "[::1]x",
        "::1",
        "",
        "   ",
        "//",
    ],
)
def test_anything_that_is_not_a_bare_loopback_host_is_remote_authorization(base):
    authorizer, _, _, _ = built()
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.redirect_uri(base)
    assert refused.value.status == 409
    assert refused.value.code == "remote_authorization_unavailable"
    assert refused.value.message == (
        "This server authorizes YouTube only over the local loopback address."
    )
    for marker in BANNED:
        assert marker not in refused.value.message


def test_a_refused_start_stores_no_pending_state():
    authorizer, _, _, _ = built()
    with pytest.raises(auth.AuthorizationError):
        authorizer.start("example.com:8745")
    assert authorizer.token_exchanger.calls == []
    # And a later loopback start still works: the refusal wrote nothing down.
    state, _ = started_state(authorizer)
    authorizer.complete(state, AUTH_CODE)
    assert len(authorizer.token_exchanger.calls) == 1


# --------------------------------------------------------------------- starting


def test_start_needs_a_client_and_names_that_as_its_own_code():
    empty = auth.YouTubeAuthorizer(
        CredentialStore(MemoryCredentialProvider()), clock=lambda: NOW
    )
    with pytest.raises(auth.AuthorizationError) as refused:
        empty.start("127.0.0.1:8745")
    assert refused.value.status == 409
    assert refused.value.code == "youtube_client_missing"
    assert refused.value.message == "Store a YouTube OAuth client first."
    assert refused.value.__cause__ is None


def test_the_link_carries_the_managed_scope_and_an_offline_consent_prompt():
    authorizer, _, _, _ = built()
    started = authorizer.start("127.0.0.1:8745")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(started.authorization_url).query)
    assert started.authorization_url.startswith(f"{yc.AUTH_URL}?")
    assert query["scope"] == [yc.MANAGE_SCOPE]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [
        f"http://127.0.0.1:8745{auth.CALLBACK_PATH}"
    ]
    assert started.expires_at == NOW + auth.PENDING_SECONDS


def test_the_state_is_at_least_128_bits_and_never_a_repetition():
    authorizer, _, _, _ = built()
    states = {started_state(authorizer)[0] for _ in range(40)}
    assert len(states) == 40
    for state in states:
        assert len(state) >= 22, state  # 128 bits of base64url is 22 characters
        assert all(marker not in state for marker in "+/=")


def test_only_one_authorization_is_pending_and_a_new_start_spends_the_old_one():
    authorizer, _, _, _ = built()
    first, _ = started_state(authorizer)
    second, _ = started_state(authorizer)
    assert first != second
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(first, AUTH_CODE)
    assert refused.value.code == "authorization_state_invalid"
    authorizer.complete(second, AUTH_CODE)
    assert len(authorizer.token_exchanger.calls) == 1


def test_the_authorizer_never_opens_a_browser_unless_asked():
    calls = []
    authorizer, _, _, _ = built(browser_opener=calls.append)
    authorizer.start("127.0.0.1:8745")
    assert calls == []
    started = authorizer.start("127.0.0.1:8745", open_browser=True)
    assert calls == [started.authorization_url]


def test_an_opener_that_raises_is_reported_without_a_reason():
    def boom(url):
        raise OSError(CREDENTIAL_PATH)

    authorizer, _, _, _ = built(browser_opener=boom)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.start("127.0.0.1:8745", open_browser=True)
    assert refused.value.code == "authorization_failed"
    assert CREDENTIAL_PATH not in refused.value.message
    assert refused.value.__cause__ is None


# ------------------------------------------------------------------- completing


def test_the_state_is_matched_before_the_client_is_read_or_anything_exchanged():
    """The refusal order, measured by watching the provider rather than reading the code."""

    class WatchingProvider(MemoryCredentialProvider):
        def __init__(self, values=None):
            super().__init__(values)
            self.reads = []

        def read(self, target):
            self.reads.append(target)
            return super().read(target)

    provider = WatchingProvider(dict(CLIENT_ONLY))
    exchanger = RecordingExchanger()
    authorizer = auth.YouTubeAuthorizer(
        CredentialStore(provider), token_exchanger=exchanger, clock=lambda: NOW
    )
    started = authorizer.start("127.0.0.1:8745")
    state = urllib.parse.parse_qs(
        urllib.parse.urlsplit(started.authorization_url).query
    )["state"][0]
    provider.reads.clear()

    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete("wrong-" + state, AUTH_CODE)
    assert refused.value.code == "authorization_state_invalid"
    assert provider.reads == [], "a wrong state may not even look at the client"
    assert exchanger.calls == []


def test_an_unknown_state_and_no_state_at_all_get_the_same_answer():
    authorizer, _, _, _ = built()
    started_state(authorizer)
    answers = []
    for state in (None, "", "guessed", " "):
        with pytest.raises(auth.AuthorizationError) as refused:
            authorizer.complete(state, AUTH_CODE)
        answers.append(refused.value.code)
    assert set(answers) == {"authorization_state_invalid"}
    assert authorizer.token_exchanger.calls == []


def test_the_exchanger_is_handed_the_code_the_redirect_and_the_stored_client():
    authorizer, _, _, _ = built()
    state, _ = started_state(authorizer, "localhost:8745")
    authorizer.complete(state, AUTH_CODE)
    assert authorizer.token_exchanger.calls == [
        (
            AUTH_CODE,
            f"http://localhost:8745{auth.CALLBACK_PATH}",
            CLIENT_ID,
            CLIENT_SECRET,
        )
    ]


def test_a_successful_completion_writes_only_the_refresh_target():
    authorizer, _, provider, _ = built()
    state, _ = started_state(authorizer)
    authorizer.complete(state, AUTH_CODE)
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN
    assert sorted(provider.read(target) is not None for target in TARGETS) == [
        False,
        True,
        True,
        True,
    ]
    assert provider.read(wc.TARGET_STARTGG_TOKEN) is None


def test_a_replay_is_invalid_and_a_second_exchange_never_happens():
    authorizer, _, provider, _ = built()
    state, _ = started_state(authorizer)
    authorizer.complete(state, AUTH_CODE)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    assert refused.value.code == "authorization_state_invalid"
    assert len(authorizer.token_exchanger.calls) == 1
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN


def test_a_completion_can_be_driven_from_the_pasted_address_alone():
    authorizer, _, provider, _ = built()
    state, _ = started_state(authorizer)
    authorizer.complete_redirect_url(pasted_url(state, code=AUTH_CODE))
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a url",
        "http://127.0.0.1:8745/",
        "http://127.0.0.1:8745/?code=only-a-code",
        "http://127.0.0.1:8745/?state=",
        "http://127.0.0.1:8745/?nope=1",
        "http://example.com/?state=x&code=y",
    ],
)
def test_a_pasted_address_that_carries_no_usable_state_is_refused(url):
    authorizer, _, provider, _ = built()
    started_state(authorizer)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete_redirect_url(url)
    assert refused.value.code == "authorization_state_invalid"
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    assert authorizer.token_exchanger.calls == []


def test_expiry_is_bounded_by_the_deadline_the_start_answered():
    authorizer, _, provider, clock = built()
    state, started = started_state(authorizer)
    clock[0] = started.expires_at - 0.5
    authorizer.complete(state, AUTH_CODE)
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN

    clock[0] = NOW
    state, started = started_state(authorizer)
    clock[0] = started.expires_at
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    assert refused.value.code == "authorization_expired"
    assert len(authorizer.token_exchanger.calls) == 1, "the deadline never exchanged"


def test_an_expired_state_refuses_forever_without_changing_anything():
    authorizer, _, provider, clock = built()
    provider.write(wc.TARGET_YOUTUBE_REFRESH_TOKEN, "the-previous-token")
    state, started = started_state(authorizer)
    clock[0] = started.expires_at + 1
    for _ in range(3):
        with pytest.raises(auth.AuthorizationError) as refused:
            authorizer.complete(state, AUTH_CODE)
        assert refused.value.code == "authorization_expired"
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == "the-previous-token"
    assert authorizer.token_exchanger.calls == []


def test_the_pending_lifetime_is_injectable():
    authorizer, _, _, clock = built(pending_seconds=1.0)
    state, started = started_state(authorizer)
    assert started.expires_at == NOW + 1
    clock[0] = NOW + 2
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    assert refused.value.code == "authorization_expired"


@pytest.mark.parametrize("error", ["access_denied", "consent_required", "invalid_scope", ""])
def test_a_google_error_consumes_the_state_and_stores_nothing(error):
    authorizer, _, provider, _ = built()
    state, _ = started_state(authorizer)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, None, error=error)
    assert refused.value.code == "authorization_failed"
    assert refused.value.message == "YouTube did not complete the authorization."
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    assert authorizer.token_exchanger.calls == []
    # Spent: the same state is now simply not the pending one.
    with pytest.raises(auth.AuthorizationError) as again:
        authorizer.complete(state, AUTH_CODE)
    assert again.value.code == "authorization_state_invalid"


def test_a_matched_state_with_neither_code_nor_error_fails_after_spending_it():
    authorizer, _, provider, _ = built()
    state, _ = started_state(authorizer)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, None)
    assert refused.value.code == "authorization_failed"
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    assert authorizer.token_exchanger.calls == []


def test_a_state_is_spent_even_when_the_client_has_vanished():
    """Single use means single use: a refusal after the match cannot be retried."""
    authorizer, _, provider, _ = built()
    state, _ = started_state(authorizer)
    provider.delete(wc.TARGET_YOUTUBE_CLIENT_SECRET)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    assert refused.value.code == "youtube_client_missing"
    provider.write(wc.TARGET_YOUTUBE_CLIENT_SECRET, CLIENT_SECRET)
    with pytest.raises(auth.AuthorizationError) as again:
        authorizer.complete(state, AUTH_CODE)
    assert again.value.code == "authorization_state_invalid"
    assert authorizer.token_exchanger.calls == []


@pytest.mark.parametrize(
    "exchanger",
    [
        lambda *args: (_ for _ in ()).throw(RuntimeError(f"nope: {CREDENTIAL_PATH}")),
        lambda *args: (_ for _ in ()).throw(urllib.error.URLError("unreachable")),
        lambda *args: "",
        lambda *args: None,
        lambda *args: 42,
    ],
)
def test_every_exchange_failure_stops_at_one_fixed_message(exchanger):
    authorizer, _, provider, _ = built()
    authorizer.token_exchanger = exchanger
    state, _ = started_state(authorizer)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    error = refused.value
    assert (error.status, error.code) == (409, "authorization_failed")
    assert error.message == "YouTube did not complete the authorization."
    assert error.__cause__ is None
    for marker in BANNED:
        assert marker not in error.message
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None


def test_an_authorizers_own_error_keeps_its_own_code():
    authorizer, _, _, _ = built()
    authorizer.token_exchanger = lambda *args: (_ for _ in ()).throw(
        auth.AuthorizationError(409, "authorization_expired", "fixed text")
    )
    state, _ = started_state(authorizer)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    assert refused.value.code == "authorization_expired"


def test_a_provider_that_refuses_the_write_becomes_authorization_failed():
    class RefusingWrite(CredentialStore):
        def write_youtube_refresh_token(self, token):
            raise CredentialStoreError(f"refused at {CREDENTIAL_PATH} for {REFRESH_TOKEN}")

    authorizer = auth.YouTubeAuthorizer(
        RefusingWrite(MemoryCredentialProvider(dict(CLIENT_ONLY))),
        token_exchanger=RecordingExchanger(),
        clock=lambda: NOW,
    )
    state, _ = started_state(authorizer)
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    error = refused.value
    assert (error.status, error.code) == (409, "authorization_failed")
    assert error.message == "YouTube did not complete the authorization."
    assert error.__cause__ is None
    for marker in BANNED:
        assert marker not in error.message


def test_a_store_that_cannot_be_read_refuses_the_start_too():
    """A provider error is not reportable as "nothing configured"."""

    class Unreadable(CredentialStore):
        def read_youtube_client(self):
            raise CredentialStoreError()

    authorizer = auth.YouTubeAuthorizer(Unreadable(), clock=lambda: NOW)
    with pytest.raises(CredentialStoreError) as refused:
        authorizer.start("127.0.0.1:8745")
    assert str(refused.value) == "The credential store refused that change."
    for marker in BANNED:
        assert marker not in str(refused.value)


# --------------------------------------------------------------------- forgetting


def test_forgetting_takes_the_refresh_token_and_the_pending_state():
    authorizer, _, provider, _ = built()
    provider.write(wc.TARGET_YOUTUBE_REFRESH_TOKEN, REFRESH_TOKEN)
    state, _ = started_state(authorizer)
    authorizer.forget()
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) is None
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    assert refused.value.code == "authorization_state_invalid"


def test_forgetting_clears_the_pending_state_even_when_the_store_refuses():
    class RefusingDelete(CredentialStore):
        def delete_youtube_refresh_token(self):
            raise CredentialStoreError("no")

    values = dict(CLIENT_ONLY)
    values[wc.TARGET_YOUTUBE_REFRESH_TOKEN] = REFRESH_TOKEN
    authorizer = auth.YouTubeAuthorizer(
        RefusingDelete(MemoryCredentialProvider(values)), clock=lambda: NOW
    )
    state, _ = started_state(authorizer)
    with pytest.raises(CredentialStoreError):
        authorizer.forget()
    with pytest.raises(auth.AuthorizationError) as refused:
        authorizer.complete(state, AUTH_CODE)
    assert refused.value.code == "authorization_state_invalid"


def test_forgetting_twice_is_quiet():
    authorizer, _, _, _ = built()
    authorizer.forget()
    authorizer.forget()


# --------------------------------------------------------------- the default helpers


def the_form_sent(monkeypatch, answer_body, status_error=None):
    """Runs the default exchanger against a stand-in ``urlopen`` and reports the request."""
    sent = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def read(self):
            return answer_body

    def fake_urlopen(request, timeout=None):
        sent.append((request.full_url, request.get_method(), request.data, timeout))
        if status_error is not None:
            raise status_error
        return Answer()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return sent


def client_half():
    return auth.YouTubeClient(client_id=CLIENT_ID, client_secret=CLIENT_SECRET)


def test_the_default_exchanger_posts_once_to_the_token_url_with_a_bounded_timeout(monkeypatch):
    body = json.dumps({"access_token": "x", "refresh_token": REFRESH_TOKEN}).encode()
    sent = the_form_sent(monkeypatch, body)
    token = auth.exchange_code(
        AUTH_CODE, "http://127.0.0.1:8745" + auth.CALLBACK_PATH, client_half()
    )
    assert token == REFRESH_TOKEN
    assert len(sent) == 1
    url, method, data, timeout = sent[0]
    assert url == yc.TOKEN_URL
    assert method == "POST"
    assert timeout == auth.TOKEN_TIMEOUT_SECONDS > 0
    assert dict(urllib.parse.parse_qsl(data.decode("utf-8"))) == {
        "code": AUTH_CODE,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uri": "http://127.0.0.1:8745" + auth.CALLBACK_PATH,
        "grant_type": "authorization_code",
    }


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"access_token": "only-an-access-token"}).encode(),
        json.dumps({"error": "invalid_grant"}).encode(),
        json.dumps({"refresh_token": ""}).encode(),
        json.dumps({"refresh_token": "   "}).encode(),
        b"not json",
        json.dumps([]).encode(),
        b"",
    ],
)
def test_the_default_exchanger_refuses_any_answer_without_a_refresh_token(monkeypatch, body):
    the_form_sent(monkeypatch, body)
    with pytest.raises(auth.AuthorizationError) as refused:
        auth.exchange_code("c", "http://127.0.0.1/x", client_half())
    assert (refused.value.status, refused.value.code) == (409, "authorization_failed")
    for marker in BANNED:
        assert marker not in refused.value.message


def test_the_default_exchanger_swallows_a_transport_failure_completely(monkeypatch):
    failure = urllib.error.HTTPError(
        yc.TOKEN_URL, 400, f"Bad Request for {CLIENT_SECRET}", {}, None
    )
    the_form_sent(monkeypatch, b"", status_error=failure)
    with pytest.raises(auth.AuthorizationError) as refused:
        auth.exchange_code(AUTH_CODE, "http://127.0.0.1/x", client_half())
    error = refused.value
    assert (error.status, error.code) == (409, "authorization_failed")
    assert error.__cause__ is None
    for marker in BANNED:
        assert marker not in error.message


def test_the_default_exchanger_writes_nothing_itself(monkeypatch):
    """The whole point of not calling the legacy helper: the store stays the only writer."""
    body = json.dumps({"refresh_token": REFRESH_TOKEN}).encode()
    sent = the_form_sent(monkeypatch, body)
    store = CredentialStore(MemoryCredentialProvider(dict(CLIENT_ONLY)))
    authorizer = auth.YouTubeAuthorizer(store, clock=lambda: NOW)
    assert authorizer.token_exchanger is auth.exchange_code
    auth.exchange_code(AUTH_CODE, "http://127.0.0.1/x", client_half())
    assert len(sent) == 1
    assert store.read_youtube_refresh_token() is None


def _called_and_named(tree):
    """Every attribute name the module reaches for, from its syntax tree."""
    names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    return names


def test_the_module_avoids_the_legacy_writer_that_stores_around_the_provider():
    """The store is the only writer, so the helper that writes by itself is never named."""
    tree = ast.parse(inspect.getsource(auth))
    names = _called_and_named(tree)
    assert "exchange_code_for_refresh_token" not in names, sorted(names)
    assert "write_youtube_refresh_token" in names
    assert {"authorization_url", "TOKEN_URL", "MANAGE_SCOPE"} <= names
    assert not hasattr(auth, "windows_credentials")
    imported = {
        (alias.name if isinstance(node, ast.Import) else node.module) or ""
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert {"webbrowser", "urllib.request"} <= imported, imported
    assert not [name for name in imported if "windows_credentials" in name], imported


def test_the_default_opener_is_the_system_browser(monkeypatch):
    opened = []
    monkeypatch.setattr(auth.webbrowser, "open", lambda url: opened.append(url) or True)
    store = CredentialStore(MemoryCredentialProvider(dict(CLIENT_ONLY)))
    authorizer = auth.YouTubeAuthorizer(store, clock=lambda: NOW)
    assert authorizer.browser_opener is auth.open_in_browser
    started = authorizer.start("127.0.0.1:8745", open_browser=True)
    assert opened == [started.authorization_url]


def test_the_module_never_logs_a_value():
    """No logger is configured here at all, which is the strongest version of this rule."""
    import logging

    assert not [
        name
        for name in vars(auth)
        if isinstance(getattr(auth, name), logging.Logger)
    ]
    source = open(auth.__file__, encoding="utf-8").read()
    assert "logger" not in source
    assert "print(" not in source


# ---------------------------------------------------------------- parsing the paste


@pytest.mark.parametrize(
    "url,expected",
    [
        ("http://127.0.0.1:8/?state=S&code=C", ("S", "C", None)),
        (
            "http://127.0.0.1:8/?state=S&error=access_denied",
            ("S", None, "access_denied"),
        ),
        ("http://127.0.0.1:8/?code=C", (None, "C", None)),
        ("http://127.0.0.1:8/", (None, None, None)),
        ("", (None, None, None)),
        ("nonsense", (None, None, None)),
        ("http://127.0.0.1:8/?state=S&state=T&code=C", ("S", "C", None)),
        ("http://127.0.0.1:8/?state=S&code=C#fragment", ("S", "C", None)),
        ("http://127.0.0.1:8/?state=%2F%3D%2B&code=%20", ("/=+", " ", None)),
    ],
)
def test_parse_redirect_url_reads_the_query_and_judges_nothing(url, expected):
    assert auth.parse_redirect_url(url) == expected


def test_the_module_names_the_codes_the_contract_freezes():
    assert (
        auth.STATE_INVALID,
        auth.EXPIRED,
        auth.FAILED,
        auth.CLIENT_MISSING,
        auth.REMOTE_UNAVAILABLE,
    ) == (
        "authorization_state_invalid",
        "authorization_expired",
        "authorization_failed",
        "youtube_client_missing",
        "remote_authorization_unavailable",
    )
    assert auth.CALLBACK_PATH == "/api/v1/integrations/youtube/callback"
    assert auth.PENDING_SECONDS == 600.0
    assert auth.STATE_BYTES * 8 >= 128
