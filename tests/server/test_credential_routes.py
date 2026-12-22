"""Packet 20 - the credential routes: what a store that cannot serve is allowed to say.

``tests/server/test_youtube_auth.py`` drives this family over an injected in-memory
provider that always works. This file drives it over the providers that do not, because
that is where a credential route is tempted to talk: a legacy provider whose
``CredentialError`` text is a filesystem path, and an unavailable provider that refuses
every write. Both are answered ``503 credentials_unavailable`` with one fixed sentence,
and both are checked for that sentence's contents rather than for its code alone.

Three further things are pinned here:

* the off-Windows legacy provider really is the shared file, at the route level - a token
  stored over HTTP is read back by ``windows_credentials`` itself, and the file keeps mode
  600;
* every store access happens in a worker thread, so a slow credential store cannot stall
  the event loop (the recorder asserts no event loop is running where it ran);
* capabilities gained no flag in this packet: ``/api/v1/capabilities`` still answers
  exactly the four features it answered before, and the credentials route is the answer.
"""

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from tekken_vod_helper import windows_credentials as wc
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.services.credentials import (
    CredentialStore,
    CredentialStoreError,
    LegacyCredentialProvider,
    MemoryCredentialProvider,
    UnavailableCredentialProvider,
)

HOST = "127.0.0.1:8746"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL
BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
CAPABILITIES_PATH = "/api/v1/capabilities"
BOOTSTRAP_TOKEN = "packet-20-routes-8Pq4Pv6Xn2Rb9Tz1"
SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"

CREDENTIALS_PATH = "/api/v1/integrations/credentials"
STARTGG_TOKEN_PATH = "/api/v1/integrations/startgg/token"
YOUTUBE_CLIENT_PATH = "/api/v1/integrations/youtube/client"
YOUTUBE_AUTHORIZE_PATH = "/api/v1/integrations/youtube/authorize"
YOUTUBE_COMPLETE_PATH = YOUTUBE_AUTHORIZE_PATH + "/complete"
YOUTUBE_AUTHORIZATION_PATH = "/api/v1/integrations/youtube/authorization"

MUTATIONS = (
    ("PUT", STARTGG_TOKEN_PATH, {"token": "csrf-probe"}),
    ("DELETE", STARTGG_TOKEN_PATH, None),
    ("PUT", YOUTUBE_CLIENT_PATH, {"client_id": "a", "client_secret": "b"}),
    ("POST", YOUTUBE_AUTHORIZE_PATH, {}),
    ("POST", YOUTUBE_COMPLETE_PATH, {"redirect_url": f"{BASE_URL}/?state=s"}),
    ("DELETE", YOUTUBE_AUTHORIZATION_PATH, None),
)

TOKEN = "SECRET-STARTGG-TOKEN-2b3c4d"
CLIENT_ID = "SECRET-CLIENT-ID-5e6f70.apps.googleusercontent.com"
CLIENT_SECRET = "SECRET-CLIENT-SECRET-8a9b0c"

UNAVAILABLE_MESSAGE = "The credential store is unavailable."


def loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class ThreadRecordingProvider(MemoryCredentialProvider):
    """The in-memory provider, reporting whether each call ran on an event loop."""

    def __init__(self, values=None):
        super().__init__(values)
        self.on_loop = []

    def read(self, target):
        self.on_loop.append(loop_running())
        return super().read(target)

    def write(self, target, value):
        self.on_loop.append(loop_running())
        return super().write(target, value)

    def delete(self, target):
        self.on_loop.append(loop_running())
        return super().delete(target)


class LoudFailureProvider(MemoryCredentialProvider):
    """A provider that fails the way the legacy file store fails: a path in the text."""

    kind = "loud"

    def __init__(self, message):
        super().__init__()
        self.message = message

    def read(self, target):
        raise wc.CredentialError(self.message)

    def write(self, target, value):
        raise wc.CredentialError(self.message)

    def delete(self, target):
        raise wc.CredentialError(self.message)


class Access:
    def __init__(self, app, client, csrf, data_dir):
        self.app = app
        self.client = client
        self.csrf = csrf
        self.data_dir = data_dir

    def call(self, method, path, body=None, csrf=True):
        headers = {"Origin": ORIGIN}
        if csrf:
            headers[CSRF_HEADER] = self.csrf
        return self.client.request(
            method, path, headers=headers, json=body if body is not None else None
        )

    def get(self, path):
        return self.client.get(path, headers={"Origin": ORIGIN})

    def status(self):
        return self.get(CREDENTIALS_PATH)

    def provider(self):
        return self.app.state.credentials.provider

    def quiet(self, label, response):
        text = response.text + json.dumps(dict(response.headers))
        for marker in (TOKEN, CLIENT_ID, CLIENT_SECRET, str(self.data_dir), "/tmp/",
                       "TekkenVodHelper:", "credentials.json", BOOTSTRAP_TOKEN):
            assert marker not in text, (label, marker, text[:300])
        return text


def build(tmp_path: Path, provider, *, credential_file: Path | None = None):
    """A real application over one injected provider, bootstrapped and ready."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            bootstrap_token=BOOTSTRAP_TOKEN,
            credential_provider=provider,
        )
    )
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    started = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert started.status_code == 303, started.text
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(app, client, session.json()["csrf_token"], data_dir)


def assert_json_error(response, status_code: int, code: str) -> dict:
    assert response.status_code == status_code, (response.status_code, response.text)
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert body["retryable"] is False
    return body


# ------------------------------------------------------------- an unusable store


def test_an_unavailable_provider_answers_the_status_as_available_but_empty(tmp_path):
    access = build(tmp_path, UnavailableCredentialProvider())
    response = access.status()
    assert response.status_code == 200, response.text
    assert response.json() == {
        "provider_kind": "unavailable",
        "startgg_token": False,
        "youtube_client": False,
        "youtube_authorized": False,
    }
    access.quiet("unavailable status", response)


#: What each mutation answers when the provider cannot serve. The point of the tables is
#: the entries that are *not* 503: a completion whose state was never started is refused
#: by the state machine before the store is reached at all, and a provider whose reads
#: merely return ``None`` is an empty store rather than an unavailable one - its clears
#: and its deletes have nothing to refuse.
UNAVAILABLE_ANSWERS = {
    ("PUT", STARTGG_TOKEN_PATH): (503, "credentials_unavailable"),
    ("DELETE", STARTGG_TOKEN_PATH): (200, None),
    ("PUT", YOUTUBE_CLIENT_PATH): (503, "credentials_unavailable"),
    ("POST", YOUTUBE_AUTHORIZE_PATH): (409, "youtube_client_missing"),
    ("POST", YOUTUBE_COMPLETE_PATH): (409, "authorization_state_invalid"),
    ("DELETE", YOUTUBE_AUTHORIZATION_PATH): (200, None),
}

LOUD_ANSWERS = {
    ("PUT", STARTGG_TOKEN_PATH): (503, "credentials_unavailable"),
    ("DELETE", STARTGG_TOKEN_PATH): (503, "credentials_unavailable"),
    ("PUT", YOUTUBE_CLIENT_PATH): (503, "credentials_unavailable"),
    ("POST", YOUTUBE_AUTHORIZE_PATH): (503, "credentials_unavailable"),
    ("POST", YOUTUBE_COMPLETE_PATH): (409, "authorization_state_invalid"),
    ("DELETE", YOUTUBE_AUTHORIZATION_PATH): (503, "credentials_unavailable"),
}

BODIES = {(method, path): body for method, path, body in MUTATIONS}


def answer_each_mutation(access, table, *, forbid=()):
    for (method, path), (status_code, code) in table.items():
        response = access.call(method, path, BODIES[(method, path)])
        assert response.status_code == status_code, (method, path, response.text)
        assert response.headers["content-type"].startswith("application/json")
        if code is None:
            assert set(response.json()) == {
                "provider_kind",
                "startgg_token",
                "youtube_client",
                "youtube_authorized",
            }, (method, path, response.text)
        else:
            assert response.json()["code"] == code, (method, path, response.text)
            assert isinstance(response.json()["message"], str)
        for marker in forbid:
            assert marker not in response.text, (method, path, marker, response.text[:300])
        access.quiet(f"{method} {path}", response)


def test_an_unavailable_provider_answers_503_only_where_a_write_was_refused(tmp_path):
    access = build(tmp_path, UnavailableCredentialProvider())
    answer_each_mutation(access, UNAVAILABLE_ANSWERS)
    for method, path in (("PUT", STARTGG_TOKEN_PATH), ("PUT", YOUTUBE_CLIENT_PATH)):
        detail = assert_json_error(
            access.call(method, path, BODIES[(method, path)]),
            503,
            "credentials_unavailable",
        )
        assert detail["message"] == UNAVAILABLE_MESSAGE, method
    assert access.status().json()["startgg_token"] is False


def test_a_refused_write_stores_nothing(tmp_path):
    provider = UnavailableCredentialProvider()
    access = build(tmp_path, provider)
    access.call("PUT", STARTGG_TOKEN_PATH, {"token": TOKEN})
    access.call(
        "PUT", YOUTUBE_CLIENT_PATH, {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
    )
    assert provider.read(wc.TARGET_STARTGG_TOKEN) is None
    assert provider.read(wc.TARGET_YOUTUBE_CLIENT_ID) is None
    assert access.status().json() == {
        "provider_kind": "unavailable",
        "startgg_token": False,
        "youtube_client": False,
        "youtube_authorized": False,
    }


def test_a_store_that_names_a_path_in_its_error_never_repeats_it(tmp_path):
    loud = (
        f"{tmp_path / 'credentials.json'} is readable by other users; "
        f"run chmod 600 on it (token={TOKEN})"
    )
    access = build(tmp_path, LoudFailureProvider(loud))

    status = access.status()
    detail = assert_json_error(status, 503, "credentials_unavailable")
    assert detail["message"] == UNAVAILABLE_MESSAGE
    assert loud not in status.text
    access.quiet("loud status", status)

    answer_each_mutation(access, LOUD_ANSWERS, forbid=(TOKEN, "chmod", "credentials.json"))


def test_a_store_failure_is_still_a_store_failure_after_a_start_was_made(tmp_path):
    provider = MemoryCredentialProvider(
        {wc.TARGET_YOUTUBE_CLIENT_ID: CLIENT_ID, wc.TARGET_YOUTUBE_CLIENT_SECRET: CLIENT_SECRET}
    )
    access = build(tmp_path, provider)
    assert access.call("POST", YOUTUBE_AUTHORIZE_PATH, {}).status_code == 200
    provider.read = lambda target: (_ for _ in ()).throw(
        wc.CredentialError(f"{tmp_path / 'credentials.json'} unreadable")
    )
    assert_json_error(access.status(), 503, "credentials_unavailable")
    assert_json_error(
        access.call("DELETE", YOUTUBE_AUTHORIZATION_PATH), 503, "credentials_unavailable"
    )


# ------------------------------------------------- the legacy file, over HTTP


def test_a_token_stored_over_http_is_the_legacy_files_own_token(tmp_path, monkeypatch):
    """The route and the desktop app are the same file, asserted through the real module."""
    credential_file = tmp_path / "shared" / "credentials.json"
    monkeypatch.setenv(wc.CREDENTIALS_FILE_ENV, str(credential_file))
    access = build(tmp_path, LegacyCredentialProvider())

    assert access.status().json()["provider_kind"] == "file"
    stored = access.call("PUT", STARTGG_TOKEN_PATH, {"token": TOKEN})
    assert stored.status_code == 200, stored.text
    assert stored.json()["startgg_token"] is True
    access.quiet("legacy write", stored)

    assert wc.read_credential(wc.TARGET_STARTGG_TOKEN) == TOKEN
    assert json.loads(credential_file.read_text(encoding="utf-8")) == {
        wc.TARGET_STARTGG_TOKEN: TOKEN
    }
    assert stat.S_IMODE(os.stat(credential_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(credential_file.parent).st_mode) == 0o700

    wc.write_credential(wc.TARGET_STARTGG_TOKEN, "written-by-the-legacy-app")
    assert access.status().json()["startgg_token"] is True

    cleared = access.call("DELETE", STARTGG_TOKEN_PATH)
    assert cleared.status_code == 200, cleared.text
    assert wc.read_credential(wc.TARGET_STARTGG_TOKEN) is None
    assert access.status().json()["startgg_token"] is False


def test_a_client_document_stored_over_http_reaches_both_legacy_targets(tmp_path, monkeypatch):
    credential_file = tmp_path / "shared" / "credentials.json"
    monkeypatch.setenv(wc.CREDENTIALS_FILE_ENV, str(credential_file))
    access = build(tmp_path, LegacyCredentialProvider())
    document = json.dumps({"installed": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}})
    response = access.call("PUT", YOUTUBE_CLIENT_PATH, {"client_json": document})
    assert response.status_code == 200, response.text
    assert response.json()["youtube_client"] is True
    assert wc.read_credential(wc.TARGET_YOUTUBE_CLIENT_ID) == CLIENT_ID
    assert wc.read_credential(wc.TARGET_YOUTUBE_CLIENT_SECRET) == CLIENT_SECRET
    access.quiet("legacy client write", response)
    assert access.status().json()["youtube_authorized"] is False


# ------------------------------------------------------ nothing blocks the loop


def test_every_store_access_runs_off_the_event_loop(tmp_path):
    provider = ThreadRecordingProvider()
    access = build(tmp_path, provider)
    access.status()
    access.call("PUT", STARTGG_TOKEN_PATH, {"token": TOKEN})
    access.call("PUT", YOUTUBE_CLIENT_PATH, {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET})
    access.call("POST", YOUTUBE_AUTHORIZE_PATH, {})
    access.call("DELETE", YOUTUBE_AUTHORIZATION_PATH)
    access.call("DELETE", STARTGG_TOKEN_PATH)
    assert provider.on_loop, "the provider was never reached"
    assert not any(provider.on_loop), "no credential access may run on the event loop"


def test_the_provider_is_reached_once_per_target_and_never_cached(tmp_path):
    provider = ThreadRecordingProvider()
    access = build(tmp_path, provider)
    reads = len(provider.on_loop)
    access.status()
    assert len(provider.on_loop) == reads + 4, "four targets, four reads, one status"


# ------------------------------------------------------------------ capabilities


def test_the_credentials_route_is_the_answer_and_capabilities_gained_no_flag(tmp_path):
    access = build(tmp_path, MemoryCredentialProvider())
    body = access.get(CAPABILITIES_PATH).json()
    assert set(body) == {"mode", "features", "has_roots"}
    assert set(body["features"]) == {"project", "editing", "jobs", "file_grants"}
    assert body["mode"] == "server"
