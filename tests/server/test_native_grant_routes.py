"""The native-grant route: the shell's key, the path policy, and the grant it mints.

Everything here drives a real application from :func:`create_app` through Starlette's
``TestClient`` on ``http://127.0.0.1:8731``, the way the desktop shell drives it. The
contract these tests hold to is the owner's, in full:

* The route exists only when a key is configured. With no key — ``tvh`` in a browser, a
  headless ``serve`` — the path answers the frozen ``not_found`` 404, and a blank key is
  no key.
* Authentication is the ``X-TVH-Shell-Key`` header and nothing else: no session cookie,
  no CSRF token, constant-time compare. A wrong key and a missing key are the same
  indistinguishable 403, any ``Origin`` header is refused even with the right key (the
  shell's main process sends none; every browser ``fetch`` sends one), and the Host
  allowlist still applies.
* The path policy: absolute, an existing regular file, one of ``.mp4``/``.mkv``/``.mov``/
  ``.tvh.json`` case-insensitively (``.tvh.json`` as a whole suffix, so a plain ``.json``
  is refused). Every refusal is a 422 ``invalid_path`` — or a 422 ``invalid_request`` for
  a malformed body — and no answer, and no log line, ever carries the path.
* A success answers exactly what ``POST /api/v1/files/grants`` answers for a grant, and
  the grant then works through the existing grant read and media routes.
* The launcher reads and pops ``TVH_SHELL_GRANT_KEY`` from the environment, so the route
  exists for the run the shell handed the key to and nothing this process starts inherits
  it.
"""

import json
import logging
import os
from pathlib import Path
from uuid import uuid4

import pytest

uvicorn = pytest.importorskip("uvicorn")

from starlette.testclient import TestClient

from tekken_vod_helper import launcher, resources
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.server.native_grant_routes import (
    NATIVE_GRANTS_PATH,
    SHELL_KEY_HEADER,
)

HOST = "127.0.0.1:8731"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_COOKIE = "tvh_session"
GRANTS_PATH = "/api/v1/files/grants"
MEDIA_PATH = "/api/v1/media"

#: The shape the shell generates: ``crypto.randomBytes(32).toString("hex")``.
SHELL_KEY = "9f5a2c7e41b8d063af29c81e5b740d92e6c31f8a05b27d49e1c6830af5b27d04"
WRONG_KEY = "0" * 64

#: Pinned so the session helper can spend the same credential the app was configured with.
BOOTSTRAP_TOKEN = "owner-changed-bootstrap-7Zt2pQm1xK4d"

VIDEO_BYTES = b"TVH-NATIVE-GRANT-VIDEO-BYTES-0123456789"
PROJECT_BYTES = b'{"event_name": "Basement Brawl #9", "matches": []}'


def make_client(app):
    return TestClient(app, base_url=BASE_URL, follow_redirects=False)


def make_app(data_dir: Path, *, key: str | None = SHELL_KEY):
    return create_app(
        ServerSettings(
            data_dir=data_dir,
            bootstrap_token=BOOTSTRAP_TOKEN,
            shell_grant_key=key,
        )
    )


def post_native(client: TestClient, path: str, **kwargs):
    """One POST with the shell key header, and nothing else a browser would send."""
    headers = dict(kwargs.pop("headers", None) or {})
    headers.setdefault(SHELL_KEY_HEADER, SHELL_KEY)
    return client.post(
        NATIVE_GRANTS_PATH, json={"path": path}, headers=headers, **kwargs
    )


def open_session(app):
    """A bootstrapped client, the way the shell's window signs in."""
    client = make_client(app)
    response = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert response.status_code == 303, response.text
    assert response.cookies.get(SESSION_COOKIE), "the session cookie must be set"
    return client


def assert_json_error(response, status_code: int, code: str) -> dict:
    """Right status, JSON, never HTML, and the frozen ``ErrorBody`` shape."""
    assert response.status_code == status_code, (
        response.request.method,
        response.request.url,
        response.status_code,
        response.text,
    )
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text.lower()
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert isinstance(body["details"], dict), body
    assert isinstance(body["retryable"], bool), body
    return body


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def recording(tmp_path: Path) -> Path:
    """A video file with a name no other test can collide with."""
    video = tmp_path / f"fightnight-{uuid4().hex}.mkv"
    video.write_bytes(VIDEO_BYTES)
    return video


# --------------------------------------------------------------- the key gate


def test_the_route_is_absent_without_a_key(data_dir):
    app = make_app(data_dir, key=None)
    assert NATIVE_GRANTS_PATH not in [route.path for route in app.routes]
    client = make_client(app)
    body = assert_json_error(client.post(NATIVE_GRANTS_PATH, json={"path": "/x.mkv"}), 404, "not_found")
    assert body["retryable"] is False
    assert_json_error(client.get(NATIVE_GRANTS_PATH), 404, "not_found")


def test_a_blank_key_is_no_key(data_dir):
    app = make_app(data_dir, key="")
    assert NATIVE_GRANTS_PATH not in [route.path for route in app.routes]
    assert_json_error(
        make_client(app).post(NATIVE_GRANTS_PATH, json={"path": "/x.mkv"}), 404, "not_found"
    )


def test_a_missing_key_header_is_refused(data_dir, recording):
    app = make_app(data_dir)
    client = make_client(app)
    body = assert_json_error(
        client.post(NATIVE_GRANTS_PATH, json={"path": str(recording)}), 403, "shell_key_denied"
    )
    assert body["retryable"] is False


def test_a_wrong_key_is_refused_exactly_like_a_missing_one(data_dir, recording):
    app = make_app(data_dir)
    client = make_client(app)
    missing = assert_json_error(
        client.post(NATIVE_GRANTS_PATH, json={"path": str(recording)}), 403, "shell_key_denied"
    )
    wrong = assert_json_error(
        client.post(
            NATIVE_GRANTS_PATH,
            json={"path": str(recording)},
            headers={SHELL_KEY_HEADER: WRONG_KEY},
        ),
        403,
        "shell_key_denied",
    )
    # No hint which: the two refusals are the same answer down to the text.
    assert wrong == missing


def test_any_origin_header_is_refused_even_with_the_right_key(data_dir, recording):
    app = make_app(data_dir)
    client = make_client(app)
    for origin in ("http://evil.example", ORIGIN):
        body = assert_json_error(
            client.post(
                NATIVE_GRANTS_PATH,
                json={"path": str(recording)},
                headers={SHELL_KEY_HEADER: SHELL_KEY, "Origin": origin},
            ),
            403,
            "forbidden_origin",
        )
        assert body["retryable"] is False


def test_a_foreign_host_is_refused_even_with_the_right_key(data_dir, recording):
    app = make_app(data_dir)
    client = TestClient(app, base_url="http://evil.example", follow_redirects=False)
    assert_json_error(
        client.post(
            NATIVE_GRANTS_PATH,
            json={"path": str(recording)},
            headers={SHELL_KEY_HEADER: SHELL_KEY},
        ),
        403,
        "forbidden_host",
    )


def test_the_key_header_alone_is_the_whole_auth(data_dir, recording):
    # No session cookie, no CSRF header, no Origin: the shell's main process has none of
    # a browser's trappings, and the route asks for nothing it does not carry.
    app = make_app(data_dir)
    client = make_client(app)
    response = post_native(client, str(recording))
    assert response.status_code == 201, response.text


def test_a_get_on_the_route_is_a_json_405(data_dir):
    app = make_app(data_dir)
    assert_json_error(make_client(app).get(NATIVE_GRANTS_PATH), 405, "method_not_allowed")


# ------------------------------------------------------------- the grant itself


def test_a_video_file_is_granted_and_reads_back_like_any_grant(data_dir, recording):
    app = make_app(data_dir)
    response = post_native(make_client(app), str(recording))
    assert response.status_code == 201, response.text
    grant = response.json()
    assert set(grant) == {"grant_id", "name", "kind", "size"}, grant
    assert grant["name"] == recording.name
    assert grant["kind"] == "file"
    assert grant["size"] == len(VIDEO_BYTES)
    assert str(recording) not in response.text

    # The existing grant read answers the same model for the same id...
    session = open_session(app)
    read = session.get(
        f"{GRANTS_PATH}/{grant['grant_id']}", headers={"Origin": ORIGIN}
    )
    assert read.status_code == 200, read.text
    assert read.json() == grant

    # ...and the existing media route serves the file's bytes through the grant.
    media = session.get(f"{MEDIA_PATH}/{grant['grant_id']}", headers={"Origin": ORIGIN})
    assert media.status_code == 200, media.text
    assert media.content == VIDEO_BYTES
    assert str(recording) not in media.text


@pytest.mark.parametrize("suffix", [".mp4", ".mkv", ".mov", ".MP4", ".Mkv"])
def test_every_allowed_suffix_is_granted_case_insensitively(
    data_dir, tmp_path: Path, suffix: str
):
    video = tmp_path / f"clip-{uuid4().hex}{suffix}"
    video.write_bytes(VIDEO_BYTES)
    app = make_app(data_dir)
    granted = post_native(make_client(app), str(video))
    assert granted.status_code == 201, granted.text
    assert granted.json()["name"] == video.name


def test_a_project_file_is_granted(data_dir, tmp_path: Path):
    project = tmp_path / f"event-{uuid4().hex}.tvh.json"
    project.write_text(PROJECT_BYTES.decode(), encoding="utf-8")
    app = make_app(data_dir)
    granted = post_native(make_client(app), str(project))
    assert granted.status_code == 201, granted.text
    assert granted.json()["name"] == project.name
    assert granted.json()["kind"] == "file"


# -------------------------------------------------------------- the path policy


def test_a_relative_path_is_refused(data_dir, recording):
    body = assert_json_error(
        post_native(make_client(make_app(data_dir)), recording.name), 422, "invalid_path"
    )
    assert recording.name not in json.dumps(body)


def test_a_directory_is_refused(data_dir, tmp_path: Path):
    folder = tmp_path / "vods"
    folder.mkdir()
    body = assert_json_error(
        post_native(make_client(make_app(data_dir)), str(folder)), 422, "invalid_path"
    )
    assert str(folder) not in json.dumps(body)


def test_a_missing_file_is_refused(data_dir, tmp_path: Path):
    missing = tmp_path / f"gone-{uuid4().hex}.mkv"
    body = assert_json_error(
        post_native(make_client(make_app(data_dir)), str(missing)), 422, "invalid_path"
    )
    assert str(missing) not in json.dumps(body)


def test_a_disallowed_suffix_is_refused(data_dir, tmp_path: Path):
    for name in (f"notes-{uuid4().hex}.txt", f"clip-{uuid4().hex}", f"notes-{uuid4().hex}.mp45"):
        file = tmp_path / name
        file.write_bytes(b"x")
        body = assert_json_error(
            post_native(make_client(make_app(data_dir)), str(file)), 422, "invalid_path"
        )
        assert name not in json.dumps(body)


def test_a_plain_json_file_is_refused(data_dir, tmp_path: Path):
    # `.tvh.json` is matched as a whole suffix, never as `json`: a plain `.json` file is
    # exactly what the dialog's project filter makes visible and the path check refuses.
    plain = tmp_path / f"notes-{uuid4().hex}.json"
    plain.write_text("{}", encoding="utf-8")
    body = assert_json_error(
        post_native(make_client(make_app(data_dir)), str(plain)), 422, "invalid_path"
    )
    assert plain.name not in json.dumps(body)


def test_a_malformed_body_is_refused(data_dir):
    client = make_client(make_app(data_dir))
    # Not JSON at all.
    assert_json_error(
        client.post(
            NATIVE_GRANTS_PATH,
            content=b"not json at all",
            headers={SHELL_KEY_HEADER: SHELL_KEY, "content-type": "application/json"},
        ),
        422,
        "invalid_request",
    )
    # JSON, but no `path`, a wrong type for it, or not an object. The access checks run
    # before the body is read, so these carry the key like every other accepted request.
    for payload in ({}, {"path": 5}, {"path": None}, [], "a string"):
        assert_json_error(
            client.post(
                NATIVE_GRANTS_PATH,
                json=payload,
                headers={SHELL_KEY_HEADER: SHELL_KEY},
            ),
            422,
            "invalid_request",
        )


def test_no_refusal_echoes_the_path_in_a_body_or_a_log_line(
    data_dir, tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    secret = f"private-recording-{uuid4().hex}.mkv"
    located = tmp_path / secret
    located.write_bytes(VIDEO_BYTES)
    app = make_app(data_dir)
    client = make_client(app)
    with caplog.at_level(logging.DEBUG):
        answers = [
            # Relative shape of the same name.
            client.post(
                NATIVE_GRANTS_PATH,
                json={"path": secret},
                headers={SHELL_KEY_HEADER: SHELL_KEY},
            ),
            # A missing file wearing the same name's stem.
            client.post(
                NATIVE_GRANTS_PATH,
                json={"path": str(tmp_path / f"private-recording-{uuid4().hex}.mkv")},
                headers={SHELL_KEY_HEADER: SHELL_KEY},
            ),
            # A wrong key, a foreign origin, a foreign host: none may answer with the path.
            client.post(
                NATIVE_GRANTS_PATH,
                json={"path": str(located)},
                headers={SHELL_KEY_HEADER: WRONG_KEY},
            ),
            client.post(
                NATIVE_GRANTS_PATH,
                json={"path": str(located)},
                headers={SHELL_KEY_HEADER: SHELL_KEY, "Origin": ORIGIN},
            ),
            # A malformed body that quotes the path.
            client.post(
                NATIVE_GRANTS_PATH,
                content=json.dumps({"path": secret}).encode() + b"\x00",
                headers={SHELL_KEY_HEADER: SHELL_KEY, "content-type": "application/json"},
            ),
        ]
    assert [answer.status_code for answer in answers] == [422, 422, 403, 403, 422], [
        (answer.status_code, answer.text) for answer in answers
    ]
    for answer in answers:
        assert secret not in answer.text, answer.text
        assert located.name not in answer.text, answer.text
    assert secret not in caplog.text
    assert located.name not in caplog.text


# ------------------------------------------------------------------- the launcher


def build_web_ui(directory: Path) -> Path:
    web = directory / "_web"
    (web / "assets").mkdir(parents=True, exist_ok=True)
    (web / "index.html").write_text("<!doctype html><title>TVH</title>", encoding="utf-8")
    (web / "build.json").write_text(json.dumps({"build_id": "web-native-grant"}), encoding="utf-8")
    (web / "assets" / "app.js").write_text("console.log('ui')", encoding="utf-8")
    return web


def run_launcher(data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, key: str | None):
    """One ``tvh`` run against a recording stand-in, returning the app it served."""
    monkeypatch.setattr(resources, "web_dir", lambda *args, **kwargs: build_web_ui(tmp_path))
    monkeypatch.setattr(launcher, "resolve_tool", lambda _config, name: f"/usr/bin/{name}")
    if key is None:
        monkeypatch.delenv(launcher.SHELL_GRANT_KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(launcher.SHELL_GRANT_KEY_ENV, key)
    apps = []

    def serve(app, host, port, on_ready):
        apps.append(app)

    status = launcher.main(
        ["--no-browser", "--data-dir", str(data_dir)], serve=serve
    )
    assert status == 0
    assert len(apps) == 1
    return apps[0]


def test_the_launcher_pops_the_key_and_serves_the_route_for_that_run(
    data_dir, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recording: Path
):
    key = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678901234567890abcdef123456"
    app = run_launcher(data_dir, tmp_path, monkeypatch, key=key)
    # Read and removed: nothing this process starts — FFmpeg included — inherits it.
    assert launcher.SHELL_GRANT_KEY_ENV not in os.environ
    assert NATIVE_GRANTS_PATH in [route.path for route in app.routes]
    # And the route answers to exactly the key that was popped, with no Origin.
    client = make_client(app)
    granted = client.post(
        NATIVE_GRANTS_PATH,
        json={"path": str(recording)},
        headers={SHELL_KEY_HEADER: key},
    )
    assert granted.status_code == 201, granted.text
    refused = client.post(
        NATIVE_GRANTS_PATH,
        json={"path": str(recording)},
        headers={SHELL_KEY_HEADER: SHELL_KEY},
    )
    assert_json_error(refused, 403, "shell_key_denied")


def test_a_launcher_run_without_a_key_serves_no_native_grant_route(
    data_dir, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app = run_launcher(data_dir, tmp_path, monkeypatch, key=None)
    assert launcher.SHELL_GRANT_KEY_ENV not in os.environ
    assert NATIVE_GRANTS_PATH not in [route.path for route in app.routes]
    assert_json_error(
        make_client(app).post(NATIVE_GRANTS_PATH, json={"path": "/x.mkv"}), 404, "not_found"
    )


def test_a_blank_launcher_key_is_popped_and_serves_no_route(
    data_dir, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # A blank value is no key: it is popped like any other value, and the route stays absent.
    app = run_launcher(data_dir, tmp_path, monkeypatch, key="")
    assert launcher.SHELL_GRANT_KEY_ENV not in os.environ
    assert NATIVE_GRANTS_PATH not in [route.path for route in app.routes]