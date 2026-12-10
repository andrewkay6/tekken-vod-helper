"""Packet 18a — the overlay and OBS routes: status, publication, capture, redaction.

The application under test is a real ``create_app`` driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8751`` with only the two transports of packet 16
replaced, at the seams packet 18a added to ``ServerSettings``: an overlay server that
records ``start``/``stop``/``write_state`` instead of binding anything, and an OBS client
that returns an armed status instead of opening a WebSocket. That choice is the point of the
file. **Nothing here binds a socket, starts a listener thread or touches 1337** -- there is
no bind to allow and no port to release, which is what lets the same suite run on a machine
that is streaming right now. The service those routes call is the real
:class:`~tekken_vod_helper.services.live.LiveService`, so the normalization, the swap, the
capture timing priority, the duplicate refusal and every redaction gate are packet 16's
rules exercised over HTTP rather than a route's imitation of them.

What this contract pins:

* Every route answers ``401 unauthenticated`` without the session, every one of the eight
  mutations answers ``403 csrf_failed`` without the header, and a wrong Host or Origin is
  answered first, in packet 03's order and before a body is read.
* Every write carries ``expected_revision``, and a stale one answers packet 09's
  ``revision_conflict`` 409 having provably changed nothing: the whole in-process
  ``ProjectState`` is compared, the fake server reports no publication, the fake OBS client
  reports no round trip and the listener reports no start or stop.
* Like the legacy app, Overlay Control works on a project that was never saved to a file:
  every route answers, and every accepted write refreshes the recovery copy, which is what
  the Tk app's autosave kept for unsaved work.
* The listener starts only when asked; a taken port is a 200 whose status carries
  ``overlay_port_conflict`` and is retried by calling again; starting twice and stopping
  twice are safe; shutdown releases it, once.
* Each of packet 16's five ``LiveError`` codes is answered as its own status, code and
  message, and an exception the service does not name becomes the generic 500 -- quoted
  neither to the client nor to the log, including when the failure's own text contained the
  OBS password.
* The OBS password appears in no response body and no log record for any route in the
  family, including the route that writes it and the capture that asks OBS with it.
"""

import asyncio
import ast
import errno
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from starlette.testclient import TestClient

from tekken_vod_helper.obs_client import ObsError
from tekken_vod_helper.server import live_routes
from tekken_vod_helper.server.app import OVERLAY_PORT, ServerSettings, create_app
from tekken_vod_helper.server.project_routes import ProjectApiError
from tekken_vod_helper.server.schemas import OverlayStateView
from tekken_vod_helper.services.credentials import MemoryCredentialProvider
from tekken_vod_helper.services.live import LiveError, LiveService
from tekken_vod_helper.services.live import redacted_obs_settings
from tekken_vod_helper.windows_credentials import TARGET_STARTGG_TOKEN

HOST = "127.0.0.1:8751"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
HEALTH_PATH = "/api/v1/health"
CAPABILITIES_PATH = "/api/v1/capabilities"
PROJECT_PATH = "/api/v1/project"
LOAD_PATH = PROJECT_PATH + "/load"

OVERLAY_PATH = "/api/v1/overlay"
START_PATH = OVERLAY_PATH + "/start"
STOP_PATH = OVERLAY_PATH + "/stop"
SWAP_PATH = OVERLAY_PATH + "/swap"
RESET_PATH = OVERLAY_PATH + "/reset-scores"
CAPTURE_PATH = OVERLAY_PATH + "/capture"
OBS_PATH = "/api/v1/integrations/obs/settings"
OBS_CHECK_PATH = "/api/v1/integrations/obs/check"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-18a-overlay-4Rd7Kq2Lm9Xz3Wb6"

#: Markers planted where a leak would have to pass over them to matter.
OBS_PASSWORD = "SECRET-OBS-PASSWORD-hunter2"
OBS_HOST = "192.168.0.42"
OBS_PORT = 4455
STARTGG_TOKEN = "SECRET-STARTGG-TOKEN-9f3a"
VIDEO_MARKER = "SECRET-VIDEO-PATH"
PROJECT_NAME = "project.tvh.json"
DURATION = 600.0

OVERLAY_FIELDS = set(OverlayStateView.model_fields)

#: The eight writes this family registers, each with a minimal body. Every one of them is
#: driven without a CSRF header, at a stale revision, and with no active project.
MUTATIONS = [
    ("PUT", OVERLAY_PATH, {"p1name": "Ag"}),
    ("POST", START_PATH, {}),
    ("POST", STOP_PATH, {}),
    ("POST", SWAP_PATH, {}),
    ("POST", RESET_PATH, {}),
    ("POST", CAPTURE_PATH, {}),
    ("PUT", OBS_PATH, {"host": "127.0.0.1"}),
    ("POST", OBS_CHECK_PATH, {}),
]

READS = [("GET", OVERLAY_PATH, None), ("GET", OBS_PATH, None)]

#: The routes that read or change ``ProjectState``: none of them needs a saved project.
PROJECT_ROUTES = [
    ("GET", OVERLAY_PATH, None),
    ("PUT", OVERLAY_PATH, {"p1name": "Ag"}),
    ("POST", SWAP_PATH, {}),
    ("POST", RESET_PATH, {}),
    ("POST", CAPTURE_PATH, {}),
    ("GET", OBS_PATH, None),
    ("PUT", OBS_PATH, {"host": "127.0.0.1"}),
    ("POST", OBS_CHECK_PATH, {}),
]


# ----------------------------------------------------------------------- the fakes


class FakeOverlayServer:
    """The ``OverlayServer`` this family must be tested against: it binds nothing.

    It keeps the four things ``LiveService`` actually depends on -- ``httpd`` says whether
    it is listening, ``start`` is a no-op when it already is, ``stop`` is a no-op when it
    is not, and ``write_state`` is the only publication -- and adds what a test needs to
    see them: every published snapshot, a call count, and an error to raise on the next
    start or write. It never creates a socket or a thread, which is the whole reason a port
    conflict can be *staged* here instead of raced for.
    """

    def __init__(self, static_dir: Any, *, port: int, history_dir: Any = None,
                 runtime_dir: Any = None) -> None:
        self.static_dir = static_dir
        self.port = port
        self.history_dir = history_dir
        self.runtime_dir = runtime_dir
        self.httpd: Any = None
        self.thread: Any = None
        self.published: list[dict] = []
        self.start_calls = 0
        self.stop_calls = 0
        self.start_error: BaseException | None = None
        self.write_error: BaseException | None = None

    @property
    def url(self) -> str:
        return "http://127.0.0.1:{}".format(self.port)

    def start(self) -> None:
        self.start_calls += 1
        if self.start_error is not None:
            error, self.start_error = self.start_error, None
            raise error
        if self.httpd is None:
            self.httpd = object()

    def stop(self) -> None:
        self.stop_calls += 1
        self.httpd = None

    def write_state(self, state: Any) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.published.append(state.to_dict())


class FakeObsStatus:
    """An ``ObsRecordStatus`` with the four fields the service reads."""

    def __init__(self, *, active: bool = False, paused: bool = False,
                 duration: float = 0.0, timecode: str = "") -> None:
        self.active = active
        self.paused = paused
        self.duration_seconds = duration
        self.timecode = timecode


class FakeObsClient:
    """The OBS WebSocket client: it answers what the test armed and records what it was
    asked with, so a test can see the settings a request reached OBS with -- password
    included, which is why the redaction sweep checks the *outward* direction of the same
    value."""

    seen: list = []
    handler: Callable[[Any], Any] | None = None

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        FakeObsClient.seen.append(self)

    def get_record_status(self) -> FakeObsStatus:
        if FakeObsClient.handler is not None:
            return FakeObsClient.handler(self.settings)
        return FakeObsStatus()


def arm_obs(handler: Callable[[Any], Any] | None = None) -> None:
    FakeObsClient.seen = []
    FakeObsClient.handler = handler


class RecordingLive:
    """A stand-in whose every attribute raises one chosen error.

    Used for the one thing a fake transport cannot do: prove the *route layer's* mapping of
    each ``LiveError`` code, including ``obs_unavailable``, the code packet 16 defines for
    this layer and never raises itself because its own contract turns every OBS transport
    failure into a status.
    """

    def __init__(self, error: BaseException) -> None:
        object.__setattr__(self, "_error", error)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        error = object.__getattribute__(self, "_error")

        def raiser(*args: Any, **kwargs: Any) -> Any:
            raise error

        return raiser


# ------------------------------------------------------------------- the harness


def write_project(directory: Path, name: str = PROJECT_NAME) -> Path:
    """A legacy project document with this file's markers planted in it."""
    payload = {
        "video_path": str(directory / f"{VIDEO_MARKER}.mkv"),
        "event_name": "Basement Brawl #12",
        "description_boilerplate": "kwtekken.ca",
        "output_dir": str(directory / "exports"),
        "portrait_dir": "",
        "thumbnail_background_path": "",
        "ffmpeg_path": "ffmpeg",
        "ffprobe_path": "ffprobe",
        "reencode": False,
        "duration": DURATION,
        "players": ["Ag", "SPL"],
        "characters": ["Claudio"],
        "player_characters": {"ag": "Claudio"},
        "matches": [
            {"start": 10.0, "end": 120.0, "player1": "Ag", "player2": "SPL",
             "character1": "Claudio", "character2": "Jin", "round_name": "Winners R1"}
        ],
        "overlay": {"p1name": "Ag", "p2name": "SPL", "p1score": 2, "p2score": 1},
        "obs": {"host": OBS_HOST, "port": OBS_PORT, "password": OBS_PASSWORD},
        "startgg": {"tournament_slug": "basement-brawl-12"},
    }
    target = directory / name
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target


class Access:
    """A bootstrapped client, its session's CSRF token, and the one fake it built."""

    def __init__(self, app: Any, client: TestClient, csrf: str,
                 server: FakeOverlayServer, vault: Path) -> None:
        self.app = app
        self.client = client
        self.csrf = csrf
        self.server = server
        self.vault = vault

    def call(self, method: str, path: str, **kwargs: Any):
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("Origin", ORIGIN)
        headers.setdefault(CSRF_HEADER, self.csrf)
        return self.client.request(method, path, headers=headers, **kwargs)

    def get(self, path: str, **kwargs: Any):
        return self.call("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any):
        return self.call("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any):
        return self.call("PUT", path, **kwargs)

    def write(self, method: str, path: str, body: dict | None = None, **kwargs: Any):
        """One mutation of this family, at the revision the workspace is really at."""
        payload = dict(body or {})
        payload["expected_revision"] = self.revision()
        return self.call(method, path, json=payload, **kwargs)

    def anonymous(self, method: str, path: str, body: dict | None = None, **kwargs: Any):
        """One request from a client that has never bootstrapped."""
        bare = TestClient(self.app, base_url=BASE_URL, follow_redirects=False)
        if body is not None:
            kwargs["json"] = body
        return bare.request(method, path, headers={"Origin": ORIGIN}, **kwargs)

    @property
    def state(self):
        return self.app.state.project_workspace.session.state

    def revision(self) -> int:
        response = self.get(PROJECT_PATH)
        assert response.status_code == 200, response.text
        return response.json()["revision"]

    def load(self, target: Path) -> dict:
        root_id = self.get(ROOTS_PATH).json()[0]["root_id"]
        grant = self.post(GRANTS_PATH, json={"root_id": root_id,
                                             "path": target.name})
        assert grant.status_code == 201, grant.text
        response = self.post(LOAD_PATH, json={"grant_id": grant.json()["grant_id"]})
        assert response.status_code == 200, response.text
        return response.json()

    def overlay(self) -> dict:
        response = self.get(OVERLAY_PATH)
        assert response.status_code == 200, response.text
        return response.json()

    def snapshot(self) -> str:
        """The whole in-process project, so "changed nothing" is a fact, not a guess."""
        return json.dumps(self.state.to_dict(), sort_keys=True)

    def untouched_by(self, method: str, path: str, body: dict | None) -> dict:
        """The state a refused write must leave behind, captured before the call."""
        return {
            "state": self.snapshot(),
            "revision": self.revision(),
            "published": list(self.server.published),
            "starts": self.server.start_calls,
            "stops": self.server.stop_calls,
            "obs_calls": len(FakeObsClient.seen),
        }


def build_app(data_dir: Path, roots, servers: list, **extra: Any) -> Any:
    """One application, over the fake transports and an injected credential provider."""
    arm_obs()

    def factory(static_dir, **kwargs):
        server = FakeOverlayServer(static_dir, **kwargs)
        servers.append(server)
        return server

    return create_app(
        ServerSettings(
            data_dir=data_dir,
            allowed_roots=tuple(roots),
            bootstrap_token=BOOTSTRAP_TOKEN,
            overlay_server_factory=factory,
            obs_client_factory=FakeObsClient,
            credential_provider=MemoryCredentialProvider({TARGET_STARTGG_TOKEN:
                                                           STARTGG_TOKEN}),
            **extra,
        )
    )


def open_access(app: Any, vault: Path, *, lifespan: bool = False) -> Access:
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    if lifespan:
        client.__enter__()
    response = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert response.status_code == 303, response.text
    assert client.cookies.get(SESSION_COOKIE)
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(app, client, session.json()["csrf_token"], app.state.live._server,
                  vault)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    root.mkdir()
    return root


@pytest.fixture
def created() -> list:
    return []


@pytest.fixture
def app(data_dir: Path, vault: Path, created: list) -> Any:
    return build_app(data_dir, (vault,), created)


@pytest.fixture
def access(app: Any, vault: Path) -> Access:
    return open_access(app, vault)


@pytest.fixture
def loaded(access: Access, vault: Path) -> Access:
    access.load(write_project(vault))
    return access


def assert_json_error(response, status_code: int, code: str) -> dict:
    assert response.status_code == status_code, (
        response.request.method,
        str(response.request.url),
        response.status_code,
        response.text,
    )
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text.lower(), response.text
    assert "Traceback" not in response.text, response.text
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    return body


def sweep(access: Access) -> list:
    """Drive every route of this family successfully, so a redaction claim covers each.

    The password is written *and* read here, and OBS is asked with it, because the sweep is
    the answer to "can this family ever say the word", and only a run that used it can say
    no.
    """
    arm_obs(lambda settings: FakeObsStatus(active=True, duration=42.5, timecode="0:00:42"))
    responses = [
        access.get(OVERLAY_PATH),
        access.write("PUT", OVERLAY_PATH, {
            "description": "Basement Brawl #12", "subtitle": "Winners Final",
            "p1name": "Ag", "p1score": 2, "p2name": "SPL", "p2score": 1,
            "accent_color": "#F3135E", "opacity": 0.55,
            "character1": "Claudio", "character2": "Jin"}),
        access.write("POST", SWAP_PATH, {"character1": "Claudio", "character2": "Jin"}),
        access.write("POST", RESET_PATH, None),
        access.write("POST", START_PATH, None),
        access.write("POST", CAPTURE_PATH, {"current_vod_time": 400.0}),
        access.get(OBS_PATH),
        access.write("PUT", OBS_PATH, {"host": OBS_HOST, "port": OBS_PORT}),
        access.write("PUT", OBS_PATH, {"password": OBS_PASSWORD}),
        access.write("PUT", OBS_PATH, {"password": ""}),
        access.write("PUT", OBS_PATH, {"password": OBS_PASSWORD}),
        access.write("POST", OBS_CHECK_PATH, None),
        access.write("POST", STOP_PATH, None),
        access.get(OVERLAY_PATH),
    ]
    return responses


class Collect(logging.Handler):
    """Every record any logger emitted, formatted, and its exception text too."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.text: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        import traceback

        self.text.append(record.getMessage())
        if record.exc_info:
            self.text.append("".join(traceback.format_exception(*record.exc_info)))

    def __str__(self) -> str:  # pragma: no cover - only used in a failure message
        return "\n".join(self.text)


# ------------------------------------------------------------------- registration


def test_the_overlay_and_obs_routes_are_registered(app: Any):
    routes = {route.path: sorted(getattr(route, "methods", None) or [])
              for route in app.routes}
    assert routes[OVERLAY_PATH] == ["GET", "PUT"]
    assert routes[START_PATH] == ["POST"]
    assert routes[STOP_PATH] == ["POST"]
    assert routes[SWAP_PATH] == ["POST"]
    assert routes[RESET_PATH] == ["POST"]
    assert routes[CAPTURE_PATH] == ["POST"]
    assert routes[OBS_PATH] == ["GET", "PUT"]
    assert routes[OBS_CHECK_PATH] == ["POST"]


def test_the_application_owns_one_live_service_built_on_the_injected_transports(
    loaded: Access, created: list, data_dir: Path, vault: Path
):
    """The service is packet 16's, its port is the legacy one, its transports are fakes."""
    assert isinstance(loaded.app.state.live, LiveService)
    assert len(created) == 1 and created[0] is loaded.server
    assert isinstance(loaded.server, FakeOverlayServer)
    assert loaded.overlay()["status"]["port"] == OVERLAY_PORT == 1337
    # One service per application, and a second application builds and owns its own.
    second = build_app(data_dir, (vault,), [])
    assert second.state.live is not loaded.app.state.live
    assert second.state.live._server is not loaded.app.state.live._server


def test_the_overlay_listener_is_not_started_by_starting_the_application(
    data_dir: Path, vault: Path, created: list
):
    """A server that never went on air must not hold the port a live scene names."""
    app = build_app(data_dir, (vault,), created)
    with TestClient(app, base_url=BASE_URL) as client:
        assert client.get(HEALTH_PATH).status_code == 200
        assert created[0].start_calls == 0
        assert created[0].httpd is None
    assert created[0].stop_calls == 1


def test_shutdown_stops_the_listener_exactly_once(
    data_dir: Path, vault: Path, created: list
):
    app = build_app(data_dir, (vault,), created)
    access = open_access(app, vault, lifespan=True)
    server = created[0]
    access.write("POST", START_PATH)
    assert server.httpd is not None
    assert server.stop_calls == 0
    access.client.__exit__(None, None, None)
    assert server.stop_calls == 1
    assert server.httpd is None
    # The cleanup registry drains its list as it runs, so a second shutdown registers
    # nothing left to stop and cannot stop the same listener twice.
    with TestClient(app, base_url=BASE_URL):
        pass
    assert server.stop_calls == 1


def test_no_route_of_this_family_ever_starts_a_thread(loaded: Access):
    """The real listener serves on a daemon thread; nothing here should make one."""
    before = set(threading.enumerate())
    for response in sweep(loaded):
        assert response.status_code == 200, response.text
    added = {
        thread
        for thread in set(threading.enumerate()) - before
        if not thread.name.lower().startswith(("asyncio-portal", "anyio"))
    }
    assert not added
    assert loaded.server.thread is None


# ------------------------------------------------------------------------ the reads


def test_the_overlay_read_answers_the_listener_and_the_published_scoreboard(loaded: Access):
    body = loaded.overlay()
    assert set(body) == {"status", "overlay", "character1", "character2", "revision"}
    assert body["status"] == {"running": False, "url": None, "port": OVERLAY_PORT,
                              "error": None}
    assert set(body["overlay"]) == OVERLAY_FIELDS
    assert body["overlay"]["p1name"] == "Ag" and body["overlay"]["p2score"] == 1
    assert body["character1"] == "Claudio"
    assert body["character2"] == ""
    assert body["revision"] == loaded.revision()


def test_an_overlay_read_moves_nothing(loaded: Access):
    before = loaded.snapshot()
    for _ in range(3):
        loaded.overlay()
    assert loaded.snapshot() == before
    assert loaded.server.published == []


def test_the_overlay_answer_reports_the_characters_remembered_for_those_names(loaded: Access):
    loaded.write("PUT", OVERLAY_PATH, {"p1name": "Ag", "p2name": "CrispyBacon",
                                       "character1": "Claudio", "character2": "Alisa"})
    body = loaded.overlay()
    assert (body["character1"], body["character2"]) == ("Claudio", "Alisa")


def test_the_obs_read_answers_the_endpoint_and_never_the_password(loaded: Access):
    response = loaded.get(OBS_PATH)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "obs": {"host": OBS_HOST, "port": OBS_PORT, "has_password": True},
        "revision": loaded.revision(),
    }
    # The answer is the service's own redaction, not a copy of its rules.
    assert response.json()["obs"] == redacted_obs_settings(loaded.state.obs)


def test_the_reads_need_the_session_and_no_csrf_header(loaded: Access):
    for method, path, body in READS:
        assert loaded.get(path).status_code == 200
        bare = TestClient(loaded.app, base_url=BASE_URL, follow_redirects=False)
        assert_json_error(bare.get(path, headers={"Origin": ORIGIN}), 401,
                          "unauthenticated")


# ------------------------------------------------------------------ publication


def test_put_overlay_publishes_the_normalized_snapshot(loaded: Access):
    revision = loaded.revision()
    response = loaded.put(OVERLAY_PATH, json={
        "expected_revision": revision,
        "description": "  Basement Brawl #12  ", "subtitle": "Winners Final",
        "p1name": "  Ag", "p1country": "CA", "p1score": 3, "p1team": "KW",
        "p2name": "SPL ", "p2country": "US", "p2score": 2, "p2team": "NYC",
        "font": "   ", "accent_color": "#F3135E", "opacity": 0.55,
        "character1": "Claudio", "character2": "Jin",
    })
    overlay = response.json()["overlay"]
    assert overlay == {
        "description": "Basement Brawl #12", "subtitle": "Winners Final",
        "p1name": "Ag", "p1country": "CA", "p1score": 3, "p1team": "KW",
        "p2name": "SPL", "p2country": "US", "p2score": 2, "p2team": "NYC",
        # The legacy font default, applied by the service rather than repeated here.
        "font": "Bahnschrift", "accent_color": "#f3135e", "opacity": 0.55,
    }
    assert response.json()["character1"] == "Claudio"
    assert response.json()["character2"] == "Jin"
    assert response.json()["revision"] == revision + 1
    assert loaded.server.published == [overlay]
    assert loaded.state.overlay.to_dict() == overlay


def test_put_overlay_replaces_the_whole_snapshot(loaded: Access):
    """A PUT that names no players leaves no players: the absent field is the default."""
    body = loaded.write("PUT", OVERLAY_PATH, {"p1score": 1}).json()
    assert body["overlay"]["p1name"] == "" and body["overlay"]["p1score"] == 1
    assert loaded.server.published[-1]["p1name"] == ""


def test_put_overlay_fills_what_is_absent_with_the_model_defaults(loaded: Access):
    overlay = loaded.write("PUT", OVERLAY_PATH, {}).json()["overlay"]
    assert overlay["font"] == "Bahnschrift" and overlay["opacity"] == 1.0
    assert overlay["accent_color"] == "#f3135e"


@pytest.mark.parametrize("field,value", [("p1score", "two"), ("p2score", None),
                                         ("opacity", "half"), ("opacity", "NaN")])
def test_an_unreadable_snapshot_is_the_services_refusal_and_publishes_nothing(
    loaded: Access, field, value
):
    before = loaded.snapshot()
    body = assert_json_error(
        loaded.write("PUT", OVERLAY_PATH, {field: value}), 422, "invalid_overlay_state"
    )
    assert body["message"] == "The overlay state could not be published."
    assert loaded.server.published == []
    assert loaded.snapshot() == before
    assert loaded.revision() == 1


def test_a_failed_publication_answers_the_generic_500_with_no_path_in_it(loaded: Access):
    """A filesystem failure is a bug, and its text names the runtime directory."""
    revision = loaded.revision()
    loaded.server.write_error = OSError(errno.EIO, "could not write /tmp/x/state.json")
    response = loaded.write("PUT", OVERLAY_PATH, {"p1name": "Ag"})
    body = assert_json_error(response, 500, "internal_error")
    assert body["message"] == "The server failed to handle the request."
    assert body["details"] == {}
    assert "/tmp/x" not in response.text and "state.json" not in response.text
    assert loaded.revision() == revision


def test_the_publish_reaches_the_service_that_owns_it(loaded: Access):
    """The route calls ``LiveService.apply_overlay`` with the workspace's own state."""
    live = loaded.app.state.live
    original = live.apply_overlay
    calls: list = []

    def spy(state, overlay, **kwargs):
        calls.append((state, overlay, kwargs))
        return original(state, overlay, **kwargs)

    live.apply_overlay = spy
    loaded.write("PUT", OVERLAY_PATH, {"p1name": "Ag"})
    assert len(calls) == 1
    assert calls[0][0] is loaded.state
    assert calls[0][1].p1name == "Ag"
    live.apply_overlay = original


# --------------------------------------------------------- swap, reset and capture


def test_swap_trades_names_scores_teams_and_characters(loaded: Access):
    loaded.write("PUT", OVERLAY_PATH, {
        "p1name": "Ag", "p1score": 2, "p1team": "KW", "p1country": "CA",
        "p2name": "SPL", "p2score": 1, "p2team": "NYC", "p2country": "US",
    })
    body = loaded.write("POST", SWAP_PATH, {"character1": "Claudio",
                                            "character2": "Jin"}).json()
    overlay = body["overlay"]
    assert (overlay["p1name"], overlay["p2name"]) == ("SPL", "Ag")
    assert (overlay["p1score"], overlay["p2score"]) == (1, 2)
    assert (overlay["p1team"], overlay["p2team"]) == ("NYC", "KW")
    assert (overlay["p1country"], overlay["p2country"]) == ("CA", "US")
    assert (body["character1"], body["character2"]) == ("Jin", "Claudio")
    assert loaded.server.published[-1] == overlay


def test_reset_scores_zeroes_both_sides_and_publishes(loaded: Access):
    before = loaded.overlay()["overlay"]
    body = loaded.write("POST", RESET_PATH).json()
    assert body["overlay"]["p1score"] == 0 and body["overlay"]["p2score"] == 0
    assert body["overlay"]["p1name"] == before["p1name"]
    assert body["overlay"]["subtitle"] == before["subtitle"]
    assert loaded.server.published[-1] == body["overlay"]
    # The load left revision 1 and this is the workspace's only accepted edit.
    assert loaded.revision() == 2


def test_capture_uses_an_active_obs_recording_as_its_clock(loaded: Access):
    arm_obs(lambda settings: FakeObsStatus(active=True, duration=123.456789,
                                           timecode="0:02:03"))
    body = loaded.write("POST", CAPTURE_PATH, {"character1": "Claudio",
                                               "character2": "Jin"}).json()
    assert body["source"] == "OBS" and body["obs_message"] == "Recording 0:02:03"
    assert body["match"]["start"] == 123.457 and body["match"]["end"] is None
    assert body["match"]["player1"] == "Ag"
    # The row is described by the scoreboard, not by the row before it: round_name is the
    # overlay subtitle, which this project's snapshot has never set.
    assert body["match"]["round_name"] == ""
    # OBS was asked with the project's endpoint, which is where the password lives.
    assert FakeObsClient.seen[-1].settings.host == OBS_HOST
    assert FakeObsClient.seen[-1].settings.password == OBS_PASSWORD


def test_the_captured_row_takes_its_round_from_the_scoreboard_subtitle(loaded: Access):
    arm_obs()
    loaded.write("PUT", OVERLAY_PATH, {"p1name": "Ag", "p2name": "SPL",
                                       "subtitle": "Grand Final"})
    body = loaded.write("POST", CAPTURE_PATH, {"current_vod_time": 500.0}).json()
    assert body["match"]["round_name"] == "Grand Final"


def test_capture_falls_back_to_the_playhead_and_says_so(loaded: Access):
    arm_obs(lambda settings: FakeObsStatus())
    body = loaded.write("POST", CAPTURE_PATH, {"current_vod_time": 300.5}).json()
    assert body["source"] == "loaded VOD" and body["match"]["start"] == 300.5
    assert body["obs_message"] == "Connected, not recording"


def test_capture_with_no_usable_clock_drafts_at_zero(loaded: Access):
    arm_obs(lambda settings: (_ for _ in ()).throw(RuntimeError("no OBS here")))
    body = loaded.write("POST", CAPTURE_PATH).json()
    assert body["source"] == "draft"
    assert (body["match"]["start"], body["match"]["end"]) == (0.0, 0.0)
    assert body["obs_message"] == "OBS is not reachable with those settings."


def test_a_non_numeric_playhead_is_no_playhead(loaded: Access):
    arm_obs()
    body = loaded.write("POST", CAPTURE_PATH, {"current_vod_time": "paused"}).json()
    assert body["source"] == "draft"


def test_a_near_duplicate_capture_is_refused_and_captures_nothing(loaded: Access):
    arm_obs()
    loaded.write("POST", CAPTURE_PATH, {"current_vod_time": 300.0})
    guard = loaded.untouched_by("POST", CAPTURE_PATH, {"current_vod_time": 300.1})
    body = assert_json_error(
        loaded.write("POST", CAPTURE_PATH, {"current_vod_time": 300.1}), 409,
        "match_duplicate_start",
    )
    assert body["message"] == "A match start is already close to this time."
    assert loaded.snapshot() == guard["state"]
    assert loaded.revision() == guard["revision"]


def test_the_capture_answer_addresses_the_row_it_created(loaded: Access):
    arm_obs()
    before = {row["match_id"] for row in loaded.get(PROJECT_PATH).json()["matches"]}
    body = loaded.write("POST", CAPTURE_PATH, {"current_vod_time": 300.0}).json()
    rows = loaded.get(PROJECT_PATH).json()["matches"]
    created = {row["match_id"] for row in rows} - before
    assert body["match"]["match_id"] in created
    row = next(row for row in rows if row["match_id"] == body["match"]["match_id"])
    assert row["start"] == body["match"]["start"] == 300.0
    assert set(body["match"]) == {"match_id", "start", "end", "player1", "player2",
                                  "character1", "character2", "round_name", "notes"}
    assert "recovery" not in body["match"] and "review" not in body["match"]


def test_two_drafts_may_stack_where_two_timed_captures_may_not(loaded: Access):
    arm_obs()
    first = loaded.write("POST", CAPTURE_PATH).json()
    second = loaded.write("POST", CAPTURE_PATH).json()
    assert first["source"] == second["source"] == "draft"
    assert first["match"]["start"] == second["match"]["start"] == 0.0
    assert first["match"]["match_id"] != second["match"]["match_id"]


# -------------------------------------------------------------------- the listener


def test_start_and_stop_report_the_listener(loaded: Access):
    assert loaded.write("POST", START_PATH).json()["status"] == {
        "running": True, "url": f"http://127.0.0.1:{OVERLAY_PORT}",
        "port": OVERLAY_PORT, "error": None,
    }
    stopped = loaded.write("POST", STOP_PATH).json()
    assert stopped["status"] == {"running": False, "url": None, "port": OVERLAY_PORT,
                                 "error": None}
    assert stopped["revision"] == loaded.revision()


def test_starting_twice_and_stopping_twice_are_safe(loaded: Access):
    first = loaded.write("POST", START_PATH).json()["status"]
    second = loaded.write("POST", START_PATH).json()["status"]
    assert first == second and first["running"] is True
    assert loaded.server.httpd is not None
    loaded.write("POST", STOP_PATH)
    loaded.write("POST", STOP_PATH)
    assert loaded.server.httpd is None
    assert loaded.overlay()["status"]["running"] is False


def test_a_taken_port_is_a_visible_retryable_status_and_not_an_error(loaded: Access):
    """The plan's rule at the route: a conflict is shown and retried from here."""
    loaded.server.start_error = OSError(errno.EADDRINUSE, "Address already in use")
    response = loaded.write("POST", START_PATH)
    assert response.status_code == 200, response.text
    status = response.json()["status"]
    assert status["running"] is False and status["error"] == "overlay_port_conflict"
    assert "8751" not in response.text and "127.0.0.1" not in json.dumps(status)
    retry = loaded.write("POST", START_PATH).json()["status"]
    assert retry["running"] is True and retry["error"] is None
    assert loaded.overlay()["status"]["running"] is True


def test_any_other_start_failure_keeps_its_own_code(loaded: Access):
    loaded.server.start_error = OSError(errno.EACCES, "permission denied for /home/owner")
    response = loaded.write("POST", START_PATH)
    assert response.json()["status"]["error"] == "overlay_start_failed"
    assert "permission" not in response.text.lower() and "/home/owner" not in response.text
    # A read repeats the last start error, which is how the Live screen shows why.
    assert loaded.overlay()["status"]["error"] == "overlay_start_failed"


def test_the_stored_start_error_clears_on_the_next_good_start(loaded: Access):
    loaded.server.start_error = RuntimeError("boom")
    loaded.write("POST", START_PATH)
    assert loaded.overlay()["status"]["error"] is not None
    loaded.write("POST", START_PATH)
    assert loaded.overlay()["status"]["error"] is None


def test_overlay_control_runs_on_a_project_that_was_never_saved(access: Access):
    """The legacy app opens in Overlay Control with no project file; so does this one."""
    assert access.get(OVERLAY_PATH).status_code == 200
    assert access.write("POST", START_PATH).status_code == 200
    published = access.write("PUT", OVERLAY_PATH, {"p1name": "Ag"})
    assert published.status_code == 200, published.text
    assert access.overlay()["overlay"]["p1name"] == "Ag"
    assert access.write("POST", STOP_PATH).status_code == 200
    assert access.app.state.project_workspace.source_path is None


# --------------------------------------------------------------- the OBS endpoint


def test_put_obs_writes_only_what_was_offered(loaded: Access):
    revision = loaded.revision()
    body = loaded.write("PUT", OBS_PATH, {"host": "obs.local", "port": 4456}).json()
    assert body["obs"] == {"host": "obs.local", "port": 4456, "has_password": True}
    assert loaded.state.obs.password == OBS_PASSWORD
    assert body["revision"] == revision + 1


def test_an_omitted_password_keeps_the_current_one_and_an_offered_blank_clears_it(
    loaded: Access
):
    assert loaded.write("PUT", OBS_PATH, {"host": "127.0.0.1"}).json()["obs"][
        "has_password"
    ] is True
    assert loaded.state.obs.password == OBS_PASSWORD
    cleared = loaded.write("PUT", OBS_PATH, {"password": ""}).json()
    assert cleared["obs"]["has_password"] is False and loaded.state.obs.password == ""
    replaced = loaded.write("PUT", OBS_PATH, {"password": OBS_PASSWORD}).json()
    assert replaced["obs"]["has_password"] is True
    # The word appears only inside the presence flag; the key that would hold the value
    # never appears at all, in either spelling of this family's answers.
    assert "password" not in json.dumps(replaced["obs"]).replace("has_password", "")
    assert '"password":' not in json.dumps(replaced)


def test_a_password_is_written_verbatim_because_a_space_can_be_one(loaded: Access):
    """No trimming on the way in: this is a credential, not a display field."""
    padded = "  hunter2  "
    loaded.write("PUT", OBS_PATH, {"password": padded})
    assert loaded.state.obs.password == padded
    assert loaded.get(OBS_PATH).json()["obs"]["has_password"] is True


def test_a_blank_host_falls_back_to_the_loopback_default_the_panel_always_used(
    loaded: Access
):
    assert loaded.write("PUT", OBS_PATH, {"host": "   "}).json()["obs"]["host"] == (
        "127.0.0.1"
    )


def test_a_write_that_offers_nothing_moves_neither_the_endpoint_nor_the_revision(
    loaded: Access
):
    revision = loaded.revision()
    body = loaded.write("PUT", OBS_PATH).json()
    assert body["revision"] == revision
    assert body["obs"] == {"host": OBS_HOST, "port": OBS_PORT, "has_password": True}


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_a_port_outside_the_legal_range_is_refused_without_being_stored(
    loaded: Access, port
):
    assert_json_error(loaded.write("PUT", OBS_PATH, {"port": port}), 422,
                      "invalid_request")
    assert loaded.state.obs.port == OBS_PORT
    assert loaded.revision() == 1


def test_the_obs_check_answers_what_obs_said(loaded: Access):
    arm_obs(lambda settings: FakeObsStatus(active=True, paused=True, duration=10.0,
                                           timecode="0:00:10"))
    body = loaded.write("POST", OBS_CHECK_PATH).json()
    assert body == {
        "connected": True, "recording": False, "paused": True, "duration_seconds": 10.0,
        "timecode": "0:00:10", "message": "Recording paused",
        "revision": loaded.revision(),
    }


def test_an_unreachable_obs_is_a_status_and_not_a_failure(loaded: Access):
    """A machine with OBS closed gets 200 and the truth, not a 503 about this server."""
    arm_obs(lambda settings: (_ for _ in ()).throw(ObsError("auth failed")))
    response = loaded.write("POST", OBS_CHECK_PATH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["connected"] is False and body["recording"] is False
    assert body["message"] == "OBS rejected the recording status request."


def test_the_obs_check_moves_nothing(loaded: Access):
    arm_obs(lambda settings: FakeObsStatus(active=True, duration=99.0))
    before = loaded.snapshot()
    revision = loaded.revision()
    loaded.write("POST", OBS_CHECK_PATH)
    assert loaded.snapshot() == before and loaded.revision() == revision


def test_a_timecode_obs_invented_cannot_carry_the_password_out(loaded: Access):
    """Packet 16's seal, pinned over HTTP.

    A confused or hostile OBS server can put the configured password where a timecode
    belongs. The service re-derives the value rather than repeating it, and this checks the
    route answers with what the service sealed instead of reaching past it for the raw one.
    """
    arm_obs(lambda settings: FakeObsStatus(active=True, duration=5.0,
                                           timecode=OBS_PASSWORD))
    body = loaded.write("POST", OBS_CHECK_PATH).json()
    assert OBS_PASSWORD not in json.dumps(body)
    # Re-derived from the duration, which is the only reason a fake value cannot ride out.
    assert body["timecode"] == "00:00:05.000"


# ------------------------------------------------------------------ error mapping


#: The five codes packet 16 froze, exactly as ``services/live.py`` names them.
LIVE_ERRORS = [
    (409, "overlay_port_conflict",
     "The overlay port is already in use; free it and start again."),
    (500, "overlay_start_failed", "The overlay server could not be started."),
    (503, "obs_unavailable", "OBS is not reachable with those settings."),
    (409, "match_duplicate_start", "A match start is already close to this time."),
    (422, "invalid_overlay_state", "The overlay state could not be published."),
]


#: The routes of this family that reach ``LiveService``. ``PUT``/``GET`` on the OBS
#: endpoint are deliberately absent: those two are pure workspace reads and writes and
#: never open a connection, which is what the test below asserts as much as the mapping.
SERVICE_ROUTES = [
    ("PUT", OVERLAY_PATH, {"p1name": "Ag"}),
    ("POST", START_PATH, {}),
    ("POST", STOP_PATH, {}),
    ("POST", SWAP_PATH, {}),
    ("POST", RESET_PATH, {}),
    ("POST", CAPTURE_PATH, {}),
    ("POST", OBS_CHECK_PATH, {}),
    ("GET", OVERLAY_PATH, None),
]


@pytest.mark.parametrize("status,code,message", LIVE_ERRORS)
def test_every_live_error_code_keeps_its_own_status_code_and_message(
    loaded: Access, status, code, message
):
    """The route layer translates and invents nothing.

    Each code is raised by the service the route is about to call and must arrive as the
    ``ErrorBody`` whose status, code and message packet 16 wrote, on every route that can
    meet it. ``obs_unavailable`` is reached this way rather than through a fake transport
    because that is the one code ``LiveService`` defines for this layer and never raises
    itself -- its own contract answers every OBS transport failure with a status.

    The two OBS-settings routes are excluded because they call no service: setting an
    endpoint is a workspace edit, and a connection is only ever opened by the check.
    """
    real = loaded.app.state.live
    loaded.app.state.live = RecordingLive(LiveError(status, code, message))
    try:
        for method, path, body in SERVICE_ROUTES:
            response = loaded.call(method, path,
                                   json=dict(body or {},
                                             expected_revision=loaded.revision()))
            answered = assert_json_error(response, status, code)
            assert answered["message"] == message, (method, path)
            assert answered["retryable"] is False
            assert answered["details"] == {}
    finally:
        loaded.app.state.live = real
    # A refused service call is not a project edit: the revision never moved.
    assert loaded.revision() == 1


def test_the_obs_endpoint_routes_never_open_a_connection(loaded: Access):
    """Reading or writing the endpoint is a settings edit, not an OBS call."""
    real = loaded.app.state.live
    loaded.app.state.live = RecordingLive(LiveError(500, "overlay_start_failed",
                                                    "The overlay server could not be "
                                                    "started."))
    try:
        assert loaded.get(OBS_PATH).status_code == 200
        assert loaded.write("PUT", OBS_PATH, {"host": "obs.local"}).status_code == 200
    finally:
        loaded.app.state.live = real


def test_an_unnamed_failure_is_generic_in_both_directions(loaded: Access, caplog):
    """A bug is a 500 that quotes nothing -- neither to the client nor to the log."""
    secret = f"{OBS_PASSWORD} under /home/owner/Videos"
    loaded.app.state.live = RecordingLive(RuntimeError(secret))
    caplog.set_level(logging.DEBUG)
    response = loaded.write("PUT", OVERLAY_PATH, {"p1name": "Ag"})
    body = assert_json_error(response, 500, "internal_error")
    assert body["message"] == "The server failed to handle the request."
    assert body["details"] == {}
    assert secret not in response.text and OBS_PASSWORD not in response.text
    joined = "\n".join(
        [record.getMessage() for record in caplog.records]
        + [caplog.text]
    )
    assert OBS_PASSWORD not in joined
    assert "/home/owner/Videos" not in joined
    assert loaded.revision() == 1


def test_a_body_that_is_not_json_is_refused_without_echoing_it(loaded: Access):
    response = loaded.put(OVERLAY_PATH, content="{{ not json",
                          headers={"Content-Type": "application/json"})
    body = assert_json_error(response, 422, "invalid_request")
    assert "{{ not json" not in response.text
    assert body["details"]["errors"][0]["type"] == "json_invalid"


def test_a_mutation_with_no_body_at_all_is_refused(loaded: Access):
    assert_json_error(loaded.post(START_PATH), 422, "invalid_request")
    assert loaded.server.start_calls == 0


# ------------------------------------------------------ access, revision, no project


@pytest.mark.parametrize("method,path,body", MUTATIONS + READS)
def test_every_route_needs_the_session(app: Any, method, path, body):
    bare = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    kwargs = {"headers": {"Origin": ORIGIN}}
    if method in ("PUT", "POST"):
        kwargs["json"] = dict(body or {}, expected_revision=1)
    assert_json_error(bare.request(method, path, **kwargs), 401, "unauthenticated")


@pytest.mark.parametrize("method,path,body", MUTATIONS)
def test_every_mutation_without_the_csrf_header_is_refused(loaded: Access, method, path,
                                                          body):
    guard = loaded.untouched_by(method, path, body)
    # The session cookie is this client's own; only the header is missing.
    response = loaded.client.request(method, path,
                                     json=dict(body or {},
                                               expected_revision=guard["revision"]),
                                     headers={"Origin": ORIGIN})
    answered = assert_json_error(response, 403, "csrf_failed")
    assert answered["message"] == "The CSRF header did not match this session."
    assert loaded.snapshot() == guard["state"]
    assert loaded.server.published == guard["published"]
    assert loaded.server.start_calls == guard["starts"]
    assert loaded.server.stop_calls == guard["stops"]
    assert len(FakeObsClient.seen) == guard["obs_calls"]


@pytest.mark.parametrize("method,path,body", MUTATIONS)
def test_every_mutation_at_a_stale_revision_changes_nothing(loaded: Access, method, path,
                                                           body):
    arm_obs(lambda settings: FakeObsStatus(active=True, duration=1.0))
    guard = loaded.untouched_by(method, path, body)
    stale = guard["revision"] + 5
    response = loaded.call(method, path,
                           json=dict(body or {}, expected_revision=stale))
    answered = assert_json_error(response, 409, "revision_conflict")
    assert answered["details"] == {"current_revision": guard["revision"]}
    assert loaded.snapshot() == guard["state"]
    assert loaded.server.published == guard["published"]
    assert loaded.server.start_calls == guard["starts"]
    assert loaded.server.stop_calls == guard["stops"]
    assert len(FakeObsClient.seen) == guard["obs_calls"]
    assert loaded.revision() == guard["revision"]


def test_a_wrong_host_or_origin_is_answered_before_the_session(loaded: Access):
    for header in ({"host": "example.com:8751"}, {"Origin": "http://evil.example"}):
        headers = {"Origin": ORIGIN, CSRF_HEADER: loaded.csrf, **header}
        response = loaded.client.post(START_PATH, json={"expected_revision": 1},
                                      headers=headers)
        code = "forbidden_host" if "host" in header else "forbidden_origin"
        assert_json_error(response, 403, code)
    assert loaded.server.start_calls == 0


@pytest.mark.parametrize("method,path,body", PROJECT_ROUTES)
def test_with_no_saved_project_every_project_route_still_answers(
    access: Access, method, path, body
):
    arm_obs(lambda settings: FakeObsStatus(active=True, duration=1.0))
    response = access.get(path) if method == "GET" else access.write(method, path, body)
    assert response.status_code == 200, (method, path, response.text)


def test_an_unsaved_live_edit_keeps_a_recovery_copy(access: Access):
    """The legacy autosave's safety net: unsaved work is on disk after every live write."""
    repository = access.app.state.project_workspace.repository
    assert not repository.recovery_status().available
    access.write("PUT", OVERLAY_PATH, {"p1name": "Ag"})
    assert repository.recovery_status().available
    assert "Ag" in repository._recovery_path.read_text(encoding="utf-8")


def test_a_stale_revision_is_still_refused_with_no_saved_project(access: Access):
    assert_json_error(access.post(SWAP_PATH, json={"expected_revision": 88}), 409,
                      "revision_conflict")
    assert access.write("POST", SWAP_PATH).status_code == 200


# ------------------------------------------------------------------- redaction


def test_the_password_appears_in_no_answer_this_family_gives(loaded: Access):
    for response in sweep(loaded):
        assert response.status_code == 200, (
            response.request.method, str(response.request.url), response.text
        )
        assert OBS_PASSWORD not in response.text, str(response.request.url)
        # ``has_password`` is the presence flag and the only place the word may appear:
        # a body that carries the key "password" would be carrying the credential.
        assert '"password":' not in response.text, str(response.request.url)
        assert VIDEO_MARKER not in response.text, str(response.request.url)
        assert str(loaded.vault) not in response.text, str(response.request.url)


def test_the_password_appears_in_no_log_record_this_family_writes(loaded: Access):
    handler = Collect()
    root = logging.getLogger()
    root.addHandler(handler)
    level = root.level
    root.setLevel(logging.DEBUG)
    try:
        assert all(response.status_code == 200 for response in sweep(loaded))
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    text = str(handler)
    assert text, "a sweep that logs nothing cannot prove a log claim"
    assert OBS_PASSWORD not in text
    assert STARTGG_TOKEN not in text
    assert VIDEO_MARKER not in text
    assert str(loaded.vault) not in text


def test_the_credentials_route_and_the_obs_route_agree_that_nothing_is_readable(
    loaded: Access
):
    """No path in this family answers with a secret; the two that hold them say so alike."""
    obs = loaded.get(OBS_PATH).json()["obs"]
    assert set(obs) == {"host", "port", "has_password"}
    assert loaded.get(PROJECT_PATH).json()["state"]["obs"] == obs


def test_capabilities_still_answers_the_frozen_four_features(loaded: Access):
    """The features contract packet 09 froze is untouched, and that is a reported conflict.

    This packet was handed a request for ``overlay`` and ``startgg`` flags. It cannot add
    them: ``ProjectFeatures`` is what ``GET /api/v1/capabilities`` answers, packet 09's own
    test pins that body to exactly ``project``, ``editing``, ``jobs`` and ``file_grants``,
    and the route that builds it lives in ``project_routes.py``, outside this packet's
    write scope. Adding the flags would turn a frozen test red, so the flags are left for
    the owner to accept with a one-line change to that assertion, and what is pinned here
    instead is the promise a feature flag carries: these two families answer rather than
    404.
    """
    body = loaded.get(CAPABILITIES_PATH).json()
    assert body["features"] == {"project": True, "editing": True, "jobs": True,
                                "file_grants": True}
    assert "overlay" not in body["features"] and "startgg" not in body["features"]
    for method, path, body_ in READS:
        assert loaded.get(path).status_code != 404, path


# ----------------------------------------------------------------------- shapes


def test_the_response_models_are_the_frozen_field_sets():
    from tekken_vod_helper.server import schemas

    assert set(schemas.OverlayStatusView.model_fields) == {"running", "url", "port",
                                                           "error"}
    assert set(schemas.OverlayStateView.model_fields) == OVERLAY_FIELDS
    assert set(schemas.OverlayView.model_fields) == {"status", "overlay", "character1",
                                                     "character2", "revision"}
    assert set(schemas.OverlayAppliedView.model_fields) == {"overlay", "character1",
                                                            "character2", "revision"}
    assert set(schemas.OverlayLifecycleView.model_fields) == {"status", "revision"}
    assert set(schemas.OverlayCapturedView.model_fields) == {"match", "source",
                                                             "obs_message", "revision"}
    assert set(schemas.CapturedMatchView.model_fields) == {
        "match_id", "start", "end", "player1", "player2", "character1", "character2",
        "round_name", "notes",
    }
    assert set(schemas.ObsView.model_fields) == {"obs", "revision"}
    assert set(schemas.ObsSettingsView.model_fields) == {"host", "port", "has_password"}
    assert set(schemas.ObsCheckView.model_fields) == {"connected", "recording", "paused",
                                                      "duration_seconds", "timecode",
                                                      "message", "revision"}
    assert set(schemas.ObsUpdateRequest.model_fields) == {"expected_revision", "host",
                                                          "port", "password"}
    assert set(schemas.ObsCheckRequest.model_fields) == {"expected_revision"}
    assert set(schemas.OverlayLifecycleRequest.model_fields) == {"expected_revision"}
    assert set(schemas.OverlayResetRequest.model_fields) == {"expected_revision"}
    assert set(schemas.OverlaySwapRequest.model_fields) == {"expected_revision",
                                                            "character1", "character2"}
    assert set(schemas.OverlayCaptureRequest.model_fields) == {"expected_revision",
                                                               "current_vod_time",
                                                               "character1", "character2"}
    assert set(schemas.OverlayApplyRequest.model_fields) == {
        "expected_revision", "character1", "character2", *OVERLAY_FIELDS
    }


def test_the_apply_request_leaves_the_service_the_ruling_on_every_value():
    """The body accepts what a form holds, because a usable score is packet 16's question."""
    from tekken_vod_helper.server.schemas import OverlayApplyRequest

    defaults = OverlayApplyRequest.model_validate({"expected_revision": 1})
    assert defaults.p1score == 0 and defaults.opacity == 1.0
    assert defaults.font == "Bahnschrift" and defaults.accent_color == "#f3135e"
    textual = OverlayApplyRequest.model_validate(
        {"expected_revision": 1, "p1score": "3", "opacity": "0.5"})
    assert int(textual.p1score) == 3 and float(textual.opacity) == 0.5
    assert OverlayApplyRequest.model_fields["p1score"].default == 0


def test_an_unsafe_method_on_a_read_only_path_is_a_json_405(loaded: Access):
    for method, path in (("DELETE", OVERLAY_PATH), ("PATCH", OBS_CHECK_PATH)):
        response = loaded.call(method, path, json={})
        assert_json_error(response, 405, "method_not_allowed")


def test_paths_deeper_than_the_family_are_still_unowned(loaded: Access):
    for path in ("/api/v1/overlay/state", "/api/v1/overlay/websocket",
                 "/api/v1/integrations/obs", "/api/v1/integrations/obs/password"):
        assert_json_error(loaded.get(path), 404, "not_found")


def test_the_routes_module_needs_no_gui_and_no_network_module():
    """The headless promise of packet 01, held by the module this packet adds."""
    tree = ast.parse(Path(live_routes.__file__).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    for banned in ("tkinter", "customtkinter", "vlc", "PIL", "urllib", "http",
                   "socket", "webbrowser", "subprocess"):
        assert not any(name == banned or name.startswith(banned + ".")
                       for name in sorted(names)), (banned, sorted(names))
    assert "tekken_vod_helper.app" not in names
    assert "overlay_server" not in names and "obs_client" not in names


def test_the_routes_module_holds_no_module_level_mutable_state():
    """No shared scoreboard, no shared listener: every mutable thing hangs off an app."""
    tree = ast.parse(Path(live_routes.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                assert isinstance(target, ast.Name), ast.dump(target)
                if target.id == "logger" or target.id == "__all__":
                    continue
                # A module level name is a constant or the one logger this module owns.
                assert target.id.isupper() or target.id.startswith("_"), target.id
                assert not isinstance(
                    node.value, (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp,
                                 ast.SetComp)
                ), target.id
        assert not isinstance(node, (ast.ClassDef,)), node.name


def test_a_local_publish_runs_on_the_loop_inside_its_revision_check(loaded: Access):
    """A write that touches only this process is made in the loop's own turn.

    Asked of the service rather than of a transport: the assertion records whether a loop
    was running where the work happened. Only a call that does *not* hop a thread can be
    atomic with the ``check`` before it and the ``accept_command`` after it -- and only a
    call that does not hop has a claim to be atomic at all, because an await in the middle
    admits a second request at the revision the first one is about to replace.
    """
    seen: list[bool] = []

    class LoopReportingServer(FakeOverlayServer):
        def write_state(self, state):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                seen.append(False)
            else:
                seen.append(True)
            return super().write_state(state)

    live = loaded.app.state.live
    live._server = LoopReportingServer("static", port=OVERLAY_PORT)
    # Publication only reaches the server while the listener is running -- packet 16's
    # rule, and the reason the start below is part of the test and not decoration.
    loaded.write("POST", START_PATH)
    loaded.write("PUT", OVERLAY_PATH, {"p1name": "Ag"})
    assert seen and all(seen), "a local publish may not hop off the event loop"


def test_a_socket_call_still_runs_off_the_event_loop(loaded: Access):
    """The calls that reach another machine keep their distance from the loop.

    The mirror of the test above: what is atomic with a revision check is a local write,
    and everything that crosses a socket is still parked in a worker thread, because a
    request must not hold up the loop every other request is being answered on.
    """
    seen: list[bool] = []

    class LoopReportingObs(FakeObsClient):
        def get_record_status(self):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                seen.append(False)
            else:
                seen.append(True)
            return super().get_record_status()

    loaded.app.state.live._obs_client_factory = LoopReportingObs
    assert loaded.write("POST", CAPTURE_PATH, {"current_vod_time": 12.0}).status_code == 200
    assert seen and not any(seen), "an OBS round trip may not run on the event loop"


def race(access: Access, items: list, *, one_revision: bool = True) -> list:
    """Release these requests together over the client's one event loop.

    Each item is ``(method, path, kwargs)``. With ``one_revision`` -- the default -- every
    non-``GET`` party is aimed at the revision read once beforehand, so two *different*
    writes can be made to disagree about nothing except which of them arrived stale, which is
    exactly the question a race asks. The capture test uses it to pair a slow capture with a
    fast swap, a publish and an OBS settings write in turn.

    Call inside ``with access.client``, like :func:`release`.
    """
    revision = access.revision() if one_revision else None
    barrier = threading.Barrier(len(items))
    responses: list[Any] = []
    guard = threading.Lock()

    def hit(item: tuple) -> None:
        method, path, kwargs = item
        payload = dict(kwargs.pop("json", None) or {})
        if one_revision and method != "GET":
            payload["expected_revision"] = revision
        barrier.wait(timeout=10)
        response = access.call(method, path, json=payload or None, **kwargs)
        with guard:
            responses.append(response)

    threads = [threading.Thread(target=hit, args=(item,)) for item in items]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "a raced request never answered"
    assert len(responses) == len(items), responses
    return responses


def release(access: Access, method: str, path: str, body: dict | None,
            *, parties: int = 2, **kwargs: Any) -> list:
    """Release ``parties`` copies of one request at one revision and return the responses.

    Call this inside ``with access.client``, which is what makes the race real: outside a
    context manager Starlette's ``TestClient`` gives every request its own event loop (three
    sequential requests are three loops, measured), and a check that is atomic on one loop
    means nothing across two. One entered client is one portal -- what uvicorn and the
    desktop shell both actually give the application.

    Every party is given the *same* ``expected_revision``, read once beforehand: a race
    where each caller reads the revision itself is not a race, it is a queue.
    """
    payload = dict(body or {})
    return race(access, [(method, path, {"json": dict(payload), **kwargs})
                         for _ in range(parties)])


def staggered(access: Access, first: tuple, second: tuple,
              inside: threading.Event) -> tuple:
    """Fire ``first``, wait until it is provably inside the call it holds open, fire ``second``.

    Releasing both at once proves nothing. The fast request can win outright and finish
    before the slow one has even been dispatched, and a pair that merely queued looks exactly
    like a pair that serialized -- which is how a first version of these tests passed against
    the unlocked code it was written to catch. ``inside`` is set by the fake transport from
    the call it is holding open, so the second request demonstrably arrives mid-flight: after
    the slow one passed its revision check and before it can accept.

    Both parties aim at the revision read once beforehand, so the only thing that can refuse
    the second is the first having finished. Item shape is ``race``'s.
    """
    revision = access.revision()
    answers: dict[str, Any] = {}

    def run(key: str, item: tuple) -> None:
        method, path, kwargs = item
        payload = dict(kwargs.pop("json", None) or {})
        if method != "GET":
            payload["expected_revision"] = revision
        answers[key] = access.call(method, path, json=payload or None, **kwargs)

    slow_thread = threading.Thread(target=run, args=("first", first))
    slow_thread.start()
    assert inside.wait(timeout=5), "the slow request never reached the call held open"
    fast_thread = threading.Thread(target=run, args=("second", second))
    fast_thread.start()
    slow_thread.join(timeout=30)
    fast_thread.join(timeout=30)
    assert not slow_thread.is_alive() and not fast_thread.is_alive(), "a request never answered"
    return answers["first"], answers["second"]


def test_two_concurrent_publishes_at_one_revision_admit_exactly_one(
    loaded: Access, monkeypatch
):
    """The loser is refused with the revision answer, having published nothing.

    Publication is slowed by 50ms to hold the window open the way a slow disk would: the
    code this test pins admitted *both* requests while the publish ran in a worker thread,
    answered 200 twice, moved the revision from 1 to 3 and swapped the scoreboard for
    nothing. With the write in the loop's own turn the second request cannot start its
    mutation until the first has finished it.
    """
    original = FakeOverlayServer.write_state

    def slow(self, state):
        time.sleep(0.05)
        return original(self, state)

    monkeypatch.setattr(FakeOverlayServer, "write_state", slow)
    loaded.write("POST", START_PATH)
    published = len(loaded.server.published)
    with loaded.client:
        responses = release(loaded, "PUT", OVERLAY_PATH, {"p1name": "Ag", "p2name": "SPL"})
        assert sorted(r.status_code for r in responses) == [200, 409], [
            r.status_code for r in responses
        ]
        loser = next(r for r in responses if r.status_code == 409)
        assert_json_error(loser, 409, "revision_conflict")
        assert len(loaded.server.published) == published + 1, "one publish, not two"
        assert loaded.revision() == json.loads(
            next(r for r in responses if r.status_code == 200).text
        )["revision"]


def test_two_concurrent_captures_at_one_revision_admit_exactly_one(loaded: Access):
    """The one write that must cross a socket is serialized by the application's lock.

    Two captures of the same playhead are the worst case the lock exists for: the OBS
    query is off the loop, the row is appended to the project, and the duplicate-start
    rule would *also* refuse the second one, for a reason that has nothing to do with the
    revision. Asserting the loser's code is what tells the two refusals apart.
    """

    def slow_obs(settings):
        time.sleep(0.05)
        return FakeObsStatus(active=True, duration=100.0, timecode="0:01:40")

    arm_obs(slow_obs)
    matches = len(loaded.state.matches)
    with loaded.client:
        responses = release(loaded, "POST", CAPTURE_PATH, {"current_vod_time": 400.0})
        assert sorted(r.status_code for r in responses) == [200, 409], [
            r.status_code for r in responses
        ]
        loser = next(r for r in responses if r.status_code == 409)
        assert_json_error(loser, 409, "revision_conflict")
        assert len(loaded.state.matches) == matches + 1, "one row appended, not two"


#: A capture held off the loop by a slow OBS answer, raced against each *other* write of
#: this family at the same revision. Each entry says how to spot that its own write took
#: effect, so the assertion can be "exactly one of the two happened" without knowing which
#: one won the lock -- the barrier makes the winner arbitrary on purpose.
CAPTURE_RIVALS = [
    pytest.param("POST", SWAP_PATH, {},
                 lambda b, a: (a["p1"], a["p2"]) == (b["p2"], b["p1"]),
                 id="swap"),
    pytest.param("PUT", OVERLAY_PATH, {"p1name": "Noukk"},
                 lambda b, a: a["p1"] == "Noukk",
                 id="publish"),
    pytest.param("PUT", OBS_PATH, {"host": "obs.local"},
                 lambda b, a: a["host"] == "obs.local",
                 id="obs-settings"),
]


def board(access: Access) -> dict:
    """The four fields these two writes can move, read as one snapshot."""
    state = access.state
    return {"p1": state.overlay.p1name, "p2": state.overlay.p2name,
            "host": state.obs.host, "matches": len(state.matches)}


@pytest.mark.parametrize("method, path, body, took_effect", CAPTURE_RIVALS)
def test_a_capture_and_another_write_at_one_revision_admit_exactly_one(
    loaded: Access, method: str, path: str, body: dict, took_effect: Callable
):
    """A second writer arriving mid-capture is refused and changes nothing.

    This is the case the round-2 fix missed: ``_local`` made the fast writes atomic with
    their own check, but the capture sat off the loop in a worker thread reading and
    appending to the very same ``ProjectState``, so a swap that arrived while it was there
    passed its check at the capture's revision, answered 200, and moved the revision twice.
    The second request is therefore released only after the fake OBS answers that it has
    been asked -- the one moment the capture is provably between its check and its
    accept -- which makes the winner the capture rather than a coin toss.
    """
    inside = threading.Event()

    def slow_obs(settings):
        inside.set()
        time.sleep(0.2)
        return FakeObsStatus(active=True, duration=100.0, timecode="0:01:40")

    arm_obs(slow_obs)
    before = board(loaded)
    with loaded.client:
        capture, rival = staggered(
            loaded,
            ("POST", CAPTURE_PATH, {"json": {"current_vod_time": 400.0}}),
            (method, path, {"json": dict(body)}),
            inside,
        )
        assert capture.status_code == 200, capture.text
        assert_json_error(rival, 409, "revision_conflict")
        after = board(loaded)
        assert after["matches"] == before["matches"] + 1, "the capture appended its one row"
        assert not took_effect(before, after), (
            f"the refused {method} {path} still wrote: before={before} after={after}"
        )
