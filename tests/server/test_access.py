"""Packet 03 — the local session, the host/origin/CSRF checks and the file-grant path policy.

Everything here drives a real application from ``create_app`` through Starlette's
``TestClient`` on ``http://127.0.0.1:8731`` (or an explicitly different host where a
test needs one) and pins the frozen packet 03 contract:

* One use of the bootstrap credential creates the one and only session of that
  application: an HttpOnly ``tvh_session`` cookie plus a 303 back to ``/`` so the
  token leaves the address bar. A replay, a wrong token and a missing token are all
  the same indistinguishable ``bootstrap_invalid`` 403 with no cookie, the token is
  compared in constant time, and it never appears in a response body or a log record.
* Every route this packet adds is checked in one order: loopback host, then origin,
  then the session cookie, then (for a mutation) the CSRF header. The checks are route
  dependencies, not a global middleware, so packet 02 stays exactly as written:
  ``/api/v1/health``, ``/assets`` and the SPA fallback are public and an unowned
  ``/api`` path is still the ``not_found`` 404.
* A file becomes usable only through a grant: a configured root plus a relative path,
  or in-process by a native picker. The answer is an opaque id, a basename, a kind and
  a size. Traversal, absolute or drive-qualified paths, backslashes, NUL bytes, dot
  components and symlink escapes are refused, and no answer carries an absolute path,
  the bootstrap token, a cookie value or a CSRF token.
* There is no file-content endpoint, no native-grant route and no feature route, and
  nothing about one application's sessions, roots, grants or token is true of another.

``test_boot.py`` registers its own routes on the application it tests
(``/api/v1/counted``, ``/api/v1/explode``); the redaction and method-coverage checks
below use the same technique, because the error-response builder and the check order
are the things under test and packet 03 owns no route that may put a secret into
``details``.
"""

import dataclasses
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

uvicorn = pytest.importorskip("uvicorn")

from fastapi import Depends, FastAPI, Request
from pydantic import ValidationError
from starlette.testclient import TestClient

from tekken_vod_helper.server import security
from tekken_vod_helper.server.__main__ import (
    BOOTSTRAP_TOKEN_MASK,
    BootstrapCredentialFilter,
    main as server_main,
)
from tekken_vod_helper.server.__main__ import install_access_log_filter
from tekken_vod_helper.server.app import ServerSettings, StartupError, create_app
from tekken_vod_helper.server.schemas import ErrorBody, Grant, Health, Root, Session
from tekken_vod_helper.services import files as files_module
from tekken_vod_helper.services.files import FileGrantError, FileGrants

REPO_ROOT = Path(__file__).resolve().parents[2]

HOST = "127.0.0.1:8731"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"

#: Pinned so a test can compare an answer against the configured credential.
BOOTSTRAP_TOKEN = "owner-changed-bootstrap-7Zt2pQm1xK4d"

SECRET_TEXT = "correct-horse-battery-staple"
BUILD_ID = "build-2026.11.21-a"
INDEX_HTML = (
    "<!doctype html><html><head><title>Tekken VOD Helper</title></head>"
    "<body><div id=\"root\">INDEX-MARKER</div></body></html>"
)

#: The GUI dependencies a headless server import must never need (the same list as
#: tests/server/test_boot.py and tests/test_headless_imports.py, repeated so this
#: contract stays independent of both).
BLOCKED = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

_BLOCKER_SOURCE = """
import sys


class _GuiDependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/server/test_access.py: " + name)
        return None


sys.meta_path.insert(0, _GuiDependencyBlocker(%r))
""" % (list(BLOCKED),)

OMIT = object()

BAD_ROOT_BODY = {"root_id": "not-a-real-root-id", "path": "notes.txt"}


def protected_calls(
    grant_id: str = "not-a-real-grant-id", body: dict | None = None
) -> list[tuple[str, str, str, dict]]:
    """The four protected calls, with placeholders where a blocked request never lands.

    The checks run before the handler, so an unknown id still answers 401/403 - which
    is what lets one table cover every protected route.
    """
    body = BAD_ROOT_BODY if body is None else body
    return [
        ("session", "GET", SESSION_PATH, {}),
        ("roots", "GET", ROOTS_PATH, {}),
        ("grants.create", "POST", GRANTS_PATH, {"json": body}),
        ("grants.read", "GET", f"{GRANTS_PATH}/{grant_id}", {}),
    ]


CALLS = protected_calls()
CALL_IDS = [call[0] for call in CALLS]
SAFE_CALLS = [call for call in CALLS if call[1] != "POST"]
UNSAFE_CALLS = [call for call in CALLS if call[1] == "POST"]


def request_as(
    client: TestClient,
    method: str,
    path: str,
    *,
    host: str | None = None,
    origin: str | None | object = OMIT,
    csrf: str | None | object = OMIT,
    headers: dict | None = None,
    **kwargs,
):
    """One request carrying exactly the credentials the test asked for.

    ``origin=None``/``csrf=None`` mean "send no such header"; no client in this file
    has default headers, so nothing leaks a credential the test meant to withhold.
    """
    sent = dict(headers or {})
    if host is not None:
        sent["host"] = host
    if origin is not OMIT and origin is not None:
        sent["Origin"] = str(origin)
    if csrf is not OMIT and csrf is not None:
        sent[CSRF_HEADER] = str(csrf)
    return client.request(method, path, headers=sent or None, **kwargs)


def make_client(app: FastAPI, *, base_url: str = BASE_URL, cookies: dict | None = None):
    return TestClient(app, base_url=base_url, cookies=cookies, follow_redirects=False)


def settings_for(
    data_dir: Path,
    roots: tuple[Path, ...] = (),
    *,
    token: str | None = BOOTSTRAP_TOKEN,
    static_dir: Path | None = None,
) -> ServerSettings:
    return ServerSettings(
        data_dir=data_dir,
        static_dir=static_dir,
        allowed_roots=roots,
        bootstrap_token=token,
    )


def make_app(
    data_dir: Path,
    *roots: Path,
    token: str | None = BOOTSTRAP_TOKEN,
    static_dir: Path | None = None,
) -> FastAPI:
    return create_app(
        settings_for(data_dir, tuple(roots), token=token, static_dir=static_dir)
    )


def bootstrap(client: TestClient, token: str | None = BOOTSTRAP_TOKEN, **kwargs):
    params = {} if token is None else {"token": token}
    return client.get(BOOTSTRAP_PATH, params=params, **kwargs)


def set_cookie_of(response) -> str:
    cookies = response.headers.get_list("set-cookie")
    assert len(cookies) == 1, cookies
    return cookies[0]


def cookie_of(response) -> str:
    name, _, rest = set_cookie_of(response).partition("=")
    assert name == SESSION_COOKIE, name
    return rest.split(";")[0]


@dataclasses.dataclass
class Access:
    """A bootstrapped client plus the two secrets the session owns."""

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

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    def grants(self):
        return self.app.state.file_grants


def open_session(app: FastAPI, *, token: str = BOOTSTRAP_TOKEN) -> Access:
    """Bootstrap once, the way the packet 05 launcher will, and keep the client."""
    client = make_client(app)
    response = bootstrap(client, token)
    assert response.status_code == 303, response.text
    cookie = client.cookies.get(SESSION_COOKIE)
    assert cookie, "the browser-visible cookie must be the session credential"
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(app=app, client=client, cookie=cookie, csrf=session.json()["csrf_token"])


def create_grant(access: Access, root_id: str, path: str):
    return access.post(GRANTS_PATH, json={"root_id": root_id, "path": path})


def root_ids(access: Access) -> list[str]:
    response = access.get(ROOTS_PATH)
    assert response.status_code == 200, response.text
    return [entry["root_id"] for entry in response.json()]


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
        # A HEAD answer carries no body by definition, so the declared JSON type
        # above is the whole contract for it.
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


def link(target: str, name: Path) -> None:
    """A symlink, or a skip on a host that cannot make one."""
    try:
        os.symlink(target, str(name))
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - host policy
        pytest.skip(f"this host cannot create symlinks: {exc}")


def write_static_build(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    asset = root / "assets" / "app.js"
    asset.parent.mkdir(parents=True, exist_ok=True)
    asset.write_text("console.log('asset-marker');", encoding="utf-8")
    (root / "build.json").write_text(json.dumps({"build_id": BUILD_ID}), encoding="utf-8")
    return root


def texts_of(*responses) -> str:
    return "\n".join(
        r.text + "\n" + "\n".join(v for _, v in r.headers.items()) for r in responses
    )


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def static_dir(tmp_path: Path) -> Path:
    return write_static_build(tmp_path / "build")


@pytest.fixture
def vault(outside: Path) -> Path:
    """The configured recording root: files, a directory, dot names and symlinks.

    It depends on ``outside`` so a symlink that escapes is a real escape to a real
    file, never a dangling link that would fail for the wrong reason.
    """
    root = outside.parent / "vault"
    (root / "sets" / "set-a").mkdir(parents=True)
    (root / "sets" / "set-a" / "game1.mkv").write_bytes(b"game-one-bytes")
    (root / "sets" / "..b").write_text("awkward nested name\n", encoding="utf-8")
    (root / "notes.txt").write_text("round one started at 12:04\n", encoding="utf-8")
    (root / ".hidden").write_text("dot file\n", encoding="utf-8")
    (root / "..b").write_text("awkward name\n", encoding="utf-8")
    link("..", root / "escape-up")
    link("../outside/elsewhere.bin", root / "escape-link")
    link("../outside", root / "escape-dir")
    link("notes.txt", root / "internal-link")
    link("sets", root / "internal-dir")
    return root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A directory no root covers: reachable only by escaping ``vault``."""
    root = tmp_path / "outside"
    root.mkdir()
    (root / "elsewhere.bin").write_bytes(b"elsewhere")
    return root


@pytest.fixture
def second_root(tmp_path: Path) -> Path:
    root = tmp_path / "exports"
    (root / "clips").mkdir(parents=True)
    return root


@pytest.fixture
def app(data_dir, vault):
    return make_app(data_dir, vault)


@pytest.fixture
def access(app, vault, data_dir) -> Access:
    session = open_session(app)
    # Every answer the fixture produced must be clean too.
    assert_nothing_leaked(
        session.get(SESSION_PATH),
        secrets_=(BOOTSTRAP_TOKEN, session.cookie),
        paths=(vault, data_dir, Path(vault).parent),
    )
    return session


# --------------------------------------------------------------------- settings/shape


def test_server_settings_gains_the_frozen_fields_with_defaults(data_dir, vault):
    settings = ServerSettings(data_dir=data_dir)
    assert [field.name for field in dataclasses.fields(settings)] == [
        "data_dir",
        "static_dir",
        "instance_id",
        "allowed_roots",
        "bootstrap_token",
    ]
    assert settings.allowed_roots == ()
    assert settings.bootstrap_token is None
    configured = ServerSettings(
        data_dir=data_dir, allowed_roots=(vault,), bootstrap_token="t"
    )
    assert configured.allowed_roots == (vault,)
    assert configured.bootstrap_token == "t"
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.bootstrap_token = "other"


def test_new_schemas_have_exactly_the_frozen_fields():
    assert set(Session.model_fields) == {"csrf_token"}
    assert set(Root.model_fields) == {"root_id", "label"}
    assert set(Grant.model_fields) == {"grant_id", "name", "kind", "size"}
    assert Session(csrf_token="a").model_dump() == {"csrf_token": "a"}
    assert Root(root_id="a", label="vault").model_dump() == {"root_id": "a", "label": "vault"}
    assert Grant(grant_id="a", name="n", kind="file", size=3).model_dump() == {
        "grant_id": "a",
        "name": "n",
        "kind": "file",
        "size": 3,
    }
    assert Grant(grant_id="a", name="n", kind="directory", size=None).model_dump()["size"] is None


def test_grant_schema_refuses_any_other_kind_or_a_text_size():
    with pytest.raises(ValidationError):
        Grant(grant_id="a", name="n", kind="symlink", size=None)
    with pytest.raises(ValidationError):
        Grant(grant_id="a", name="n", kind="file", size="3 bytes")


def test_the_packet_02_schemas_are_unchanged():
    assert set(Health.model_fields) == {"status", "api_version", "instance_id", "build_id"}
    assert set(ErrorBody.model_fields) == {"code", "message", "details", "retryable"}


def test_the_application_exposes_its_secrets_in_process_only(data_dir, vault):
    app = make_app(data_dir, vault, token=BOOTSTRAP_TOKEN)
    assert app.state.bootstrap_token == BOOTSTRAP_TOKEN
    assert isinstance(app.state.file_grants, FileGrants)
    assert [entry.label for entry in app.state.file_grants.roots()] == ["vault"]


def test_a_missing_bootstrap_token_is_generated_per_application(data_dir):
    first = create_app(ServerSettings(data_dir=data_dir))
    second = create_app(ServerSettings(data_dir=data_dir))
    for app in (first, second):
        token = app.state.bootstrap_token
        assert isinstance(token, str) and token
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token), token
    assert first.state.bootstrap_token != second.state.bootstrap_token
    assert bootstrap(make_client(first), first.state.bootstrap_token).status_code == 303
    assert bootstrap(make_client(second), first.state.bootstrap_token).status_code == 403


def test_the_registered_routes_are_exactly_the_frozen_five(data_dir, vault, static_dir):
    app = make_app(data_dir, vault, static_dir=static_dir)
    routes = {
        route.path: sorted(getattr(route, "methods", None) or []) for route in app.routes
    }
    assert set(routes) == {
        "/api/v1/health",
        "/api/v1/session",
        "/api/v1/session/bootstrap",
        "/api/v1/files/roots",
        "/api/v1/files/grants",
        "/api/v1/files/grants/{grant_id}",
        "/api/v1/jobs",
        "/api/v1/jobs/{job_id}",
        "/api/v1/jobs/{job_id}/log",
        "/api/v1/jobs/{job_id}/cancel",
        "/api/v1/capabilities",
        "/api/v1/media/{grant_id}",
        # Packet 12b: the playback preparation family - one submission, one grant's state,
        # and the cached artifact delivery beside packet 06's media route.
        "/api/v1/playback/artifacts/{cache_key}",
        "/api/v1/playback/prepare",
        "/api/v1/playback/{grant_id}",
        # Packet 18a: the overlay family the Live screen owns.
        "/api/v1/overlay",
        "/api/v1/overlay/capture",
        "/api/v1/overlay/reset-scores",
        "/api/v1/overlay/start",
        "/api/v1/overlay/stop",
        "/api/v1/overlay/swap",
        "/api/v1/project",
        "/api/v1/project/load",
        "/api/v1/project/save",
        "/api/v1/project/recovery",
        "/api/v1/project/commands",
        "/api/v1/detection",
        "/api/v1/detection/{job_id}/proposal",
        "/api/v1/detection/{job_id}/apply",
        "/api/v1/detection/{job_id}/reject",
        # Packet 15a: the export dry run, the export job, and its outcome.
        "/api/v1/export",
        "/api/v1/export/plan",
        "/api/v1/export/{job_id}/result",
        "/api/v1/integrations/credentials",
        # Packet 18a: the OBS settings, their check, and the start.gg bracket picker.
        "/api/v1/integrations/obs/check",
        "/api/v1/integrations/obs/settings",
        "/api/v1/integrations/startgg/apply-match",
        "/api/v1/integrations/startgg/apply-overlay",
        "/api/v1/integrations/startgg/select",
        "/api/v1/integrations/startgg/sets",
        "/api/v1/integrations/startgg/token",
        "/api/v1/integrations/startgg/tournaments",
        "/api/v1/integrations/youtube/authorization",
        "/api/v1/integrations/youtube/authorize",
        "/api/v1/integrations/youtube/authorize/complete",
        "/api/v1/integrations/youtube/callback",
        "/api/v1/integrations/youtube/client",
        # Packet 21a: the upload review queue, the reads and writes it takes to review it
        # locally, the confirmation a submission needs, and one submission job's outcome.
        "/api/v1/uploads",
        "/api/v1/uploads/load",
        "/api/v1/uploads/videos",
        "/api/v1/uploads/rows/{upload_id}/match",
        "/api/v1/uploads/rows/{upload_id}",
        "/api/v1/uploads/save",
        "/api/v1/uploads/revert",
        "/api/v1/uploads/preview",
        "/api/v1/uploads/submit",
        "/api/v1/uploads/jobs/{job_id}/result",
        "/assets",
    }
    assert routes["/api/v1/session"] == ["GET"]
    assert routes["/api/v1/session/bootstrap"] == ["GET"]
    assert routes["/api/v1/files/roots"] == ["GET"]
    assert routes["/api/v1/files/grants"] == ["POST"]
    assert routes["/api/v1/files/grants/{grant_id}"] == ["GET"]
    # Packet 10: job reads and cancellation only; submission arrives with feature packets.
    assert routes["/api/v1/jobs"] == ["GET"]
    assert routes["/api/v1/jobs/{job_id}"] == ["GET"]
    assert routes["/api/v1/jobs/{job_id}/log"] == ["GET"]
    assert routes["/api/v1/jobs/{job_id}/cancel"] == ["POST"]
    # Packet 09: the envelope is a read, and its four writes are its own paths.
    assert routes["/api/v1/capabilities"] == ["GET"]
    assert routes["/api/v1/project"] == ["GET"]
    assert routes["/api/v1/project/load"] == ["POST"]
    assert routes["/api/v1/project/save"] == ["POST"]
    assert routes["/api/v1/project/recovery"] == ["POST"]
    assert routes["/api/v1/project/commands"] == ["POST"]
    # Packet 06: one grant-addressed media route, read by whole body or byte range.
    assert routes["/api/v1/media/{grant_id}"] == ["GET", "HEAD"]
    # Packet 12b: a preparation is submitted as a POST, its state is read per grant, and
    # the cached artifact is delivered by GET/HEAD under packet 06's byte-range contract.
    assert routes["/api/v1/playback/prepare"] == ["POST"]
    assert routes["/api/v1/playback/artifacts/{cache_key}"] == ["GET", "HEAD"]
    assert routes["/api/v1/playback/{grant_id}"] == ["GET"]
    # Packet 22a: a detection is submitted, and its proposal is read, applied or rejected.
    assert routes["/api/v1/detection"] == ["POST"]
    assert routes["/api/v1/detection/{job_id}/proposal"] == ["GET"]
    assert routes["/api/v1/detection/{job_id}/apply"] == ["POST"]
    assert routes["/api/v1/detection/{job_id}/reject"] == ["POST"]
    # Packet 15a: an export is planned and submitted as a POST, and its outcome is read.
    assert routes["/api/v1/export/plan"] == ["POST"]
    assert routes["/api/v1/export"] == ["POST"]
    assert routes["/api/v1/export/{job_id}/result"] == ["GET"]
    # Packet 20: the credentials status is a read, its writes are PUT/DELETE, and the
    # YouTube family has two completion doors - the browser callback and the paste.
    assert routes["/api/v1/integrations/credentials"] == ["GET"]
    assert routes["/api/v1/integrations/startgg/token"] == ["DELETE", "PUT"]
    assert routes["/api/v1/integrations/youtube/client"] == ["PUT"]
    assert routes["/api/v1/integrations/youtube/authorize"] == ["POST"]
    assert routes["/api/v1/integrations/youtube/authorize/complete"] == ["POST"]
    assert routes["/api/v1/integrations/youtube/callback"] == ["GET"]
    assert routes["/api/v1/integrations/youtube/authorization"] == ["DELETE"]
    # Packet 18a: the overlay is read and published on one path, its five actions are
    # their own POSTs, the OBS endpoint is read and written on one path, and the bracket
    # picker reads two things and writes three.
    assert routes["/api/v1/overlay"] == ["GET", "PUT"]
    assert routes["/api/v1/overlay/start"] == ["POST"]
    assert routes["/api/v1/overlay/stop"] == ["POST"]
    assert routes["/api/v1/overlay/swap"] == ["POST"]
    assert routes["/api/v1/overlay/reset-scores"] == ["POST"]
    assert routes["/api/v1/overlay/capture"] == ["POST"]
    assert routes["/api/v1/integrations/obs/settings"] == ["GET", "PUT"]
    assert routes["/api/v1/integrations/obs/check"] == ["POST"]
    assert routes["/api/v1/integrations/startgg/tournaments"] == ["GET"]
    assert routes["/api/v1/integrations/startgg/sets"] == ["GET"]
    assert routes["/api/v1/integrations/startgg/select"] == ["POST"]
    assert routes["/api/v1/integrations/startgg/apply-overlay"] == ["POST"]
    assert routes["/api/v1/integrations/startgg/apply-match"] == ["POST"]
    # Packet 21a: the queue and one submission's outcome are reads; the eight ways to move that
    # session -- six local writes, one channel read, one confirmed submission -- are one unsafe
    # method each, and the row itself is edited by PUT rather than POST.
    assert routes["/api/v1/uploads"] == ["GET"]
    assert routes["/api/v1/uploads/load"] == ["POST"]
    assert routes["/api/v1/uploads/videos"] == ["POST"]
    assert routes["/api/v1/uploads/rows/{upload_id}/match"] == ["POST"]
    assert routes["/api/v1/uploads/rows/{upload_id}"] == ["PUT"]
    assert routes["/api/v1/uploads/save"] == ["POST"]
    assert routes["/api/v1/uploads/revert"] == ["POST"]
    assert routes["/api/v1/uploads/preview"] == ["POST"]
    assert routes["/api/v1/uploads/submit"] == ["POST"]
    assert routes["/api/v1/uploads/jobs/{job_id}/result"] == ["GET"]
    # The native-grant route (desktop shell packet): the keyless application above carries
    # no such path, and the same application built with a shell key carries exactly one
    # more — the shell's own POST, authenticated by the key header and nothing else.
    assert "/api/v1/files/native-grants" not in routes
    keyed = create_app(
        ServerSettings(
            data_dir=data_dir,
            static_dir=static_dir,
            allowed_roots=(vault,),
            bootstrap_token=BOOTSTRAP_TOKEN,
            shell_grant_key="9f5a2c7e41b8d063af29c81e5b740d92e6c31f8a05b27d49e1c6830af5b27d04",
        )
    )
    keyed_routes = {
        route.path: sorted(getattr(route, "methods", None) or [])
        for route in keyed.routes
    }
    assert keyed_routes["/api/v1/files/native-grants"] == ["POST"]
    assert set(keyed_routes) - set(routes) == {"/api/v1/files/native-grants"}


def test_no_feature_route_or_path_addressed_reader_is_registered(data_dir, vault):
    paths = [route.path for route in make_app(data_dir, vault).routes]
    # Packet 09 registered ``/api/v1/project`` and ``/api/v1/capabilities``, packet 06
    # registered ``/api/v1/media/{grant_id}`` and packet 20 registered
    # ``/api/v1/integrations``; every other family below stays unregistered.
    # Packet 18a owns the ``/api/v1/overlay`` family now, so it is no longer banned.
    for family in (
        "/api/v1/files/native",
        "/api/v1/files/content",
        "/api/v1/files/read",
        "/api/v1/files/browse",
    ):
        assert not any(path.startswith(family) for path in paths), paths
    assert not any(path.startswith("/api/v1/project/") and path.count("/") > 4
                   for path in paths), paths
    # Packet 06's media route is addressed by a grant id alone: no stream, thumbnail or
    # path-naming reader may appear beside it, and the grant id is not a path.
    assert [path for path in paths if path.startswith("/api/v1/media")] == [
        "/api/v1/media/{grant_id}"
    ], paths
    session = open_session(make_app(data_dir, vault))
    for path in ("/api/v1/files/native", "/api/v1/files/content", "/api/v1/media"):
        assert_json_error(session.get(path, params={"path": "/etc/passwd"}), 404, "not_found")
    # A configured-root reader ignores a path argument instead of serving it.
    roots = session.get(ROOTS_PATH, params={"path": "/etc/passwd"})
    assert roots.status_code == 200, roots.text
    assert "/etc/passwd" not in roots.text
    assert [entry["label"] for entry in roots.json()] == ["vault"]


# ---------------------------------------------------------------------------- bootstrap


def test_a_correct_bootstrap_token_starts_the_session_and_redirects_to_root(data_dir, vault):
    app = make_app(data_dir, vault)
    client = make_client(app)
    response = bootstrap(client)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/"
    assert response.text == ""
    assert set_cookie_of(response).startswith(f"{SESSION_COOKIE}=")
    assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN,), paths=(vault,))
    assert client.get(SESSION_PATH, headers={"Origin": ORIGIN}).status_code == 200


def test_the_bootstrap_cookie_carries_exactly_the_frozen_attributes(data_dir, vault):
    app = make_app(data_dir, vault)
    response = bootstrap(make_client(app))
    raw = set_cookie_of(response)
    value = cookie_of(response)
    attributes = [
        part.split("=")[0].strip().lower() for part in raw.split(";")[1:]
    ]
    assert sorted(attributes) == ["httponly", "path", "samesite"]
    lowered = raw.lower()
    assert "path=/" in lowered and "samesite=strict" in lowered
    assert "max-age" not in attributes and "expires" not in attributes
    assert "secure" not in attributes, "loopback is plain HTTP: Secure would break it"
    assert value != BOOTSTRAP_TOKEN
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", value), value
    fresh = make_client(app)
    assert fresh.get(SESSION_PATH, headers={"Origin": ORIGIN}).status_code == 401
    assert make_client(app, cookies={SESSION_COOKIE: value}).get(
        SESSION_PATH, headers={"Origin": ORIGIN}
    ).status_code == 200


def test_the_bootstrap_token_is_spent_after_one_use(data_dir, vault):
    app = make_app(data_dir, vault)
    started = open_session(app)
    replay = bootstrap(make_client(app))
    body = assert_json_error(replay, 403, "bootstrap_invalid")
    assert body["retryable"] is False
    assert replay.headers.get_list("set-cookie") == []
    assert started.get(SESSION_PATH).status_code == 200, "the first session survives"


def test_a_second_bootstrap_cannot_create_a_second_session(data_dir, vault):
    app = make_app(data_dir, vault)
    first = open_session(app)
    with pytest.raises(AssertionError):
        open_session(app)
    assert first.client.cookies.get(SESSION_COOKIE) == first.cookie
    assert_json_error(bootstrap(make_client(app)), 403, "bootstrap_invalid")


def test_a_wrong_token_is_refused_and_sets_no_cookie(data_dir, vault):
    app = make_app(data_dir, vault)
    wrong_values = (
        "",
        "wrong",
        BOOTSTRAP_TOKEN + "x",
        BOOTSTRAP_TOKEN[:-1],
        BOOTSTRAP_TOKEN.lower(),
        BOOTSTRAP_TOKEN.replace("-", ""),
        "0" * len(BOOTSTRAP_TOKEN),
    )
    for wrong in wrong_values:
        response = bootstrap(make_client(app), wrong)
        body = assert_json_error(response, 403, "bootstrap_invalid")
        assert body["retryable"] is False
        assert response.headers.get_list("set-cookie") == []
    assert bootstrap(make_client(app)).status_code == 303, "a rejection spent nothing"


def test_a_missing_token_is_refused(data_dir, vault):
    app = make_app(data_dir, vault)
    assert_json_error(bootstrap(make_client(app), None), 403, "bootstrap_invalid")
    assert_json_error(
        make_client(app).get(BOOTSTRAP_PATH, params={"not-token": "x"}),
        403,
        "bootstrap_invalid",
    )


def test_a_non_ascii_bootstrap_token_is_refused_and_not_a_server_error(
    data_dir, vault
):
    """Check the credential through a text a client is allowed to send.

    ``secrets.compare_digest`` raises ``TypeError`` for a ``str`` holding a non-ASCII
    character, and the query string is exactly such a str. A guess in another alphabet
    has to be the same ``bootstrap_invalid`` 403 as any other guess, not a 500 with a
    logged traceback, and it must not spend the credential on the way there.
    """
    app = make_app(data_dir, vault)
    for guess in ("\u00e9", "tok\u00e9n", "\u00fcber-\u00b5", "\N{SNOWMAN}", "0" * 43 + "\u00e9"):
        response = bootstrap(make_client(app), guess)
        body = assert_json_error(response, 403, "bootstrap_invalid")
        assert body["retryable"] is False
        assert response.headers.get_list("set-cookie") == []
    assert bootstrap(make_client(app)).status_code == 303, "a failed guess spent nothing"


def test_a_configured_non_ascii_bootstrap_token_still_authenticates(data_dir, vault):
    """The encoding is for the client's sake, not a limit on what the operator may use."""
    token = "h\u00e9llo-\u00fcber-\u7981\u308c\u309e"
    app = make_app(data_dir, vault, token=token)
    assert app.state.bootstrap_token == token
    assert bootstrap(make_client(app), token).status_code == 303
    assert_json_error(bootstrap(make_client(app), token + "\u00e9"), 403, "bootstrap_invalid")


def test_a_non_ascii_session_cookie_is_refused_and_not_a_server_error(access):
    """Check 3 against a raw header byte, which Starlette decodes as latin-1.

    The request has to carry no valid cookie (a stranger client) while the application
    already has a session, so the answer comes from the comparison and not from the
    "this application has no session yet" short circuit.
    """
    stranger = make_client(access.app)
    for cookie in (b"tvh_session=\xe9", b"tvh_session=\xff\xfe", b"tvh_session=\xc3\xa9"):
        response = stranger.request(
            "GET",
            SESSION_PATH,
            headers=[(b"cookie", cookie), (b"origin", ORIGIN.encode())],
        )
        assert_json_error(response, 401, "unauthenticated")
    assert access.get(SESSION_PATH).status_code == 200, "the real session still works"


def test_a_non_ascii_csrf_header_is_refused_and_not_a_server_error(access):
    """Check 4 against a raw header byte on a mutation with an otherwise valid session."""
    for csrf in (b"\xe9", b"h\xc3\xa9llo", b"\xff"):
        response = access.client.request(
            "POST",
            GRANTS_PATH,
            headers=[(b"origin", ORIGIN.encode()), (b"x-tvh-csrf", csrf)],
            json=BAD_ROOT_BODY,
        )
        assert_json_error(response, 403, "csrf_failed")
    assert access.call("POST", GRANTS_PATH, json=BAD_ROOT_BODY).status_code == 404


def test_compare_secret_does_what_the_builtin_one_cannot_on_text():
    """Why the packet wraps compare_digest: the builtin refuses non-ASCII str."""
    assert security.compare_secret("h\u00e9llo", "h\u00e9llo")
    assert not security.compare_secret("h\u00e9llo", "hello")
    assert not security.compare_secret("", "\u00e9")
    with pytest.raises(TypeError):
        secrets.compare_digest("h\u00e9llo", "h\u00e9llo")


def test_a_blank_configured_bootstrap_token_refuses_startup(data_dir, vault):
    """Only ``None`` generates a credential; a blank one is refused, never rewritten.

    Silently replacing ``""`` with a random token would print a launcher credential that
    no configuration produced, and an empty credential that *is* honoured would let any
    local page mint a session with ``?token=``. Neither is what the operator asked for,
    so the application simply refuses to start.
    """
    for blank in ("", " ", "\t", "  \n"):
        with pytest.raises(StartupError) as excinfo:
            create_app(settings_for(data_dir, (vault,), token=blank))
        assert "blank" in str(excinfo.value)
    assert create_app(settings_for(data_dir, (vault,), token="x")).state.bootstrap_token == "x"
    assert create_app(settings_for(data_dir, (vault,), token=None)).state.bootstrap_token
    # The store keeps what it is given: refusing a blank credential is the boundary's
    # job, and create_app is the only way to build a serving application.
    assert security.SessionStore("").bootstrap_token == ""
    assert security.SessionStore(None).bootstrap_token != ""


def test_every_bootstrap_rejection_is_the_same_answer(data_dir, vault):
    """Wrong, missing and replayed must be indistinguishable to the caller."""
    app = make_app(data_dir, vault)
    responses = [
        bootstrap(make_client(app), "wrong"),
        bootstrap(make_client(app), None),
    ]
    open_session(app)
    responses.append(bootstrap(make_client(app)))
    answers = {(r.status_code, r.json()["code"]) for r in responses}
    assert answers == {(403, "bootstrap_invalid")}, answers
    assert all(not r.headers.get_list("set-cookie") for r in responses)
    assert texts_of(*responses).count("tvh_session") == 0


def compared(value: object) -> str:
    """A ``compare_digest`` argument as text, whether it arrived as bytes or str.

    The secrets comparisons encode to UTF-8 so a non-ASCII credential cannot raise
    (``compare_digest`` rejects non-ASCII ``str``), so the spies read arguments that may
    be bytes either way and assert on the secret itself rather than its container.
    """
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def test_bootstrap_compares_the_token_in_constant_time(data_dir, vault, monkeypatch):
    """The credential must reach ``secrets.compare_digest``, never an ``==`` shortcut."""
    app = make_app(data_dir, vault)
    seen: list[tuple[str, str]] = []
    real = secrets.compare_digest

    def spy(left, right):
        seen.append((compared(left), compared(right)))
        return real(left, right)

    monkeypatch.setattr(security.secrets, "compare_digest", spy)
    assert bootstrap(make_client(app), "the-wrong-token").status_code == 403
    assert bootstrap(make_client(app)).status_code == 303
    assert len(seen) == 2, seen
    for pair in seen:
        assert BOOTSTRAP_TOKEN in pair, pair
    assert {"the-wrong-token", BOOTSTRAP_TOKEN} == set(seen[0]), seen
    assert set(seen[1]) == {BOOTSTRAP_TOKEN} or BOOTSTRAP_TOKEN in seen[1], seen


def test_bootstrap_applies_the_host_check_only(data_dir, vault):
    """No origin and no session are needed to bootstrap; a foreign host still blocks."""
    app = make_app(data_dir, vault)
    response = bootstrap(make_client(app), headers={"host": "evil.example"})
    assert_json_error(response, 403, "forbidden_host")
    assert response.headers.get_list("set-cookie") == []
    assert bootstrap(make_client(app)).status_code == 303, "a host failure spent nothing"
    wrong_origin = bootstrap(make_client(app), "wrong", headers={"Origin": "http://evil.example"})
    assert_json_error(wrong_origin, 403, "bootstrap_invalid", )
    assert_json_error(
        bootstrap(make_client(app), headers={"host": "localhost.evil.example"}),
        403,
        "forbidden_host",
    )


def test_a_correct_bootstrap_on_a_foreign_host_creates_no_session(data_dir, vault):
    app = make_app(data_dir, vault)
    for host in ("evil.example", "127.0.0.1.evil.example", "localhost.evil.example", "testserver"):
        response = bootstrap(make_client(app), headers={"host": host})
        assert_json_error(response, 403, "forbidden_host")
        assert response.headers.get_list("set-cookie") == []
    client = make_client(app)
    assert bootstrap(client).status_code == 303
    assert client.cookies.get(SESSION_COOKIE)


def test_the_bootstrap_credential_never_appears_in_any_answer(data_dir, vault):
    app = make_app(data_dir, vault)
    client = make_client(app)
    responses = [
        bootstrap(client),
        request_as(client, "GET", SESSION_PATH, origin=ORIGIN),
        request_as(client, "GET", SESSION_PATH),
        request_as(client, "GET", ROOTS_PATH, origin=ORIGIN),
        bootstrap(make_client(app), "wrong"),
        bootstrap(make_client(app), None),
        bootstrap(make_client(app), headers={"host": "evil.example"}),
        make_client(app).get("/api/v1/nope"),
        make_client(app).get("/api/v1/health"),
    ]
    for response in responses:
        assert BOOTSTRAP_TOKEN not in response.text, response.request.url
        assert BOOTSTRAP_TOKEN not in " ".join(
            value for _, value in response.headers.items()
        ), response.request.url
        assert "bootstrap?token" not in response.text
    assert responses[0].headers["location"] == "/"


def test_no_token_cookie_or_csrf_ever_reaches_the_log(data_dir, vault, caplog):
    app = make_app(data_dir, vault)
    session = open_session(app)
    csrf = session.client.get(SESSION_PATH, headers={"Origin": ORIGIN}).json()["csrf_token"]
    # The test transport logs its own request lines at INFO, including the query string
    # it was asked to fetch. That is this file's client, not the server: the claim under
    # test is that nothing the application logs repeats a credential.
    caplog.set_level(logging.WARNING, logger="httpx2")
    with caplog.at_level(logging.DEBUG):
        bootstrap(session.client)
        bootstrap(make_client(app), "wrong")
        bootstrap(make_client(app), None)
        request_as(make_client(app), "GET", SESSION_PATH, origin=ORIGIN)
        request_as(session.client, "GET", SESSION_PATH, host="evil.example", origin=ORIGIN)
        request_as(
            session.client, "POST", GRANTS_PATH, origin=ORIGIN, csrf="wrong", json=BAD_ROOT_BODY
        )
        create_grant(session, root_ids(session), "../outside/elsewhere.bin")
        create_grant(session, "not-a-real-root-id", "notes.txt")
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (BOOTSTRAP_TOKEN, session.cookie, csrf):
        assert secret not in logged
        assert secret not in caplog.text
    assert str(vault) not in logged
    assert str(vault / "notes.txt") not in logged


# ----------------------------------------------------------------------- session route


def test_the_session_route_reports_only_a_csrf_token(access, vault):
    response = access.get(SESSION_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"csrf_token"}
    csrf = body["csrf_token"]
    assert isinstance(csrf, str) and csrf
    assert csrf != access.cookie
    assert csrf != BOOTSTRAP_TOKEN
    assert re.fullmatch(r"[A-Za-z0-9_-]{22,}", csrf), csrf
    assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN, access.cookie), paths=(vault,))
    assert response.headers.get_list("set-cookie") == [], "reading a session rotates nothing"


def test_the_csrf_token_is_stable_for_a_session_and_random_per_application(data_dir, vault):
    first = open_session(make_app(data_dir, vault))
    second = open_session(make_app(data_dir, vault))
    assert first.get(SESSION_PATH).json()["csrf_token"] == first.csrf
    assert second.get(SESSION_PATH).json()["csrf_token"] == second.csrf
    assert first.csrf != second.csrf
    assert first.cookie != second.cookie


def test_the_session_route_is_read_only(access):
    assert_json_error(access.post(SESSION_PATH, json={}), 405, "method_not_allowed")
    assert_json_error(access.call("DELETE", SESSION_PATH), 405, "method_not_allowed")


# ------------------------------------------------------- host / origin / CSRF coverage


@pytest.mark.parametrize("name,method,path,kwargs", CALLS, ids=CALL_IDS)
def test_a_protected_route_needs_a_session_cookie(data_dir, vault, name, method, path, kwargs):
    app = make_app(data_dir, vault)
    response = request_as(make_client(app), method, path, origin=ORIGIN, **kwargs)
    body = assert_json_error(response, 401, "unauthenticated")
    assert body["retryable"] is False
    assert body["details"] == {}
    assert response.headers.get_list("set-cookie") == [], "a rejection grants nothing"
    assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN,), paths=(vault,))


@pytest.mark.parametrize("name,method,path,kwargs", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize("cookie", ["", "bogus", "0" * 43, BOOTSTRAP_TOKEN, "tvh_session"])
def test_a_forged_or_empty_cookie_is_not_a_session(
    data_dir, vault, access, name, method, path, kwargs, cookie
):
    assert_json_error(
        request_as(
            make_client(access.app, cookies={SESSION_COOKIE: cookie}),
            method,
            path,
            origin=ORIGIN,
            **kwargs,
        ),
        401,
        "unauthenticated",
    )


@pytest.mark.parametrize("name,method,path,kwargs", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "127.0.0.1.evil.example",
        "localhost.evil.example",
        "evil.example:8731",
        "testserver",
        "127.0.0.2",
        "127.0.0.1:8731.evil.example",
        "evil.example#127.0.0.1:8731",
        "Localhost.evil.example",
        "[::1]",
        "127.0.0.1 ",
    ],
)
def test_a_foreign_host_is_refused_on_every_protected_route(
    access, name, method, path, kwargs, host
):
    assert_json_error(access.call(method, path, host=host, **kwargs), 403, "forbidden_host")


@pytest.mark.parametrize("name,method,path,kwargs", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize(
    "host",
    ["127.0.0.1:8731", "127.0.0.1", "localhost:8731", "localhost", "LOCALHOST:8731", "127.0.0.1:1"],
)
def test_loopback_hosts_are_accepted_with_any_port(access, host, name, method, path, kwargs):
    """A loopback Host with a different port is still this application."""
    response = access.call(method, path, host=host, origin=f"http://{host}", **kwargs)
    assert response.status_code not in (401, 403), response.text
    body = response.json()
    code = body.get("code") if isinstance(body, dict) else None
    assert code not in ("forbidden_host", "forbidden_origin", "unauthenticated")


@pytest.mark.parametrize("name,method,path,kwargs", CALLS, ids=CALL_IDS)
@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "http://127.0.0.1:9000",
        "https://127.0.0.1:8731",
        "http://localhost:8731",
        "null",
        "http://127.0.0.1",
        "http://127.0.0.18731",
        f"{ORIGIN}/extra",
        f"{ORIGIN} ",
        ORIGIN.upper(),
    ],
)
def test_an_origin_that_is_not_this_origin_is_refused(access, name, method, path, kwargs, origin):
    assert_json_error(access.call(method, path, origin=origin, **kwargs), 403, "forbidden_origin")


@pytest.mark.parametrize("name,method,path,kwargs", UNSAFE_CALLS, ids=[c[0] for c in UNSAFE_CALLS])
def test_a_mutation_needs_an_origin(access, name, method, path, kwargs):
    body = assert_json_error(
        access.call(method, path, origin=None, **kwargs), 403, "forbidden_origin"
    )
    assert body["details"] == {}


@pytest.mark.parametrize("name,method,path,kwargs", SAFE_CALLS, ids=[c[0] for c in SAFE_CALLS])
def test_a_read_needs_no_origin(access, name, method, path, kwargs):
    response = access.call(method, path, origin=None, csrf=None, **kwargs)
    assert response.status_code in (200, 201, 404), response.text
    body = response.json()
    code = body.get("code") if isinstance(body, dict) else None
    assert code not in ("forbidden_origin", "unauthenticated", "csrf_failed")


def test_only_get_and_head_may_omit_the_origin_and_only_mutations_need_csrf(data_dir, vault):
    """The method tables, pinned directly on the packet's own checks."""
    app = make_app(data_dir, vault)
    session = open_session(app)

    async def probe(request: Request):
        return {"ok": True}

    for path, methods in (
        ("/api/v1/head-probe", ["GET", "HEAD"]),
        ("/api/v1/options-probe", ["OPTIONS"]),
        ("/api/v1/put-probe", ["PUT"]),
        ("/api/v1/patch-probe", ["PATCH"]),
        ("/api/v1/delete-probe", ["DELETE"]),
    ):
        app.add_api_route(
            path, probe, methods=methods, dependencies=[Depends(security.require_session)]
        )

    for method, path in (
        ("HEAD", "/api/v1/head-probe"),
        ("GET", "/api/v1/head-probe"),
    ):
        assert session.call(method, path, origin=None).status_code == 200
    assert_json_error(
        session.call("HEAD", "/api/v1/head-probe", origin="http://evil.example"),
        403,
        "forbidden_origin",
    )
    assert_json_error(
        session.call("OPTIONS", "/api/v1/options-probe", origin=None), 403, "forbidden_origin"
    )
    assert session.call("OPTIONS", "/api/v1/options-probe", origin=ORIGIN).status_code == 200
    for method, path in (
        ("PUT", "/api/v1/put-probe"),
        ("PATCH", "/api/v1/patch-probe"),
        ("DELETE", "/api/v1/delete-probe"),
    ):
        assert_json_error(session.call(method, path, origin=None), 403, "forbidden_origin")
        assert_json_error(
            session.call(method, path, origin=ORIGIN, csrf=None), 403, "csrf_failed"
        )
        assert session.call(method, path, origin=ORIGIN).status_code == 200


@pytest.mark.parametrize("csrf", [None, "", "wrong", BOOTSTRAP_TOKEN, "0" * 43])
def test_a_mutation_needs_the_matching_csrf_header(access, csrf):
    response = access.call("POST", GRANTS_PATH, csrf=csrf, json=BAD_ROOT_BODY)
    body = assert_json_error(response, 403, "csrf_failed")
    assert body["retryable"] is False
    assert response.headers.get_list("set-cookie") == []


def test_the_csrf_header_name_and_value_are_exact(access, vault):
    root_id = root_ids(access)[0]
    assert access.call(
        "POST", GRANTS_PATH, csrf=None, headers={CSRF_HEADER.lower() + "-x": access.csrf}, json=BAD_ROOT_BODY
    ).status_code == 403
    assert access.call(
        "POST", GRANTS_PATH, csrf=access.csrf + "=", json=BAD_ROOT_BODY
    ).status_code == 403
    granted = access.call("POST", GRANTS_PATH, json={"root_id": root_id, "path": "notes.txt"})
    assert granted.status_code == 201, granted.text
    assert access.call("GET", ROOTS_PATH, csrf="wrong").status_code == 200, "reads need no CSRF"


def test_the_csrf_token_is_compared_in_constant_time(access, monkeypatch):
    seen: list[tuple[str, str]] = []
    real = secrets.compare_digest

    def spy(left, right):
        seen.append((compared(left), compared(right)))
        return real(left, right)

    monkeypatch.setattr(security.secrets, "compare_digest", spy)
    assert access.call("POST", GRANTS_PATH, csrf="wrong", json=BAD_ROOT_BODY).status_code == 403
    assert any({access.csrf, "wrong"} == set(pair) for pair in seen), seen


def test_the_session_cookie_is_compared_in_constant_time(access, monkeypatch):
    """Check 3 compares the presented cookie with ``compare_digest`` too.

    The frozen contract names ``compare_digest`` for the credential and the CSRF token;
    this pins the same rule for the value that actually authenticates every request, so
    the packet has no timing-leaky secret comparison left in it.
    """
    seen: list[tuple[str, str]] = []
    real = secrets.compare_digest

    def spy(left, right):
        seen.append((compared(left), compared(right)))
        return real(left, right)

    monkeypatch.setattr(security.secrets, "compare_digest", spy)
    assert access.get(SESSION_PATH).status_code == 200
    assert seen, "the cookie lookup must not fall back to an == shortcut"
    assert all(pair == (access.cookie, access.cookie) for pair in seen), seen
    assert BOOTSTRAP_TOKEN not in {value for pair in seen for value in pair}, seen


def test_the_checks_run_in_the_frozen_order(access, data_dir, vault):
    """Host beats origin, origin beats session, session beats CSRF."""
    method, path, kwargs = "POST", GRANTS_PATH, {"json": BAD_ROOT_BODY}
    assert_json_error(
        access.call(method, path, host="evil.example", origin="http://evil.example", csrf="nope", **kwargs),
        403,
        "forbidden_host",
    )
    assert_json_error(
        access.call(method, path, origin="http://evil.example", csrf="nope", **kwargs),
        403,
        "forbidden_origin",
    )
    stranger = make_client(access.app)
    assert_json_error(
        request_as(stranger, method, path, origin="http://evil.example", csrf="nope", **kwargs),
        403,
        "forbidden_origin",
    )
    assert_json_error(
        request_as(stranger, method, path, origin=ORIGIN, csrf="nope", **kwargs),
        401,
        "unauthenticated",
    )
    started = open_session(make_app(data_dir, vault))
    assert_json_error(
        started.call(method, path, csrf=None, **kwargs), 403, "csrf_failed"
    )


# ------------------------------------------------- packet 02 behaviour stays public


def test_health_is_public_and_reveals_no_access_state(data_dir, vault, static_dir):
    app = make_app(data_dir, vault, static_dir=static_dir)
    open_session(app)
    for base in (BASE_URL, "http://testserver", "http://evil.example", LOCALHOST_URL):
        response = make_client(app, base_url=base).get("/api/v1/health")
        assert response.status_code == 200, (base, response.text)
        assert set(response.json()) == {"status", "api_version", "instance_id", "build_id"}
    assert BOOTSTRAP_TOKEN not in make_client(app).get("/api/v1/health").text
    assert SESSION_COOKIE not in make_client(app).get("/api/v1/health").text


LOCALHOST_URL = "http://localhost:8731"


def test_unowned_api_paths_stay_json_not_found_without_credentials(data_dir, vault):
    app = make_app(data_dir, vault)
    for path in ("/api", "/api/", "/api/v1/nope", "/api/v1/files", "/api/v1/sessions"):
        assert_json_error(make_client(app).get(path), 404, "not_found")
    assert_json_error(make_client(app).request("POST", "/api/v1/files"), 404, "not_found")
    assert_json_error(
        request_as(make_client(app), "GET", "/api/v1/nope", host="evil.example"),
        404,
        "not_found",
    )
    assert_json_error(make_client(app).request("PUT", GRANTS_PATH), 405, "method_not_allowed")


def test_the_static_build_and_spa_fallback_stay_public(data_dir, vault, static_dir):
    app = make_app(data_dir, vault, static_dir=static_dir)
    client = make_client(app)
    assert client.get("/").text == INDEX_HTML
    assert client.get("/live/scoreboard").status_code == 200
    assert client.get("/assets/app.js").text == "console.log('asset-marker');"
    assert client.get("/openapi.json").text == INDEX_HTML
    assert make_client(app, base_url="http://evil.example").get("/").text == INDEX_HTML


# ------------------------------------------------------------------------------ roots


def test_roots_are_listed_as_opaque_ids_and_basenames(access, vault, data_dir):
    response = access.get(ROOTS_PATH)
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list) and len(body) == 1
    assert set(body[0]) == {"root_id", "label"}
    assert body[0]["label"] == "vault"
    assert "/" not in body[0]["label"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,}", body[0]["root_id"]), body
    assert_nothing_leaked(
        response,
        secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
        paths=(vault, Path(vault).parent, data_dir),
    )


def test_two_roots_are_both_listed_and_independently_usable(data_dir, vault, second_root):
    app = make_app(data_dir, vault, second_root)
    access = open_session(app)
    listed = access.get(ROOTS_PATH).json()
    assert [entry["label"] for entry in listed] == ["vault", "exports"]
    assert len({entry["root_id"] for entry in listed}) == 2
    for entry, name in zip(listed, ("notes.txt", "clips")):
        created = create_grant(access, entry["root_id"], name)
        assert created.status_code == 201, created.text
        assert created.json()["name"] == name


def test_no_configured_root_leaves_nothing_to_grant(data_dir):
    app = create_app(ServerSettings(data_dir=data_dir, bootstrap_token=BOOTSTRAP_TOKEN))
    access = open_session(app)
    assert access.get(ROOTS_PATH).json() == []
    assert_json_error(create_grant(access, "anything", "notes.txt"), 404, "root_not_found")


def test_root_ids_are_random_per_application(data_dir, vault):
    first = open_session(make_app(data_dir, vault))
    second = open_session(make_app(data_dir, vault))
    assert root_ids(first) != root_ids(second)
    assert root_ids(first)[0] != "vault"
    assert first.get(ROOTS_PATH).json()[0]["label"] == second.get(ROOTS_PATH).json()[0]["label"]


def test_a_root_configured_through_a_symlink_still_grants_its_own_files(tmp_path, data_dir):
    """Containment is tested against the *resolved* root, so a linked root works.

    A media directory reached through a symlink is the ordinary case (a library moved
    to another disk), and the contract compares a resolved path to the resolved root.
    Resolving the root late - or not at all - would answer ``path_outside_root`` for
    every legitimate file in it, which is a broken server rather than a safe one. The
    label is the base name of the directory the link leads to, the only spelling this
    application ever tests containment against.
    """
    real = tmp_path / "real-media"
    (real / "sets").mkdir(parents=True)
    (real / "notes.txt").write_text("round one started at 12:04\n", encoding="utf-8")
    (real / "sets" / "game1.mkv").write_bytes(b"game-one")
    link("real-media", tmp_path / "linked-media")
    (tmp_path / "elsewhere.bin").write_bytes(b"elsewhere")
    link("../elsewhere.bin", real / "escape-link")

    app = make_app(data_dir, tmp_path / "linked-media")
    session = open_session(app)
    listed = session.get(ROOTS_PATH).json()
    assert [entry["label"] for entry in listed] == ["real-media"], listed
    root_id = listed[0]["root_id"]

    for path, name in (("notes.txt", "notes.txt"), ("sets/game1.mkv", "game1.mkv")):
        created = create_grant(session, root_id, path)
        assert created.status_code == 201, (path, created.text)
        assert created.json()["name"] == name
        assert session.grants().resolve(created.json()["grant_id"]) == (real / path).resolve()
        assert_nothing_leaked(
            created,
            secrets_=(BOOTSTRAP_TOKEN, session.cookie, session.csrf),
            paths=(real, tmp_path / "linked-media", tmp_path),
        )
    escaped = create_grant(session, root_id, "escape-link")
    assert_json_error(escaped, 403, "path_outside_root")
    assert_nothing_leaked(
        escaped,
        secrets_=(BOOTSTRAP_TOKEN, session.cookie, session.csrf),
        paths=(real, tmp_path / "linked-media", tmp_path),
    )
    assert (tmp_path / "elsewhere.bin").is_file(), "the escape target had to exist"


# ---------------------------------------------------------------- startup validation


def test_startup_rejects_an_allowed_root_that_is_not_an_existing_directory(data_dir, tmp_path, vault):
    missing = tmp_path / "no-such-media"
    a_file = vault / "notes.txt"
    for bad in (missing, a_file):
        with pytest.raises(StartupError) as excinfo:
            create_app(settings_for(data_dir, (bad,)))
        assert str(bad) in str(excinfo.value)
    with pytest.raises(StartupError) as excinfo:
        create_app(settings_for(data_dir, (vault, missing)))
    assert str(missing) in str(excinfo.value)
    assert str(vault) not in str(excinfo.value), "only the bad root is named"


def test_startup_accepts_an_existing_directory_root(data_dir, vault):
    app = create_app(settings_for(data_dir, (vault,)))
    assert app.state.bootstrap_token == BOOTSTRAP_TOKEN
    assert open_session(app).get(ROOTS_PATH).json()[0]["label"] == "vault"


# ------------------------------------------------------------------ creating a grant


def test_a_file_inside_a_root_becomes_a_grant(access, vault):
    response = create_grant(access, root_ids(access)[0], "notes.txt")
    assert response.status_code == 201, response.text
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"grant_id", "name", "kind", "size"}
    assert body["name"] == "notes.txt"
    assert body["kind"] == "file"
    assert body["size"] == (vault / "notes.txt").stat().st_size
    assert re.fullmatch(r"[A-Za-z0-9_-]{22}", body["grant_id"]), body
    assert_nothing_leaked(
        response,
        secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
        paths=(vault, Path(vault).parent),
    )


def test_a_nested_path_and_a_directory_are_grantable(access, vault):
    root_id = root_ids(access)[0]
    nested = create_grant(access, root_id, "sets/set-a/game1.mkv")
    assert nested.status_code == 201, nested.text
    assert nested.json()["name"] == "game1.mkv"
    assert nested.json()["kind"] == "file"
    assert nested.json()["size"] == (vault / "sets/set-a/game1.mkv").stat().st_size
    directory = create_grant(access, root_id, "sets/set-a")
    assert directory.status_code == 201, directory.text
    assert directory.json()["kind"] == "directory"
    assert directory.json()["size"] is None
    assert directory.json()["name"] == "set-a"


@pytest.mark.parametrize("name", [".hidden", "..b", "sets/..b"])
def test_dot_names_that_are_not_dot_components_are_fine(access, vault, name):
    response = create_grant(access, root_ids(access)[0], name)
    assert response.status_code == 201, response.text
    assert response.json()["name"] == Path(name).name


def test_a_grant_can_be_read_back_by_its_id(access, vault):
    created = create_grant(access, root_ids(access)[0], "notes.txt").json()
    response = access.get(f"{GRANTS_PATH}/{created['grant_id']}")
    assert response.status_code == 200, response.text
    assert response.json() == created
    assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN, access.cookie), paths=(vault,))


def test_reading_a_grant_answers_the_issued_record(access, vault):
    """The contract is "the same Grant", so a read re-describes nothing new."""
    target = vault / "notes.txt"
    created = create_grant(access, root_ids(access)[0], "notes.txt").json()
    assert created["size"] == target.stat().st_size
    target.write_text("the recording was re-cut and is now longer\n\n", encoding="utf-8")
    assert access.get(f"{GRANTS_PATH}/{created['grant_id']}").json() == created
    target.unlink()
    assert access.get(f"{GRANTS_PATH}/{created['grant_id']}").json() == created


def test_a_grant_of_a_deleted_file_still_reads_until_it_is_asked_for(access, vault):
    """Reading the record is not opening the file; a later packet resolves it."""
    target = vault / ".hidden"
    created = create_grant(access, root_ids(access)[0], ".hidden").json()
    target.unlink()
    assert access.get(f"{GRANTS_PATH}/{created['grant_id']}").status_code == 200
    assert access.grants().resolve(created["grant_id"]) == (vault / ".hidden").resolve()


def test_registering_the_same_path_twice_yields_working_grants(access, vault):
    root_id = root_ids(access)[0]
    first = create_grant(access, root_id, "notes.txt")
    second = create_grant(access, root_id, "notes.txt")
    assert first.status_code == second.status_code == 201
    one, two = first.json(), second.json()
    assert (one["name"], one["kind"], one["size"]) == (two["name"], two["kind"], two["size"])
    assert one["grant_id"] != two["grant_id"], "ids may be new, and both must work"
    for grant in (one, two):
        assert access.get(f"{GRANTS_PATH}/{grant['grant_id']}").json() == grant
    assert access.grants().resolve(one["grant_id"]) == access.grants().resolve(two["grant_id"])


def test_grant_ids_are_random_per_application(data_dir, vault):
    first = open_session(make_app(data_dir, vault))
    second = open_session(make_app(data_dir, vault))
    one = create_grant(first, root_ids(first)[0], "notes.txt").json()["grant_id"]
    two = create_grant(second, root_ids(second)[0], "notes.txt").json()["grant_id"]
    assert one != two


def test_an_unknown_grant_id_is_a_404(access):
    body = assert_json_error(
        access.get(f"{GRANTS_PATH}/not-a-real-grant-id"), 404, "grant_not_found"
    )
    assert body["retryable"] is False
    assert body["details"] == {}
    assert_json_error(
        access.get(f"{GRANTS_PATH}/{secrets.token_urlsafe(16)}"), 404, "grant_not_found"
    )


def test_an_unknown_root_id_is_a_404(access):
    assert_json_error(create_grant(access, "not-a-real-root-id", "notes.txt"), 404, "root_not_found")


def test_resolve_refuses_an_unknown_grant_id_in_process(access, vault):
    """``resolve`` is the in-process door later packets use, so it guesses nothing.

    The HTTP surface reads the issued record through ``grant``; a caller of ``resolve``
    gets the absolute path itself, so an id this application never issued has to stay a
    ``grant_not_found`` rather than becoming some other file.
    """
    grants = access.grants()
    issued = create_grant(access, root_ids(access)[0], "notes.txt").json()["grant_id"]
    assert grants.resolve(issued) == (vault / "notes.txt").resolve()
    for unknown in ("", "not-a-real-grant-id", secrets.token_urlsafe(16)):
        with pytest.raises(FileGrantError) as excinfo:
            grants.resolve(unknown)
        assert excinfo.value.code == "grant_not_found", unknown
        assert excinfo.value.status_code == 404, unknown
        assert os.sep not in excinfo.value.message, excinfo.value.message
    with pytest.raises(FileGrantError) as excinfo:
        grants.grant(secrets.token_urlsafe(16))
    assert (excinfo.value.code, excinfo.value.status_code) == ("grant_not_found", 404)


def test_a_grant_request_must_carry_both_fields(access, vault):
    root_id = root_ids(access)[0]
    for body in ({}, {"root_id": root_id}, {"path": "notes.txt"}, {"root_id": 7, "path": None}):
        assert_json_error(access.post(GRANTS_PATH, json=body), 422, "invalid_request")
    assert create_grant(access, root_id, "notes.txt").status_code == 201


#: A document that is not valid JSON, so parsing it is itself the failure FastAPI would
#: raise - and the point of the next two checks is that no caller gets that far without
#: passing the host, origin, session and CSRF checks first.
MALFORMED_JSON = b"{bad"


@pytest.mark.parametrize(
    "host,origin,expected_status,expected_code",
    [
        (None, ORIGIN, 401, "unauthenticated"),
        (None, None, 403, "forbidden_origin"),
        ("evil.example", ORIGIN, 403, "forbidden_host"),
        ("127.0.0.1.evil.example", ORIGIN, 403, "forbidden_host"),
        (None, "http://evil.example", 403, "forbidden_origin"),
    ],
)
def test_an_unauthenticated_caller_never_reaches_the_body_parser(
    access, vault, host, origin, expected_status, expected_code
):
    """The frozen order answers a malformed body with the check that failed.

    FastAPI reads and JSON-parses a declared body argument inside its request handler,
    before it solves route dependencies, so a body declared as a model would let an
    unauthenticated caller trade malformed bytes for a 422 - and make this server parse
    input it should never have accepted. The grant handler therefore reads the body
    itself, after the checks have run. A stranger client is what makes this the *session*
    question rather than the CSRF one.
    """
    response = request_as(
        make_client(access.app),
        "POST",
        GRANTS_PATH,
        host=host,
        origin=origin,
        content=MALFORMED_JSON,
    )
    assert_json_error(response, expected_status, expected_code)
    assert_nothing_leaked(
        response, secrets_=(BOOTSTRAP_TOKEN,), paths=(vault, Path(vault).parent)
    )


def test_a_session_without_a_matching_csrf_header_is_refused_before_the_body(access, vault):
    """Check 4 also precedes the body: a mutation with no header is `csrf_failed`."""
    assert_json_error(
        access.call("POST", GRANTS_PATH, csrf=None, content=MALFORMED_JSON),
        403,
        "csrf_failed",
    )
    assert_json_error(
        access.call("POST", GRANTS_PATH, csrf="wrong", content=MALFORMED_JSON),
        403,
        "csrf_failed",
    )
    assert access.grants().roots(), "the application was healthy throughout"


def test_a_malformed_body_is_still_a_422_for_a_fully_credentialled_mutation(access, vault):
    """Fixing the order must not swallow the validation answer the UI depends on."""
    response = access.call("POST", GRANTS_PATH, content=MALFORMED_JSON)
    body = assert_json_error(response, 422, "invalid_request")
    assert [entry["type"] for entry in body["details"]["errors"]] == ["json_invalid"]
    assert body["details"]["errors"][0]["loc"][0] == "body"
    assert "JSON decode error" not in response.text, "the message text stays out of the body"

    for content in (b"", b"[]", b'"a string"', b"null"):
        assert_json_error(
            access.call("POST", GRANTS_PATH, content=content), 422, "invalid_request"
        )


def test_a_rejected_body_never_echoes_what_was_sent(access, vault):
    """Neither a broken document nor a well-formed wrong one is quoted back."""
    canary = f"{vault}/notes.txt {BOOTSTRAP_TOKEN}"
    for content in (
        canary.encode(),
        canary.encode("utf-16"),
        ('{"path": "' + canary + '"}').encode(),
        b'{"root_id": "' + canary.encode() + b'"}',
    ):
        response = access.call("POST", GRANTS_PATH, content=content)
        assert response.status_code == 422, (content, response.text)
        assert response.json()["code"] == "invalid_request"
        assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN,), paths=(vault,))
        assert "notes.txt" not in response.text, content


def test_the_grant_collection_has_no_reader_and_no_list(access):
    assert_json_error(access.get(GRANTS_PATH), 405, "method_not_allowed")
    assert_json_error(access.post(GRANTS_PATH, json=BAD_ROOT_BODY), 404, "root_not_found")


# ------------------------------------------------------------------------ path policy


@pytest.mark.parametrize(
    "path",
    [
        "",
        "../outside/elsewhere.bin",
        "../vault/notes.txt",
        "sets/../../outside/elsewhere.bin",
        "a/../../x",
        "..",
        ".",
        "./notes.txt",
        "sets/../notes.txt",
        "notes.txt/..",
        "../..",
        "/etc/passwd",
        "/",
        "/home/andy/notes.txt",
        "C:\\evil.bin",
        "C:/evil.bin",
        "C:notes.txt",
        "\\\\server\\share\\clip.mkv",
        "sets\\set-a\\game1.mkv",
        "notes.txt\\",
        "notes.txt\x00.mkv",
        "..\x00outside",
    ],
)
def test_a_path_must_be_relative_and_clean(access, vault, path):
    response = create_grant(access, root_ids(access)[0], path)
    body = assert_json_error(response, 422, "invalid_path")
    assert body["retryable"] is False
    assert_nothing_leaked(
        response,
        secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
        paths=(vault, Path(vault).parent),
    )
    assert "grant_id" not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "%2e%2e/outside/elsewhere.bin",
        "%2E%2E%2Foutside",
        "..%2foutside%2felsewhere.bin",
        "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
        "~/notes.txt",
    ],
)
def test_a_percent_encoded_dot_dot_is_not_a_traversal_shortcut(access, vault, path):
    """It stays a literal name, so it is simply not there - and never a grant.

    A leading ``~`` is the same case: nothing in the frozen rejection list covers it,
    and neither the resolver nor the shell expands it here, so it is an ordinary
    missing name rather than a shape the policy has to call out.
    """
    response = create_grant(access, root_ids(access)[0], path)
    assert_json_error(response, 404, "file_not_found")
    assert_nothing_leaked(response, secrets_=(BOOTSTRAP_TOKEN,), paths=(vault, Path(vault).parent))


@pytest.mark.parametrize(
    "path,expected",
    [
        ("notes.txt", 201),
        ("sets/set-a/game1.mkv", 201),
        ("sets", 201),
        ("sets/", 201),
        ("escape-up", 403),
        # The frozen order resolves strictly first, so a name that does not exist under
        # an escaping symlink is simply not found; either way it never becomes a grant.
        ("escape-up/elsewhere.bin", 404),
        ("escape-link", 403),
        ("escape-dir", 403),
        ("escape-dir/elsewhere.bin", 403),
        ("internal-link", 201),
        ("internal-dir", 201),
        ("internal-dir/set-a/game1.mkv", 201),
        ("missing.txt", 404),
        ("sets/missing.txt", 404),
        ("missing/deep/path", 404),
    ],
)
def test_a_symlink_may_move_inside_a_root_and_never_outside_it(access, vault, path, expected):
    response = create_grant(access, root_ids(access)[0], path)
    assert response.status_code == expected, (path, response.text)
    code = {201: None, 403: "path_outside_root", 404: "file_not_found"}[expected]
    if code:
        assert response.json()["code"] == code
    assert_nothing_leaked(
        response,
        secrets_=(BOOTSTRAP_TOKEN, access.cookie, access.csrf),
        paths=(vault, Path(vault).parent),
    )


def test_a_symlink_escape_answers_path_outside_root_not_found(access, outside):
    """An escape is refused as an escape even though the target really exists."""
    assert (outside / "elsewhere.bin").is_file()
    response = create_grant(access, root_ids(access)[0], "escape-link")
    assert_json_error(response, 403, "path_outside_root")


def test_no_escape_attempt_leaves_a_grant_behind(access, vault):
    for path in (
        "../outside/elsewhere.bin",
        "escape-dir/elsewhere.bin",
        "escape-link",
        "/etc/passwd",
        "C:\\evil.bin",
        "missing.txt",
    ):
        response = create_grant(access, root_ids(access)[0], path)
        assert response.status_code in (403, 404, 422), (path, response.text)
        assert "grant_id" not in response.json()
    # What this application does hold is all inside the root.
    for grant in (
        access.grants().register(root_ids(access)[0], "notes.txt"),
        access.grants().register(root_ids(access)[0], "internal-link"),
    ):
        resolved = access.grants().resolve(grant.grant_id)
        assert resolved.is_relative_to(vault.resolve()), resolved


def test_no_grant_this_application_holds_is_outside_its_root(data_dir, vault, outside):
    """The service is the policy: no accepted registration resolves outside its root."""
    app = make_app(data_dir, vault)
    access = open_session(app)
    grants = app.state.file_grants
    root_id = root_ids(access)[0]
    for path in (
        "notes.txt",
        "internal-link",
        "sets/set-a",
        "internal-dir",
        "internal-dir/set-a/game1.mkv",
    ):
        resolved = grants.resolve(grants.register(root_id, path).grant_id)
        assert resolved.is_relative_to(vault.resolve()), (path, resolved)
    escapees = [
        grants.resolve(grants.register_native(target).grant_id)
        for target in (outside / "elsewhere.bin", outside)
    ]
    assert all(item == target.resolve() for item, target in zip(escapees, (outside / "elsewhere.bin", outside)))


# ------------------------------------------------------------ native picker grants


def test_a_native_picker_result_needs_no_root(data_dir, vault, outside):
    app = make_app(data_dir, vault)
    access = open_session(app)
    target = outside / "elsewhere.bin"
    grant = app.state.file_grants.register_native(target)
    assert grant.name == "elsewhere.bin"
    assert grant.kind == "file"
    assert grant.size == target.stat().st_size
    assert app.state.file_grants.resolve(grant.grant_id) == target.resolve()
    response = access.get(f"{GRANTS_PATH}/{grant.grant_id}")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "grant_id": grant.grant_id,
        "name": "elsewhere.bin",
        "kind": "file",
        "size": target.stat().st_size,
    }
    assert str(outside) not in response.text
    assert str(target) not in response.text


def test_a_native_directory_is_granted_as_a_directory(data_dir, vault, outside):
    app = make_app(data_dir, vault)
    grant = app.state.file_grants.register_native(outside)
    assert grant.kind == "directory"
    assert grant.size is None
    assert grant.name == "outside"


def test_a_native_grant_rejects_a_relative_or_missing_path(data_dir, vault):
    grants = make_app(data_dir, vault).state.file_grants
    for bad, code, status in (
        (Path("elsewhere.bin"), "invalid_path", 422),
        (Path(""), "invalid_path", 422),
        (data_dir / "nope.bin", "file_not_found", 404),
    ):
        with pytest.raises(FileGrantError) as excinfo:
            grants.register_native(bad)
        assert excinfo.value.code == code, bad
        assert excinfo.value.status_code == status, bad
        assert os.sep not in excinfo.value.message, excinfo.value.message


def test_native_granting_has_no_http_route(data_dir, vault, outside):
    app = make_app(data_dir, vault)
    access = open_session(app)
    access.grants().register_native(outside / "elsewhere.bin")
    assert_json_error(access.post("/api/v1/files/native", json={"path": str(outside)}), 404, "not_found")
    assert_json_error(access.get("/api/v1/files/native"), 404, "not_found")
    assert not any(route.path.startswith("/api/v1/files/native") for route in app.routes)


def test_no_endpoint_returns_file_contents(data_dir, vault):
    media = vault / "sets" / f"{SECRET_TEXT}.mkv"
    media.write_bytes(SECRET_TEXT.encode())
    app = make_app(data_dir, vault)
    access = open_session(app)
    grant = create_grant(access, root_ids(access)[0], f"sets/{SECRET_TEXT}.mkv")
    assert grant.status_code == 201, grant.text
    grant_id = grant.json()["grant_id"]
    candidates = [
        access.get(f"{GRANTS_PATH}/{grant_id}/content"),
        access.get(f"{GRANTS_PATH}/{grant_id}/download"),
        access.get(f"{GRANTS_PATH}/{grant_id}/stream"),
        access.get(GRANTS_PATH, params={"grant_id": grant_id}),
        access.get("/api/v1/media", params={"path": str(media)}),
        access.post(f"{GRANTS_PATH}/{grant_id}/play"),
    ]
    for response in candidates:
        assert SECRET_TEXT not in response.text, response.request.url
        # Nothing that could serve a file exists: no route owns the path (404) and the
        # only registered shape for it is a POST that creates a grant (405).
        assert response.status_code in (404, 405), (response.request.url, response.status_code)
    # The one route that accepts a path argument answers with root labels only.
    roots = access.get(ROOTS_PATH, params={"path": "sets"})
    assert roots.status_code == 200, roots.text
    assert SECRET_TEXT not in roots.text
    assert roots.json() == [{"root_id": root_ids(access)[0], "label": "vault"}]
    assert access.get(f"{GRANTS_PATH}/{grant_id}").status_code == 200


# -------------------------------------------------------------------------- redaction


def test_redact_replaces_secrets_and_deep_copies():
    value = {
        "password": SECRET_TEXT,
        "ObsPassword": "mixed case key",
        "Nested": [
            {"api_key": SECRET_TEXT, "label": "shown"},
            {"Token": SECRET_TEXT, "list": [{"Secret": SECRET_TEXT}]},
        ],
        "credential_store": "win",
        "credentials": {"user": {"password": SECRET_TEXT}},
        "keep": [{"path_ish": "fine", "count": 2}],
        "plain": "value",
        "empty": {},
    }
    original = json.loads(json.dumps(value))
    redacted = security.redact(value)
    assert redacted is not value
    assert redacted["password"] == "[redacted]"
    assert redacted["ObsPassword"] == "[redacted]"
    assert redacted["credential_store"] == "[redacted]"
    assert redacted["credentials"] == "[redacted]"
    assert redacted["Nested"][0]["api_key"] == "[redacted]"
    assert redacted["Nested"][0]["label"] == "shown"
    assert redacted["Nested"][1]["Token"] == "[redacted]"
    assert redacted["Nested"][1]["list"][0]["Secret"] == "[redacted]"
    assert redacted["keep"] == [{"path_ish": "fine", "count": 2}]
    assert redacted["plain"] == "value"
    assert redacted["empty"] == {}
    assert value == original, "redact must not mutate its input"
    assert security.redact("scalar") == "scalar"
    assert security.redact(7) == 7
    assert security.redact(None) is None
    assert security.redact([]) == []


def test_redact_marks_every_frozen_key_fragment():
    for key in ("password", "dbPassword", "secret", "client_secret", "token", "csrf_token",
                "credential", "credentials", "api_key", "youtube_api_key", "TOKEN"):
        assert security.redact({key: SECRET_TEXT})[key] == "[redacted]", key
    for key in ("path", "root_id", "label", "kind", "size", "instance_id", "reason"):
        assert security.redact({key: SECRET_TEXT})[key] == SECRET_TEXT, key


def test_the_error_builder_redacts_details(data_dir, vault):
    app = make_app(data_dir, vault)

    async def leaky():
        raise FileGrantError(
            403,
            "path_outside_root",
            "the policy refused this path",
            details={
                "password": SECRET_TEXT,
                "bootstrap_token": BOOTSTRAP_TOKEN,
                "csrf": {"api_key": SECRET_TEXT},
                "chain": [{"client_secret": SECRET_TEXT, "kept": "shown"}],
                "reason": "named in the policy",
            },
        )

    app.add_api_route("/api/v1/redaction-probe", leaky, methods=["GET"])
    response = make_client(app).get("/api/v1/redaction-probe")
    body = assert_json_error(response, 403, "path_outside_root")
    assert SECRET_TEXT not in json.dumps(body)
    assert BOOTSTRAP_TOKEN not in json.dumps(body)
    assert body["details"]["password"] == "[redacted]"
    assert body["details"]["bootstrap_token"] == "[redacted]"
    assert body["details"]["csrf"] == {"api_key": "[redacted]"}
    assert body["details"]["chain"] == [{"client_secret": "[redacted]", "kept": "shown"}]
    assert body["details"]["reason"] == "named in the policy"


def test_an_access_denied_error_is_redacted_too(data_dir, vault):
    app = make_app(data_dir, vault)

    async def leaky():
        raise security.AccessDenied(
            403,
            "csrf_failed",
            "the CSRF token did not match",
            details={"csrf_token": SECRET_TEXT, "method": "POST"},
        )

    app.add_api_route("/api/v1/access-probe", leaky, methods=["GET"])
    body = assert_json_error(make_client(app).get("/api/v1/access-probe"), 403, "csrf_failed")
    assert body["details"] == {"csrf_token": "[redacted]", "method": "POST"}


def test_the_packet_03_error_bodies_carry_no_path_and_no_secret(data_dir, vault):
    app = make_app(data_dir, vault)
    session = open_session(app)
    root_id = root_ids(session)[0]
    responses = [
        request_as(make_client(app), "GET", SESSION_PATH, origin=ORIGIN),
        session.call("GET", SESSION_PATH, host="evil.example"),
        session.call("GET", SESSION_PATH, origin="http://evil.example"),
        session.call("POST", GRANTS_PATH, csrf="wrong", json=BAD_ROOT_BODY),
        bootstrap(make_client(app), "wrong"),
        bootstrap(make_client(app), None),
        create_grant(session, root_id, "../outside/elsewhere.bin"),
        create_grant(session, root_id, "C:\\evil.bin"),
        create_grant(session, root_id, "escape-dir/elsewhere.bin"),
        create_grant(session, root_id, "missing.txt"),
        create_grant(session, "not-a-real-root-id", "notes.txt"),
        session.get(f"{GRANTS_PATH}/not-a-real-grant-id"),
    ]
    for response in responses:
        body = assert_json_error(response, response.status_code, response.json()["code"])
        assert body["details"] == {}, body
        assert_nothing_leaked(
            response,
            secrets_=(BOOTSTRAP_TOKEN, session.cookie, session.csrf),
            paths=(vault, Path(vault).parent, data_dir),
        )


def test_a_validation_error_never_echos_the_rejected_value(access, vault, data_dir):
    """Packet 02 drops pydantic's message; a path in the body must stay out too."""
    response = access.post(
        GRANTS_PATH, json={"root_id": 7, "path": f"{vault}/notes.txt"}
    )
    body = assert_json_error(response, 422, "invalid_request")
    assert str(vault) not in json.dumps(body)
    assert str(data_dir) not in json.dumps(body)
    locs = [entry["loc"] for entry in body["details"]["errors"]]
    assert ["body", "root_id"] in locs, locs


def test_error_codes_are_the_frozen_ones(data_dir, vault):
    app = make_app(data_dir, vault)
    session = open_session(app)
    answers = {
        "unauthenticated": request_as(make_client(app), "GET", SESSION_PATH, origin=ORIGIN),
        "forbidden_host": session.call("GET", SESSION_PATH, host="evil.example"),
        "forbidden_origin": session.call("GET", SESSION_PATH, origin="http://evil.example"),
        "csrf_failed": session.call("POST", GRANTS_PATH, csrf="x", json=BAD_ROOT_BODY),
        "bootstrap_invalid": bootstrap(make_client(app), "wrong"),
    }
    for code, response in answers.items():
        assert_json_error(response, response.status_code, code)
    assert answers["unauthenticated"].status_code == 401
    for code in ("forbidden_host", "forbidden_origin", "csrf_failed", "bootstrap_invalid"):
        assert answers[code].status_code == 403, code
    policy = {
        "invalid_path": create_grant(session, root_ids(session)[0], "../x"),
        "path_outside_root": create_grant(session, root_ids(session)[0], "escape-link"),
        "file_not_found": create_grant(session, root_ids(session)[0], "missing.txt"),
        "root_not_found": create_grant(session, "nope", "notes.txt"),
        "grant_not_found": session.get(f"{GRANTS_PATH}/nope"),
    }
    for code, response in policy.items():
        assert_json_error(response, response.status_code, code)
    assert policy["invalid_path"].status_code == 422
    assert policy["path_outside_root"].status_code == 403
    assert policy["file_not_found"].status_code == 404
    assert policy["root_not_found"].status_code == 404
    assert policy["grant_not_found"].status_code == 404


# ------------------------------------------------------------------------ isolation


def test_two_applications_share_no_session_root_grant_or_token(data_dir, vault, second_root):
    """Identical settings, including the same configured token, and still strangers."""
    first = make_app(data_dir, vault, second_root)
    second = make_app(data_dir, vault, second_root)
    a = open_session(first)
    assert_json_error(
        request_as(make_client(second, cookies={SESSION_COOKIE: a.cookie}), "GET", SESSION_PATH, origin=ORIGIN),
        401,
        "unauthenticated",
    )
    assert_json_error(bootstrap(make_client(second), "never-used"), 403, "bootstrap_invalid")
    b = open_session(second)
    assert b.cookie != a.cookie and b.csrf != a.csrf
    assert root_ids(a) != root_ids(b)
    assert_json_error(create_grant(b, root_ids(a)[0], "notes.txt"), 404, "root_not_found")
    grant_a = create_grant(a, root_ids(a)[0], "notes.txt")
    assert grant_a.status_code == 201
    assert_json_error(
        b.get(f"{GRANTS_PATH}/{grant_a.json()['grant_id']}"), 404, "grant_not_found"
    )
    assert first.state.bootstrap_token == second.state.bootstrap_token == BOOTSTRAP_TOKEN
    assert first.state.file_grants is not second.state.file_grants


def test_a_native_grant_of_one_application_is_unknown_to_another(data_dir, vault, outside):
    first, second = make_app(data_dir, vault), make_app(data_dir, vault)
    grant = first.state.file_grants.register_native(outside / "elsewhere.bin")
    a, b = open_session(first), open_session(second)
    assert a.get(f"{GRANTS_PATH}/{grant.grant_id}").status_code == 200
    assert_json_error(b.get(f"{GRANTS_PATH}/{grant.grant_id}"), 404, "grant_not_found")


def test_no_module_level_session_grant_or_token_state():
    """All per-application state lives on the instance, so nothing can be shared."""
    modules = (security, files_module)
    for module in modules:
        for name, value in vars(module).items():
            if name.startswith("__"):
                continue
            assert not isinstance(value, (dict, list, set)), (
                f"{module.__name__}.{name} is module-level mutable state"
            )
            assert getattr(type(value), "__module__", None) != module.__name__ or isinstance(
                value, type
            ), f"{module.__name__}.{name} is a module-level instance of a local class"
            assert not isinstance(value, FastAPI), f"{module.__name__}.{name} is an application"
    assert callable(create_app)


# ------------------------------------------------------------------ headless imports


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


ACCESS_MODULES = (
    "tekken_vod_helper.server",
    "tekken_vod_helper.server.app",
    "tekken_vod_helper.server.schemas",
    "tekken_vod_helper.server.security",
    "tekken_vod_helper.server.__main__",
    "tekken_vod_helper.services",
    "tekken_vod_helper.services.files",
)


@pytest.mark.parametrize("module_name", ACCESS_MODULES)
def test_each_access_module_imports_with_the_gui_dependencies_blocked(module_name):
    _assert_ok(
        _run_blocked(
            "import importlib\nimportlib.import_module(%r)\nprint('OK')\n" % module_name
        )
    )


def test_the_access_modules_import_without_the_legacy_controller():
    _assert_ok(
        _run_blocked(
            "import importlib, sys\n"
            + "".join("importlib.import_module(%r)\n" % name for name in ACCESS_MODULES)
            + "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
            "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
            "assert not [name for name in sys.modules if name in %r], sorted(sys.modules)\n"
            "print('OK')\n" % (list(BLOCKED),)
        )
    )


def test_creating_an_application_with_roots_does_not_import_the_legacy_controller(
    tmp_path, data_dir
):
    root = tmp_path / "media-root"
    root.mkdir()
    _assert_ok(
        _run_blocked(
            "import sys\n"
            "from pathlib import Path\n"
            "from tekken_vod_helper.server.app import ServerSettings, create_app\n"
            "app = create_app(ServerSettings(data_dir=Path(%r), allowed_roots=(Path(%r),)))\n"
            "assert app is not None and app.state.bootstrap_token\n"
            "assert app.state.file_grants is not None\n"
            "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
            "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
            "print('OK')\n" % (str(data_dir), str(root))
        )
    )


# -------------------------------------------------------------------------- __main__


@pytest.fixture
def uvicorn_calls(monkeypatch):
    """Capture ``uvicorn.run`` instead of binding a socket."""
    calls: list[tuple] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    return calls


@pytest.fixture
def uvicorn_calls_with_stdout(monkeypatch, capsys):
    """Capture the call *and* what had already been printed when it happened."""
    calls: list[tuple] = []
    printed: dict[str, str] = {}

    def fake_run(app, **kwargs):
        printed["stdout"] = sys.stdout.getvalue()
        calls.append((app, kwargs))

    monkeypatch.setattr(uvicorn, "run", fake_run)
    capsys.readouterr()
    return calls, printed


def test_main_prints_exactly_one_bootstrap_line_before_serving(data_dir, vault, uvicorn_calls_with_stdout):
    calls, printed = uvicorn_calls_with_stdout
    argv = ["--data-dir", str(data_dir), "--allowed-root", str(vault), "--port", "8731"]
    assert server_main(argv) == 0
    assert len(calls) == 1
    app, kwargs = calls[0]
    assert isinstance(app, FastAPI)
    assert kwargs["host"] == "127.0.0.1" and kwargs["port"] == 8731
    assert kwargs["workers"] == 1 and kwargs["reload"] is False
    lines = printed["stdout"].strip().splitlines()
    assert len(lines) == 1, printed["stdout"]
    token = app.state.bootstrap_token
    assert lines[0] == f"bootstrap: {BOOTSTRAP_PATH}?token={token}"
    client = make_client(app)
    assert bootstrap(client, token).status_code == 303
    assert bootstrap(make_client(app), token).status_code == 403


def test_main_passes_repeated_allowed_roots_into_the_settings(data_dir, vault, second_root, uvicorn_calls, capsys):
    assert (
        server_main(
            [
                "--data-dir",
                str(data_dir),
                "--allowed-root",
                str(vault),
                "--allowed-root",
                str(second_root),
            ]
        )
        == 0
    )
    app, _ = uvicorn_calls[0]
    session = open_session(app, token=app.state.bootstrap_token)
    assert [entry["label"] for entry in session.get(ROOTS_PATH).json()] == ["vault", "exports"]
    out = capsys.readouterr().out
    assert str(vault) not in out and str(second_root) not in out
    assert out.count("bootstrap:") == 1


def test_main_without_an_allowed_root_still_bootstraps(data_dir, uvicorn_calls, capsys):
    assert server_main(["--data-dir", str(data_dir)]) == 0
    app, kwargs = uvicorn_calls[0]
    assert kwargs["port"] == 0
    session = open_session(app, token=app.state.bootstrap_token)
    assert session.get(ROOTS_PATH).json() == []
    assert session.grants().roots() == []
    assert capsys.readouterr().out.count("bootstrap:") == 1


def test_main_exits_2_for_an_invalid_allowed_root(data_dir, tmp_path, uvicorn_calls, capsys):
    missing = tmp_path / "not-media"
    assert server_main(["--data-dir", str(data_dir), "--allowed-root", str(missing)]) == 2
    captured = capsys.readouterr()
    assert str(missing) in captured.err
    assert "bootstrap:" not in captured.out
    assert "Traceback" not in captured.err
    assert uvicorn_calls == []


def test_main_exits_2_when_only_one_allowed_root_is_bad(data_dir, vault, tmp_path, uvicorn_calls, capsys):
    missing = tmp_path / "not-media"
    assert (
        server_main(
            ["--data-dir", str(data_dir), "--allowed-root", str(vault), "--allowed-root", str(missing)]
        )
        == 2
    )
    assert str(missing) in capsys.readouterr().err
    assert uvicorn_calls == []


def test_main_still_rejects_a_bad_data_dir_before_any_bootstrap_line(tmp_path, vault, uvicorn_calls, capsys):
    missing = tmp_path / "no-data"
    assert server_main(["--data-dir", str(missing), "--allowed-root", str(vault)]) == 2
    captured = capsys.readouterr()
    assert str(missing) in captured.err
    assert "bootstrap:" not in captured.out
    assert uvicorn_calls == []


def test_main_accepts_paths_written_as_text(data_dir, vault, uvicorn_calls):
    assert (
        server_main(["--data-dir", os.fspath(data_dir), "--allowed-root", os.fspath(vault)]) == 0
    )
    app, _ = uvicorn_calls[0]
    assert open_session(app, token=app.state.bootstrap_token).get(ROOTS_PATH).json()


def test_module_entry_point_help_lists_the_allowed_root_option():
    result = subprocess.run(
        [sys.executable, "-m", "tekken_vod_helper.server", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    for option in ("--data-dir", "--static-dir", "--port", "--allowed-root"):
        assert option in result.stdout, result.stdout
    assert "--host" not in result.stdout
    assert "--bootstrap-token" not in result.stdout


def test_module_entry_point_refuses_an_invalid_allowed_root(tmp_path, data_dir):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tekken_vod_helper.server",
            "--data-dir",
            str(data_dir),
            "--allowed-root",
            str(tmp_path / "nope"),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 2, result.stderr
    assert str(tmp_path / "nope") in result.stderr
    assert "Traceback" not in result.stderr


# ------------------------------------------------------------------ access-log filter

#: uvicorn's own request-line format (uvicorn/protocols/http/h11_impl.py), where the
#: path-and-query - the one place the bootstrap credential is ever carried - is arg 2.
UVICORN_ACCESS_FORMAT = '%s - "%s %s HTTP/%s" %d'


class _CollectHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def uvicorn_access_record(path: str, status: int = 303) -> logging.LogRecord:
    """A ``LogRecord`` shaped exactly like the one uvicorn's HTTP protocol emits."""
    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="uvicorn/protocols/http/h11_impl.py",
        lineno=477,
        msg=UVICORN_ACCESS_FORMAT,
        args=("127.0.0.1:52340", "GET", path, "1.1", status),
        exc_info=None,
    )


@pytest.fixture
def access_logger():
    """The real uvicorn access logger, restored to its previous configuration."""
    logger = logging.getLogger("uvicorn.access")
    saved = (
        list(logger.filters),
        list(logger.handlers),
        logger.propagate,
        logger.level,
    )
    yield logger
    logger.filters[:], logger.handlers[:] = saved[0], saved[1]
    logger.propagate, logger.level = saved[2], saved[3]


def test_the_access_log_filter_blanks_the_credential_and_nothing_else(access_logger):
    """The credential is handed over in a query string, so the access log has to lie.

    The frozen contract keeps the credential out of every HTTP response, and uvicorn's
    default access log writes the request line - which for a bootstrap *is* the
    credential. The ``uvicorn.run`` arguments are frozen too, so the fix is a filter on
    the logger that rewrites just that path, leaving every other request line (and every
    other query parameter) exactly as it arrived.
    """
    install_access_log_filter()
    assert any(
        isinstance(f, BootstrapCredentialFilter) for f in access_logger.filters
    ), "the filter must actually be attached to uvicorn's logger"
    handler = _CollectHandler()
    access_logger.addHandler(handler)
    access_logger.setLevel(logging.INFO)
    access_logger.propagate = False

    paths = [
        f"{BOOTSTRAP_PATH}?token={BOOTSTRAP_TOKEN}",
        f"{BOOTSTRAP_PATH}?x=1&token={BOOTSTRAP_TOKEN}&y=2",
        BOOTSTRAP_PATH,
        "/api/v1/health?token=keep-me",
        f"/api/v1/files/roots?path={BOOTSTRAP_TOKEN}",
    ]
    for path in paths:
        access_logger.info(
            UVICORN_ACCESS_FORMAT, "127.0.0.1:52340", "GET", path, "1.1", 303
        )

    assert len(handler.lines) == len(paths), handler.lines
    assert handler.lines[0] == (
        f'127.0.0.1:52340 - "GET {BOOTSTRAP_PATH}?token=[redacted] HTTP/1.1" 303'
    ), handler.lines[0]
    assert BOOTSTRAP_TOKEN not in handler.lines[0], handler.lines[0]
    assert BOOTSTRAP_TOKEN not in handler.lines[1], handler.lines[1]
    assert "x=1" in handler.lines[1] and "y=2" in handler.lines[1], handler.lines[1]
    assert handler.lines[2] == f'127.0.0.1:52340 - "GET {BOOTSTRAP_PATH} HTTP/1.1" 303'
    assert "token=keep-me" in handler.lines[3], "another path keeps its query"
    assert BOOTSTRAP_TOKEN in handler.lines[4], "only the bootstrap path is rewritten"


def test_the_access_log_filter_is_installed_once_and_edits_the_record(access_logger):
    """One filter per process, and it rewrites the record rather than dropping it."""
    access_logger.filters[:] = []
    install_access_log_filter()
    install_access_log_filter()
    assert (
        sum(isinstance(f, BootstrapCredentialFilter) for f in access_logger.filters) == 1
    ), access_logger.filters

    record = uvicorn_access_record(f"{BOOTSTRAP_PATH}?token={BOOTSTRAP_TOKEN}")
    assert all(isinstance(f, logging.Filter) for f in access_logger.filters)
    assert access_logger.filter(record), "a filtered record must still be logged"
    line = record.getMessage()
    assert BOOTSTRAP_TOKEN not in line, line
    assert "token=[redacted]" in line, line
    assert BOOTSTRAP_TOKEN_MASK == "token=[redacted]", "the marker text is the contract"

    untouched = uvicorn_access_record("/api/v1/health")
    assert access_logger.filter(untouched), "an unrelated record must survive untouched"
    assert untouched.getMessage() == '127.0.0.1:52340 - "GET /api/v1/health HTTP/1.1" 303'


def test_main_installs_the_access_log_filter_before_serving(
    data_dir, vault, uvicorn_calls, access_logger
):
    access_logger.filters[:] = []
    assert server_main(["--data-dir", str(data_dir), "--allowed-root", str(vault)]) == 0
    assert any(
        isinstance(f, BootstrapCredentialFilter) for f in access_logger.filters
    ), "the CLI has to install the filter itself, not leave it to the caller"


_ACCESS_LOG_SOURCE = """
import logging
import logging.config

import uvicorn.config

from tekken_vod_helper.server.__main__ import (
    BootstrapCredentialFilter,
    install_access_log_filter,
)

CANARY = "the-bootstrap-credential-canary"
install_access_log_filter()
logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)
logger = logging.getLogger("uvicorn.access")
assert any(
    isinstance(f, BootstrapCredentialFilter) for f in logger.filters
), list(logger.filters)

lines = []


class Collect(logging.Handler):
    def emit(self, record):
        lines.append(record.getMessage())


logger.addHandler(Collect())
logger.info(
    '%s - "%s %s HTTP/%s" %d',
    "127.0.0.1:5000",
    "GET",
    "/api/v1/session/bootstrap?token=" + CANARY,
    "1.1",
    303,
)
assert lines, "uvicorn's access logger emitted nothing at its INFO level"
assert CANARY not in lines[0], lines
assert "token=[redacted]" in lines[0], lines
print("OK")
"""


def test_the_filter_survives_uvicorns_own_logging_configuration():
    """Proved in a fresh process: uvicorn configures logging when the server starts.

    ``dictConfig`` replaces a logger's handlers and leaves a filter that was already
    attached alone, which is what makes installing before ``uvicorn.run`` work. Running
    it here would reconfigure the whole test process, so this is the one check that asks
    for a subprocess.
    """
    result = subprocess.run(
        [sys.executable, "-c", _ACCESS_LOG_SOURCE],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    _assert_ok(result)
