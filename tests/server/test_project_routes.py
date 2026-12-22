"""Packet 09 — the project API: the envelope, commands, revision conflict, redaction.

The application under test is a real ``create_app`` driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8733``, with one approved file root holding the
project files a test writes. What this contract pins:

* Every route this packet adds runs packet 03's checks in packet 03's order (host,
  origin, session, CSRF) *before* a byte of the body is read or a revision is looked
  up, so a stranger cannot use a 404 or a 409 to probe the workspace, and a refused
  mutation provably changed nothing.
* ``GET /api/v1/capabilities`` is ``{mode, features, has_roots}`` and
  ``GET /api/v1/project`` is the active envelope: ``{project_id, revision,
  has_source_path, missing_media, recovery, state, matches}``. Reads never mutate.
* The envelope never names a host filesystem path and never carries the OBS password:
  ``obs`` is ``{host, port, has_password}``, the project file's own location is only
  ``has_source_path``, and media paths are only ``missing_media`` field names plus the
  presence flags in ``state.paths``.
* Editing goes through ``POST /api/v1/project/commands`` addressed by the runtime
  ``match_id`` packet 08 mints; each accepted command raises ``revision`` by exactly
  one, and an unknown command, a refused edit or a stale ``expected_revision`` leaves
  the state, the revision and the match numbering alone.
* Saving goes to a grant or to the path the project came from (422
  ``save_path_required`` when there is neither), writes the bytes the desktop app
  writes, and preserves the in-memory OBS password in that file.
* Recovery mirrors ``ProjectRepository``: ``write``, ``dismiss``, ``delete`` and
  ``accept``, where ``accept`` replaces the workspace with a fresh session and no
  source path, and reading the copy never deletes it.

The in-process reads through ``app.state.project_workspace`` exist because the API
deliberately hides paths and secrets: a test that only looked at responses could not
tell a redacted field from a lost one, and "state untouched" has to mean the whole
``ProjectState``, including the fields a browser is never shown.
"""

import ast
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

from fastapi import FastAPI
from starlette.testclient import TestClient

from tekken_vod_helper.models import ProjectState
from tekken_vod_helper.server import project_routes as project_routes_module
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.server.project_routes import ProjectWorkspace
from tekken_vod_helper.services.editing import EditingSession
from tekken_vod_helper.services.projects import ProjectRepository

REPO_ROOT = Path(__file__).resolve().parents[2]

HOST = "127.0.0.1:8733"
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
SAVE_PATH = PROJECT_PATH + "/save"
RECOVERY_PATH = PROJECT_PATH + "/recovery"
COMMANDS_PATH = PROJECT_PATH + "/commands"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-09-bootstrap-6Yh3Wq8Zt1rK5mN0"

BAD_HOST = "example.com:8733"
BAD_ORIGIN = "http://evil.example"

#: Markers planted in the fixture project so an absence check is unambiguous. A grant
#: answer does name the basename of a file (packet 03's contract), so the media names
#: below are markers in their own right and are asserted absent from every project
#: answer, while the project file keeps an ordinary name.
OBS_PASSWORD = "SECRET-OBS-PASSWORD-do-not-return"
OBS_HOST = "192.168.0.9"
OBS_PORT = 4455
VIDEO_MARKER = "SECRET-VIDEO-PATH"
EVIDENCE_MARKER = "SECRET-BOUNDARY-EVIDENCE"
PROJECT_NAME = "project.tvh.json"
RECOVERY_NAME = "recovery.tvh.json"
DISMISSED_NAME = RECOVERY_NAME + ".deleted"
OTHER_PROJECT_NAME = "saved-by-api.tvh.json"
DURATION = 600.0

#: The GUI dependencies a headless route module must never need (the same list as
#: tests/server/test_boot.py, repeated so this contract stays independent).
BLOCKED = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

_BLOCKER_SOURCE = """
import sys


class _GuiDependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/server/test_project_routes.py: " + name)
        return None


sys.meta_path.insert(0, _GuiDependencyBlocker(%r))
""" % (list(BLOCKED),)

OMIT = object()

ENVELOPE_FIELDS = {
    "project_id",
    "revision",
    "has_source_path",
    "missing_media",
    "recovery",
    "state",
    "matches",
}

STATE_FIELDS = {
    "event_name",
    "description_boilerplate",
    "reencode",
    "duration",
    "players",
    "characters",
    "player_characters",
    "paths",
    "overlay",
    "obs",
    "startgg",
}

PATH_FIELDS = {
    "video_path",
    "portrait_dir",
    "thumbnail_background_path",
    "output_dir",
    "ffmpeg_path",
    "ffprobe_path",
}

MATCH_FIELDS = {
    "match_id",
    "start",
    "end",
    "player1",
    "player2",
    "character1",
    "character2",
    "round_name",
    "notes",
    "has_recovery",
    "has_review",
}

#: One accepted call per command this packet supports, against the default three-match
#: fixture, in the order the tests apply them.
VALID_COMMANDS = {
    "mark_start": {"start": 500.0},
    "set_start": {"match_id": "m_0002", "start": 210.0},
    "set_end": {"match_id": "m_0001", "end": 130.0},
    "update_details": {"match_id": "m_0001", "player1": "DeJov3", "notes": "bone spur"},
    "swap_players": {"match_id": "m_0001"},
    "delete_match": {"match_id": "m_0003"},
    "import_matches_json": {"text": '[{"start": 12.0}, {"start": 45.0, "end": 60.0}]'},
    "update_project_meta": {"event_name": "Basement Brawl #10", "duration": 720.5},
}

#: A refused edit for every command that can be refused by the service rather than by
#: this packet: (fields, code, status).
REFUSED_COMMANDS = {
    "mark_start": ({"start": 120.5}, "match_duplicate_start", 409),
    "set_start": ({"match_id": "m_0001", "start": "nope"}, "invalid_timestamp", 422),
    "set_end": ({"match_id": "m_0001", "end": 10.0}, "invalid_timestamp", 422),
    "swap_players": ({"match_id": "m_9999"}, "match_not_found", 404),
    "delete_match": ({"match_id": "m_9999"}, "match_not_found", 404),
    "update_details": ({"match_id": "m_9999", "player1": "X"}, "match_not_found", 404),
    "import_matches_json": ({"text": "{"}, "invalid_match_json", 422),
    # The one command that carries two fields is refused with the *other* field valid, so
    # a handler that wrote as it went is caught here rather than flattered by a test that
    # offers only the field that fails.
    "update_project_meta": (
        {"event_name": "CHANGED BY REFUSED COMMAND", "duration": -1.0},
        "invalid_timestamp",
        422,
    ),
}


# --------------------------------------------------------------------- fixtures


def make_project_payload(
    *,
    video_path: str = "",
    output_dir: str = "",
    portrait_dir: str = "",
    thumbnail_background_path: str = "",
    password: str = OBS_PASSWORD,
    duration: float = DURATION,
    matches=None,
) -> dict:
    """A legacy project document, as the desktop app writes one."""
    return {
        "video_path": video_path,
        "event_name": "Basement Brawl #9",
        "description_boilerplate": "kwtekken.ca",
        "output_dir": output_dir,
        "portrait_dir": portrait_dir,
        "thumbnail_background_path": thumbnail_background_path,
        "ffmpeg_path": "ffmpeg",
        "ffprobe_path": "ffprobe",
        "reencode": False,
        "duration": duration,
        "players": ["Ag", "CrispyBacon"],
        "characters": ["Claudio", "Alisa"],
        "player_characters": {"ag": "Claudio"},
        "matches": (
            [
                {"start": 10.0, "end": 120.5, "player1": "Ag", "player2": "CrispyBacon",
                 "character1": "Claudio", "character2": "Alisa", "round_name": "Winners R1"},
                {"start": 120.5, "end": 240.0, "player1": "CrispyBacon", "player2": "Ag",
                 "character1": "Alisa", "character2": "Claudio", "round_name": "Winners F"},
                {"start": 240.0, "player1": "Ag", "player2": "SPL", "round_name": "Grand Final"},
            ]
            if matches is None
            else matches
        ),
        "overlay": {"p1name": "Ag", "p2name": "CrispyBacon", "p1score": 2, "p2score": 1},
        "obs": {"host": OBS_HOST, "port": OBS_PORT, "password": password},
        "startgg": {"tournament_slug": "basement-brawl-9"},
    }


def write_project(directory: Path, name: str = PROJECT_NAME, **kwargs) -> Path:
    """The project file as this application's own writer would put it on disk.

    Round-tripped through ``ProjectState`` on purpose: the response view and the
    repository's "does the saved file already match this state?" question both compare
    against what ``to_dict`` writes, and a hand-typed document with a partial ``overlay``
    block would not be that.
    """
    payload = json.loads(json.dumps(make_project_payload(**kwargs)))
    state = ProjectState.from_dict(payload)
    target = directory / name
    target.write_text(json.dumps(state.to_dict(), indent=2), encoding="utf-8")
    return target


def media_paths(vault: Path) -> dict:
    """Real files and directories under the one approved root, so nothing is missing."""
    (vault / "media").mkdir(parents=True, exist_ok=True)
    (vault / "media" / f"{VIDEO_MARKER}.mkv").write_bytes(b"recording-bytes")
    (vault / "media" / "portraits").mkdir(exist_ok=True)
    (vault / "media" / "background.jpg").write_bytes(b"background-bytes")
    (vault / "exports").mkdir(exist_ok=True)
    return {
        "video_path": str(vault / "media" / f"{VIDEO_MARKER}.mkv"),
        "output_dir": str(vault / "exports"),
        "portrait_dir": str(vault / "media" / "portraits"),
        "thumbnail_background_path": str(vault / "media" / "background.jpg"),
    }


def missing_media_paths(vault: Path) -> dict:
    """Every media field set to something that is not there."""
    return {
        "video_path": str(vault / "media" / "gone.mkv"),
        "portrait_dir": str(vault / "media" / "no-portraits"),
        "thumbnail_background_path": str(vault / "media" / "gone.jpg"),
    }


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
def project(vault: Path) -> Path:
    """A saved project whose every media path exists on this host."""
    return write_project(vault, **media_paths(vault))


def build_app(data_dir: Path, *roots: Path) -> FastAPI:
    return create_app(
        ServerSettings(
            data_dir=data_dir, allowed_roots=tuple(roots), bootstrap_token=BOOTSTRAP_TOKEN
        )
    )


@pytest.fixture
def app(data_dir: Path, vault: Path) -> FastAPI:
    return build_app(data_dir, vault)


# ------------------------------------------------------------------- test harness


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
    """One request carrying exactly the credentials the test asked for."""
    sent = dict(headers or {})
    if host is not None:
        sent["host"] = host
    if origin is not OMIT and origin is not None:
        sent["Origin"] = str(origin)
    if csrf is not OMIT and csrf is not None:
        sent[CSRF_HEADER] = str(csrf)
    return client.request(method, path, headers=sent or None, **kwargs)


def make_client(app: FastAPI, *, base_url: str = BASE_URL) -> TestClient:
    return TestClient(app, base_url=base_url, follow_redirects=False)


class Access:
    """A bootstrapped client plus the credentials of one application's session."""

    def __init__(self, app: FastAPI, client: TestClient, csrf: str, data_dir: Path,
                 vault: Path) -> None:
        self.app = app
        self.client = client
        self.csrf = csrf
        self.data_dir = data_dir
        self.vault = vault

    def call(self, method, path, **kwargs):
        kwargs.setdefault("origin", ORIGIN)
        kwargs.setdefault("csrf", self.csrf)
        return request_as(self.client, method, path, **kwargs)

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    @property
    def workspace(self) -> ProjectWorkspace:
        return self.app.state.project_workspace

    def root_id(self) -> str:
        response = self.get(ROOTS_PATH)
        assert response.status_code == 200, response.text
        return response.json()[0]["root_id"]

    def grant(self, relative_path: str) -> str:
        response = self.post(
            GRANTS_PATH, json={"root_id": self.root_id(), "path": relative_path}
        )
        assert response.status_code == 201, response.text
        return response.json()["grant_id"]

    def grant_of(self, target: Path) -> str:
        return self.grant(Path(os.path.relpath(target, self.vault)).as_posix())

    def load(self, target: Path) -> dict:
        response = self.post(LOAD_PATH, json={"grant_id": self.grant_of(target)})
        assert response.status_code == 200, response.text
        return response.json()

    def envelope(self) -> dict:
        response = self.get(PROJECT_PATH)
        assert response.status_code == 200, response.text
        return response.json()

    def revision(self) -> int:
        return self.envelope()["revision"]

    def commands(self, revision: int, command: str = None, **fields):
        body = {"expected_revision": revision, **fields}
        if command is not None:
            body["command"] = command
        return self.post(COMMANDS_PATH, json=body)

    def command(self, revision: int, command: str, **fields) -> dict:
        response = self.commands(revision, command, **fields)
        assert response.status_code == 200, response.text
        return response.json()

    def recovery(self, action: str, **fields):
        return self.post(RECOVERY_PATH, json={"action": action, **fields})

    def recover(self, action: str, **fields) -> dict:
        response = self.recovery(action, **fields)
        assert response.status_code == 200, response.text
        return response.json()

    def save(self, revision: int, **fields):
        return self.post(SAVE_PATH, json={"expected_revision": revision, **fields})

    def saved(self, revision: int, **fields) -> dict:
        response = self.save(revision, **fields)
        assert response.status_code == 200, response.text
        return response.json()

    def apply_every_command(self) -> None:
        """Walk all eight commands once, so a redaction check covers every answer."""
        for command, fields in VALID_COMMANDS.items():
            envelope = self.command(self.revision(), command, **fields)
            assert envelope["recovery"] is not None


def open_session(app: FastAPI, data_dir: Path, vault: Path) -> Access:
    client = make_client(app)
    response = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert response.status_code == 303, response.text
    assert client.cookies.get(SESSION_COOKIE)
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(app, client, session.json()["csrf_token"], data_dir, vault)


@pytest.fixture
def access(app: FastAPI, data_dir: Path, vault: Path) -> Access:
    return open_session(app, data_dir, vault)


# ------------------------------------------------------------------------- checks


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
    assert "Traceback" not in response.text, response.text
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert isinstance(body["details"], dict), body
    assert body["retryable"] is False, body
    return body


def assert_nothing_leaked(*responses, secrets_: tuple = (), paths: tuple = ()) -> None:
    """No host path, no media name, no OBS password, no session secret."""
    for response in responses:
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


def truth(app: FastAPI) -> dict:
    """The whole in-memory project, including what the API must never name."""
    return json.loads(json.dumps(app.state.project_workspace.session.state.to_dict()))


def capture(access: Access) -> dict:
    """Everything a refusal must provably leave alone."""
    return {
        "state": truth(access.app),
        "revision": access.workspace.revision,
        "project_id": access.workspace.project_id,
        "match_ids": [item["match_id"] for item in access.envelope()["matches"]],
    }


def assert_untouched(access: Access, before: dict) -> None:
    envelope = access.envelope()
    assert truth(access.app) == before["state"]
    assert envelope["revision"] == before["revision"]
    assert envelope["project_id"] == before["project_id"]
    assert [item["match_id"] for item in envelope["matches"]] == before["match_ids"]


def starts_of(envelope: dict) -> list:
    return [row["start"] for row in envelope["matches"]]


def ids_of(envelope: dict) -> list:
    return [row["match_id"] for row in envelope["matches"]]


# ------------------------------------------------------------------- route access

ALL_ROUTES = [
    ("capabilities", "GET", CAPABILITIES_PATH, {}),
    ("project.read", "GET", PROJECT_PATH, {}),
    ("project.load", "POST", LOAD_PATH, {"json": {"grant_id": "not-a-grant-id"}}),
    ("project.save", "POST", SAVE_PATH, {"json": {"expected_revision": 1}}),
    ("project.recovery", "POST", RECOVERY_PATH, {"json": {"action": "write"}}),
    (
        "project.commands",
        "POST",
        COMMANDS_PATH,
        {"json": {"expected_revision": 1, "command": "swap_players", "match_id": "m_0001"}},
    ),
]
SAFE_ROUTES = [entry for entry in ALL_ROUTES if entry[1] != "POST"]
UNSAFE_ROUTES = [entry for entry in ALL_ROUTES if entry[1] == "POST"]
ROUTE_IDS = [entry[0] for entry in ALL_ROUTES]


@pytest.mark.parametrize(("label", "method", "path", "kwargs"), ALL_ROUTES, ids=ROUTE_IDS)
def test_every_project_route_needs_the_session(data_dir, vault, label, method, path, kwargs):
    stranger = make_client(build_app(data_dir, vault))
    response = request_as(stranger, method, path, origin=ORIGIN, **kwargs)
    assert_json_error(response, 401, "unauthenticated")


@pytest.mark.parametrize(("label", "method", "path", "kwargs"), ALL_ROUTES, ids=ROUTE_IDS)
def test_the_host_check_comes_first(access, label, method, path, kwargs):
    response = access.call(method, path, host=BAD_HOST, **kwargs)
    assert_json_error(response, 403, "forbidden_host")


@pytest.mark.parametrize(("label", "method", "path", "kwargs"), UNSAFE_ROUTES,
                         ids=[entry[0] for entry in UNSAFE_ROUTES])
def test_a_mutation_without_an_origin_is_refused(access, label, method, path, kwargs):
    response = access.call(method, path, origin=None, **kwargs)
    assert_json_error(response, 403, "forbidden_origin")


@pytest.mark.parametrize(("label", "method", "path", "kwargs"), ALL_ROUTES, ids=ROUTE_IDS)
def test_a_foreign_origin_is_refused(access, label, method, path, kwargs):
    response = access.call(method, path, origin=BAD_ORIGIN, **kwargs)
    assert_json_error(response, 403, "forbidden_origin")


@pytest.mark.parametrize(("label", "method", "path", "kwargs"), UNSAFE_ROUTES,
                         ids=[entry[0] for entry in UNSAFE_ROUTES])
def test_a_mutation_without_the_csrf_token_is_refused_and_changes_nothing(
    access, project, label, method, path, kwargs
):
    access.load(project)
    before = capture(access)
    for csrf in (None, "", "wrong-token", "r" * len(access.csrf)):
        response = access.call(method, path, csrf=csrf, **kwargs)
        assert_json_error(response, 403, "csrf_failed")
    assert_untouched(access, before)


def test_health_stays_public_while_every_project_route_is_not(access):
    assert make_client(access.app).get(HEALTH_PATH).status_code == 200
    assert make_client(access.app).get(CAPABILITIES_PATH).status_code == 401
    assert make_client(access.app).get(PROJECT_PATH).status_code == 401
    assert access.get(CAPABILITIES_PATH).status_code == 200


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_a_wrong_method_on_a_project_route_is_json_405(access, method):
    assert_json_error(access.call(method, PROJECT_PATH), 405, "method_not_allowed")
    assert access.get(PROJECT_PATH).status_code == 200


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_a_wrong_method_on_a_project_action_route_is_json_405(access, method):
    for path in (LOAD_PATH, SAVE_PATH, RECOVERY_PATH, COMMANDS_PATH):
        assert_json_error(access.call(method, path), 405, "method_not_allowed")


def test_the_packet_09_routes_are_registered_with_their_methods(data_dir, vault):
    routes = {
        route.path: sorted(getattr(route, "methods", None) or [])
        for route in build_app(data_dir, vault).routes
    }
    assert routes[CAPABILITIES_PATH] == ["GET"]
    assert routes[PROJECT_PATH] == ["GET"]
    assert routes[LOAD_PATH] == ["POST"]
    assert routes[SAVE_PATH] == ["POST"]
    assert routes[RECOVERY_PATH] == ["POST"]
    assert routes[COMMANDS_PATH] == ["POST"]


# ------------------------------------------------------------------- capabilities


def test_capabilities_names_the_server_mode_and_every_frozen_feature(access):
    body = access.get(CAPABILITIES_PATH).json()
    assert set(body) == {"mode", "features", "has_roots"}
    assert body["mode"] == "server"
    assert body["features"] == {
        "project": True,
        "editing": True,
        "jobs": True,
        "file_grants": True,
    }
    assert body["has_roots"] is True


def test_capabilities_reports_whether_roots_are_configured(data_dir):
    bare = open_session(build_app(data_dir), data_dir, data_dir)
    body = bare.get(CAPABILITIES_PATH).json()
    assert body["has_roots"] is False
    assert body["mode"] == "server"
    assert body["features"]["project"] is True


# ------------------------------------------------------------- envelope and loading


def test_the_application_starts_with_an_empty_project(access):
    envelope = access.envelope()
    assert set(envelope) == ENVELOPE_FIELDS
    assert re.fullmatch(r"[0-9a-f]{32}", envelope["project_id"]), envelope
    assert envelope["revision"] == 1
    assert envelope["has_source_path"] is False
    assert envelope["missing_media"] == []
    assert envelope["recovery"] == {"available": False, "dismissed_copy": False}
    assert envelope["matches"] == []
    state = envelope["state"]
    assert set(state) == STATE_FIELDS
    assert "matches" not in state
    assert state["obs"] == {"host": "127.0.0.1", "port": 4455, "has_password": False}
    assert set(state["paths"]) == PATH_FIELDS
    assert not any(state["paths"].values())
    assert state["startgg"] == {"tournament_slug": ""}


def test_load_through_a_grant_replaces_the_workspace(access, project):
    before = access.envelope()
    envelope = access.load(project)
    assert envelope["revision"] == 1
    assert envelope["has_source_path"] is True
    assert envelope["missing_media"] == []
    assert envelope["project_id"] != before["project_id"]
    assert ids_of(envelope) == ["m_0001", "m_0002", "m_0003"]
    assert starts_of(envelope) == [10.0, 120.5, 240.0]
    assert envelope["state"]["event_name"] == "Basement Brawl #9"
    assert envelope["state"]["duration"] == DURATION
    assert envelope["state"]["player_characters"] == {"ag": "Claudio"}
    assert envelope["state"]["overlay"]["p1name"] == "Ag"


def test_a_loaded_match_row_is_its_legacy_fields_plus_the_runtime_id(access, project):
    rows = access.load(project)["matches"]
    assert all(set(row) == MATCH_FIELDS for row in rows)
    assert rows[0]["player1"] == "Ag"
    assert rows[0]["round_name"] == "Winners R1"
    assert rows[0]["has_recovery"] is False
    assert rows[0]["has_review"] is False
    assert rows[2]["end"] is None


def test_load_never_writes_to_the_file_it_opened(access, project):
    original = project.read_bytes()
    stamp = project.stat().st_mtime_ns
    access.load(project)
    for _ in range(3):
        access.get(PROJECT_PATH)
    access.command(1, "mark_start", start=500.0)
    assert project.read_bytes() == original
    assert project.stat().st_mtime_ns == stamp


def test_a_second_load_resets_the_revision_and_rebuilds_the_match_ids(access, project):
    first = access.load(project)
    marked = access.command(first["revision"], "mark_start", start=500.0)
    assert marked["revision"] == 2
    assert ids_of(marked)[-1] == "m_0004"
    second = access.load(project)
    assert second["revision"] == 1
    assert second["project_id"] != first["project_id"]
    assert ids_of(second) == ["m_0001", "m_0002", "m_0003"]
    stale = access.commands(2, "mark_start", start=560.0)
    assert_json_error(stale, 409, "revision_conflict")
    missing = access.commands(1, "swap_players", match_id="m_0004")
    assert_json_error(missing, 404, "match_not_found")


def test_missing_media_names_fields_rather_than_paths(access, vault):
    target = write_project(vault, name="unsaved.tvh.json", **missing_media_paths(vault))
    envelope = access.load(target)
    assert set(envelope["missing_media"]) == {
        "video_path",
        "portrait_dir",
        "thumbnail_background_path",
    }
    assert envelope["has_source_path"] is True
    assert_nothing_leaked(access.get(PROJECT_PATH), paths=(target, vault))


def test_readers_get_the_same_envelope_repeatedly_without_changing_anything(access, project):
    access.load(project)
    first = access.get(PROJECT_PATH)
    again = access.get(PROJECT_PATH)
    assert first.json() == again.json()
    assert first.json()["revision"] == 1
    assert truth(access.app)["duration"] == DURATION
    assert access.envelope()["matches"] == first.json()["matches"]


def test_a_document_that_is_not_a_project_is_refused_without_a_load(access, vault):
    target = vault / "notes.txt"
    target.write_text("not json at all", encoding="utf-8")
    before = capture(access)
    body = assert_json_error(
        access.post(LOAD_PATH, json={"grant_id": access.grant_of(target)}),
        422,
        "project_invalid",
    )
    assert body["message"]
    assert_untouched(access, before)


def test_a_directory_grant_cannot_be_loaded_as_a_project(access, vault):
    (vault / "sets").mkdir()
    before = capture(access)
    assert_json_error(
        access.post(LOAD_PATH, json={"grant_id": access.grant("sets")}),
        422,
        "project_invalid",
    )
    assert_untouched(access, before)


def test_an_unknown_grant_is_answered_by_the_file_policy(access):
    before = capture(access)
    assert_json_error(access.post(LOAD_PATH, json={"grant_id": "nope"}), 404,
                      "grant_not_found")
    assert_untouched(access, before)


def test_load_demands_a_grant_id_before_anything_happens(access, project):
    before = capture(access)
    for body in ({}, {"grant_id": None}, {"path": PROJECT_NAME}):
        assert_json_error(access.post(LOAD_PATH, json=body), 422, "invalid_request")
    assert access.post(LOAD_PATH, content="{").status_code == 422
    assert access.post(LOAD_PATH).status_code == 422
    assert_untouched(access, before)
    assert access.post(LOAD_PATH, json={"grant_id": access.grant_of(project)}).status_code == 200


# ------------------------------------------------------------------- redaction


def test_the_obs_password_is_never_returned_but_its_presence_is(access, project):
    envelope = access.load(project)
    assert envelope["state"]["obs"] == {
        "host": OBS_HOST,
        "port": OBS_PORT,
        "has_password": True,
    }
    seen = [access.get(PROJECT_PATH)]
    access.apply_every_command()
    seen.extend([access.get(PROJECT_PATH), access.recovery("write"),
                 access.recovery("dismiss"), access.recovery("delete")])
    seen.append(access.save(access.revision(), grant_id=access.grant_of(project)))
    assert all(response.status_code == 200 for response in seen)
    assert_nothing_leaked(*seen, secrets_=(OBS_PASSWORD,))


def test_no_project_answer_names_a_host_path(access, project, data_dir, vault):
    access.load(project)
    responses = [access.get(PROJECT_PATH)]
    access.apply_every_command()
    responses.append(access.recovery("write"))
    responses.append(access.save(access.revision()))
    assert_nothing_leaked(
        *responses,
        paths=(project, data_dir, vault, data_dir.parent),
        secrets_=(VIDEO_MARKER,),
    )
    body = access.envelope()
    assert "source_path" not in body
    for field in PATH_FIELDS:
        assert field not in body["state"]


def test_state_carries_path_presence_and_no_other_path_field(access, project):
    state = access.load(project)["state"]
    assert state["paths"] == {name: True for name in PATH_FIELDS}
    assert all(isinstance(value, bool) for value in state["paths"].values())


def test_state_reports_presence_for_the_paths_that_are_empty(access, vault):
    target = write_project(vault, name="bare.tvh.json")
    state = access.load(target)["state"]
    assert state["paths"] == {name: (name in {"ffmpeg_path", "ffprobe_path"})
                              for name in PATH_FIELDS}
    assert state["paths"]["video_path"] is False


def test_machine_evidence_stays_out_of_the_match_rows(access, vault):
    """A recovered row says it has evidence; the evidence itself is packet 22's."""
    target = write_project(
        vault,
        name="recovered.tvh.json",
        **media_paths(vault),
        matches=[{
            "start": 10.0,
            "end": 30.0,
            "player1": "Ag",
            "player2": "SPL",
            "recovery": {"games": [{"clip": EVIDENCE_MARKER}]},
            "review": {"orientation": EVIDENCE_MARKER},
        }],
    )
    row = access.load(target)["matches"][0]
    assert row["has_recovery"] is True
    assert row["has_review"] is True
    assert "recovery" not in row
    assert "review" not in row
    assert_nothing_leaked(access.get(PROJECT_PATH), secrets_=(EVIDENCE_MARKER,))


def test_an_error_never_quotes_what_the_client_sent(access, project):
    access.load(project)
    secret = "SECRET-INPUT-7f2b"
    responses = [
        access.commands(1, "mark_start", start=secret),
        access.commands(1, "import_matches_json", text='{"video_path": "%s"}' % secret),
        access.commands(1, secret),
        access.commands(1, "set_end", match_id="m_9999", end=-1),
        access.post(LOAD_PATH, json={"grant_id": secret}),
        access.save(1, grant_id=secret),
        access.recovery("accept"),
    ]
    assert all(response.status_code >= 400 for response in responses)
    assert_nothing_leaked(*responses, secrets_=(secret, OBS_PASSWORD))
    for response in responses:
        assert secret not in json.dumps(response.json()["details"])


def test_an_invalid_body_reports_the_field_location_and_not_the_value(access, project):
    access.load(project)
    before = capture(access)
    response = access.post(COMMANDS_PATH, json={"command": "mark_start", "start": DURATION})
    body = assert_json_error(response, 422, "invalid_request")
    errors = body["details"]["errors"]
    assert errors and all(entry["loc"][0] == "body" for entry in errors), errors
    assert any("expected_revision" in entry["loc"] for entry in errors), errors
    assert_untouched(access, before)


# ----------------------------------------------------------------------- commands


def test_mark_start_adds_a_row_closes_the_open_one_and_bumps_the_revision(access, project):
    access.load(project)
    envelope = access.command(1, "mark_start", start=500.0)
    assert envelope["revision"] == 2
    rows = envelope["matches"]
    assert ids_of(envelope) == ["m_0001", "m_0002", "m_0003", "m_0004"]
    assert rows[-1]["start"] == 500.0
    assert rows[-1]["end"] is None
    assert rows[2]["end"] == 500.0, "the open Grand Final is closed by the new start"
    assert rows[0]["end"] == 120.5, "an explicit end is never rewritten"


def test_mark_start_rounds_to_a_millisecond(access, project):
    access.load(project)
    rows = access.command(1, "mark_start", start=499.9999)["matches"]
    assert rows[-1]["start"] == 500.0


@pytest.mark.parametrize("start,expected", [
    (500, 500.0),
    (500.5, 500.5),
    (8.25, 8.25),
    (0.0, 0.0),
    ("500", 500.0),
    ("500.5", 500.5),
])
def test_a_marked_start_arrives_as_seconds_whether_typed_or_counted(access, project,
                                                                    start, expected):
    """A mark is the playback clock, so a number is what it holds.

    ``mark_start`` takes the seconds a media clock reports; the text a form holds is
    parsed by the two edits that hold a field, which the next check covers.
    """
    access.load(project)
    matches = access.command(1, "mark_start", start=start)["matches"]
    assert [row["start"] for row in matches] == pytest.approx(
        sorted([10.0, 120.5, 240.0, expected])
    )


@pytest.mark.parametrize("name,fields,expected", [
    ("set_start", {"match_id": "m_0003", "start": "8:20"}, 500.0),
    ("set_start", {"match_id": "m_0003", "start": "3:20"}, 200.0),
    ("set_start", {"match_id": "m_0003", "start": "9:00:00"}, DURATION),
    ("set_end", {"match_id": "m_0001", "end": "2:00"}, 120.0),
    ("set_end", {"match_id": "m_0003", "end": "9:00:00"}, DURATION),
])
def test_the_text_an_operator_types_is_parsed_the_way_the_service_parses_it(
    access, project, name, fields, expected
):
    """Text becomes seconds here, and the service's own trim to the duration applies."""
    access.load(project)
    match_id = fields["match_id"]
    rows = access.command(1, name, **fields)["matches"]
    row = [entry for entry in rows if entry["match_id"] == match_id][0]
    assert row["start" if name == "set_start" else "end"] == pytest.approx(expected)


def test_timestamp_text_a_mark_cannot_understand_is_refused_without_a_write(
    access, project
):
    access.load(project)
    before = capture(access)
    for start in ("8:20", "1:00:00", "a while"):
        assert_json_error(access.commands(1, "mark_start", start=start), 422,
                          "invalid_timestamp")
    assert_untouched(access, before)


def test_set_start_reorders_the_list_while_the_match_keeps_its_id(access, project):
    access.load(project)
    envelope = access.command(1, "set_start", match_id="m_0003", start=5.0)
    assert ids_of(envelope) == ["m_0003", "m_0001", "m_0002"]
    assert starts_of(envelope) == [5.0, 10.0, 120.5]
    assert envelope["revision"] == 2


def test_set_start_understands_the_text_the_operator_typed(access, project):
    access.load(project)
    rows = access.command(1, "set_start", match_id="m_0003", start="5:03")["matches"]
    assert [row["start"] for row in rows] == [10.0, 120.5, 303.0]


def test_set_end_closes_a_match_and_an_empty_field_opens_it_again(access, project):
    access.load(project)
    closed = access.command(1, "set_end", match_id="m_0001", end=95.5)
    assert closed["matches"][0]["end"] == 95.5
    assert closed["revision"] == 2
    reopened = access.command(2, "set_end", match_id="m_0001", end=None)
    assert reopened["matches"][0]["end"] is None
    assert reopened["revision"] == 3
    assert access.command(3, "set_end", match_id="m_0001", end="")["matches"][0]["end"] is None


def test_set_end_is_capped_to_the_known_duration(access, project):
    access.load(project)
    rows = access.command(1, "set_end", match_id="m_0003", end=99999.0)["matches"]
    assert rows[-1]["end"] == DURATION


def test_update_details_writes_what_was_offered_and_keeps_the_rest(access, project):
    access.load(project)
    assert truth(access.app)["matches"][0]["notes"] == ""
    edited = access.command(1, "update_details", match_id="m_0001",
                            player1="DeJov3", notes="bone spur")
    row = edited["matches"][0]
    assert row["player1"] == "DeJov3"
    assert row["notes"] == "bone spur"
    assert row["character1"] == "Claudio", "omitted fields survive"
    state = truth(access.app)
    assert state["players"] == ["Ag", "CrispyBacon", "DeJov3"]
    assert state["player_characters"]["dejov3"] == "Claudio"
    cleared = access.command(2, "update_details", match_id="m_0001", notes=None)
    assert cleared["matches"][0]["notes"] == ""


def test_update_details_strips_what_it_stores(access, project):
    access.load(project)
    rows = access.command(1, "update_details", match_id="m_0001",
                          player1="  Spit  ", round_name=" GF ")["matches"]
    assert rows[0]["player1"] == "Spit"
    assert rows[0]["round_name"] == "GF"


def test_swap_players_moves_the_names_and_the_characters_together(access, project):
    access.load(project)
    rows = access.command(1, "swap_players", match_id="m_0001")["matches"]
    assert rows[0]["player1"] == "CrispyBacon"
    assert rows[0]["player2"] == "Ag"
    assert rows[0]["character1"] == "Alisa"
    assert rows[0]["character2"] == "Claudio"
    assert rows[0]["match_id"] == "m_0001"


def test_delete_match_removes_one_row_and_leaves_the_others_addressed(access, project):
    access.load(project)
    rows = access.command(1, "delete_match", match_id="m_0002")["matches"]
    assert [row["match_id"] for row in rows] == ["m_0001", "m_0003"]
    assert_json_error(access.commands(2, "delete_match", match_id="m_0002"), 404,
                      "match_not_found")


def test_the_last_match_cannot_be_deleted_and_nothing_moves(access, project):
    access.load(project)
    access.command(1, "delete_match", match_id="m_0002")
    access.command(2, "delete_match", match_id="m_0003")
    assert len(access.envelope()["matches"]) == 1
    before = capture(access)
    assert_json_error(access.commands(3, "delete_match", match_id="m_0001"), 409,
                      "cannot_delete_last_match")
    assert_untouched(access, before)


def test_importing_a_match_list_replaces_it_atomically_with_new_ids(access, project):
    access.load(project)
    old_ids = ids_of(access.envelope())
    imported = access.command(1, "import_matches_json",
                              text='[{"start": 45.0, "end": 60.0}, {"start": 12.0}]')
    rows = imported["matches"]
    assert [row["start"] for row in rows] == [12.0, 45.0]
    assert [row["end"] for row in rows] == [None, 60.0]
    new_ids = ids_of(imported)
    assert len(new_ids) == 2
    assert set(new_ids).isdisjoint(old_ids), "a replaced row is not an edited row"
    assert all(re.fullmatch(r"m_[0-9]{4}", value) for value in new_ids)
    assert imported["revision"] == 2
    assert_json_error(access.commands(2, "set_end", match_id=old_ids[0], end=99.0), 404,
                      "match_not_found")


def test_an_import_understands_the_legacy_field_names_and_merges_the_rosters(access, project):
    access.load(project)
    before = truth(access.app)
    imported = access.command(1, "import_matches_json", text=json.dumps(
        [{"start_time": 3.0, "end_time": 9.0, "char1": "Lee", "round": "Top 8"}]
    ))
    row = imported["matches"][0]
    assert row["start"] == 3.0
    assert row["end"] == 9.0
    assert row["character1"] == "Lee"
    assert row["round_name"] == "Top 8"
    state = truth(access.app)
    assert state["characters"] == ["Alisa", "Claudio", "Lee"]
    assert state["players"] == before["players"], "a paste names no player it did not carry"


def test_an_import_may_replace_the_timeline_with_nothing(access, project):
    access.load(project)
    assert access.command(1, "import_matches_json", text="[]")["matches"] == []


def test_update_project_meta_writes_only_what_was_offered(access, project):
    access.load(project)
    envelope = access.command(1, "update_project_meta", event_name="Basement Brawl #10")
    assert envelope["state"]["event_name"] == "Basement Brawl #10"
    assert envelope["state"]["duration"] == DURATION
    moved = access.command(2, "update_project_meta", duration=720.5)
    assert moved["state"]["duration"] == 720.5
    assert moved["state"]["event_name"] == "Basement Brawl #10"
    assert moved["revision"] == 3
    assert truth(access.app)["matches"][0]["player1"] == "Ag"


def test_update_project_meta_strips_the_event_name_and_keeps_the_boilerplate(access, project):
    access.load(project)
    before = truth(access.app)
    envelope = access.command(1, "update_project_meta", event_name="  Basement Brawl #10  ")
    assert envelope["state"]["event_name"] == "Basement Brawl #10"
    assert truth(access.app)["description_boilerplate"] == before["description_boilerplate"]


def test_a_meta_command_that_offers_nothing_is_an_accepted_no_op(access, project):
    access.load(project)
    before = truth(access.app)
    envelope = access.command(1, "update_project_meta")
    assert envelope["revision"] == 2
    assert truth(access.app) == before


#: The unusable half of a metadata document, and the harmless half it is paired with.
#: Only finite negatives can arrive as a Python float: httpx serializes a JSON body with
#: ``allow_nan=False``, so the non-finite literals a server still has to withstand are
#: sent as raw text by their own check below.
BAD_DURATIONS = [-1.0, -0.5, -720.0]
GOOD_EVENT = "CHANGED BY REFUSED COMMAND"


@pytest.mark.parametrize("duration", BAD_DURATIONS)
@pytest.mark.parametrize("extra", [{}, {"event_name": GOOD_EVENT}], ids=["alone", "paired"])
def test_a_refused_meta_duration_writes_none_of_the_metadata(
    access, project, duration, extra
):
    """Round-1 review: a refusal mid-handler is the same bug as a refusal at all.

    ``update_project_meta`` is the one command carrying two fields, so the handler owns
    the rule the services own: read what the document offered, refuse before assigning
    any of it. The "paired" case is the one the first pass missed - a good ``event_name``
    beside an unusable ``duration`` used to write the name and answer 422 at the original
    revision, which is a committed change no client is ever told about.
    """
    access.load(project)
    before = capture(access)
    body = assert_json_error(
        access.commands(1, "update_project_meta", duration=duration, **extra),
        422,
        "invalid_timestamp",
    )
    assert body["details"] == {}
    state = access.envelope()["state"]
    assert state["event_name"] == "Basement Brawl #9"
    assert state["duration"] == DURATION
    assert_untouched(access, before)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_a_non_finite_duration_on_the_wire_is_refused_and_writes_nothing(
    access, project, literal
):
    """The same refusal, sent as the JSON a lenient client would actually put on the wire.

    ``1e999`` is what ``Infinity`` looks like when it arrives as a number rather than as
    a Python float, and the server parses both the same way; ``1e-999`` is not in this
    list because it loads as ``0.0``, which is a duration the project may hold.
    """
    access.load(project)
    before = capture(access)
    raw = (
        '{"expected_revision": 1, "command": "update_project_meta",'
        ' "event_name": "%s", "duration": %s}' % (GOOD_EVENT, literal)
    )
    assert_json_error(
        access.post(COMMANDS_PATH, content=raw), 422, "invalid_timestamp"
    )
    assert access.envelope()["state"]["event_name"] == "Basement Brawl #9"
    assert_untouched(access, before)


@pytest.mark.parametrize("event_name", [GOOD_EVENT, "  " + GOOD_EVENT + "  ", ""])
def test_a_refused_meta_duration_writes_no_event_name_however_it_arrives(
    access, project, event_name
):
    access.load(project)
    before = capture(access)
    assert_json_error(
        access.commands(1, "update_project_meta", event_name=event_name, duration=-1.0),
        422,
        "invalid_timestamp",
    )
    assert truth(access.app)["event_name"] == "Basement Brawl #9"
    assert_untouched(access, before)


def test_a_refused_meta_event_name_writes_no_duration(access, project):
    """The other half: a bad name beside a good duration leaves the duration too."""
    access.load(project)
    before = capture(access)
    assert_json_error(
        access.commands(1, "update_project_meta", event_name=None, duration=-1.0),
        422,
        "invalid_timestamp",
    )
    assert truth(access.app)["duration"] == DURATION
    assert_untouched(access, before)
    moved = access.command(1, "update_project_meta", duration=721.25)
    assert moved["state"]["duration"] == 721.25


def test_the_metadata_a_refusal_lets_through_is_the_metadata_it_writes(access, project):
    """The paired-fields command still applies both halves when both are usable."""
    access.load(project)
    envelope = access.command(
        1, "update_project_meta", event_name="  Basement Brawl #10  ", duration=721.25
    )
    assert envelope["state"]["event_name"] == "Basement Brawl #10"
    assert envelope["state"]["duration"] == 721.25
    assert envelope["revision"] == 2


@pytest.mark.parametrize("command", sorted(VALID_COMMANDS))
def test_every_accepted_command_raises_the_revision_by_exactly_one(access, project, command):
    access.load(project)
    start = access.envelope()["revision"]
    envelope = access.command(start, command, **VALID_COMMANDS[command])
    assert envelope["revision"] == start + 1
    assert access.envelope()["revision"] == start + 1


def test_commands_are_addressed_by_match_id_and_never_by_a_list_index(access, project):
    access.load(project)
    before = capture(access)
    for match_id in ("0", "1", "-1", "m_1", "1 "):
        assert_json_error(access.commands(1, "swap_players", match_id=match_id), 404,
                          "match_not_found")
    assert_untouched(access, before)
    assert access.command(1, "swap_players", match_id="m_0001")["revision"] == 2


@pytest.mark.parametrize("command", sorted(REFUSED_COMMANDS))
def test_a_refused_edit_leaves_the_state_the_revision_and_the_ids_alone(
    access, project, command
):
    access.load(project)
    fields, code, status = REFUSED_COMMANDS[command]
    before = capture(access)
    assert_json_error(access.commands(1, command, **fields), status, code)
    assert_untouched(access, before)


def test_an_unknown_command_is_refused_without_touching_anything(access, project):
    access.load(project)
    before = capture(access)
    for name in ("swap_player", "", "MARK_START", "delete", "set_start_time", "load"):
        assert_json_error(access.commands(1, name, match_id="m_0001"), 422, "invalid_command")
    assert_untouched(access, before)
    assert access.command(1, "swap_players", match_id="m_0001")["revision"] == 2


def test_a_known_command_missing_its_argument_is_a_bad_request(access, project):
    access.load(project)
    before = capture(access)
    cases = [
        ("mark_start", {}),
        ("mark_start", {"start": None}),
        ("set_start", {"start": 12.0}),
        ("set_start", {"match_id": "m_0001"}),
        ("swap_players", {}),
        ("delete_match", {}),
        ("update_details", {}),
        ("import_matches_json", {}),
    ]
    for name, fields in cases:
        response = access.commands(1, name, **fields)
        assert_json_error(response, 422, "invalid_request")
    assert_untouched(access, before)


@pytest.mark.parametrize("value", [None, 1.5, {}, [], "one"])
def test_expected_revision_has_to_be_an_integer(access, project, value):
    access.load(project)
    before = capture(access)
    response = access.post(COMMANDS_PATH, json={
        "expected_revision": value, "command": "swap_players", "match_id": "m_0001"
    })
    assert_json_error(response, 422, "invalid_request")
    assert_untouched(access, before)


@pytest.mark.parametrize("value", [-1, 0, 2, 99])
def test_any_revision_that_is_not_the_current_one_conflicts(access, project, value):
    access.load(project)
    before = capture(access)
    response = access.commands(value, "swap_players", match_id="m_0001")
    assert_json_error(response, 409, "revision_conflict")
    assert_untouched(access, before)


@pytest.mark.parametrize("body", ([], {}, {"command": 5}, 5, "text", True))
def test_a_body_that_is_not_a_command_document_is_refused(access, project, body):
    access.load(project)
    before = capture(access)
    assert_json_error(access.post(COMMANDS_PATH, json=body), 422, "invalid_request")
    assert_untouched(access, before)


@pytest.mark.parametrize("raw", ["", "{", "[1,", "null"])
def test_a_body_that_is_not_json_at_all_is_refused(access, project, raw):
    access.load(project)
    before = capture(access)
    assert_json_error(access.post(COMMANDS_PATH, content=raw), 422, "invalid_request")
    assert_untouched(access, before)


# ---------------------------------------------------------------- revision conflict


def test_a_stale_revision_conflicts_and_changes_nothing(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    before = capture(access)
    body = assert_json_error(access.commands(1, "mark_start", start=560.0), 409,
                             "revision_conflict")
    assert body["details"]["current_revision"] == 2
    assert_untouched(access, before)


def test_the_revision_rises_once_per_accepted_command(access, project):
    """Each command on its own project: one accepted write, one revision."""
    for command, fields in VALID_COMMANDS.items():
        access.load(project)
        assert access.envelope()["revision"] == 1
        envelope = access.command(1, command, **fields)
        assert envelope["revision"] == 2, command
        assert access.envelope()["revision"] == 2, command


def test_a_stale_revision_is_answered_before_the_command_is_interpreted(access, project):
    access.load(project)
    before = capture(access)
    for fields, name in (({"start": 500.0}, "mark_start"),
                         ({"match_id": "m_9999"}, "swap_players"),
                         ({"match_id": "m_0001", "end": 5.0}, "set_end"),
                         ({}, "import_matches_json")):
        assert_json_error(access.commands(99, name, **fields), 409, "revision_conflict")
    for name in ("not_a_command", ""):
        assert_json_error(access.commands(99, name), 409, "revision_conflict")
    assert_untouched(access, before)


def test_a_stale_save_conflicts_before_the_file_is_touched(access, project, vault):
    access.load(project)
    target = vault / OTHER_PROJECT_NAME
    target.write_text("previous bytes", encoding="utf-8")
    before = capture(access)
    assert_json_error(access.save(99, grant_id=access.grant_of(target)), 409,
                      "revision_conflict")
    assert target.read_text(encoding="utf-8") == "previous bytes"
    assert_untouched(access, before)


def test_a_stale_recovery_expectation_conflicts(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    access.recovery("write")
    before = capture(access)
    assert_json_error(access.recovery("dismiss", expected_revision=99), 409,
                      "revision_conflict")
    assert (access.data_dir / RECOVERY_NAME).is_file()
    assert access.envelope()["recovery"] == {"available": True, "dismissed_copy": False}
    assert_untouched(access, before)


def test_a_conflict_leaves_the_next_correct_write_able_to_apply(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    assert_json_error(access.commands(1, "mark_start", start=560.0), 409,
                      "revision_conflict")
    envelope = access.command(2, "mark_start", start=560.0)
    assert envelope["revision"] == 3
    assert starts_of(envelope)[-1] == 560.0


def test_a_conflicting_answer_names_the_revision_it_wanted_and_the_one_it_saw(access, project):
    access.load(project)
    access.command(1, "swap_players", match_id="m_0001")
    body = assert_json_error(access.commands(7, "swap_players", match_id="m_0001"), 409,
                             "revision_conflict")
    assert body["details"] == {"current_revision": 2}
    assert access.envelope()["revision"] == 2


# ---------------------------------------------------------------------------- save


def test_saving_to_a_grant_writes_the_legacy_bytes_and_retargets_the_workspace(
    access, project, vault
):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    target = write_project(vault, name=OTHER_PROJECT_NAME, duration=99.0)
    saved = access.saved(2, grant_id=access.grant_of(target))
    assert saved["revision"] == 2, "a save persists state, it is not a new edit"
    assert saved["has_source_path"] is True
    assert target.is_file()
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["obs"] == {"host": OBS_HOST, "port": OBS_PORT, "password": OBS_PASSWORD}
    assert [row["start"] for row in written["matches"]][-1] == 500.0
    assert written["duration"] == DURATION, "the file it was overwritten with is replaced"
    assert set(written) == set(make_project_payload())
    assert target.read_text(encoding="utf-8") == json.dumps(written, indent=2)
    assert target.read_text(encoding="utf-8").startswith("{\n  \"video_path\"")
    assert access.saved(2)["has_source_path"] is True
    assert access.revision() == 2
    assert json.loads(project.read_text("utf-8"))["duration"] == DURATION
    assert [row["start"] for row in json.loads(project.read_text("utf-8"))["matches"]] == [
        10.0, 120.5, 240.0
    ], "the file the project came from is left alone once the save went elsewhere"


def test_save_without_a_grant_goes_where_the_project_came_from(access, project):
    access.load(project)
    before = project.read_bytes()
    access.command(1, "mark_start", start=500.0)
    saved = access.saved(2)
    assert saved["revision"] == 2
    assert project.read_bytes() != before
    written = json.loads(project.read_text(encoding="utf-8"))
    assert starts_of({"matches": written["matches"]})[-1] == 500.0
    assert written["obs"]["password"] == OBS_PASSWORD, "legacy saves keep the password"
    assert written["video_path"] == media_paths(project.parent)["video_path"]


def test_saving_a_project_with_no_known_path_asks_for_one(access, project, vault):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    access.recovery("write")
    access.recovery("accept")
    assert access.envelope()["has_source_path"] is False
    before = capture(access)
    body = assert_json_error(access.save(1), 422, "save_path_required")
    assert body["message"]
    assert_json_error(access.save(1, grant_id=None), 422, "save_path_required")
    assert_untouched(access, before)
    saved = access.saved(1, grant_id=access.grant_of(project))
    assert saved["has_source_path"] is True
    assert json.loads(project.read_text(encoding="utf-8"))["matches"][-1]["start"] == 500.0


def test_allow_replace_false_refuses_to_touch_an_existing_file(access, project, vault):
    access.load(project)
    target = vault / "existing.tvh.json"
    target.write_bytes(b"somebody elses project")
    before = capture(access)
    assert_json_error(
        access.save(1, grant_id=access.grant_of(target), allow_replace=False),
        409,
        "project_exists",
    )
    assert target.read_bytes() == b"somebody elses project"
    assert_untouched(access, before)
    assert access.saved(1, grant_id=access.grant_of(target))["has_source_path"] is True


def test_a_save_retires_the_recovery_copy(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    assert access.recover("write")["recovery"]["available"] is True
    saved = access.saved(2)
    assert saved["recovery"] == {"available": False, "dismissed_copy": False}
    assert not (access.data_dir / RECOVERY_NAME).exists()


def test_saving_never_increments_the_revision(access, project):
    access.load(project)
    for _ in range(3):
        assert access.saved(1)["revision"] == 1
    assert access.command(1, "swap_players", match_id="m_0001")["revision"] == 2


def test_an_unknown_grant_on_save_is_answered_by_the_file_policy(access, project):
    access.load(project)
    before = capture(access)
    assert_json_error(access.save(1, grant_id="nope"), 404, "grant_not_found")
    assert_untouched(access, before)


def test_a_save_body_must_carry_a_usable_revision(access, project):
    access.load(project)
    before = capture(access)
    for body in ({}, {"expected_revision": "one"}, {"expected_revision": None}):
        assert_json_error(access.post(SAVE_PATH, json=body), 422, "invalid_request")
    assert_json_error(access.post(SAVE_PATH, json=[]), 422, "invalid_request")
    assert access.post(SAVE_PATH, content="{").status_code == 422
    assert_untouched(access, before)


def test_a_save_answer_carries_no_path_and_no_password(access, project, vault, data_dir):
    access.load(project)
    target = write_project(vault, name=OTHER_PROJECT_NAME)
    response = access.save(1, grant_id=access.grant_of(target))
    assert_nothing_leaked(response, secrets_=(OBS_PASSWORD, VIDEO_MARKER),
                          paths=(target, project, data_dir, vault))
    assert response.json()["has_source_path"] is True


# ---------------------------------------------------------------------- recovery


def test_writing_a_recovery_copy_keeps_unsaved_work_and_says_so(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    envelope = access.recovery("write").json()
    assert envelope["recovery"] == {"available": True, "dismissed_copy": False}
    assert (access.data_dir / RECOVERY_NAME).is_file()
    assert envelope["revision"] == 2, "a copy is not an edit"
    assert json.loads((access.data_dir / RECOVERY_NAME).read_text("utf-8"))["duration"] == DURATION


def test_writing_a_copy_the_saved_file_already_matches_removes_the_copies(access, project):
    access.load(project)
    assert access.recovery("write").json()["recovery"] == {
        "available": False,
        "dismissed_copy": False,
    }
    assert not (access.data_dir / RECOVERY_NAME).exists()


def test_dismissing_keeps_the_copy_visible_as_a_deleted_file(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    access.recovery("write")
    dismissed = access.recovery("dismiss").json()
    assert dismissed["recovery"] == {"available": False, "dismissed_copy": True}
    assert not (access.data_dir / RECOVERY_NAME).exists()
    assert (access.data_dir / DISMISSED_NAME).is_file()
    assert dismissed["revision"] == 2
    after = access.recovery("write").json()
    assert after["recovery"] == {"available": False, "dismissed_copy": True}
    assert not (access.data_dir / RECOVERY_NAME).exists(), "a dismissal is respected"


def test_deleting_removes_both_copies(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    access.recovery("write")
    access.recovery("dismiss")
    deleted = access.recovery("delete").json()
    assert deleted["recovery"] == {"available": False, "dismissed_copy": False}
    assert not (access.data_dir / RECOVERY_NAME).exists()
    assert not (access.data_dir / DISMISSED_NAME).exists()
    assert access.recovery("delete").json()["recovery"]["available"] is False


def test_accepting_a_recovery_copy_replaces_the_workspace_without_losing_the_file(
    access, project
):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    assert access.recovery("write").json()["recovery"]["available"] is True
    before = capture(access)
    copy_path = access.data_dir / RECOVERY_NAME
    copied = json.loads(copy_path.read_text(encoding="utf-8"))
    accepted = access.recovery("accept").json()
    assert accepted["has_source_path"] is False
    assert accepted["revision"] == 1
    assert accepted["project_id"] != before["project_id"]
    assert [row["start"] for row in accepted["matches"]] == [
        row["start"] for row in copied["matches"]
    ]
    assert ids_of(accepted) == ["m_0001", "m_0002", "m_0003", "m_0004"]
    assert copy_path.is_file(), "accepting a copy is a read until the next save"
    assert accepted["recovery"] == {"available": True, "dismissed_copy": False}
    assert_nothing_leaked(access.get(PROJECT_PATH), secrets_=(OBS_PASSWORD,),
                          paths=(copy_path, project, access.data_dir))
    saved = access.saved(1, grant_id=access.grant_of(project))
    assert saved["has_source_path"] is True
    assert json.loads(project.read_text(encoding="utf-8"))["matches"][-1]["start"] == 500.0
    assert saved["recovery"] == {"available": False, "dismissed_copy": False}
    assert not copy_path.exists(), "the save is what retires the copy"


def test_a_second_project_can_be_loaded_after_accepting_a_copy(access, project, vault):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    access.recovery("write")
    access.recovery("accept")
    other = write_project(vault, name="other.tvh.json", **media_paths(vault))
    envelope = access.load(other)
    assert envelope["has_source_path"] is True
    assert envelope["recovery"] == {"available": True, "dismissed_copy": False}
    assert (access.data_dir / RECOVERY_NAME).is_file()


def test_accepting_with_no_copy_is_a_not_found(access, project):
    access.load(project)
    before = capture(access)
    assert_json_error(access.recovery("accept"), 404, "recovery_not_found")
    assert_json_error(access.recovery("dismiss"), 404, "recovery_not_found")
    assert_untouched(access, before)
    assert access.recovery("delete").json()["recovery"] == {
        "available": False,
        "dismissed_copy": False,
    }


def test_a_refused_dismiss_leaves_the_copy_rule_it_could_not_change(access, project):
    """Round-1 review, same defect one route over: a 404 that changed something.

    ``ProjectRepository.dismiss_recovery`` marks the repository dismissed on its way to
    answering False, so a dismiss that found nothing to dismiss used to silence every
    recovery copy this application writes until the next load - an invisible state change
    behind a refusal. The route asks whether there is a copy first, so the answer and the
    effect agree: a refused dismiss is followed by a write that still works.

    The mark is what makes the write worth copying: a project whose state still matches
    its saved file needs no recovery copy at all, which is packet 07's rule rather than a
    silenced one.
    """
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    before = capture(access)
    assert_json_error(access.recovery("dismiss"), 404, "recovery_not_found")
    assert access.workspace.repository.dismissed is False
    assert_untouched(access, before)
    written = access.recover("write")
    assert written["recovery"] == {"available": True, "dismissed_copy": False}
    assert (access.data_dir / RECOVERY_NAME).is_file()


def test_a_refused_dismiss_still_leaves_a_real_copy_untouched(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    access.recover("write")
    access.recover("delete")
    before = capture(access)
    assert_json_error(access.recovery("dismiss"), 404, "recovery_not_found")
    assert_untouched(access, before)
    assert access.recover("write")["recovery"] == {
        "available": True,
        "dismissed_copy": False,
    }


def test_a_dismiss_with_a_copy_still_dismisses(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    access.recover("write")
    dismissed = access.recover("dismiss")
    assert dismissed["recovery"] == {"available": False, "dismissed_copy": True}
    assert (access.data_dir / DISMISSED_NAME).is_file()
    assert access.recover("write")["recovery"] == {
        "available": False,
        "dismissed_copy": True,
    }, "a dismiss that found a copy is respected, which is the whole point of it"


def test_a_recovery_copy_on_disk_is_offered_to_the_first_reader(access, project, data_dir):
    (data_dir / RECOVERY_NAME).write_text(
        json.dumps(make_project_payload(duration=11.0), indent=2), encoding="utf-8"
    )
    envelope = access.envelope()
    assert envelope["recovery"] == {"available": True, "dismissed_copy": False}
    assert envelope["revision"] == 1
    assert envelope["matches"] == []
    accepted = access.recovery("accept").json()
    assert accepted["state"]["duration"] == 11.0
    assert starts_of(accepted) == [10.0, 120.5, 240.0]
    assert accepted["has_source_path"] is False


def test_the_recovery_action_is_one_of_four(access):
    before = capture(access)
    for action in ("accepte", "", "delete-all", "Accept", None, 5, {}):
        assert_json_error(access.recovery(action), 422, "invalid_request")
    assert_json_error(access.post(RECOVERY_PATH, json={}), 422, "invalid_request")
    assert access.recovery("write", expected_revision="1.5").status_code == 422
    assert_untouched(access, before)


def test_the_recovery_files_live_in_app_data_and_are_never_named(access, project):
    access.load(project)
    access.command(1, "mark_start", start=500.0)
    responses = [access.recovery("write"), access.get(PROJECT_PATH)]
    assert (access.data_dir / RECOVERY_NAME).is_file()
    assert_nothing_leaked(*responses, paths=(access.data_dir, access.data_dir / RECOVERY_NAME))


# --------------------------------------------------------------- per-application


def test_two_applications_over_two_data_directories_share_no_project(tmp_path):
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()
    target = write_project(vault, **media_paths(vault))
    first = open_session(build_app(first_dir, vault), first_dir, vault)
    second = open_session(build_app(second_dir, vault), second_dir, vault)
    loaded = first.load(target)
    assert first.command(1, "mark_start", start=500.0)["revision"] == 2
    assert loaded["revision"] == 1
    other = second.envelope()
    assert other["project_id"] != first.envelope()["project_id"]
    assert other["matches"] == []
    assert other["has_source_path"] is False
    assert second.recovery("write").json()["recovery"]["available"] is True
    assert first.envelope()["recovery"]["available"] is False
    assert (second_dir / RECOVERY_NAME).is_file()
    assert not (first_dir / RECOVERY_NAME).exists()


def test_the_workspace_is_one_per_application(data_dir, vault):
    app = build_app(data_dir, vault)
    workspace = app.state.project_workspace
    assert isinstance(workspace, ProjectWorkspace)
    assert isinstance(workspace.repository, ProjectRepository)
    assert isinstance(workspace.session, EditingSession)
    assert workspace.revision == 1
    assert re.fullmatch(r"[0-9a-f]{32}", workspace.project_id)
    other = build_app(data_dir, vault)
    assert other.state.project_workspace is not workspace
    assert other.state.project_workspace.project_id != workspace.project_id


def test_a_project_envelope_carries_exactly_the_frozen_fields(access, project):
    envelope = access.load(project)
    assert set(envelope) == ENVELOPE_FIELDS
    assert isinstance(envelope["project_id"], str)
    assert isinstance(envelope["revision"], int)
    assert isinstance(envelope["has_source_path"], bool)
    assert isinstance(envelope["missing_media"], list)
    assert set(envelope["recovery"]) == {"available", "dismissed_copy"}
    assert set(envelope["state"]) == STATE_FIELDS
    assert all(set(row) == MATCH_FIELDS for row in envelope["matches"])


# ----------------------------------------------------- module hygiene and headless


def test_the_route_module_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(project_routes_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(
            value, (ProjectWorkspace, EditingSession, ProjectRepository) + locks
        ), f"{name} is module-level state"
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
    assert callable(ProjectWorkspace)
    assert callable(project_routes_module.add_project_routes)
    assert not isinstance(project_routes_module.__dict__.get("_COMMANDS"), dict)


def imported_modules(module) -> set:
    """Every absolute module name the source of ``module`` reaches for."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"),
                     filename=module.__file__)
    package = module.__name__.rsplit(".", 1)[0]
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module:
                    names.add(node.module)
                continue
            base = package
            for _ in range(node.level - 1):
                base = base.rsplit(".", 1)[0]
            names.add(f"{base}.{node.module}" if node.module else base)
    return names


def test_the_route_module_imports_only_its_allowed_neighbours():
    """Stdlib, the web layer, three services and models. Never the controller."""
    imported = imported_modules(project_routes_module)
    allowed = {
        "__future__",
        "dataclasses",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "types",
        "typing",
        "uuid",
        "fastapi",
        "fastapi.exceptions",
        "pydantic",
        "starlette.responses",
        "tekken_vod_helper.models",
        "tekken_vod_helper.services.editing",
        "tekken_vod_helper.services.files",
        "tekken_vod_helper.services.projects",
        "tekken_vod_helper.server.schemas",
        "tekken_vod_helper.server.security",
    }
    assert sorted(imported - allowed) == []
    assert {"tekken_vod_helper.services.projects",
            "tekken_vod_helper.services.editing",
            "tekken_vod_helper.services.files"} <= imported
    assert "tekken_vod_helper.app" not in imported
    assert "tkinter" not in imported and "vlc" not in imported


_USE_THE_PROJECT_ROUTES = """
import importlib
import json
import sys
import tempfile
from pathlib import Path

project_routes = importlib.import_module("tekken_vod_helper.server.project_routes")
from tekken_vod_helper.server.app import ServerSettings, create_app
from starlette.testclient import TestClient

origin = "http://127.0.0.1:8733"
with tempfile.TemporaryDirectory() as raw:
    root = Path(raw)
    data = root / "data"
    data.mkdir()
    vault = root / "vault"
    (vault / "media").mkdir(parents=True)
    (vault / "media" / "set.mkv").write_bytes(b"recording")
    target = vault / "project.tvh.json"
    target.write_text(json.dumps({
        "video_path": str(vault / "media" / "set.mkv"),
        "duration": 100.0,
        "obs": {"host": "127.0.0.1", "port": 4455, "password": "never-returned"},
        "matches": [{"start": 1.0}, {"start": 40.0}],
    }), encoding="utf-8")
    app = create_app(ServerSettings(data_dir=data, allowed_roots=(vault,)))
    assert isinstance(app.state.project_workspace, project_routes.ProjectWorkspace)
    client = TestClient(app, base_url=origin, follow_redirects=False)
    assert client.get("/api/v1/capabilities").status_code == 401
    client.get("/api/v1/session/bootstrap", params={"token": app.state.bootstrap_token})
    csrf = client.get("/api/v1/session", headers={"Origin": origin}).json()["csrf_token"]
    headers = {"Origin": origin, "X-TVH-CSRF": csrf}
    roots = client.get("/api/v1/files/roots", headers={"Origin": origin}).json()
    grant = client.post("/api/v1/files/grants", headers=headers,
                        json={"root_id": roots[0]["root_id"],
                              "path": "project.tvh.json"}).json()["grant_id"]
    loaded = client.post("/api/v1/project/load", headers=headers,
                         json={"grant_id": grant}).json()
    assert [m["match_id"] for m in loaded["matches"]] == ["m_0001", "m_0002"], loaded
    assert loaded["state"]["obs"] == {"host": "127.0.0.1", "port": 4455,
                                      "has_password": True}, loaded
    assert "never-returned" not in json.dumps(loaded)
    assert "set.mkv" not in json.dumps(loaded)
    edited = client.post("/api/v1/project/commands", headers=headers,
                         json={"expected_revision": 1, "command": "mark_start",
                               "start": 70.0}).json()
    assert edited["revision"] == 2, edited
    stale = client.post("/api/v1/project/commands", headers=headers,
                        json={"expected_revision": 1, "command": "mark_start",
                              "start": 90.0})
    assert stale.status_code == 409, stale.text
    assert stale.json()["code"] == "revision_conflict", stale.text
    recovered = client.post("/api/v1/project/recovery", headers=headers,
                            json={"action": "write"}).json()
    assert recovered["recovery"]["available"] is True, recovered
    assert str(data) not in client.get("/api/v1/project",
                                       headers={"Origin": origin}).text
assert "tekken_vod_helper.app" not in sys.modules, sorted(
    name for name in sys.modules if name.startswith("tekken_vod_helper"))
assert not [name for name in sys.modules if name in %r], sorted(sys.modules)
print("OK")
""" % (list(BLOCKED),)


def _run_blocked(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _BLOCKER_SOURCE + "\n" + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_the_project_routes_work_headless_with_the_gui_dependencies_blocked():
    result = _run_blocked(_USE_THE_PROJECT_ROUTES)
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout
