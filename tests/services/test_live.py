"""Packet 16b — the live overlay and OBS service, with complete password redaction.

Everything here drives :mod:`tekken_vod_helper.services.live` and the hardened
:class:`tekken_vod_helper.overlay_server.OverlayServer`. The overlay checks bind a real
loopback socket on an ephemeral port and read it back over HTTP; every other check uses
in-process fakes. No check touches an external host, none imports
``tekken_vod_helper.app`` in-process, and none sleeps.

The contract these checks hold to:

* ``start_overlay`` reports a taken port as ``OverlayStatus(running=False, error=
  "overlay_port_conflict")`` without raising, retrying after the conflict clears
  succeeds, and every other start failure collapses to ``overlay_start_failed`` whose
  text is fixed -- never the OS message, which quotes addresses and paths.
* ``stop_overlay`` is idempotent, releases the listening socket (the port rebinds), and
  the service owns shutdown as a context manager; the overlay serves ``state.json``
  byte-exact to ``OverlayState.to_dict()`` under ``json.dumps(indent=2)`` with no-cache
  headers while running.
* ``write_state`` publishes atomically: a failed ``os.replace`` leaves the previous
  ``state.json`` intact, records no history line, and leaves no temp file behind.
* ``swap_players`` trades name, score and team (country stays put), publishes, and
  returns the swapped characters; ``reset_scores`` zeroes both scores and publishes.
* ``check_obs`` translates every OBS failure -- ObsError or otherwise -- into
  ``connected=False`` with fixed text, and never lets the password appear in any
  returned ``message`` or ``timecode``: not from an error comment crafted so that
  deleting the password re-forms it ("hunhunter2ter2" minus "hunter2" is "hunter2"),
  and not through a server-supplied timecode, which must pass a strict format gate or
  is re-derived from the duration.
* ``capture_match`` keeps the legacy timing priority -- active unpaused OBS, then a
  loaded VOD with a playhead time, then a 0:00 draft -- enforces the 0.25 s
  near-duplicate rule outside drafts (drafts may stack), fills the previous match's
  unset end, and carries the same redaction through ``obs_message``.
* ``redacted_obs_settings`` returns exactly host/port/has_password; the value types are
  frozen; ``live.py`` imports only the standard library, models, util, overlay_server
  and obs_client; it imports headless with Tk/VLC/customtkinter/ImageTk and the HTTP
  stack blocked, never reaches ``app`` or ``server``, and keeps no module-level
  mutable state.
"""

import ast
import dataclasses
import errno
import json
import os
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from tekken_vod_helper.models import MatchSegment, ObsSettings, OverlayState, ProjectState
from tekken_vod_helper.obs_client import ObsError
from tekken_vod_helper.overlay_server import OverlayServer
from tekken_vod_helper.services import live as live_module
from tekken_vod_helper.services.live import (
    CapturedMatchResult,
    LiveError,
    LiveService,
    OverlayStatus,
    ObsConnectionStatus,
    normalize_accent_color,
    normalize_opacity,
    redacted_obs_settings,
)
from tekken_vod_helper.util import seconds_to_timestamp

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The GUI dependencies a headless service import must never need (the same list as
#: tests/services/test_projects.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: a service has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")

#: A password string unmistakable inside any message, so a leak cannot slip past.
PASSWORD = "hunter2"

#: Round-1 review case: with PASSWORD as the password, this crafted text *becomes*
#: the password when the password is deleted from it exactly once.
CRAFTED_REJOIN = "hun" + PASSWORD + "ter2"


# --------------------------------------------------------------------- helpers/fakes


def _free_port():
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


def _static_dir(tmp_path):
    static = tmp_path / "static"
    static.mkdir(exist_ok=True)
    (static / "index.html").write_text("<!doctype html><title>overlay</title>", encoding="utf-8")
    return static


def _service(tmp_path, port=None, **overrides):
    kwargs = {
        "history_dir": tmp_path / "history",
        "runtime_dir": tmp_path / "runtime",
    }
    kwargs.update(overrides)
    return LiveService(_static_dir(tmp_path), port=_free_port() if port is None else port, **kwargs)


def _fetch(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read(), response.headers


def _published(service):
    runtime_dir = service._server.runtime_dir
    return json.loads((runtime_dir / "state.json").read_text(encoding="utf-8"))


class ObsStatusStub:
    def __init__(self, active=False, paused=False, duration_seconds=0.0, timecode=""):
        self.active = active
        self.paused = paused
        self.duration_seconds = duration_seconds
        self.timecode = timecode


class RecordingObsClient:
    """Stand-in client returning one scripted status or raising one scripted error."""

    def __init__(self, behaviour):
        self._behaviour = behaviour

    def get_record_status(self):
        if isinstance(self._behaviour, BaseException):
            raise self._behaviour
        return self._behaviour


class ObsFactory:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    def __call__(self, settings):
        self.calls.append(settings)
        return RecordingObsClient(self.behaviour)


def _obs_service(tmp_path, behaviour, **overrides):
    factory = ObsFactory(behaviour)
    service = _service(tmp_path, obs_client_factory=factory, **overrides)
    return service, factory


class FakeServer:
    """OverlayServer stand-in exercising the factory contract without a socket."""

    def __init__(self, static_dir, port=1337, history_dir=None, runtime_dir=None):
        self.static_dir = static_dir
        self.port = port
        self.history_dir = history_dir
        self.runtime_dir = runtime_dir
        self.httpd = None
        self.published = []
        self.starts = 0
        self.stops = 0

    @property
    def url(self):
        return "http://127.0.0.1:{}".format(self.port)

    def start(self):
        self.starts += 1
        self.httpd = object()

    def stop(self):
        self.stops += 1
        self.httpd = None

    def write_state(self, state):
        self.published.append(state)


class FlakyServer(FakeServer):
    """Refuses the first N starts with a real EADDRINUSE, then binds."""

    def __init__(self, *args, conflicts=1, **kwargs):
        super().__init__(*args, **kwargs)
        self.conflicts = conflicts

    def start(self):
        if self.conflicts > 0:
            self.conflicts -= 1
            raise OSError(errno.EADDRINUSE, "Address already in use")
        super().start()


class RaisingServer(FakeServer):
    def __init__(self, *args, exc=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._exc = exc or OSError(errno.EACCES, "permission denied: /home/operator/secret")

    def start(self):
        raise self._exc


def _server_service(tmp_path, server):
    return LiveService(
        _static_dir(tmp_path),
        port=1337,
        history_dir=tmp_path / "history",
        runtime_dir=tmp_path / "runtime",
        overlay_server_factory=lambda static_dir, **kwargs: server,
    )


# ------------------------------------------------------- real loopback HTTP behaviour


def test_overlay_serves_state_json_with_the_exact_json_shape(tmp_path):
    service = _service(tmp_path)
    try:
        status = service.start_overlay()
        assert status.running and status.error is None
        state = ProjectState()
        applied = service.apply_overlay(
            state,
            OverlayState(description="Basement Brawl", p1name="Alice", p1score=2,
                         p2name="Bob", p2score=1),
        )
        body, headers = _fetch(status.url + "/state.json")
        assert body.decode("utf-8") == json.dumps(applied.to_dict(), indent=2)
        assert json.loads(body) == {
            "description": "Basement Brawl",
            "subtitle": "",
            "p1name": "Alice",
            "p1country": "",
            "p1score": 2,
            "p1team": "",
            "p2name": "Bob",
            "p2country": "",
            "p2score": 1,
            "p2team": "",
            "font": "Bahnschrift",
            "accent_color": "#f3135e",
            "opacity": 1.0,
        }
        cache_control = headers["Cache-Control"]
        assert "no-store" in cache_control and "no-cache" in cache_control and "max-age=0" in cache_control
        assert headers["Pragma"] == "no-cache"
        assert headers["Expires"] == "0"
    finally:
        service.stop_overlay()


def test_overlay_serves_static_assets_read_only(tmp_path):
    service = _service(tmp_path)
    try:
        status = service.start_overlay()
        body, _headers = _fetch(status.url + "/index.html")
        assert body.decode("utf-8") == "<!doctype html><title>overlay</title>"
    finally:
        service.stop_overlay()


def test_port_conflict_is_reported_without_raising_and_retries_cleanly(tmp_path):
    port = _free_port()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", port))
    blocker.listen(1)
    service = _service(tmp_path, port=port)
    try:
        status = service.start_overlay()
        assert status.running is False
        assert status.url is None
        assert status.port == port
        assert status.error == "overlay_port_conflict"
        assert "/" not in status.error  # a code, not the OS text
        assert service.overlay_status() == status

        blocker.close()
        retry = service.start_overlay()
        assert retry.running and retry.error is None
        body, _headers = _fetch(retry.url + "/state.json")
        assert json.loads(body) == OverlayState().to_dict()
    finally:
        blocker.close()
        service.stop_overlay()


def test_stop_overlay_releases_the_listening_socket(tmp_path):
    port = _free_port()
    service = _service(tmp_path, port=port)
    status = service.start_overlay()
    assert status.running
    service.stop_overlay()
    service.stop_overlay()  # idempotent
    after = service.overlay_status()
    assert after.running is False and after.url is None and after.error is None
    rebind = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    rebind.bind(("127.0.0.1", port))  # a lingering listener would raise EADDRINUSE here
    rebind.close()
    with pytest.raises(urllib.error.URLError):
        _fetch(status.url + "/state.json")


def test_overlay_server_start_and_stop_are_idempotent_directly(tmp_path):
    server = OverlayServer(_static_dir(tmp_path), port=_free_port(),
                           history_dir=tmp_path / "h", runtime_dir=tmp_path / "r")
    server.stop()  # stop before start is a no-op
    server.start()
    port = server.httpd.server_address[1]
    server.start()  # a second start keeps the first listener
    assert server.httpd.server_address[1] == port
    server.stop()
    server.stop()
    assert server.httpd is None and server.thread is None
    server.start()  # rebinding the same instance after stop works
    assert server.httpd is not None
    server.stop()


def test_context_manager_owns_startup_and_shutdown(tmp_path):
    service = _service(tmp_path)
    with service as entered:
        assert entered is service
        assert service.overlay_status().running
    assert service.overlay_status().running is False
    service.stop_overlay()  # and exiting is not the one chance to shut down

    with pytest.raises(RuntimeError):
        with _service(tmp_path) as inner:
            assert inner.overlay_status().running
            raise RuntimeError("boom")
    assert service.overlay_status().running is False


# ----------------------------------------------------------------- start failure codes


def test_non_conflict_oserror_start_collapses_to_a_fixed_code(tmp_path):
    server = RaisingServer(_static_dir(tmp_path))
    service = _server_service(tmp_path, server)
    status = service.start_overlay()
    assert status.running is False
    assert status.error == "overlay_start_failed"
    assert "/" not in status.error and "secret" not in status.error


def test_unexpected_start_exception_collapses_to_the_same_fixed_code(tmp_path):
    server = RaisingServer(_static_dir(tmp_path), exc=RuntimeError("OBS path /home/operator/x"))
    service = _server_service(tmp_path, server)
    status = service.start_overlay()
    assert (status.running, status.error) == (False, "overlay_start_failed")


def test_start_retry_after_a_conflict_clears_the_error(tmp_path):
    server = FlakyServer(_static_dir(tmp_path))
    service = _server_service(tmp_path, server)
    first = service.start_overlay()
    assert (first.running, first.error) == (False, "overlay_port_conflict")
    second = service.start_overlay()
    assert second.running and second.error is None
    assert service.overlay_status().running


def test_status_before_any_start_attempt_reports_stopped_and_no_error(tmp_path):
    service = _server_service(tmp_path, FakeServer(_static_dir(tmp_path), port=1337))
    status = service.overlay_status()
    assert status == OverlayStatus(running=False, url=None, port=1337, error=None)


# ---------------------------------------------------------------- atomic state.json


def test_publication_goes_through_a_unique_temp_file_and_replace(tmp_path, monkeypatch):
    server = OverlayServer(_static_dir(tmp_path), port=0,
                           history_dir=tmp_path / "h", runtime_dir=tmp_path / "r")
    seen = []
    real_replace = os.replace

    def spying_replace(src, dst):
        seen.append((os.path.basename(str(src)), str(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spying_replace)
    server.write_state(OverlayState(p1name="Alice"))
    assert len(seen) == 1
    temp_name, target = seen[0]
    assert temp_name.startswith("state.json-") and temp_name != "state.json"
    assert target.endswith(os.path.join("r", "state.json"))


def test_failed_replace_leaves_previous_state_intact_and_no_temp_file(tmp_path, monkeypatch):
    runtime = tmp_path / "r"
    server = OverlayServer(_static_dir(tmp_path), port=0, history_dir=tmp_path / "h", runtime_dir=runtime)
    server.write_state(OverlayState(p1name="First"))

    def refuse(_src, _dst):
        raise OSError(errno.EIO, "replace refused")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        server.write_state(OverlayState(p1name="Second"))

    text = (runtime / "state.json").read_text(encoding="utf-8")
    assert '"p1name": "First"' in text and "Second" not in text
    assert [path.name for path in runtime.iterdir()] == ["state.json"]  # no temp leftover
    history_files = list((tmp_path / "h").glob("overlay-*.jsonl"))
    assert len(history_files) == 1
    assert len(history_files[0].read_text(encoding="utf-8").splitlines()) == 1


def test_service_publishes_through_the_atomic_path(tmp_path, monkeypatch):
    service = _service(tmp_path)
    runtime = service._server.runtime_dir
    state = ProjectState()
    service.apply_overlay(state, OverlayState(p1name="Alice"))

    def refuse(_src, _dst):
        raise OSError(errno.EIO, "replace refused")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        service.apply_overlay(state, OverlayState(p1name="Bob"))
    assert '"p1name": "Alice"' in (runtime / "state.json").read_text(encoding="utf-8")
    assert [path.name for path in runtime.iterdir() if path.suffix == ".tmp"] == []


# ----------------------------------------------------------------- apply/swap/reset


def test_apply_overlay_normalizes_and_publishes(tmp_path):
    service = _service(tmp_path)
    state = ProjectState(players=["Existing"], characters=["King"], player_characters={"cara": "Jin"})
    supplied = OverlayState(description="  Basement Brawl  ", subtitle="  Winners Final  ",
                            p1name="  Alice  ", p2name="  Bob  ", p1score=2, p2score=1,
                            font="  ", accent_color="#AABBCC", opacity=0.55)
    applied = service.apply_overlay(state, supplied, character1=" Jin ", character2="Lili")

    assert applied.description == "Basement Brawl" and applied.subtitle == "Winners Final"
    assert applied.p1name == "Alice" and applied.p2name == "Bob"
    assert applied.font == "Bahnschrift" and applied.accent_color == "#aabbcc"
    assert applied.opacity == 0.55
    assert supplied.p1name == "  Alice  "  # the caller's object is never mutated
    assert state.overlay is applied
    assert state.players == ["Alice", "Bob", "Existing"]
    assert state.characters == ["Jin", "King", "Lili"]
    assert state.player_characters == {"cara": "Jin", "alice": "Jin", "bob": "Lili"}
    assert _published(service) == applied.to_dict()


def test_apply_overlay_refuses_structurally_invalid_state(tmp_path):
    service = _service(tmp_path)
    state = ProjectState()
    for bad in (OverlayState(p1score="abc"), OverlayState(p2score=None), {"p1name": "dict"}, None):
        with pytest.raises(LiveError) as caught:
            service.apply_overlay(state, bad)
        assert (caught.value.code, caught.value.status) == ("invalid_overlay_state", 422)
        assert "/" not in caught.value.message
    assert state.matches == []


def test_swap_players_swaps_publishes_and_preserves_characters(tmp_path):
    service = _service(tmp_path)
    state = ProjectState()
    service.apply_overlay(
        state,
        OverlayState(p1name="Alice", p2name="Bob", p1score=2, p2score=1,
                     p1team="Red", p2team="Blue", p1country="CA", p2country="US"),
        character1="Jin", character2="King",
    )
    applied, new1, new2 = service.swap_players(state, character1="Jin", character2="King")

    assert (applied.p1name, applied.p2name) == ("Bob", "Alice")
    assert (applied.p1score, applied.p2score) == (1, 2)
    assert (applied.p1team, applied.p2team) == ("Blue", "Red")
    assert (applied.p1country, applied.p2country) == ("CA", "US")  # legacy never swapped countries
    assert (new1, new2) == ("King", "Jin")
    assert state.overlay is applied
    published = _published(service)
    assert published["p1name"] == "Bob" and published["p1team"] == "Blue" and published["p1score"] == 1
    assert state.player_characters == {"bob": "King", "alice": "Jin"}


def test_reset_scores_zeroes_both_sides_and_publishes(tmp_path):
    service = _service(tmp_path)
    state = ProjectState()
    service.apply_overlay(state, OverlayState(p1name="Alice", p2name="Bob", p1score=3, p2score=2,
                                              subtitle="Grand Final", description="Event"))
    reset = service.reset_scores(state)
    assert (reset.p1score, reset.p2score) == (0, 0)
    assert reset.p1name == "Alice" and reset.subtitle == "Grand Final"
    published = _published(service)
    assert published["p1score"] == 0 and published["p2score"] == 0
    assert published["p1name"] == "Alice" and published["description"] == "Event"


def test_reset_scores_keeps_character_memory_untouched(tmp_path):
    service = _service(tmp_path)
    state = ProjectState()
    service.apply_overlay(state, OverlayState(p1name="Alice", p2name="Bob"), character1="Jin", character2="King")
    service.reset_scores(state)
    assert state.player_characters == {"alice": "Jin", "bob": "King"}


# ---------------------------------------------------------------------- check_obs


def test_check_obs_reports_an_active_recording(tmp_path):
    service, factory = _obs_service(tmp_path, ObsStatusStub(active=True, duration_seconds=125.4567,
                                                            timecode="0:02:05.457"))
    settings = ObsSettings(password=PASSWORD)
    status = service.check_obs(settings)
    assert factory.calls == [settings]
    assert status == ObsConnectionStatus(True, True, False, 125.4567, "0:02:05.457",
                                         "Recording 0:02:05.457")
    assert PASSWORD not in status.message and PASSWORD not in status.timecode


def test_check_obs_reports_connected_but_idle(tmp_path):
    service, _factory = _obs_service(tmp_path, ObsStatusStub(active=False))
    status = service.check_obs(ObsSettings())
    assert (status.connected, status.recording, status.paused) == (True, False, False)
    assert status.message == "Connected, not recording"
    assert status.timecode == seconds_to_timestamp(0.0)


def test_check_obs_reports_a_paused_recording_as_not_capturable(tmp_path):
    service, _factory = _obs_service(tmp_path, ObsStatusStub(active=True, paused=True,
                                                             duration_seconds=60.0,
                                                             timecode="0:01:00.000"))
    status = service.check_obs(ObsSettings(password=PASSWORD))
    assert status.connected and status.paused and not status.recording
    assert status.message == "Recording paused"


def test_check_obs_translates_obs_error_to_fixed_clean_text(tmp_path):
    service, _factory = _obs_service(tmp_path, ObsError("OBS requires a valid password: " + PASSWORD))
    status = service.check_obs(ObsSettings(password=PASSWORD))
    assert status == ObsConnectionStatus(False, False, False, 0.0, seconds_to_timestamp(0.0),
                                         "OBS rejected the recording status request.")
    assert PASSWORD not in status.message and PASSWORD not in status.timecode


def test_check_obs_survives_a_rejoined_password_in_an_error_comment(tmp_path):
    # Round-1 review case: ".replace(password, '')" on this text yields the password itself.
    service, _factory = _obs_service(tmp_path, ObsError("auth failed: " + CRAFTED_REJOIN))
    status = service.check_obs(ObsSettings(password=PASSWORD))
    assert status.connected is False
    assert PASSWORD not in status.message
    assert CRAFTED_REJOIN not in status.message
    assert "/" not in status.message and "\\" not in status.message


def test_check_obs_translates_unexpected_errors_too(tmp_path):
    service, _factory = _obs_service(tmp_path, RuntimeError("ws://evil " + CRAFTED_REJOIN))
    status = service.check_obs(ObsSettings(password=PASSWORD))
    assert (status.connected, status.recording) == (False, False)
    assert PASSWORD not in status.message and status.message == "OBS is not reachable with those settings."


def test_check_obs_rejects_a_foreign_timecode_and_re_derives_it(tmp_path):
    service, _factory = _obs_service(tmp_path, ObsStatusStub(active=True, duration_seconds=42.5,
                                                             timecode="see /home/operator/Videos/x"))
    status = service.check_obs(ObsSettings())
    assert status.timecode == seconds_to_timestamp(42.5)
    assert status.message == "Recording " + seconds_to_timestamp(42.5)


def test_check_obs_rejects_a_timecode_holding_the_password(tmp_path):
    service, _factory = _obs_service(tmp_path, ObsStatusStub(active=True, duration_seconds=5.0,
                                                             timecode="0:00:05." + PASSWORD))
    status = service.check_obs(ObsSettings(password=PASSWORD))
    assert status.timecode == seconds_to_timestamp(5.0)
    assert PASSWORD not in status.message and PASSWORD not in status.timecode


def test_check_obs_guards_a_password_shaped_like_a_timecode(tmp_path):
    # A regex-legal timecode that *is* the password still never goes out.
    tricky = "0:02:05"
    service, _factory = _obs_service(tmp_path, ObsStatusStub(active=True, duration_seconds=4000.0,
                                                             timecode=tricky))
    status = service.check_obs(ObsSettings(password=tricky))
    assert status.timecode == seconds_to_timestamp(4000.0)
    assert tricky not in status.timecode and tricky not in status.message


def test_check_obs_sanitizes_a_nonsense_duration(tmp_path):
    service, _factory = _obs_service(tmp_path, ObsStatusStub(active=True, duration_seconds=float("nan"),
                                                             timecode="bogus " + CRAFTED_REJOIN))
    status = service.check_obs(ObsSettings())
    assert status.duration_seconds == 0.0
    assert status.timecode == seconds_to_timestamp(0.0)


def test_check_obs_falls_back_to_empty_when_the_password_is_inside_the_replacement(tmp_path):
    # Round-2 review P1: a single-letter password like "e" lives both in the fixed
    # success text and in "[redacted]" itself, so the seal must be judged on the value
    # actually returned, not on the name of the replacement.
    service, _factory = _obs_service(tmp_path, ObsStatusStub(active=True, duration_seconds=30.0,
                                                             timecode="0:00:30"))
    status = service.check_obs(ObsSettings(password="e"))
    assert status.connected and status.recording
    assert status.message == ""  # "Recording 0:00:30" holds "e", and so does "[redacted]"
    assert "e" not in status.message and "e" not in status.timecode
    assert status.timecode == "0:00:30"  # a digits-only timecode is untouched by the seal


def test_check_obs_error_text_seals_too_when_the_password_is_a_letter_in_it(tmp_path):
    service, _factory = _obs_service(tmp_path, ObsError("auth failed: " + CRAFTED_REJOIN))
    status = service.check_obs(ObsSettings(password="e"))
    assert status.connected is False and status.recording is False
    assert status.message == ""
    assert "e" not in status.message
    assert status.timecode == seconds_to_timestamp(0.0) and "e" not in status.timecode


# -------------------------------------------------------------------- capture_match


def _capture_service(tmp_path, behaviour):
    return _obs_service(tmp_path, behaviour)


def test_capture_match_prefers_an_active_obs_recording(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, duration_seconds=125.4567,
                                                                 timecode="0:02:05.457"))
    state = ProjectState(matches=[MatchSegment(start=10.0)], video_path="C:/Vods/event.mkv")
    result = service.capture_match(
        state,
        obs_settings=ObsSettings(password=PASSWORD),
        current_vod_time=999.0,
        character1="Jin",
        character2="King",
    )
    assert result.source == "OBS"
    assert result.match.start == 125.457 and result.match.end is None
    assert result.obs_message == "Recording 0:02:05.457"
    assert state.matches[0].end == 125.457  # the unset previous end was filled
    assert result.match.player1 == "" and result.match.player2 == ""  # overlay was empty
    assert state.players == [] and state.characters == ["Jin", "King"]
    assert [item.start for item in state.matches] == [10.0, 125.457]


def test_capture_match_names_and_remembers_the_overlay_pair(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, duration_seconds=30.0,
                                                                 timecode="0:00:30.000"))
    state = ProjectState()
    service.apply_overlay(state, OverlayState(p1name="Alice", p2name="Bob", subtitle="Winners Final"),
                          character1="Jin", character2="King")
    result = service.capture_match(state, character1="Jin", character2="King")
    assert result.match.player1 == "Alice" and result.match.player2 == "Bob"
    assert result.match.character1 == "Jin" and result.match.character2 == "King"
    assert result.match.round_name == "Winners Final"
    assert state.players == ["Alice", "Bob"]
    assert state.player_characters == {"alice": "Jin", "bob": "King"}


def test_capture_match_falls_back_to_a_loaded_vod_when_obs_is_idle(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=False))
    state = ProjectState(video_path="/vods/event.mkv")
    result = service.capture_match(state, current_vod_time=300.1234)
    assert result.source == "loaded VOD"
    assert result.match.start == 300.123 and result.match.end is None
    assert result.obs_message == "Connected, not recording"


def test_capture_match_falls_back_to_a_loaded_vod_when_obs_errors(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsError("boom " + CRAFTED_REJOIN))
    state = ProjectState(video_path="/vods/event.mkv")
    result = service.capture_match(state, obs_settings=ObsSettings(password=PASSWORD),
                                   current_vod_time=45.0)
    assert result.source == "loaded VOD" and result.match.start == 45.0
    assert PASSWORD not in result.obs_message and CRAFTED_REJOIN not in result.obs_message


def test_capture_match_seals_a_password_bearing_obs_timecode(tmp_path):
    # Round-2 review P2: the timecode-holding-the-password case through
    # capture_match itself -- OBS timing must stay selected while the seal keeps the
    # password out of obs_message.
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, duration_seconds=5.0,
                                                                 timecode="0:00:05." + PASSWORD))
    state = ProjectState()
    result = service.capture_match(state, obs_settings=ObsSettings(password=PASSWORD))
    assert result.source == "OBS"
    assert result.match.start == 5.0 and result.match.end is None
    assert PASSWORD not in result.obs_message
    assert result.obs_message == "Recording " + seconds_to_timestamp(5.0)


def test_capture_match_obs_message_sealed_when_password_inside_replacement(tmp_path):
    # Round-2 review P1, capture side: password "e" is inside "Recording ...",
    # inside "[redacted]", and inside the fixed error text, so obs_message must come
    # back sealed on its final value while the OBS clock is still chosen.
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, duration_seconds=30.0,
                                                                 timecode="0:00:30"))
    state = ProjectState()
    result = service.capture_match(state, obs_settings=ObsSettings(password="e"))
    assert result.source == "OBS" and result.match.start == 30.0
    assert "e" not in result.obs_message


def test_capture_match_paused_obs_still_uses_the_vod(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, paused=True,
                                                                 duration_seconds=500.0))
    state = ProjectState(video_path="/vods/event.mkv")
    result = service.capture_match(state, current_vod_time=12.0)
    assert result.source == "loaded VOD" and result.match.start == 12.0


def test_capture_match_drafts_at_zero_and_drafts_may_stack(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsError("no OBS " + PASSWORD))
    state = ProjectState()
    first = service.capture_match(state, obs_settings=ObsSettings(password=PASSWORD),
                                  character1="Asuka", character2="Lili")
    second = service.capture_match(state, obs_settings=ObsSettings(password=PASSWORD),
                                   character1="Asuka", character2="Lili")
    assert first.source == second.source == "draft"
    assert (first.match.start, first.match.end) == (0.0, 0.0)
    assert [(item.start, item.end) for item in state.matches] == [(0.0, 0.0), (0.0, 0.0)]
    assert state.matches[0].character1 == "Asuka" and state.matches[0].character2 == "Lili"
    assert PASSWORD not in first.obs_message


def test_capture_match_uses_project_obs_settings_when_none_is_given(tmp_path):
    service, factory = _capture_service(tmp_path, ObsStatusStub(active=False))
    state = ProjectState()
    state.obs.password = PASSWORD
    service.capture_match(state)
    assert factory.calls == [state.obs]


def test_capture_match_refuses_a_near_duplicate_start(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, duration_seconds=10.1,
                                                                 timecode="0:00:10.100"))
    state = ProjectState(matches=[MatchSegment(start=10.0)])
    with pytest.raises(LiveError) as caught:
        service.capture_match(state)
    assert (caught.value.code, caught.value.status) == ("match_duplicate_start", 409)
    assert caught.value.message == "A match start is already close to this time."
    assert len(state.matches) == 1 and state.matches[0].end is None


def test_capture_match_allows_a_start_exactly_at_the_duplicate_window(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, duration_seconds=10.25))
    state = ProjectState(matches=[MatchSegment(start=10.0)])
    result = service.capture_match(state)
    assert result.source == "OBS" and len(state.matches) == 2


def test_capture_match_only_fills_an_unset_previous_end(tmp_path):
    service, _factory = _capture_service(tmp_path, ObsStatusStub(active=True, duration_seconds=50.0))
    closed = MatchSegment(start=10.0, end=20.0)
    state = ProjectState(matches=[closed])
    service.capture_match(state)
    assert closed.end == 20.0  # an already-closed set stays closed
    assert state.matches[1].start == 50.0


# ------------------------------------------------------------------ redaction surface


def test_redacted_obs_settings_returns_only_host_port_and_has_password():
    settings = ObsSettings(host="192.168.1.5", port=4456, password=PASSWORD)
    assert redacted_obs_settings(settings) == {"host": "192.168.1.5", "port": 4456, "has_password": True}
    assert redacted_obs_settings(ObsSettings()) == {"host": "127.0.0.1", "port": 4455, "has_password": False}
    assert LiveService.redacted_obs_settings(settings) == {
        "host": "192.168.1.5", "port": 4456, "has_password": True,
    }
    assert PASSWORD not in repr(redacted_obs_settings(settings))


# ------------------------------------------------------------------ pure normalizers


def test_normalize_accent_color_follows_the_legacy_rule():
    assert normalize_accent_color("#F3135E") == "#f3135e"
    assert normalize_accent_color("  #a1B2C3 ") == "#a1b2c3"
    assert normalize_accent_color("#fff") == "#f3135e"
    assert normalize_accent_color("rebeccapurple") == "#f3135e"
    assert normalize_accent_color(None) == "#f3135e"
    assert normalize_accent_color("#12345g") == "#f3135e"


def test_normalize_opacity_returns_a_fraction_from_the_ui_percent_scale():
    assert normalize_opacity("55%") == 0.55
    assert normalize_opacity("55") == 0.55
    assert normalize_opacity(55) == 0.55
    assert normalize_opacity(55.5) == 0.555
    assert normalize_opacity(150) == 1.0
    assert normalize_opacity(-5) == 0.0
    assert normalize_opacity("0") == 0.0
    assert normalize_opacity("100") == 1.0
    assert normalize_opacity(None) == 1.0
    assert normalize_opacity("opaque") == 1.0
    assert 0.0 <= normalize_opacity(33.3) <= 1.0


# ----------------------------------------------------------------------- type shapes


def test_the_value_types_are_frozen():
    for value, field, replacement in (
        (OverlayStatus(True, "u", 1, None), "running", False),
        (OverlayStatus(True, "u", 1, None), "error", "x"),
        (ObsConnectionStatus(True, True, False, 1.0, "t", "m"), "duration_seconds", 2.0),
        (ObsConnectionStatus(True, True, False, 1.0, "t", "m"), "message", "m2"),
        (CapturedMatchResult(match=MatchSegment(start=0.0), source="draft", obs_message=""),
         "source", "OBS"),
        (CapturedMatchResult(match=MatchSegment(start=0.0), source="draft", obs_message=""),
         "obs_message", "x"),
    ):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, field, replacement)
    for value in (OverlayStatus(True, "u", 1, None),
                  ObsConnectionStatus(True, True, False, 1.0, "t", "m"),
                  CapturedMatchResult(match=MatchSegment(start=0.0), source="draft", obs_message="")):
        assert dataclasses.is_dataclass(value)


def test_the_error_carries_a_code_a_status_and_the_message():
    error = LiveError(409, "match_duplicate_start", "A match start is already close to this time.")
    assert (error.code, error.status, error.message) == (
        "match_duplicate_start", 409, "A match start is already close to this time.")
    assert str(error) == error.message
    assert isinstance(error, Exception)


def test_the_frozen_code_vocabulary_is_complete():
    assert live_module.OVERLAY_PORT_CONFLICT == "overlay_port_conflict"
    assert live_module.OVERLAY_START_FAILED == "overlay_start_failed"
    assert live_module.OBS_UNAVAILABLE == "obs_unavailable"
    assert live_module.MATCH_DUPLICATE_START == "match_duplicate_start"
    assert live_module.INVALID_OVERLAY_STATE == "invalid_overlay_state"


# ---------------------------------------------------------------- structural checks


def test_the_service_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(live_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(
            value, (LiveService, LiveError, OverlayServer, live_module.ObsClient) + locks
        ), "{} is module-level state".format(name)
        assert not isinstance(value, (dict, list, set)), (
            "{} is a mutable module-level container".format(name)
        )
    assert callable(LiveService)


def _imported_modules():
    tree = ast.parse(Path(live_module.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module)
    return imported


def test_the_service_imports_only_the_allowed_set_of_modules():
    imported = _imported_modules()
    allowed = {
        "__future__",
        "dataclasses",
        "errno",
        "re",
        "typing",
        "tekken_vod_helper.models",
        "tekken_vod_helper.obs_client",
        "tekken_vod_helper.overlay_server",
        "tekken_vod_helper.util",
    }
    assert "tekken_vod_helper.overlay_server" in imported
    assert "tekken_vod_helper.obs_client" in imported
    assert "tekken_vod_helper.util" in imported
    assert sorted(imported - allowed) == []


def test_the_service_never_imports_the_controller_or_the_http_layer():
    imported = _imported_modules()
    for module in imported:
        assert module != "tekken_vod_helper.app" and not module.startswith("tekken_vod_helper.app."), module
        assert module != "tekken_vod_helper.server" and not module.startswith("tekken_vod_helper.server."), module
        assert module != "tkinter" and module != "vlc", module
    source = Path(live_module.__file__).read_text(encoding="utf-8")
    for never in ("tkinter", "customtkinter", "ImageTk", "import vlc", "time.sleep", "urlopen", "app.py"):
        assert never not in source, never


def test_the_service_is_its_own_module():
    assert (REPO_ROOT / "tekken_vod_helper" / "services" / "live.py").is_file()
    assert live_module.__name__ == "tekken_vod_helper.services.live"
    assert live_module.__package__ == "tekken_vod_helper.services"


def test_the_package_init_still_exports_nothing():
    init = (REPO_ROOT / "tekken_vod_helper" / "services" / "__init__.py").read_text(encoding="utf-8")
    assert "live" not in init.split('"""', 2)[-1]


# --------------------------------------------------------------- headless import


def _run_blocked(body, blocked):
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/services/test_live.py: " + name)
        return None


sys.meta_path.insert(0, _DependencyBlocker(%r))
""" % (list(blocked),)
    return subprocess.run(
        [sys.executable, "-c", source + "\n" + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _assert_ok(result):
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


_USE_THE_SERVICE = """
import importlib, pathlib, sys, tempfile
from types import SimpleNamespace

live = importlib.import_module('tekken_vod_helper.services.live')
from tekken_vod_helper.models import ObsSettings, OverlayState, ProjectState
from tekken_vod_helper.obs_client import ObsError


class FakeServer:
    def __init__(self, static_dir, port=1337, history_dir=None, runtime_dir=None):
        self.httpd = None
        self.port = port
        self.published = []

    @property
    def url(self):
        return 'http://127.0.0.1:%s' % self.port

    def start(self):
        self.httpd = object()

    def stop(self):
        self.httpd = None

    def write_state(self, state):
        self.published.append(state)


class RecordingObs:
    def __init__(self, settings):
        self.settings = settings

    def get_record_status(self):
        return SimpleNamespace(active=True, paused=False, duration_seconds=12.5,
                               timecode='0:00:12.500')


class FailingObs:
    def __init__(self, settings):
        pass

    def get_record_status(self):
        raise ObsError('auth failed: hunhunter2ter2')


tmp = pathlib.Path(tempfile.mkdtemp())
static = tmp / 'static'
static.mkdir()

state = ProjectState()
service = live.LiveService(static, port=1337, history_dir=tmp / 'h', runtime_dir=tmp / 'r',
                           overlay_server_factory=FakeServer, obs_client_factory=RecordingObs)
status = service.start_overlay()
assert status.running and status.url == 'http://127.0.0.1:1337' and status.error is None

applied = service.apply_overlay(state, OverlayState(p1name='Alice', p2name='Bob',
                                                    accent_color='#AABBCC', font=''),
                                character1='Jin', character2='King')
assert applied.accent_color == '#aabbcc' and applied.font == 'Bahnschrift'
assert state.player_characters == {'alice': 'Jin', 'bob': 'King'}

swapped, new1, new2 = service.swap_players(state, character1='Jin', character2='King')
assert (swapped.p1name, swapped.p2name) == ('Bob', 'Alice') and (new1, new2) == ('King', 'Jin')
assert service.reset_scores(state).p1score == 0

result = service.capture_match(state, obs_settings=ObsSettings(password='hunter2'),
                               character1='Jin', character2='King')
assert result.source == 'OBS' and result.match.start == 12.5
assert result.obs_message == 'Recording 0:00:12.500'

broken = live.LiveService(static, port=0, history_dir=tmp / 'h', runtime_dir=tmp / 'r2',
                          overlay_server_factory=FakeServer, obs_client_factory=FailingObs)
conn = broken.check_obs(ObsSettings(password='hunter2'))
assert not conn.connected and 'hunter2' not in conn.message and 'hunter2' not in conn.timecode

assert live.redacted_obs_settings(ObsSettings(password='hunter2')) == {
    'host': '127.0.0.1', 'port': 4455, 'has_password': True}

service.stop_overlay()
assert not service.overlay_status().running
assert 'tekken_vod_helper.app' not in sys.modules, sorted(
    name for name in sys.modules if name.startswith('tekken_vod_helper'))
assert 'tekken_vod_helper.server' not in sys.modules, sorted(sys.modules)
print('OK')
"""


def test_the_service_imports_with_gui_dependencies_blocked():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_GUI))


def test_the_service_needs_no_http_framework_or_legacy_controller():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_WEB + BLOCKED_GUI))
