"""Packet 06 — registered media byte-range delivery over ``GET``/``HEAD``.

The application under test is a real ``create_app`` driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8733``, with a vault of generated media registered
through packet 03's grant API. What these checks pin is everything a browser video
element depends on and nothing else:

* The bytes come back whole for a plain ``GET`` and exactly for a ``Range``, in every
  form the contract allows: an explicit pair, a mid-file pair, an open-ended start, an
  end past EOF (clamped, per RFC 9110) and a suffix range counting back from the end,
  including a suffix longer than the file.
* Every answer declares ``Accept-Ranges: bytes``, its own ``Content-Length``, the MIME
  type the extension implies and ``Cache-Control: no-store``; a ``HEAD`` answers with
  exactly those headers and no body, for a whole file and for a range.
* A range that cannot be served - at or past EOF, inverted, malformed, a unit other
  than ``bytes``, more than one range, an empty suffix, any range at all on an empty
  file - is a 416 carrying ``Content-Range: bytes */<total>`` and the frozen
  ``ErrorBody``. It is never a 500 and never an HTML page.
* A grant is the only address. An unregistered id is 404 ``grant_not_found``, a
  directory is 422 ``media_not_a_file``, a registered file that has gone is 404
  ``file_not_found``, and none of those answers, nor any other, names a path. A
  ``?path=`` argument is ignored rather than read.
* Packet 03's checks run before a grant is resolved: with no session cookie a request
  for a real grant and a request for a made-up one both answer ``unauthenticated``, and
  a wrong Host is refused before that.
* The body is streamed in bounded chunks, so no response this file can produce has
  ever held a whole recording, and the module itself imports with the GUI dependencies
  blocked while holding no module-level state.
"""

import asyncio
import ast
import dataclasses
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

from fastapi import FastAPI
from starlette.testclient import TestClient

from tekken_vod_helper.server import media_routes
from tekken_vod_helper.server.app import ServerSettings, create_app

REPO_ROOT = Path(__file__).resolve().parents[2]

HOST = "127.0.0.1:8733"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
MEDIA_PATH = "/api/v1/media"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-06-bootstrap-8Wq3Lz0cV6tN1sHk"

BAD_HOST = "example.com:8733"
BAD_ORIGIN = "http://evil.example"

#: A string no media type table knows, for the fallback branch.
UNKNOWN_SUFFIX = "tvhclip"

#: A byte bound longer than CPython will convert: ``int()`` gives up past 4300 digits,
#: so a spelling this long can only be answered by comparing digits, never by parsing.
HUGE = "9" * 5000

#: A bound padded with more zeros than any offset needs: the same number, spelled badly.
LEADING_ZEROS = "0" * 60

#: Text that appears in ``/etc/passwd`` on every host this runs on, used to prove a
#: ``path`` query argument is ignored instead of read.
OTHER_FILE = "/etc/passwd"

BLOCKED = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

_BLOCKER_SOURCE = """
import sys


class _GuiDependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/server/test_media_ranges.py: " + name)
        return None


sys.meta_path.insert(0, _GuiDependencyBlocker(%r))
""" % (list(BLOCKED),)

#: The imports this module is allowed to have: the standard library, the web stack, and
#: the three in-repo modules the frozen contract names. Anything else (a Tkinter or VLC
#: import, or ``server.app`` reaching back into the factory) is a contract break.
ALLOWED_IMPORTS = frozenset(
    {
        "__future__",
        "errno",
        "mimetypes",
        "re",
        "stat",
        "collections.abc",
        "pathlib",
        "types",
        "fastapi",
        "starlette.responses",
        ".schemas",
        ".security",
        "..services.files",
    }
)


def blob(size: int) -> bytes:
    """Deterministic bytes, so a slice is checkable without a fixture file on disk."""
    alphabet = bytes(range(256))
    return (alphabet * (size // 256 + 1))[:size]


#: name -> size, of everything the vault holds. ``.tvhclip`` is the unknown extension
#: and ``empty.mp4`` the zero-byte file every range against it has to refuse.
FILES = {
    "clip.mp4": 100,
    "long.mp4": 300_000,
    "clip.mkv": 100,
    "clip.webm": 100,
    "clip.mov": 100,
    "clip.avi": 100,
    "clip.m4v": 100,
    "still.png": 100,
    "still.jpg": 100,
    "still.jpeg": 100,
    f"notes.{UNKNOWN_SUFFIX}": 100,
    "UPPER.MP4": 100,
    "empty.mp4": 0,
}

#: The extension mapping the contract freezes, checked against both spellings.
MIME_BY_NAME = {
    "clip.mp4": "video/mp4",
    "clip.mkv": "video/x-matroska",
    "clip.webm": "video/webm",
    "clip.mov": "video/quicktime",
    "clip.avi": "video/x-msvideo",
    "clip.m4v": "video/x-m4v",
    "still.png": "image/png",
    "still.jpg": "image/jpeg",
    "still.jpeg": "image/jpeg",
    "UPPER.MP4": "video/mp4",
    f"notes.{UNKNOWN_SUFFIX}": "application/octet-stream",
}

#: The five the contract names explicitly, as the minimum MIME coverage for a 200.
FULL_GET_NAMES = ("clip.mp4", "clip.mkv", "clip.webm", "still.png", f"notes.{UNKNOWN_SUFFIX}")


def content_for(name: str) -> bytes:
    return blob(FILES[name])


def media_url(grant_id: str) -> str:
    return f"{MEDIA_PATH}/{grant_id}"


def request_as(
    client: TestClient,
    method: str,
    path: str,
    *,
    host: str | None = None,
    origin: str | None | object = ...,
    csrf: str | None | object = ...,
    headers: dict | None = None,
    **kwargs,
):
    """One request carrying exactly the credentials the test asked for.

    ``origin=None``/``csrf=None`` mean "send no such header"; no client in this file has
    default headers, so nothing leaks a credential a test meant to withhold.
    """
    sent = dict(headers or {})
    if host is not None:
        sent["host"] = host
    if origin is not ... and origin is not None:
        sent["Origin"] = str(origin)
    if csrf is not ... and csrf is not None:
        sent[CSRF_HEADER] = str(csrf)
    return client.request(method, path, headers=sent or None, **kwargs)


def make_client(app: FastAPI, *, base_url: str = BASE_URL, cookies: dict | None = None):
    return TestClient(app, base_url=base_url, cookies=cookies, follow_redirects=False)


def bootstrap(client: TestClient, token: str | None = BOOTSTRAP_TOKEN, **kwargs):
    params = {} if token is None else {"token": token}
    return client.get(BOOTSTRAP_PATH, params=params, **kwargs)


@dataclasses.dataclass
class Access:
    """A bootstrapped client plus the secrets of the session it owns."""

    app: FastAPI
    client: TestClient
    cookie: str
    csrf: str

    def call(self, method, path, **kwargs):
        kwargs.setdefault("origin", ORIGIN)
        kwargs.setdefault("csrf", self.csrf)
        return request_as(self.client, method, path, **kwargs)

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def head(self, path, **kwargs):
        return self.call("HEAD", path, **kwargs)

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    def media(self, grant_id: str, **kwargs):
        return self.call("GET", media_url(grant_id), **kwargs)

    def head_media(self, grant_id: str, **kwargs):
        return self.call("HEAD", media_url(grant_id), **kwargs)

    @property
    def grants(self):
        return self.app.state.file_grants


def open_session(app: FastAPI, token: str = BOOTSTRAP_TOKEN) -> Access:
    """Bootstrap once, the way the launcher will, and keep the client."""
    client = make_client(app)
    response = bootstrap(client, token)
    assert response.status_code == 303, response.text
    cookie = client.cookies.get(SESSION_COOKIE)
    assert cookie, "the browser-visible cookie must be the session credential"
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(
        app=app, client=client, cookie=cookie, csrf=session.json()["csrf_token"]
    )


def register(access: Access, root_id: str, relative: str) -> str:
    """Mints a grant through the API, the only way a path becomes servable."""
    response = access.post(GRANTS_PATH, json={"root_id": root_id, "path": relative})
    assert response.status_code == 201, response.text
    return response.json()["grant_id"]


def assert_json_error(response, status_code: int, code: str) -> dict:
    """Right status, JSON, never HTML, and the frozen ``ErrorBody`` shape."""
    assert response.status_code == status_code, (
        f"{response.request.method} {response.request.url}",
        response.status_code,
        response.text,
    )
    assert response.headers["content-type"].startswith("application/json"), (
        response.headers["content-type"]
    )
    assert "<html" not in response.text.lower(), response.text
    if response.request.method == "HEAD":
        return {}
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert isinstance(body["details"], dict), body
    assert isinstance(body["retryable"], bool), body
    return body


def assert_nothing_leaked(response, *, secrets_: tuple = (), paths: tuple = ()):
    """No absolute path, no bootstrap token, no cookie value, no CSRF token."""
    haystack = response.text + "\n" + "\n".join(
        f"{name}: {value}" for name, value in response.headers.items()
    )
    for secret in secrets_:
        if secret:
            assert secret not in haystack, (secret, response.status_code, haystack)
    for path in paths:
        for candidate in {os.fspath(path), str(Path(path).resolve())}:
            assert candidate not in haystack, (
                candidate,
                response.status_code,
                haystack,
            )


def assert_seekable_headers(response, media_type: str, length: int) -> None:
    """The four headers every 200 and every 206 carries, whatever method asked."""
    assert response.headers["accept-ranges"] == "bytes", response.headers
    assert response.headers["cache-control"] == "no-store", response.headers
    assert response.headers["content-type"] == media_type, response.headers
    assert response.headers["content-length"] == str(length), response.headers


# --------------------------------------------------------------------------- fixtures


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """The approved recording root: every media extension, an empty file, a directory."""
    root = tmp_path / "vault"
    (root / "sets").mkdir(parents=True)
    for name, size in FILES.items():
        (root / name).write_bytes(content_for(name))
    return root


@pytest.fixture
def app(data_dir, vault) -> FastAPI:
    return create_app(
        ServerSettings(
            data_dir=data_dir, allowed_roots=(vault,), bootstrap_token=BOOTSTRAP_TOKEN
        )
    )


@pytest.fixture
def access(app) -> Access:
    return open_session(app)


@pytest.fixture
def root_id(access: Access) -> str:
    response = access.get(ROOTS_PATH)
    assert response.status_code == 200, response.text
    ids = [entry["root_id"] for entry in response.json()]
    assert len(ids) == 1, ids
    return ids[0]


@pytest.fixture
def grants(access: Access, root_id: str) -> dict:
    """One grant per vault file name, plus the directory and an unregistered id."""
    issued = {name: register(access, root_id, name) for name in FILES}
    issued["<directory>"] = register(access, root_id, "sets")
    return issued


def grant_of(grants: dict, name: str) -> str:
    return grants[name]


# ------------------------------------------------------------------ full body and MIME


@pytest.mark.parametrize("name", FULL_GET_NAMES)
def test_a_full_get_returns_every_byte_with_the_media_headers(access, grants, vault, name):
    """The play path: 200, the whole file, and the headers a player probes for."""
    grant_id = grant_of(grants, name)
    expected = content_for(name)
    response = access.media(grant_id)
    assert response.status_code == 200, response.text
    assert response.content == expected
    assert_seekable_headers(response, MIME_BY_NAME[name], len(expected))
    assert "content-range" not in response.headers, response.headers
    assert_nothing_leaked(
        response,
        secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
        paths=(vault, access.app.state.file_grants.resolve(grant_id).parent),
    )


def test_the_whole_file_is_answered_from_a_range_free_head_too(access, grants, vault):
    """A player's first probe: the same headers a GET would give, and no body."""
    grant_id = grant_of(grants, "clip.mp4")
    expected = content_for("clip.mp4")
    head = access.head_media(grant_id)
    assert head.status_code == 200, head.text
    assert head.content == b""
    assert_seekable_headers(head, MIME_BY_NAME["clip.mp4"], len(expected))
    get = access.media(grant_id)
    for name in ("accept-ranges", "content-type", "content-length", "cache-control"):
        assert head.headers[name] == get.headers[name], name
    assert_nothing_leaked(head, paths=(vault,))


@pytest.mark.parametrize(
    "name,media_type",
    sorted(MIME_BY_NAME.items()),
    ids=sorted(MIME_BY_NAME),
)
def test_the_declared_media_type_follows_the_frozen_extension_table(
    access, grants, name, media_type
):
    response = access.media(grant_of(grants, name))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == media_type


def test_an_unknown_extension_is_still_served_and_still_seekable(access, grants):
    """``application/octet-stream`` is a truthful type, not a reason to refuse a file."""
    grant_id = grant_of(grants, f"notes.{UNKNOWN_SUFFIX}")
    response = access.media(grant_id)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["accept-ranges"] == "bytes"
    partial = access.media(grant_id, headers={"Range": "bytes=0-3"})
    assert partial.status_code == 206, partial.text
    assert partial.content == content_for(f"notes.{UNKNOWN_SUFFIX}")[:4]


# ------------------------------------------------------------------------- 206 partial


@pytest.mark.parametrize(
    "spec,start,end",
    [
        ("bytes=0-9", 0, 9),
        ("bytes=10-19", 10, 19),
        ("bytes=10-", 10, 99),
        ("bytes=10-99999", 10, 99),
        ("bytes=-8", 92, 99),
        ("bytes=-99999", 0, 99),
        ("bytes=0-0", 0, 0),
        ("bytes=99-99", 99, 99),
        ("bytes=99-", 99, 99),
        ("BYTES=0-9", 0, 9),
        ("bytes=-1", 99, 99),
        # A bound's length is not a validity question. An end at or past the last byte is
        # clamped however many digits spell it, and leading zeros name one offset.
        ("bytes=10-" + HUGE, 10, 99),
        ("bytes=-" + HUGE, 0, 99),
        ("bytes=0-" + HUGE, 0, 99),
        ("bytes=" + LEADING_ZEROS + "10-19", 10, 19),
        ("bytes=" + LEADING_ZEROS + "10-", 10, 99),
        ("bytes=-" + LEADING_ZEROS + "8", 92, 99),
        ("bytes=00000-00000", 0, 0),
        ("bytes=" + LEADING_ZEROS + "99-", 99, 99),
    ],
)
def test_a_valid_range_answers_exactly_the_requested_slice(
    access, grants, vault, spec, start, end
):
    grant_id = grant_of(grants, "clip.mp4")
    expected = content_for("clip.mp4")[start : end + 1]
    response = access.media(grant_id, headers={"Range": spec})
    assert response.status_code == 206, response.text
    assert response.content == expected
    assert response.headers["content-range"] == f"bytes {start}-{end}/100"
    assert_seekable_headers(response, MIME_BY_NAME["clip.mp4"], len(expected))
    assert_nothing_leaked(response, paths=(vault,))


@pytest.mark.parametrize(
    "spec,start,end",
    [
        ("bytes=10-" + HUGE, 10, 99),
        ("bytes=-" + HUGE, 0, 99),
        ("bytes=" + LEADING_ZEROS + "10-19", 10, 19),
    ],
)
def test_a_head_answer_clamps_a_long_bound_exactly_as_the_get_does(
    access, grants, spec, start, end
):
    """A probe asks the same question a play does, so it gets the same clamped answer."""
    head = access.head_media(grant_of(grants, "clip.mp4"), headers={"Range": spec})
    assert head.status_code == 206, head.text
    assert head.content == b""
    assert head.headers["content-range"] == f"bytes {start}-{end}/100"
    assert_seekable_headers(head, MIME_BY_NAME["clip.mp4"], end - start + 1)


@pytest.mark.parametrize(
    "spec,start,end",
    [
        ("bytes=0-9", 0, 9),
        ("bytes=10-", 10, 99),
        ("bytes=-8", 92, 99),
    ],
)
def test_a_head_of_a_range_answers_the_partial_headers_with_no_body(
    access, grants, vault, spec, start, end
):
    """The probe and the play agree: same status, same headers, nothing after them."""
    grant_id = grant_of(grants, "clip.mp4")
    head = access.head_media(grant_id, headers={"Range": spec})
    assert head.status_code == 206, head.text
    assert head.content == b""
    assert head.headers["content-range"] == f"bytes {start}-{end}/100"
    assert_seekable_headers(head, MIME_BY_NAME["clip.mp4"], end - start + 1)
    get = access.media(grant_id, headers={"Range": spec})
    assert get.status_code == 206, get.text
    for name in ("accept-ranges", "content-type", "content-length", "cache-control"):
        assert head.headers[name] == get.headers[name], name
    assert_nothing_leaked(head, paths=(vault,))


def test_a_slice_from_the_middle_of_a_long_file_costs_only_its_own_bytes(
    access, grants, vault
):
    """The seek a player makes: a slice of a 300 kB file answers with just the slice."""
    grant_id = grant_of(grants, "long.mp4")
    total = FILES["long.mp4"]
    start = 120_000
    end = start + 5_000
    response = access.media(grant_id, headers={"Range": f"bytes={start}-{end}"})
    assert response.status_code == 206, response.text
    assert response.content == content_for("long.mp4")[start : end + 1]
    assert response.headers["content-range"] == f"bytes {start}-{end}/{total}"
    assert response.headers["content-length"] == str(end - start + 1)


# ---------------------------------------------------------------------- 416 refusals


@pytest.mark.parametrize(
    "spec",
    [
        "bytes=100-",
        "bytes=100-200",
        "bytes=199-300",
        "bytes=20-10",
        "bytes=50-49",
        "bytes=abc",
        "bytes=x-",
        "bytes=-abc",
        "items=0-5",
        "none=0-5",
        "bytes=0-1, 2-3",
        "bytes=0-1,4-5",
        "bytes=-0",
        "bytes=",
        "bytes=-",
        "bytes",
        "bytes=0-1;",
        "bytes= 0 - 10",
        "bytes=+0-9",
        "bytes=-1-9",
        "bytes=1--9",
        "bytes=00000",
        # A start at or past EOF is unsatisfiable whatever its spelling, even one that
        # only becomes 100 after the leading zeros are dropped, or one far too long to be
        # an offset in any file. What is *not* here is a long end: that is a clamp.
        "bytes=" + HUGE + "-",
        "bytes=" + HUGE + "-" + HUGE,
        "bytes=" + LEADING_ZEROS + "100-200",
        "bytes=" + LEADING_ZEROS + "100-",
    ],
)
def test_a_range_that_cannot_be_served_is_416_with_the_total(access, grants, vault, spec):
    """Every refusal is the same shape: a 416, the real length, and an ErrorBody."""
    grant_id = grant_of(grants, "clip.mp4")
    response = access.media(grant_id, headers={"Range": spec})
    body = assert_json_error(response, 416, "range_not_satisfiable")
    assert response.headers["content-range"] == "bytes */100"
    assert body["details"] == {}
    assert body["retryable"] is False
    assert_nothing_leaked(
        response,
        secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
        paths=(vault,),
    )


def test_a_head_of_an_unsatisfiable_range_is_the_same_refusal(access, grants, vault):
    grant_id = grant_of(grants, "clip.mp4")
    head = access.head_media(grant_id, headers={"Range": "bytes=100-200"})
    assert_json_error(head, 416, "range_not_satisfiable")
    assert head.headers["content-range"] == "bytes */100"
    assert head.content == b""


@pytest.mark.parametrize("spec", ["bytes=0-", "bytes=0-0", "bytes=-1", "bytes=5-9"])
def test_any_range_on_an_empty_file_is_unsatisfiable(access, grants, vault, spec):
    """There is no byte zero of nothing, and the answer says so with ``*/0``."""
    grant_id = grant_of(grants, "empty.mp4")
    response = access.media(grant_id, headers={"Range": spec})
    assert_json_error(response, 416, "range_not_satisfiable")
    assert response.headers["content-range"] == "bytes */0"
    assert_nothing_leaked(response, paths=(vault,))


def test_an_empty_file_still_answers_a_whole_get_with_a_zero_length(access, grants, vault):
    grant_id = grant_of(grants, "empty.mp4")
    response = access.media(grant_id)
    assert response.status_code == 200, response.text
    assert response.content == b""
    assert_seekable_headers(response, "video/mp4", 0)
    assert_nothing_leaked(response, paths=(vault,))


# ------------------------------------------------------------- grants that serve nothing


def test_an_unregistered_grant_id_is_a_json_404_without_a_path(access, grants, vault):
    response = access.media("not-a-real-grant-id")
    body = assert_json_error(response, 404, "grant_not_found")
    assert body["details"] == {}
    assert_nothing_leaked(
        response,
        secrets_=(BOOTSTRAP_TOKEN, access.cookie),
        paths=(vault,),
    )


def test_a_directory_grant_is_refused_as_not_a_file(access, grants, vault):
    response = access.media(grants["<directory>"])
    body = assert_json_error(response, 422, "media_not_a_file")
    assert body["details"] == {}
    assert "sets" not in response.text, response.text
    assert_nothing_leaked(
        response, secrets_=(BOOTSTRAP_TOKEN,), paths=(vault, vault / "sets")
    )


def test_a_directory_grant_is_refused_on_head_too(access, grants, vault):
    head = access.head_media(grants["<directory>"])
    assert_json_error(head, 422, "media_not_a_file")
    assert head.content == b""
    assert_nothing_leaked(head, paths=(vault,))


def test_a_registered_file_that_has_disappeared_is_a_json_404(access, grants, vault, tmp_path):
    """A grant outlives its file; the answer says the bytes are gone, not where they were."""
    name = "clip.mkv"
    grant_id = grant_of(grants, name)
    location = vault / name
    os.remove(location)
    assert not location.exists()
    for response in (access.media(grant_id), access.head_media(grant_id)):
        assert_json_error(response, 404, "file_not_found")
        if response.request.method == "GET":
            assert response.json()["details"] == {}
        assert_nothing_leaked(
            response,
            secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
            paths=(vault, location, tmp_path),
        )


def test_no_media_answer_ever_carries_a_filesystem_path(access, grants, vault, data_dir):
    """Sweep of every answer this route produces for a bad request, path-free by shape."""
    grant_id = grant_of(grants, "clip.mp4")
    responses = [
        access.media("not-a-real-grant-id"),
        access.media(grants["<directory>"]),
        access.head_media(grants["<directory>"]),
        access.media(grant_id, headers={"Range": "bytes=500-900"}),
        access.media(grant_id, headers={"Range": "nonsense"}),
        access.head_media("not-a-real-grant-id"),
        access.client.request("GET", MEDIA_PATH),
    ]
    for response in responses:
        assert_nothing_leaked(
            response,
            secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
            paths=(vault, data_dir, data_dir.parent),
        )


# ------------------------------------------------------------------- no path-addressed reader


def test_a_path_query_argument_is_ignored_rather_than_read(access, grants, vault):
    """The grant is the address; ``path`` is someone else's idea of one."""
    grant_id = grant_of(grants, "clip.mp4")
    response = access.media(grant_id, params={"path": OTHER_FILE})
    assert response.status_code == 200, response.text
    assert response.content == content_for("clip.mp4")
    assert b"root:" not in response.content
    assert_nothing_leaked(response, paths=(vault, Path(OTHER_FILE).parent))


@pytest.mark.parametrize("suffix", ["", "/", "/../etc/passwd", "/abc/stream", "?path=/etc/passwd"])
def test_media_paths_beside_the_grant_route_are_not_registered(access, grants, suffix):
    response = access.client.request("GET", f"{MEDIA_PATH}{suffix}")
    assert_json_error(response, 404, "not_found")


# ------------------------------------------------------------------------ session checks


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_a_request_with_no_session_cookie_is_refused(access, grants, vault, method):
    grant_id = grant_of(grants, "clip.mp4")
    stranger = make_client(access.app)
    response = stranger.request(method, media_url(grant_id), headers={"Origin": ORIGIN})
    assert_json_error(response, 401, "unauthenticated")
    assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN, access.cookie), paths=(vault,))


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_the_session_checks_run_before_a_grant_is_resolved(access, grants, vault, method):
    """A stranger learns nothing about which ids exist: the refusal comes first."""
    stranger = make_client(access.app)
    for target in ("not-a-real-grant-id", grant_of(grants, "clip.mp4"), grants["<directory>"]):
        response = stranger.request(method, media_url(target), headers={"Origin": ORIGIN})
        assert_json_error(response, 401, "unauthenticated")
        assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN,), paths=(vault,))


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_a_wrong_host_is_refused_before_the_media_is_opened(access, grants, method):
    grant_id = grant_of(grants, "clip.mp4")
    response = access.call(method, media_url(grant_id), host=BAD_HOST)
    assert_json_error(response, 403, "forbidden_host")
    assert_nothing_leaked(response, secrets_=(access.cookie,), paths=())


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_a_foreign_origin_is_refused(access, grants, method):
    grant_id = grant_of(grants, "clip.mp4")
    response = access.call(method, media_url(grant_id), origin=BAD_ORIGIN)
    assert_json_error(response, 403, "forbidden_origin")


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_a_read_with_no_origin_at_all_is_allowed(access, grants, method):
    """A media element asks for no Origin; the cookie and the Host are the checks."""
    grant_id = grant_of(grants, "clip.mp4")
    response = access.call(method, media_url(grant_id), origin=None)
    assert response.status_code == 200, response.text


def test_a_grant_is_only_an_id_inside_the_application_that_issued_it(vault, tmp_path):
    """Two applications over the same vault share files and nothing else.

    The cookie of one is no credential for the other, and a grant id minted by one is
    simply not a grant the other has ever heard of - which is the refusal shape this
    route has to keep when a second instance is started over the same recordings.
    """
    first = session_over(vault, tmp_path / "data-a", "a-7Kd2Qm")
    second = session_over(vault, tmp_path / "data-b", "b-4Zt8Vc")
    grant_id = register(first, root_id_of(first), "clip.mp4")

    with_first_cookie = make_client(second.app, cookies={SESSION_COOKIE: first.cookie})
    response = with_first_cookie.get(media_url(grant_id), headers={"Origin": ORIGIN})
    assert_json_error(response, 401, "unauthenticated")

    elsewhere = second.media(grant_id)
    assert_json_error(elsewhere, 404, "grant_not_found")
    assert_nothing_leaked(elsewhere, secrets_=(first.cookie, first.csrf), paths=(vault,))


def root_id_of(access: Access) -> str:
    response = access.get(ROOTS_PATH)
    assert response.status_code == 200, response.text
    ids = [entry["root_id"] for entry in response.json()]
    assert len(ids) == 1, ids
    return ids[0]


def session_over(vault: Path, data_dir: Path, token: str) -> Access:
    """A booted, bootstrapped application over ``vault`` with its own data directory."""
    data_dir.mkdir()
    return open_session(
        create_app(
            ServerSettings(
                data_dir=data_dir, allowed_roots=(vault,), bootstrap_token=token
            )
        ),
        token,
    )


# ---------------------------------------------------------------------------- streaming


def test_a_body_is_streamed_in_chunks_no_larger_than_the_module_declares(tmp_path, vault):
    """Bounded memory is the point of the route: one read is never the whole file."""
    assert media_routes.CHUNK_BYTES <= 64 * 1024
    path = vault / "long.mp4"
    total = FILES["long.mp4"]
    chunks = list(media_routes._chunks(path, 0, total))
    assert b"".join(chunks) == content_for("long.mp4")
    assert all(len(chunk) <= media_routes.CHUNK_BYTES for chunk in chunks)
    assert len(chunks) > 1, "a 300 kB body must not arrive as one read"

    sliced = list(media_routes._chunks(path, total - 10, 10))
    assert b"".join(sliced) == content_for("long.mp4")[-10:]
    assert sum(len(chunk) for chunk in sliced) == 10


def test_a_smaller_chunk_size_changes_the_transport_and_not_the_bytes(
    access, grants, vault, monkeypatch
):
    monkeypatch.setattr(media_routes, "CHUNK_BYTES", 7)
    grant_id = grant_of(grants, "clip.mp4")
    expected = content_for("clip.mp4")
    full = access.media(grant_id)
    assert full.content == expected
    partial = access.media(grant_id, headers={"Range": "bytes=90-"})
    assert partial.status_code == 206, partial.text
    assert partial.content == expected[90:]
    assert partial.headers["content-range"] == "bytes 90-99/100"
    head = access.head_media(grant_id)
    assert head.content == b""
    assert head.headers["content-length"] == str(len(expected))


# --------------------------------------------------------------- framing on the wire


def asgi_exchange(
    app: FastAPI, method: str, path: str, *, cookie: str, range_header: str | None = None
):
    """Drives the application over raw ASGI, where a HEAD body has nowhere to hide.

    A real HTTP client (including ``TestClient``) is obliged to read no body from a
    HEAD answer, so it cannot tell an application that sends nothing from one that
    streams the whole file and gets it thrown away. Only the messages themselves say.
    """
    sent: list[dict] = []
    reads = 0

    async def drive() -> None:
        pairs = [("host", HOST), ("cookie", f"{SESSION_COOKIE}={cookie}")]
        if range_header is not None:
            pairs.append(("range", range_header))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "client": ("127.0.0.1", 51234),
            "server": ("127.0.0.1", 8733),
            "headers": [
                (name.encode("latin-1"), value.encode("latin-1")) for name, value in pairs
            ],
        }

        async def receive() -> dict:
            nonlocal reads
            reads += 1
            if reads == 1:
                return {"type": "http.request", "body": b"", "more_body": False}
            # A real server blocks in ``receive`` until the client goes away, and
            # ``StreamingResponse`` watches exactly this call to notice a disconnect.
            # Answering it with a disconnect would cancel the body being measured.
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def send(message: dict) -> None:
            sent.append(message)

        await app(scope, receive, send)

    asyncio.run(drive())
    start = next(message for message in sent if message["type"] == "http.response.start")
    headers = {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in start["headers"]
    }
    bodies = [
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    ]
    return start["status"], headers, bodies


@pytest.mark.parametrize(
    "range_header,status_code,start,end",
    [
        (None, 200, None, None),
        ("bytes=0-9", 206, 0, 9),
        ("bytes=10-", 206, 10, 99),
        ("bytes=-8", 206, 92, 99),
        ("bytes=10-" + HUGE, 206, 10, 99),
    ],
)
def test_a_head_answer_declares_the_bytes_a_get_would_send_and_sends_none_of_them(
    access, grants, range_header, status_code, start, end
):
    """The probe a player makes before it seeks: headers only, at the protocol layer."""
    grant_id = grant_of(grants, "clip.mp4")
    length = 100 if range_header is None else end - start + 1
    status, headers, bodies = asgi_exchange(
        access.app, "HEAD", media_url(grant_id), cookie=access.cookie,
        range_header=range_header,
    )
    assert status == status_code, headers
    assert headers["content-length"] == str(length), headers
    assert headers["accept-ranges"] == "bytes", headers
    assert headers["content-type"] == "video/mp4", headers
    assert headers["cache-control"] == "no-store", headers
    assert (
        headers.get("content-range")
        == (None if range_header is None else f"bytes {start}-{end}/100")
    ), headers
    assert bodies and all(chunk == b"" for chunk in bodies), [len(b) for b in bodies]


def test_a_get_body_reaches_the_wire_as_many_chunks_not_one_buffer(
    access, grants, monkeypatch
):
    """Bounded memory is only true if the answer is actually piecewise on the socket."""
    monkeypatch.setattr(media_routes, "CHUNK_BYTES", 7)
    grant_id = grant_of(grants, "clip.mp4")
    status, headers, bodies = asgi_exchange(
        access.app, "GET", media_url(grant_id), cookie=access.cookie
    )
    assert status == 200, headers
    assert headers["content-length"] == "100", headers
    chunks = [chunk for chunk in bodies if chunk]
    assert len(chunks) == 15, [len(chunk) for chunk in chunks]
    assert all(len(chunk) <= 7 for chunk in chunks), [len(chunk) for chunk in chunks]
    assert b"".join(chunks) == content_for("clip.mp4")


def test_a_partial_get_reaches_the_wire_as_chunks_of_its_own_slice(
    access, grants, monkeypatch
):
    monkeypatch.setattr(media_routes, "CHUNK_BYTES", 7)
    grant_id = grant_of(grants, "clip.mp4")
    status, headers, bodies = asgi_exchange(
        access.app, "GET", media_url(grant_id), cookie=access.cookie,
        range_header="bytes=90-",
    )
    assert status == 206, headers
    assert headers["content-range"] == "bytes 90-99/100", headers
    assert headers["content-length"] == "10", headers
    chunks = [chunk for chunk in bodies if chunk]
    assert b"".join(chunks) == content_for("clip.mp4")[90:]
    assert [len(chunk) for chunk in chunks] == [7, 3], chunks


# --------------------------------------------------------------- module shape and imports


def _imported_modules() -> list[str]:
    tree = ast.parse(
        (REPO_ROOT / "tekken_vod_helper" / "server" / "media_routes.py").read_text(
            encoding="utf-8"
        )
    )
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.append("." * node.level + (node.module or ""))
    return found


def test_media_routes_imports_only_the_frozen_dependencies():
    for name in _imported_modules():
        assert name in ALLOWED_IMPORTS, name


def test_media_routes_holds_no_module_level_state():
    """No grant cache, no per-module file handle, no application: state is app.state's."""
    for name, value in vars(media_routes).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
        assert not isinstance(value, (FastAPI, media_routes.FileGrants)), (
            f"{name} is module-level application or grant state"
        )


def _run_blocked(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _BLOCKER_SOURCE + "\n" + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _assert_ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


def test_media_routes_imports_with_the_gui_dependencies_blocked():
    _assert_ok(
        _run_blocked(
            "import importlib\n"
            "importlib.import_module('tekken_vod_helper.server.media_routes')\n"
            "print('OK')\n"
        )
    )


def test_an_application_with_media_routes_imports_no_gui_dependency(vault, tmp_path):
    """Wiring the route into ``create_app`` must not have dragged the desktop in."""
    data = tmp_path / "blocked-data"
    data.mkdir()
    _assert_ok(
        _run_blocked(
            "import sys\n"
            "from pathlib import Path\n"
            "from tekken_vod_helper.server.app import ServerSettings, create_app\n"
            "app = create_app(ServerSettings(data_dir=Path(%r), allowed_roots=(Path(%r),)))\n"
            "assert any(getattr(r, 'path', '') == '/api/v1/media/{grant_id}' for r in app.routes)\n"
            "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
            "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
            "assert not [name for name in sys.modules if name in %r], sorted(sys.modules)\n"
            "print('OK')\n" % (str(data), str(vault), list(BLOCKED))
        )
    )
