"""Shared harness for the legacy-parity E2E suite.

Everything here drives the real application: ``create_app`` served by a real uvicorn on
loopback, the real built frontend, the real overlay listener binding its real port, and
the real job lane. External providers are injected only at the documented Python service
seams (start.gg fetchers, the OBS client, the YouTube read/write clients), and everything
from browser DOM to disk is the production code path.

The HTTP half is stdlib ``http.client`` so the suite has no dependency the check script's
environment would not have; the browser half lives in :mod:`_cdp`.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import uvicorn  # noqa: E402

from tekken_vod_helper.obs_client import ObsRecordStatus  # noqa: E402
from tekken_vod_helper.overlay_server import OverlayServer  # noqa: E402
from tekken_vod_helper.server.app import ServerSettings, create_app  # noqa: E402
from tekken_vod_helper.server.upload_routes import (  # noqa: E402
    YouTubeReadClient,
    YouTubeWriteClient,
)
from tekken_vod_helper.services.credentials import MemoryCredentialProvider  # noqa: E402
from tekken_vod_helper.startgg_client import BracketSet, TournamentSummary  # noqa: E402
from tekken_vod_helper.windows_credentials import TARGET_STARTGG_TOKEN  # noqa: E402

from _cdp import CdpError, Chrome, Page  # noqa: E402

#: The one-use bootstrap credential every test application is built with.
BOOTSTRAP_TOKEN = "legacy-parity-e2e-one-use-bootstrap-token"

#: The overlay listener's fixed port, as every OBS scene on the machine knows it.
OVERLAY_PORT = 1337

#: The session cookie name the server sets and the browser carries.
COOKIE_NAME = "tvh_session"

#: Terminal job states the lane answers with.
TERMINAL_JOB_STATES = ("succeeded", "failed", "cancelled", "interrupted")


# --------------------------------------------------------------------- discovery


def find_frontend_dist() -> Path:
    """The built frontend the server must serve: ``TVH_FRONTEND_DIST`` or the checkout's."""
    override = os.environ.get("TVH_FRONTEND_DIST", "").strip()
    if override:
        dist = Path(override)
    else:
        from tekken_vod_helper import resources

        found = resources.web_dir()
        dist = found if found is not None else Path("/nonexistent")
    if not (dist / "index.html").is_file():
        raise RuntimeError(
            f"the frontend build is missing at {dist}; build it offline with "
            "`python3 frontend/.offline-npm/run.py ci && python3 frontend/.offline-npm/run.py build`"
        )
    return dist


def wait_until(predicate: Callable[[], Any], *, timeout: float = 20.0, poll: float = 0.1,
               message: str = "condition") -> Any:
    """Poll ``predicate`` until it answers truthy, or fail with the message named."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(poll)
    raise TimeoutError(f"timed out after {timeout:g}s waiting for {message}")


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # SO_REUSEADDR so connections still in TIME_WAIT from the server that just closed
        # do not read as "the port is still held": the listener itself is what matters.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def wait_port_free(port: int, timeout: float = 15.0) -> None:
    wait_until(lambda: port_is_free(port), timeout=timeout, message=f"port {port} to be released")


def wait_port_open(port: int, timeout: float = 15.0) -> None:
    def probe() -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.5)
            try:
                connection.connect(("127.0.0.1", port))
                return True
            except OSError:
                return False

    wait_until(probe, timeout=timeout, message=f"port {port} to accept connections")


# ------------------------------------------------------------------ fake provider seams


class FakeObsClient:
    """The OBS seam: one recording clock and the count of times it was asked."""

    def __init__(self, status: Optional[ObsRecordStatus] = None):
        self.status = status or ObsRecordStatus(
            active=False, paused=False, duration_seconds=0.0, timecode="0:00:00"
        )
        self.calls = 0

    def get_record_status(self) -> ObsRecordStatus:
        self.calls += 1
        return self.status


class RecordingYouTubeReadClient(YouTubeReadClient):
    """The YouTube read seam: fixed channel data, and every call recorded."""

    def __init__(self, videos: Optional[list] = None, playlists: Optional[list] = None):
        self.videos = list(videos or [])
        self.playlists = list(playlists or [])
        self.calls: list[str] = []

    def list_videos(self, max_results: int = 50) -> list:
        self.calls.append("list_videos")
        return list(self.videos)

    def list_playlists(self) -> list:
        self.calls.append("list_playlists")
        return list(self.playlists)


class RecordingYouTubeWriteClient(YouTubeWriteClient):
    """The YouTube write seam: records every write so a test can prove none happened."""

    def __init__(self):
        self.calls: list[str] = []

    def update_metadata(self, *, video_id: str, title: str, description: str,
                        tags: list, privacy_status: str) -> dict:
        self.calls.append("update_metadata")
        return {}

    def set_thumbnail(self, *, video_id: str, path: str) -> dict:
        self.calls.append("set_thumbnail")
        return {}

    def add_to_playlist(self, *, video_id: str, playlist_id: str) -> dict:
        self.calls.append("add_to_playlist")
        return {}


class StartggProvider:
    """The start.gg seam: the two fetchers, recording the token each was handed."""

    def __init__(self, tournaments: Optional[list] = None, sets: Optional[list] = None):
        self.tournaments = list(tournaments if tournaments is not None else [])
        self.sets = list(sets if sets is not None else [])
        self.tournament_tokens: list[str] = []
        self.set_calls: list[tuple[str, str]] = []

    def fetch_tournaments(self, token: str) -> list:
        self.tournament_tokens.append(token)
        return list(self.tournaments)

    def fetch_sets(self, token: str, slug: str) -> list:
        self.set_calls.append((token, slug))
        return list(self.sets)


def sample_tournament() -> TournamentSummary:
    return TournamentSummary(name="Basement Brawl", slug="basement-brawl-9", start_at=1700000000)


def sample_sets() -> list:
    return [
        BracketSet(id="11", event_name="TEKKEN 8", round_name="Winners Round 1",
                   player1="Ag", player2="SPL", state=3, round=1, identifier="A"),
        BracketSet(id="12", event_name="TEKKEN 8", round_name="Grand Final",
                   player1="Crispy", player2="DeJov3", state=2, round=4, identifier="GG"),
    ]


# ------------------------------------------------------------------------- HTTP session


class Http:
    """One same-origin API session over stdlib ``http.client``.

    Mutations carry the session's CSRF token and an ``Origin`` that matches the Host,
    exactly as the frozen access rules require; reads carry the session cookie only.
    """

    def __init__(self, base_url: str):
        parsed = urlparse(base_url)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or 80
        self._base = base_url
        self.cookie: Optional[str] = None
        self.csrf_token: Optional[str] = None

    def _request(self, method: str, path: str, body: Optional[dict] = None,
                 extra_headers: Optional[dict] = None) -> tuple[int, dict, Any]:
        connection = http.client.HTTPConnection(self._host, self._port, timeout=30)
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.cookie:
            headers["Cookie"] = f"{COOKIE_NAME}={self.cookie}"
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
            if self.csrf_token:
                headers["X-TVH-CSRF"] = self.csrf_token
            headers["Origin"] = self._base
        if extra_headers:
            headers.update(extra_headers)
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            data = response.read()
            status = response.status
            response_headers = {name.lower(): value for name, value in response.getheaders()}
        finally:
            connection.close()
        parsed_body: Any = None
        if data:
            try:
                parsed_body = json.loads(data.decode("utf-8"))
            except ValueError:
                parsed_body = data.decode("utf-8", "replace")
        return status, response_headers, parsed_body

    def bootstrap(self, token: str = BOOTSTRAP_TOKEN) -> None:
        """Spend the one-use credential and keep the session it mints."""
        status, headers, _ = self._request(
            "GET", "/api/v1/session/bootstrap?" + urlencode({"token": token})
        )
        if status != 303:
            raise RuntimeError(f"the bootstrap credential answered {status}, expected 303")
        set_cookie = headers.get("set-cookie", "")
        if "=" not in set_cookie:
            raise RuntimeError(f"the bootstrap answer carried no session cookie: {set_cookie!r}")
        self.cookie = set_cookie.split("=", 1)[1].split(";", 1)[0].strip()
        self.fetch_csrf()

    def fetch_csrf(self) -> None:
        status, _, body = self._request("GET", "/api/v1/session")
        if status != 200 or not isinstance(body, dict) or "csrf_token" not in body:
            raise RuntimeError(f"GET /api/v1/session answered {status}: {body!r}")
        self.csrf_token = body["csrf_token"]

    def adopt_cookie(self, cookie: str) -> None:
        """Join the session a browser tab already bootstrapped."""
        self.cookie = cookie
        self.fetch_csrf()

    def get(self, path: str) -> tuple[int, dict, Any]:
        return self._request("GET", path)

    def post(self, path: str, body: Optional[dict] = None) -> tuple[int, dict, Any]:
        return self._request("POST", path, body)

    def put(self, path: str, body: Optional[dict] = None) -> tuple[int, dict, Any]:
        return self._request("PUT", path, body)


# ---------------------------------------------------------------------- server harness


class ServerHandle:
    """One real uvicorn serving one real application on loopback."""

    def __init__(self, app: Any, port: int, server: uvicorn.Server,
                 thread: threading.Thread, sock: socket.socket):
        self.app = app
        self.port = port
        self.server = server
        self.thread = thread
        self.sock = sock

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def start_app_server(app: Any, timeout: float = 30.0) -> ServerHandle:
    """Run ``app`` under uvicorn on an ephemeral loopback port and wait for health."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, log_level="warning", access_log=False, lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, name="tvh-legacy-parity-uvicorn", daemon=True
    )
    thread.start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            connection.request("GET", "/api/v1/health")
            response = connection.getresponse()
            response.read()
            healthy = response.status == 200
            connection.close()
            if healthy:
                return ServerHandle(app, port, server, thread, sock)
        except OSError:
            pass
        time.sleep(0.1)
    raise RuntimeError("the uvicorn server never became healthy")


def stop_server(handle: ServerHandle) -> None:
    """Ask uvicorn to stop, wait for the lifespan cleanups, and release the socket."""
    handle.server.should_exit = True
    handle.thread.join(timeout=30)
    if handle.thread.is_alive():
        raise RuntimeError("the uvicorn server did not stop within 30s")
    try:
        handle.sock.close()
    except OSError:
        pass


# ------------------------------------------------------------------------- test world


class Env:
    """One test's world: real paths, a real server, an HTTP session and the fake seams.

    The overlay listener is the real :class:`OverlayServer` on the real port 1337; only
    where it publishes and where it keeps its history is moved under the test's own
    directory, which is what the ``runtime_dir``/``history_dir`` seams exist for.
    """

    def __init__(self, root: Path, *, provider: Optional[StartggProvider] = None,
                 obs_status: Optional[ObsRecordStatus] = None,
                 credentials: Optional[dict] = None,
                 videos: Optional[list] = None, playlists: Optional[list] = None):
        self.root = Path(root)
        self.data_dir = self.root / "data"
        self.vault = self.root / "vault"
        self.overlay_runtime = self.root / "overlay-runtime"
        self.overlay_history = self.root / "overlay-history"
        for path in (self.data_dir, self.vault):
            path.mkdir(parents=True, exist_ok=True)
        self.provider = provider if provider is not None else StartggProvider()
        self.read_client = RecordingYouTubeReadClient(videos, playlists)
        self.write_client = RecordingYouTubeWriteClient()
        self.obs_client = FakeObsClient(obs_status)
        self.credentials = MemoryCredentialProvider(credentials or {})
        self.handle = None
        self.http: Optional[Http] = None

    # ------------------------------------------------------------------ the world

    @property
    def base_url(self) -> str:
        return self.handle.base_url

    @property
    def state_json(self) -> Path:
        return self.overlay_runtime / "state.json"

    @property
    def recovery_path(self) -> Path:
        return self.data_dir / "recovery.tvh.json"

    def _overlay_factory(self, static_dir: Any, *, port: int, history_dir: Any = None,
                         runtime_dir: Any = None) -> OverlayServer:
        return OverlayServer(
            static_dir,
            port=port,
            history_dir=self.overlay_history,
            runtime_dir=self.overlay_runtime,
        )

    def start(self) -> "Env":
        settings = ServerSettings(
            data_dir=self.data_dir,
            static_dir=find_frontend_dist(),
            allowed_roots=(self.vault,),
            bootstrap_token=BOOTSTRAP_TOKEN,
            credential_provider=self.credentials,
            overlay_server_factory=self._overlay_factory,
            obs_client_factory=lambda obs_settings: self.obs_client,
            startgg_tournaments_fetcher=self.provider.fetch_tournaments,
            startgg_sets_fetcher=self.provider.fetch_sets,
            youtube_client_factory=lambda store: self.read_client,
            youtube_uploader_factory=lambda store: self.write_client,
        )
        app = create_app(settings)
        self.handle = start_app_server(app)
        self.http = Http(self.base_url)
        return self

    def stop(self) -> None:
        if self.handle is not None:
            stop_server(self.handle)
            wait_port_free(self.handle.port, timeout=15)
            self.handle = None
            self.http = None

    # ------------------------------------------------------------------- shortcuts

    def overlay_state(self) -> dict:
        """The published snapshot as the OBS browser source reads it."""
        return json.loads(self.state_json.read_text(encoding="utf-8"))

    def served_overlay_state(self) -> dict:
        """The same snapshot over the listener's real HTTP."""
        connection = http.client.HTTPConnection("127.0.0.1", OVERLAY_PORT, timeout=5)
        try:
            connection.request("GET", "/state.json")
            response = connection.getresponse()
            body = response.read()
            if response.status != 200:
                raise RuntimeError(f"the overlay listener answered {response.status} for /state.json")
            return json.loads(body.decode("utf-8"))
        finally:
            connection.close()

    def project_envelope(self) -> dict:
        status, _, body = self.http.get("/api/v1/project")
        if status != 200:
            raise RuntimeError(f"GET /api/v1/project answered {status}: {body!r}")
        return body

    def open_tab(self, chrome: Chrome, path: str = "/") -> Page:
        """Open a tab that carries the real session and lands on ``path``.

        The first window of a test spends the one-use credential exactly as an operator's
        browser does; the Python session then adopts the very same cookie, so both halves
        of a test are one authenticated conversation with the server. Every later window
        rides the session cookie the first one minted -- which is what the shell's own
        secondary windows (the Bracket Picker among them) do, and why the one-use
        credential is spent exactly once per application instance.
        """
        if self.http is None:
            raise RuntimeError("the server is not started")
        page = chrome.open_tab("about:blank")
        if self.http.cookie is None:
            page.navigate(
                self.base_url + "/api/v1/session/bootstrap?" + urlencode({"token": BOOTSTRAP_TOKEN})
            )
            if not page.wait_for("document.querySelector('#tvh-main') !== null", timeout=20):
                raise RuntimeError("the app shell never rendered after the bootstrap redirect")
            cookie = page.cookie_value(COOKIE_NAME, self.base_url + "/")
            if not cookie:
                raise RuntimeError(f"the browser holds no {COOKIE_NAME} cookie after bootstrapping")
            self.http.adopt_cookie(cookie)
        if path != "/":
            page.navigate(self.base_url + path)
        return page


# ----------------------------------------------------------------------- fixtures


def make_test_video(path: Path, seconds: float = 2.0) -> Path:
    """A real, tiny recording for the real FFmpeg thumbnail step of a metadata export."""
    path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=320x240:rate=10",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        str(path),
    ]
    completed = subprocess.run(command, capture_output=True, timeout=120)
    if completed.returncode != 0 or not path.is_file():
        raise RuntimeError(
            "could not generate the test recording: "
            + completed.stderr.decode("utf-8", "replace")[-400:]
        )
    return path


def write_project_fixture(vault: Path, *, video_path: Path, output_dir: Path,
                          name: str = "project.tvh.json",
                          matches: Optional[list] = None) -> Path:
    """A legacy-shaped project file: the fixture the Editor opens in the parity tests."""
    if matches is None:
        matches = [
            {"start": 0.0, "end": 0.8, "player1": "Ag", "player2": "SPL",
             "character1": "Claudio", "character2": "Jin", "round_name": "Winners R1"},
            {"start": 1.0, "end": 1.8, "player1": "Jun", "player2": "Kazuya",
             "character1": "Lee", "character2": "Lars", "round_name": "Winners R2"},
        ]
    players = sorted({player for row in matches for player in (row["player1"], row["player2"])})
    characters = sorted(
        {character for row in matches for character in (row["character1"], row["character2"])}
    )
    payload = {
        "video_path": str(video_path),
        "event_name": "Basement Brawl",
        "description_boilerplate": "",
        "output_dir": str(output_dir),
        "portrait_dir": "",
        "thumbnail_background_path": "",
        "ffmpeg_path": "ffmpeg",
        "ffprobe_path": "ffprobe",
        "reencode": False,
        "duration": 2.0,
        "players": players,
        "characters": characters,
        "player_characters": {},
        "matches": matches,
        "overlay": {},
        "obs": {"host": "127.0.0.1", "port": 4455, "password": ""},
        "startgg": {"tournament_slug": ""},
    }
    path = vault / name
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def grant_root_id(http: Http, vault: Path) -> str:
    """The id of the vault root, as the file-roots route names it."""
    status, _, body = http.get("/api/v1/files/roots")
    if status != 200 or not isinstance(body, list) or not body:
        raise RuntimeError(f"GET /api/v1/files/roots answered {status}: {body!r}")
    return body[0]["root_id"]


def wait_for_export_job(http: Http, timeout: float = 120.0) -> dict:
    """Poll the job lane until the export job is terminal; fail loudly if it failed."""

    def find_job() -> Optional[dict]:
        status, _, body = http.get("/api/v1/jobs")
        if status != 200 or not isinstance(body, dict):
            return None
        for job in body.get("jobs", []):
            if job.get("kind") == "export":
                return job
        return None

    def reached() -> Optional[dict]:
        found = find_job()
        if found is not None and found["state"] in TERMINAL_JOB_STATES:
            return found
        return None

    job = wait_until(reached, timeout=timeout, poll=0.25, message="the export job to finish")
    if job["state"] != "succeeded":
        raise RuntimeError(f"the export job ended {job['state']}: {job.get('error')}")
    return job


def export_metadata_via_http(env: Env, project_path: Path) -> dict:
    """Load, save and run one metadata-only export over plain HTTP.

    This is the prerequisite half of the Upload Manager test: the same real service path
    the Export panel drives, minus the clicks, so the browser test can spend its time on
    the review workflow itself. The manifest it writes is real and on disk.
    """
    http = env.http
    if http is None:
        raise RuntimeError("the server is not started")
    root_id = grant_root_id(http, env.vault)
    status, _, body = http.post("/api/v1/files/grants", {"root_id": root_id, "path": project_path.name})
    if status != 201:
        raise RuntimeError(f"granting the project file answered {status}: {body!r}")
    grant_id = body["grant_id"]
    status, _, body = http.post("/api/v1/project/load", {"grant_id": grant_id})
    if status != 200:
        raise RuntimeError(f"loading the project answered {status}: {body!r}")
    revision = body["revision"]
    status, _, body = http.post("/api/v1/project/save", {"expected_revision": revision})
    if status != 200:
        raise RuntimeError(f"saving the project answered {status}: {body!r}")
    revision = body["revision"]
    status, _, body = http.post("/api/v1/export", {"expected_revision": revision, "metadata_only": True})
    if status not in (200, 202):
        raise RuntimeError(f"queueing the export answered {status}: {body!r}")
    return wait_for_export_job(http)