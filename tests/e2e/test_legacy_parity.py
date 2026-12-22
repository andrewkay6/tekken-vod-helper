"""Legacy-parity end-to-end tests: the real backend, the real built UI, real headless Chromium.

These six tests are the answer to the parity bugs the per-screen unit tests let through:
Overlay Control refusing an unsaved project, and the Bracket Picker's Apply to Overlay
neither publishing nor updating Overlay Control. Nothing here fakes the application. Each
test runs an operator workflow against the real ``create_app`` served by a real uvicorn on
loopback, the real built React UI from ``frontend/dist``, and a real headless Chromium
driven over the Chrome DevTools Protocol by :mod:`_cdp`. Everything from browser DOM to
fetch to FastAPI to service to disk -- ``state.json``, the recovery copy, the project
file, the export manifest and its sidecars -- is the production code path.

External providers are injected as fakes only at the documented Python service boundaries
(:class:`~_harness.StartggProvider` for the start.gg fetchers, :class:`~_harness.FakeObsClient`
for OBS, the recording YouTube read/write clients), which is what ``ServerSettings`` exists
for. No HTTP route is mocked inside the browser, and no test skips.

Every expected behavior is cited to the legacy ``tekken_vod_helper/app.py`` it must match.
"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from _cdp import CdpError, Chrome, Page  # noqa: E402
from _harness import (  # noqa: E402
    OVERLAY_PORT,
    TARGET_STARTGG_TOKEN,
    Http,
    StartggProvider,
    Env,
    export_metadata_via_http,
    find_frontend_dist,
    grant_root_id,
    make_test_video,
    sample_sets,
    sample_tournament,
    wait_for_export_job,
    wait_port_free,
    wait_port_open,
    wait_until,
    write_project_fixture,
)
from tekken_vod_helper.obs_client import ObsRecordStatus  # noqa: E402

#: The scoreboard form's player-name fields, by the id suffix the screen builds.
P1_NAME = 'input[id$="-p1name"]'
P2_NAME = 'input[id$="-p2name"]'
P1_SCORE_UP = 'button[aria-label="Increase P1 score"]'
MATCH_ROWS = 'table[aria-label="Matches in this project"] tbody tr.matches__row'
TOURNAMENT_ROWS = 'table[aria-label="Tournaments"] tbody tr[role="button"]'
SET_CARDS = "button.bracket__set"
UPLOAD_ROWS = 'table[aria-label="Upload queue"] tbody tr.uploads__row'


# --------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def chrome():
    """One real headless Chromium for the whole module, torn down cleanly at the end."""
    browser = Chrome().start()
    yield browser
    browser.close()


class TabTracker:
    """The tabs a test opened, so every one is closed again even on failure."""

    def __init__(self, browser: Chrome):
        self._browser = browser
        self._pages: list[Page] = []

    def open(self, env: Env, path: str = "/") -> Page:
        page = env.open_tab(self._browser, path)
        self._pages.append(page)
        return page

    def close_all(self) -> None:
        for page in self._pages:
            self._browser.close_tab(page)
        self._pages.clear()


@pytest.fixture
def tabs(chrome) -> TabTracker:
    tracker = TabTracker(chrome)
    yield tracker
    tracker.close_all()


@pytest.fixture
def env(tmp_path):
    """One test's real application: fresh paths, real uvicorn, fake provider seams."""
    wait_port_free(OVERLAY_PORT, timeout=30)
    world = Env(tmp_path).start()
    try:
        yield world
    finally:
        world.stop()
        wait_port_free(OVERLAY_PORT, timeout=30)


# -------------------------------------------------------------------------- helpers


def _wait_overlay(env: Env, *, timeout: float = 20.0) -> dict:
    """Wait for the listener the screen started itself to report running."""
    wait_until(
        lambda: (env.http.get("/api/v1/overlay")[2] or {}).get("status", {}).get("running") is True,
        timeout=timeout,
        message="the overlay listener to auto-start",
    )
    wait_port_open(OVERLAY_PORT, timeout=10)


def _wait_score(env: Env, score: int, *, timeout: float = 15.0) -> dict:
    def reached() -> Optional[dict]:
        if not env.state_json.is_file():
            return None
        state = env.overlay_state()
        return state if state["p1score"] == score else None

    return wait_until(reached, timeout=timeout, message=f"P1 score {score} on disk")


def _wait_published(env: Env, expected: dict, *, timeout: float = 20.0) -> dict:
    """Wait for the published snapshot to carry exactly the given fields."""

    def reached() -> Optional[dict]:
        if not env.state_json.is_file():
            return None
        state = env.overlay_state()
        return state if all(state.get(key) == value for key, value in expected.items()) else None

    return wait_until(reached, timeout=timeout, message=f"state.json to carry {expected}")


def _wait_dom_value(page: Page, selector: str, value: str, *, timeout: float = 20.0) -> bool:
    return page.wait_for(
        "(() => { const element = document.querySelector("
        + json.dumps(selector)
        + "); return element !== null && element.value === "
        + json.dumps(value)
        + "; })()",
        timeout=timeout,
    )


# --------------------------------------------------------------------------- the tests


def test_unsaved_project_overlay_control_auto_publishes_and_listens(chrome, tabs, env):
    """Overlay Control runs on a project that was never saved to a file.

    Legacy parity: ``_start_overlay_server`` (``tekken_vod_helper/app.py:2070``) binds the
    overlay listener when the app opens, with no button for it, and ``_bind_overlay_auto_apply``
    (``app.py:2110``) writes every scoreboard edit straight to the published ``state.json``
    without a save-project click -- the Tk app's autosave kept a recovery copy for exactly
    this unsaved work. This test opens ``/live`` on a fresh backend with no saved project,
    types the two names and steps the score through the real DOM, and verifies the listener
    started by itself, the disk snapshot and the served snapshot agree, the recovery copy
    carries the same work, and nothing was ever saved to a project file.
    """
    page = tabs.open(env, "/live")
    assert page.wait_for(f"document.querySelector({json.dumps(P1_NAME)}) !== null"), (
        "the Overlay Control scoreboard form never rendered"
    )

    # The screen works with no saved project at all: the legacy app ran Overlay Control on
    # an unsaved project from the moment it opened.
    assert env.project_envelope()["has_source_path"] is False

    # The listener starts by itself, exactly as the legacy app started it on open.
    _wait_overlay(env)
    served = env.served_overlay_state()
    assert served["p1name"] == "" and served["p2name"] == ""

    # Type the names and step the score with the real stepper buttons.
    page.type(P1_NAME, "Ag")
    page.type(P2_NAME, "SPL")
    page.click(P1_SCORE_UP)
    _wait_score(env, 1)
    page.click(P1_SCORE_UP)
    _wait_score(env, 2)

    # Publish-as-you-type: no "Apply & Publish" click happened, yet the typed scoreboard
    # reached the disk snapshot on its own.
    state = _wait_published(env, {"p1name": "Ag", "p2name": "SPL", "p1score": 2})
    assert state["p2score"] == 0

    # The listener serves the very snapshot the OBS browser source polls.
    assert env.served_overlay_state() == state

    # The unsaved-work safety net: the recovery copy carries the same scoreboard, which is
    # what the Tk app's autosave kept for unsaved edits.
    assert env.recovery_path.is_file(), "the recovery copy was never written"
    recovery = json.loads(env.recovery_path.read_text(encoding="utf-8"))
    assert recovery["overlay"]["p1name"] == "Ag"
    assert recovery["overlay"]["p2name"] == "SPL"
    assert recovery["overlay"]["p1score"] == 2

    # And nothing was ever saved to a project file: the whole workflow stayed in memory.
    assert env.project_envelope()["has_source_path"] is False
    assert list(env.vault.glob("*.tvh.json")) == []


def test_bracket_picker_apply_publishes_and_syncs_overlay_control(chrome, tabs, env):
    """The Bracket Picker's Apply to Overlay publishes, and every window shows it.

    Legacy parity: the picker's apply is ``_apply_picker_set_label``
    (``tekken_vod_helper/app.py:2986``): the chosen set goes onto the live scoreboard --
    names in, scores zeroed, the round as the subtitle -- and the legacy app's single
    shared form meant every other window showed it at once. The parity bug was that the
    web window neither published to ``state.json`` nor updated an open Overlay Control.
    This test opens ``/live`` in one tab and ``/window/bracket-picker`` in another (same
    origin, same session, one browser), selects the tournament and set through the real
    DOM, clicks Apply to Overlay, and verifies both halves: the disk snapshot updates
    immediately, and the first tab's DOM updates by itself through the BroadcastChannel
    with no manual reload. The start.gg provider is the injected fetcher seam; the token
    it is handed comes from the injected credential provider, as in production.
    """
    env.provider.tournaments = [sample_tournament()]
    env.provider.sets = sample_sets()
    env.credentials.write(TARGET_STARTGG_TOKEN, "e2e-startgg-token")

    live = tabs.open(env, "/live")
    assert live.wait_for(f"document.querySelector({json.dumps(P1_NAME)}) !== null")
    _wait_overlay(env)

    picker = tabs.open(env, "/window/bracket-picker")
    assert picker.wait_for(f"document.querySelector({json.dumps(TOURNAMENT_ROWS)}) !== null"), (
        "the tournament list never rendered in the Bracket Picker window"
    )

    # Selecting a tournament loads its bracket through the injected start.gg seam, and the
    # token the fetcher is handed is the one the credential provider holds.
    picker.click(TOURNAMENT_ROWS)
    wait_until(lambda: len(env.provider.set_calls) > 0, timeout=20, message="the sets fetcher to run")
    token, slug = env.provider.set_calls[0]
    assert token == "e2e-startgg-token"
    assert slug == "tournament/basement-brawl-9"

    # Both sets of the Winners section are on the board; the first card is Ag vs SPL.
    assert picker.wait_for(
        f"document.querySelectorAll({json.dumps(SET_CARDS)}).length === 2", timeout=20
    )
    picker.click(SET_CARDS)
    picker.click_button("Apply to Overlay")

    # The publish lands on disk at once: the set's names, its round as the subtitle, and
    # a fresh set starting from nil. The description carries the tournament the operator
    # selected, because selecting a tournament fills the event name and the description
    # when they are empty, and the set's own event name only defaults what is left blank.
    state = _wait_published(
        env,
        {"p1name": "Ag", "p2name": "SPL", "subtitle": "Winners Round 1", "p1score": 0, "p2score": 0},
    )
    assert state["description"] == "Basement Brawl"

    # And the other window shows it without a reload: the BroadcastChannel made Overlay
    # Control re-read the board, so its form now carries the published names.
    assert _wait_dom_value(live, P1_NAME, "Ag"), "the Live tab never adopted the published set"
    assert _wait_dom_value(live, P2_NAME, "SPL")


def test_overlay_swap_reset_and_capture_match(chrome, tabs, env):
    """Swap, Reset and Capture keep their legacy meanings on the real scoreboard.

    Legacy parity: ``swap_overlay_players`` (``tekken_vod_helper/app.py:2204``) trades both
    sides of the scoreboard including their scores, ``reset_overlay_scores``
    (``app.py:2200``) zeroes the scoreline for a new set, and ``_capture_match_from_overlay``
    (``app.py:2164``) times the new match at the best clock available -- an active unpaused
    OBS recording first. This test swaps, captures and resets through the real DOM and
    verifies ``state.json``, the overlay read and the project envelope all reflect it, with
    the captured match timed at the injected OBS recording clock (123.456 s in).
    """
    env.obs_client.status = ObsRecordStatus(
        active=True, paused=False, duration_seconds=123.456, timecode="0:02:03"
    )

    page = tabs.open(env, "/live")
    assert page.wait_for(f"document.querySelector({json.dumps(P1_NAME)}) !== null")
    _wait_overlay(env)

    page.type(P1_NAME, "Ag")
    page.type(P2_NAME, "SPL")
    page.click(P1_SCORE_UP)
    _wait_score(env, 1)
    page.click(P1_SCORE_UP)
    _wait_score(env, 2)

    # Swap: the names trade places and so do the scores, as the legacy swap did.
    page.click_button("⇄ Swap Players")
    state = _wait_published(
        env, {"p1name": "SPL", "p2name": "Ag", "p1score": 0, "p2score": 2}
    )
    assert state["p1name"] == "SPL"
    assert _wait_dom_value(page, P1_NAME, "SPL"), "the form never showed the swap"

    # Capture: the match is timed at the OBS recording clock, and it lands in the project.
    page.click_button("Capture Match")

    def captured() -> Optional[list]:
        envelope = env.project_envelope()
        return envelope["matches"] if len(envelope["matches"]) == 1 else None

    matches = wait_until(captured, timeout=20, message="the captured match to reach the project")
    match = matches[0]
    assert match["player1"] == "SPL" and match["player2"] == "Ag"
    assert match["start"] == 123.456, "the capture did not take the OBS recording clock"
    assert env.obs_client.calls >= 1, "the capture never asked OBS for the recording clock"

    # Reset: the scoreline goes back to nil, on disk, on the read, and in the project.
    page.click_button("Reset Scores")
    _wait_published(env, {"p1score": 0, "p2score": 0})
    overlay_view = env.http.get("/api/v1/overlay")[2]
    assert overlay_view["overlay"]["p1score"] == 0 and overlay_view["overlay"]["p2score"] == 0
    envelope = env.project_envelope()
    assert envelope["state"]["overlay"]["p1score"] == 0
    assert envelope["state"]["overlay"]["p2score"] == 0


def test_editor_load_edit_save_reload_and_metadata_export(chrome, tabs, env):
    """The VOD Editor's full circle against a real project file and a real export.

    Legacy parity: the editor opens a project through the file grant, edits match rows, and
    saves the project file back where it came from; the metadata-only sibling of
    ``export_clips`` (``tekken_vod_helper/app.py:3967``) writes the upload queue -- the
    manifest, the per-match sidecars and the thumbnails -- without cutting any footage. This
    test grants and opens a project fixture in ``/editor``, edits match 1's player through
    the real DOM, applies and saves, reloads the page and confirms the edit persisted from
    disk, then runs a Metadata Only export through the real panel and the real job lane and
    verifies the real manifest and sidecar files on disk. The recording is a real tiny
    video and the thumbnails are rendered by the real FFmpeg and Pillow code path.
    """
    video = make_test_video(env.vault / "recording.mp4")
    project = write_project_fixture(env.vault, video_path=video, output_dir=env.vault / "exports")

    page = tabs.open(env, "/editor")
    assert page.wait_for_button("Open project…", timeout=20), "the editor never rendered"

    # Open the fixture through the real picker: a root grant, then the project load. The
    # picker's submit button carries no disabled state, so a click that lands while React
    # is still settling would be swallowed exactly as the editor swallows any write in
    # flight; the type-and-click repeats until the matches arrive, the way an operator
    # clicking Open file would.
    page.click_button("Open project…")
    assert page.wait_for('document.querySelector(\'input[id$="-path"]\') !== null', timeout=20)
    opened = False
    deadline = time.monotonic() + 25
    while not opened and time.monotonic() < deadline:
        try:
            page.type('input[id$="-path"]', project.name)
        except CdpError:
            pass  # the loop below is the operator retyping and clicking again
        page.click_button("Open file")
        opened = page.wait_for(
            f"document.querySelectorAll({json.dumps(MATCH_ROWS)}).length === 2", timeout=5
        )
    assert opened, "the project's matches never reached the table"

    # Edit match 1's player through the real detail box, and apply it.
    page.click(MATCH_ROWS)
    assert page.wait_for('document.querySelector(\'input[name="player1"]\') !== null', timeout=20)
    assert page.value('input[name="player1"]') == "Ag"
    page.type('input[name="player1"]', "Agres")
    page.click_button("Apply Details")
    wait_until(
        lambda: (env.project_envelope()["matches"] or [{}])[0].get("player1") == "Agres",
        timeout=20,
        message="the edited player to reach the project",
    )

    # Save: the project has a source path (the load set it), so the save writes the file
    # back. The wait is the file itself: a load already made ``has_source_path`` true, so
    # polling that field would prove nothing about this save. The click may land while the
    # previous command is still settling -- the editor swallows a save in flight, exactly
    # as it swallows any write in flight -- so the click repeats until the file shows the
    # save, the way an operator clicking Save would.
    saved = False
    deadline = time.monotonic() + 25
    while not saved and time.monotonic() < deadline:
        page.click_button("Save")
        try:
            wait_until(
                lambda: "Agres" in project.read_text(encoding="utf-8"),
                timeout=5,
                message="the save to reach the project file",
            )
            saved = True
        except TimeoutError:
            pass
    assert saved, "the save never reached the project file"
    assert env.project_envelope()["has_source_path"] is True

    # Reload the page: the saved project comes back, and the edit survived on disk.
    page.navigate(env.base_url + "/editor")
    assert page.wait_for(
        f"document.querySelectorAll({json.dumps(MATCH_ROWS)}).length === 2", timeout=30
    ), "the reloaded editor never showed the saved matches"
    page.click(MATCH_ROWS)
    assert _wait_dom_value(page, 'input[name="player1"]', "Agres"), (
        "the edit did not survive the reload"
    )

    # Metadata Only export: the real panel plans it, the real lane runs it, the real
    # FFmpeg renders the thumbnails, and the manifest plus every sidecar land on disk.
    page.click_button("Generate Metadata Only")
    assert page.wait_for_button("Generate metadata for", timeout=20), (
        "the export plan never rendered its confirm button"
    )
    page.click_button("Generate metadata for")

    job = wait_for_export_job(env.http, timeout=180)
    assert job["state"] == "succeeded"

    manifest_path = env.vault / "exports" / "_youtube_uploads" / "manifest.json"
    assert manifest_path.is_file(), "the export never wrote its manifest"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = manifest["entries"]
    assert len(entries) == 2, "the metadata-only export did not plan both matches"
    for entry in entries:
        folder = env.vault / "exports" / entry["match_folder"]
        for name in ("youtube.json", "title.txt", "description.txt", "thumbnail.jpg", "match.json"):
            assert (folder / name).is_file(), f"{name} is missing for {entry['match_folder']}"
        assert (folder / "thumbnail.jpg").stat().st_size > 0
    # Metadata only means no footage: no clip was cut anywhere in the export root.
    assert list((env.vault / "exports").glob("_youtube_uploads/*.mp4")) == []
    # The review never touched YouTube: no read, and above all no write.
    assert env.read_client.calls == [] and env.write_client.calls == []


def test_upload_manager_local_review_writes_nothing_external(chrome, tabs, env):
    """The Upload Manager reviews the exported queue locally, and only locally.

    Legacy parity: ``_upload_review_rows`` (``tekken_vod_helper/app.py:4476``) loads the
    export's upload manifest into the review grid and ``_save_upload_matches``
    (``app.py:4620``) keeps the operator's decisions -- here a row's edited title -- in
    local files; the legacy app only talked to YouTube when an upload was actually run.
    This test exports a real manifest first (over plain HTTP, the same real service path),
    then opens ``/upload``, loads that manifest through the real picker, edits the pending
    row's title through the real DOM, saves it locally, and verifies the sidecar file on
    disk carries the edit while zero external YouTube reads or writes occurred.
    """
    video = make_test_video(env.vault / "recording.mp4")
    project = write_project_fixture(
        env.vault,
        video_path=video,
        output_dir=env.vault / "exports",
        matches=[
            {"start": 0.0, "end": 0.8, "player1": "Ag", "player2": "SPL",
             "character1": "Claudio", "character2": "Jin", "round_name": "Winners R1"},
        ],
    )

    page = tabs.open(env, "/upload")
    assert page.wait_for_button("Load Metadata Folder…", timeout=20), (
        "the Upload Manager never rendered"
    )

    # The prerequisite: a real metadata-only export, so a real manifest exists to review.
    export_metadata_via_http(env, project)
    manifest_path = env.vault / "exports" / "_youtube_uploads" / "manifest.json"
    assert manifest_path.is_file()

    # Load the export's folder through the real picker; the queue fills from the manifest.
    # The picker renders its path field while the shared-folder list is still loading, and
    # that load's completion rewrites the picker state once -- path back to empty -- so
    # typing before it lands is typing into a field about to be reset. The wait is the
    # root select carrying its option: the final state update, after which nothing
    # rewrites the path again.
    page.click_button("Load Metadata Folder…")
    assert page.wait_for(
        '(() => { const field = document.querySelector("#uploads-picker-path"); '
        'const options = document.querySelectorAll("#uploads-picker-root option"); '
        "return field !== null && options.length >= 1; })()",
        timeout=20,
    ), "the picker never finished loading its shared folders"
    page.type("#uploads-picker-path", "exports")
    # The field itself must hold exactly the typed folder before the click is sent.
    assert page.wait_for(
        'document.querySelector("#uploads-picker-path").value === "exports"', timeout=5
    ), "the path field never held the typed folder name"
    # The submit button is disabled until React holds the typed path, so waiting for it to
    # enable is a direct read of the picker's state before the click is sent.
    assert page.wait_for(
        '(() => { const button = [...document.querySelectorAll("button")].find('
        '(entry) => (entry.textContent || "").includes("Load folder")); '
        "return button !== null && !button.disabled; })()",
        timeout=10,
    ), "the Load folder button never enabled"
    page.click_button("Load folder")

    filled = page.wait_for(
        f"document.querySelectorAll({json.dumps(UPLOAD_ROWS)}).length === 1", timeout=20
    )
    if not filled:
        # Say precisely what the screen, the fields and the server all think happened.
        screen = page.evaluate(
            "[...document.querySelectorAll('[role=\"status\"], [role=\"alert\"]')]"
            ".map((element) => element.textContent || '').join(' | ')"
        )
        field_value = page.value("#uploads-picker-path")
        root_value = page.value("#uploads-picker-root")
        server_state = env.http.get("/api/v1/uploads")[2]
        # And ask the server directly whether the folder resolves at all, so a bad path in
        # the field is told apart from a server that cannot see the folder.
        try:
            direct_root = grant_root_id(env.http, env.vault)
            direct_status, _, direct_body = env.http.post(
                "/api/v1/files/grants", {"root_id": direct_root, "path": "exports"}
            )
            direct = f"{direct_status} {str(direct_body)[:120]}"
        except Exception as exc:  # noqa: BLE001 - the diagnostic must never be the failure
            direct = f"raised {exc!r}"
        raise AssertionError(
            "the upload queue never filled from the manifest; screen says: "
            f"{screen!r}; path field holds {field_value!r} under root {root_value!r}; "
            f"server review: loaded={server_state.get('loaded')!r} "
            f"rows={len(server_state.get('rows') or [])!r}; direct grant of 'exports': {direct}"
        )

    # Select the row, edit its pending title, and save it locally.
    page.click(UPLOAD_ROWS)
    title_field = "#uploads-title"
    assert page.wait_for(
        f"document.querySelector({json.dumps(title_field)}) !== null && "
        f"document.querySelector({json.dumps(title_field)}).value !== ''",
        timeout=20,
    ), "the row's edit form never filled"
    page.type(title_field, "Revised local title")

    # The row saved locally and nothing pending is the workspace's answer. The click may
    # land while the previous command is still settling -- the screen swallows a write in
    # flight, exactly as it swallows any write in flight -- so the click repeats until the
    # row shows the save, the way an operator clicking Save would.
    def saved_locally() -> Optional[dict]:
        body = env.http.get("/api/v1/uploads")[2]
        if (
            body.get("loaded")
            and body["counts"]["dirty"] == 0
            and body["rows"]
            and body["rows"][0].get("saved_locally")
        ):
            return body
        return None

    review = None
    deadline = time.monotonic() + 30
    while review is None and time.monotonic() < deadline:
        page.click_button("Save This Entry")
        try:
            review = wait_until(saved_locally, timeout=5, message="the row to be saved locally")
        except TimeoutError:
            pass
    assert review is not None, "the save never reached the local metadata"
    assert review["rows"][0]["saved_locally"] is True

    # The edit is on disk in the row's own metadata file: local review wrote local files.
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["entries"][0]
    sidecar = env.vault / "exports" / entry["match_folder"] / "youtube.json"
    saved_metadata = json.loads(sidecar.read_text(encoding="utf-8"))
    assert saved_metadata["title"] == "Revised local title"

    # Zero external writes -- and zero reads either: the whole review stayed local.
    assert env.write_client.calls == [], "a local review must never write to YouTube"
    assert env.read_client.calls == [], "a local review must never read the channel"


def test_launcher_exit_with_parent_frees_api_and_overlay_ports(tmp_path):
    """The launcher's ``--exit-with-parent`` promise, verified end to end.

    Legacy parity: the desktop shell holds the launcher's standard input open for its whole
    life, so when that pipe closes for any reason -- the app quit, crashed or was killed --
    the server stops instead of outliving its parent, taking the overlay listener on its
    fixed port with it (``tekken_vod_helper/launcher.py``, ``_exit_with_parent``; the
    listener itself is the legacy ``_start_overlay_server`` contract at
    ``tekken_vod_helper/app.py:2070``). This test spawns the real launcher as a real
    subprocess, bootstraps its one-use credential, starts the overlay listener on its real
    port, closes the stdin pipe, and verifies the backend exits promptly with status 0 and
    frees both the API port and the overlay port.
    """
    wait_port_free(OVERLAY_PORT, timeout=30)
    data_dir = tmp_path / "launcher-data"
    vault = tmp_path / "launcher-vault"
    data_dir.mkdir(parents=True, exist_ok=True)
    vault.mkdir(parents=True, exist_ok=True)

    environment = dict(os.environ)
    environment["TVH_FRONTEND_DIST"] = str(find_frontend_dist())
    process = subprocess.Popen(
        [
            sys.executable, "-m", "tekken_vod_helper.launcher",
            "--no-browser", "--exit-with-parent", "--port", "0",
            "--data-dir", str(data_dir), "--allowed-root", str(vault),
        ],
        cwd=str(REPO_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=environment,
        text=True,
    )
    lines: list[str] = []

    def pump() -> None:
        try:
            for line in process.stdout:
                lines.append(line)
        except (OSError, ValueError):
            pass

    threading.Thread(target=pump, daemon=True).start()
    try:
        open_line = wait_until(
            lambda: next((line for line in lines if "open: http://" in line), None),
            timeout=60,
            message="the launcher to print its sign-in address",
        )
        address = urlparse(open_line.split("open: ", 1)[1].strip())
        api_port = address.port
        token = parse_qs(address.query)["token"][0]
        assert api_port is not None and api_port != OVERLAY_PORT

        # Bootstrap the real one-use credential and start the real overlay listener.
        session = Http(f"http://127.0.0.1:{api_port}")
        session.bootstrap(token)
        status, _, body = session.get("/api/v1/overlay")
        assert status == 200 and body["status"]["running"] is False
        status, _, body = session.post(
            "/api/v1/overlay/start", {"expected_revision": body["revision"]}
        )
        assert status == 200 and body["status"]["running"] is True
        wait_port_open(OVERLAY_PORT, timeout=10)

        connection = http.client.HTTPConnection("127.0.0.1", OVERLAY_PORT, timeout=5)
        try:
            connection.request("GET", "/state.json")
            response = connection.getresponse()
            assert response.status == 200, "the overlay listener did not serve state.json"
            response.read()
        finally:
            connection.close()

        # Close the pipe the desktop shell would have held open: the server must stop.
        process.stdin.close()
        return_code = process.wait(timeout=30)
        assert return_code == 0, f"the launcher exited with {return_code}"

        # Both ports are free again: the API port and the overlay's fixed port.
        wait_port_free(api_port, timeout=15)
        wait_port_free(OVERLAY_PORT, timeout=15)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        try:
            process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.stdout.close()
        except (OSError, ValueError):
            pass