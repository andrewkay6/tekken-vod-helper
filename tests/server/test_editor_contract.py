"""Packet 13a — the editor's request contract, replayed against the real application.

``frontend/src/features/editor/__fixtures__/*.json`` is the list of requests the editor screen
says it sends for one realistic session: every step is a method, a path and a JSON body, in the
order the screen sends them. The frontend test asserts its fake received those bodies. This
file asserts the *server* answers them — the same bytes, in the same order, through the same
route table the browser will reach.

That split is the point. A fake that agrees with the screen it was written beside proves the
screen is self-consistent; only a replay proves the contract is real. So the grant ids and the
match ids here are never written out: a step names `$grant-project.grant_id` or
`$load.matches.0.match_id` and gets whatever the earlier answer actually carried, which is
exactly what the editor does. A stale revision is spelled as an earlier step's revision, and the
only thing that can make it stale is that steps between them were accepted.

What this also pins, because the editor depends on it and no other test ties the two together:
a recovery copy exists the moment the session edits and is gone once it saves, the save lands in
the file the project was opened from, and re-opening that file gives back the edited matches.

This file is never allowed to skip. It is the check that the built frontend and the API have not
drifted apart, and a skip would read exactly like the contract passing.
"""

import json
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from starlette.testclient import TestClient

from tekken_vod_helper.models import ProjectState
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.server.schemas import Grant, ProjectEnvelope, Root

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = REPO_ROOT / "frontend" / "src" / "features" / "editor" / "__fixtures__"

HOST = "127.0.0.1:8741"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
PROJECT_PATH = "/api/v1/project"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-13a-editor-contract-6Yh3Wq8Zt1rK5mN0"

RECOVERY_NAME = "recovery.tvh.json"

#: The password the fixture project holds. It must never come back in an answer, and the
#: save is still expected to write it, which is packet 09's rule, not this packet's hope.
OBS_PASSWORD = "SECRET-OBS-PASSWORD-do-not-return"

#: What the session's own edits have to leave in the file, in start order.
EXPECTED_STARTS = [10.0, 240.0, 500.0]

DURATION = 600.0

ANSWER_MODELS = {
    "envelope": lambda payload: ProjectEnvelope.model_validate(payload),
    "roots": lambda payload: [Root.model_validate(entry) for entry in payload],
    "grant": lambda payload: Grant.model_validate(payload),
}


class MissingFixture(Exception):
    """Why there is no editor contract to replay, in a sentence the operator can use."""


class Session(NamedTuple):
    """One bootstrapped client, its token, and the folders it was given."""

    client: TestClient
    csrf: str
    root_id: str
    vault: Path
    data_dir: Path


# --------------------------------------------------------------------- the fixture


def fixture_files() -> list[Path]:
    """Every editor contract fixture, or a failure saying there is none."""
    if not FIXTURE_DIR.is_dir():
        raise MissingFixture(f"{FIXTURE_DIR} is not a directory")
    found = sorted(FIXTURE_DIR.glob("*.json"))
    if not found:
        raise MissingFixture(f"no *.json fixture in {FIXTURE_DIR}")
    return found


def load_fixture(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), path
    steps = document.get("steps")
    assert isinstance(steps, list) and steps, f"{path} names no steps"
    return document


def fixture_paths() -> list[Path]:
    try:
        return fixture_files()
    except MissingFixture as exc:  # a failure, never a skip: this contract has to run
        pytest.fail(f"{exc}. The editor screen's request contract is unpinned without it.")
    return []


def expand(value: Any, answers: dict[str, Any]) -> Any:
    """Replaces `$step.field` with what that step's answer actually carried."""
    if isinstance(value, str) and value.startswith("$"):
        head, *rest = value[1:].split(".")
        if head not in answers:
            raise AssertionError(f"{value} names a step that has not answered yet")
        node: Any = answers[head]
        for key in rest:
            if isinstance(node, list):
                assert key.isdigit(), f"{value}: {key} is not a position in a list"
                node = node[int(key)]
            else:
                assert isinstance(node, dict) and key in node, f"{value}: no such field"
                node = node[key]
        return node
    if isinstance(value, list):
        return [expand(entry, answers) for entry in value]
    if isinstance(value, dict):
        return {key: expand(entry, answers) for key, entry in value.items()}
    return value


# ------------------------------------------------------------------- the real app


def project_payload(video_path: str) -> dict[str, Any]:
    """The legacy project document the session opens: three matches, one still open."""
    return {
        "video_path": video_path,
        "event_name": "Basement Brawl #9",
        "description_boilerplate": "kwtekken.ca",
        "output_dir": "",
        "portrait_dir": "",
        "thumbnail_background_path": "",
        "ffmpeg_path": "ffmpeg",
        "ffprobe_path": "ffprobe",
        "reencode": False,
        "duration": DURATION,
        "players": ["Ag", "CrispyBacon"],
        "characters": ["Alisa", "Claudio"],
        "player_characters": {"ag": "Claudio"},
        "matches": [
            {"start": 10.0, "end": 120.5, "player1": "Ag", "player2": "CrispyBacon",
             "character1": "Claudio", "character2": "Alisa", "round_name": "Winners R1"},
            {"start": 120.5, "end": 240.0, "player1": "CrispyBacon", "player2": "Ag",
             "character1": "Alisa", "character2": "Claudio", "round_name": "Winners F"},
            {"start": 240.0, "player1": "Ag", "player2": "SPL", "round_name": "Grand Final"},
        ],
        "overlay": {"p1name": "Ag", "p2name": "CrispyBacon", "p1score": 2, "p2score": 1},
        "obs": {"host": "127.0.0.1", "port": 4455, "password": OBS_PASSWORD},
        "startgg": {"tournament_slug": "basement-brawl-9"},
    }


def build_session(document: dict[str, Any], tmp_path: Path) -> Session:
    """An application with the fixture's project and recording inside one approved root."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    vault = tmp_path / "vault"
    vault.mkdir()

    video = vault / document.get("video_file", "fightnight.mkv")
    video.write_bytes(b"recording-bytes")
    state = ProjectState.from_dict(project_payload(str(video)))
    target = vault / document.get("project_file", "project.tvh.json")
    target.write_text(json.dumps(state.to_dict(), indent=2), encoding="utf-8")

    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            allowed_roots=(vault,),
            bootstrap_token=BOOTSTRAP_TOKEN,
        )
    )
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    started = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert started.status_code == 303, started.text
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    roots = client.get("/api/v1/files/roots", headers={"Origin": ORIGIN, **csrf(session.json()["csrf_token"])})
    assert roots.status_code == 200, roots.text
    assert len(roots.json()) == 1, roots.json()
    return Session(client, session.json()["csrf_token"], roots.json()[0]["root_id"], vault, data_dir)


def csrf(token: str) -> dict[str, str]:
    return {CSRF_HEADER: token}


def call(session: Session, method: str, path: str, body: Any) -> Any:
    headers = {"Origin": ORIGIN}
    if method != "GET":
        headers.update(csrf(session.csrf))
    kwargs: dict[str, Any] = {"headers": headers}
    if body is not None:
        kwargs["json"] = body
    response = session.client.request(method, path, **kwargs)
    return response


def current_revision(session: Session) -> int:
    response = call(session, "GET", PROJECT_PATH, None)
    assert response.status_code == 200, response.text
    return int(response.json()["revision"])


class Replay(NamedTuple):
    """The answers a fixture's steps got, by step id, and what the copy did meanwhile."""

    answers: dict[str, Any]
    copy_written: bool


def replay(session: Session, document: dict[str, Any]) -> Replay:
    """Sends every step of one fixture and returns the answers by step id.

    Asserts the answer's status and shape as it goes, that the recovery copy is on disk exactly
    when an answer says it is, and that no answer repeats a host path, the OBS password or the
    session's own credential.
    """
    answers: dict[str, Any] = {}
    seen: list[Any] = []
    copy_written = False
    for step in document["steps"]:
        label = f"{step.get('id')} {step['method']} {step['path']}"

        window = step.get("other_window")
        if window is not None:
            # The other window's own write, which is what makes this step's revision stale.
            bump = {
                "expected_revision": current_revision(session),
                **expand(window, answers),
            }
            answer = call(session, "POST", "/api/v1/project/commands", bump)
            assert answer.status_code == 200, f"{label}: the other window was refused: {answer.text}"

        body = expand(step["body"], answers) if step.get("body") is not None else None
        answer = call(session, step["method"], step["path"], body)
        seen.append(answer)
        assert answer.status_code == step["status"], (
            label,
            answer.status_code,
            answer.text,
        )
        payload = answer.json()
        kind = step.get("answer", "envelope")
        if kind == "error":
            assert set(payload) == {"code", "message", "details", "retryable"}, payload
            assert payload["code"] == step["code"], payload
        else:
            assert kind in ANSWER_MODELS, f"{label}: unknown answer kind {kind}"
            ANSWER_MODELS[kind](payload)
            if isinstance(body, dict) and body.get("action") == "write":
                on_disk = (session.data_dir / RECOVERY_NAME).is_file()
                assert on_disk == payload["recovery"]["available"], (
                    label,
                    payload["recovery"],
                    on_disk,
                )
                copy_written = copy_written or on_disk
        answers[str(step["id"])] = payload

    for answer in seen:
        for secret in (OBS_PASSWORD, session.csrf):
            assert secret not in answer.text, (secret, answer.status_code)
        assert str(session.vault) not in answer.text, answer.text
        assert str(session.data_dir) not in answer.text, answer.text
    return Replay(answers, copy_written)


# ---------------------------------------------------------------------------- tests


def test_the_editor_fixtures_are_ordered_and_cover_the_contract() -> None:
    """The list the screen is held to, checked without an application in the way.

    A fixture that quietly dropped the recovery copy or the delete would still let the frontend
    pass, so the coverage this packet promises is asserted here as well as replayed.
    """
    paths = fixture_paths()
    assert all(path.name.split(".")[0].islower() for path in paths), paths

    for path in paths:
        document = load_fixture(path)
        steps = document["steps"]
        ids = [step.get("id") for step in steps]
        assert len(set(ids)) == len(ids), f"{path.name}: step ids must be unique"
        assert all(step["method"] in {"GET", "POST"} for step in steps), ids
        assert all(step["path"].startswith("/api/v1/") for step in steps), path.name
        assert all(isinstance(step.get("status"), int) for step in steps), ids

        commands = {
            (step.get("body") or {}).get("command")
            for step in steps
            if step["path"].endswith("/project/commands")
        }
        for required in (
            "mark_start",
            "set_end",
            "update_details",
            "swap_players",
            "delete_match",
        ):
            assert required in commands, f"{path.name} never sends {required}"
        actions = {
            (step.get("body") or {}).get("action")
            for step in steps
            if step["path"].endswith("/project/recovery")
        }
        assert "write" in actions, f"{path.name} never writes the recovery copy"
        assert any(step["path"].endswith("/project/save") for step in steps), path.name
        assert any(step["path"].endswith("/project/load") for step in steps), path.name
        assert any(step["path"].endswith("/files/grants") for step in steps), path.name
        stale = [step for step in steps if step.get("status") == 409]
        assert stale, f"{path.name} has no stale-revision write"
        assert all(step.get("code") == "revision_conflict" for step in stale), stale
        assert all(step.get("other_window") is not None for step in stale), (
            f"{path.name}: a 409 needs a write from elsewhere to be stale about"
        )


@pytest.mark.parametrize("fixture_path", fixture_paths(), ids=lambda p: p.name)
def test_the_fixture_replays_against_the_real_application(
    fixture_path: Path, tmp_path: Path
) -> None:
    """Every body the editor sends, answered by the routes a browser will reach."""
    document = load_fixture(fixture_path)
    session = build_session(document, tmp_path)
    replayed = replay(session, document)
    answers = replayed.answers

    steps = {step["id"]: step for step in document["steps"]}
    project = ProjectEnvelope.model_validate(answers["load"])
    assert project.revision == 1
    assert project.has_source_path is True
    assert [match.start for match in project.matches] == [10.0, 120.5, 240.0]

    # The refused write is refused on its revision, and says which one the server is at.
    assert steps["stale-set-end"]["status"] == 409
    conflict = answers["stale-set-end"]
    assert conflict["code"] == "revision_conflict", conflict
    assert conflict["details"]["current_revision"] == ProjectEnvelope.model_validate(
        answers["reload-project"]
    ).revision

    # Every accepted command was followed by the copy, and the copy is on disk.
    writes = [step for step in document["steps"] if step["path"].endswith("/project/recovery")]
    commands = [step for step in document["steps"] if step["path"].endswith("/project/commands")]
    accepted = [step for step in commands if step["status"] == 200]
    assert len(writes) == len(accepted), (len(writes), len(accepted))
    assert replayed.copy_written, "no accepted command left a recovery copy on disk"

    # The save went to the file the project was opened from, and retired the copy.
    saved = ProjectEnvelope.model_validate(answers["save"])
    assert saved.revision == ProjectEnvelope.model_validate(answers["delete"]).revision, (
        "a save persists state, it is not a new edit"
    )
    assert not (session.data_dir / RECOVERY_NAME).exists(), "a save retires the copy"
    written = json.loads(
        (session.vault / document["project_file"]).read_text(encoding="utf-8")
    )
    on_disk = sorted(written["matches"], key=lambda row: row["start"])
    assert [row["start"] for row in on_disk] == EXPECTED_STARTS, on_disk
    assert [[row["start"], row["end"]] for row in on_disk] == [
        [match.start, match.end] for match in saved.matches
    ]
    assert on_disk[0]["player1"] == "CrispyBacon", "the swap moved the typed name"
    assert on_disk[0]["player2"] == "Agpit", "the details edit landed in the file"
    assert on_disk[0]["end"] is None, "the cleared end stayed cleared"
    assert on_disk[1]["end"] == 500.0, "the mark closed the match before it"
    assert written["obs"]["password"] == OBS_PASSWORD, "the file keeps what the API never shows"

    # And the edited file is what a fresh session opens: the round trip is the contract.
    grant = call(
        session,
        "POST",
        "/api/v1/files/grants",
        {"root_id": session.root_id, "path": document["project_file"]},
    )
    assert grant.status_code == 201, grant.text
    loaded = call(session, "POST", "/api/v1/project/load",
                  {"grant_id": grant.json()["grant_id"]})
    assert loaded.status_code == 200, loaded.text
    reloaded = ProjectEnvelope.model_validate(loaded.json())
    assert reloaded.revision == 1
    assert reloaded.project_id != saved.project_id, "a reload mints a new set of match ids"
    assert [[match.start, match.end] for match in reloaded.matches] == [
        [row["start"], row["end"]] for row in on_disk
    ]
    assert [match.player1 for match in reloaded.matches] == [
        row["player1"] for row in on_disk
    ]
    assert [match.match_id for match in reloaded.matches] == [
        "m_0001", "m_0002", "m_0003"
    ]


@pytest.mark.parametrize("fixture_path", fixture_paths(), ids=lambda p: p.name)
def test_the_session_refuses_a_stranger_without_losing_its_state(
    fixture_path: Path, tmp_path: Path
) -> None:
    """The editor's writes ride packet 03's checks, so replaying them without a session fails.

    This is the other half of "the screen sends exactly these requests": a body that reaches the
    right route and the right revision still has to earn the right answer from the right browser.
    """
    document = load_fixture(fixture_path)
    session = build_session(document, tmp_path)
    replay(session, document)

    stranger = TestClient(session.client.app, base_url=BASE_URL, follow_redirects=False)
    for step in document["steps"]:
        # Packet 03's order is host, origin, session, CSRF: with the origin present, every one
        # of the editor's requests is answered by the session check it has no cookie for.
        response = stranger.request(step["method"], step["path"], headers={"Origin": ORIGIN})
        assert response.status_code == 401, (step["id"], response.status_code)
        assert response.json()["code"] == "unauthenticated", step["id"]

    assert call(session, "GET", PROJECT_PATH, None).status_code == 200
