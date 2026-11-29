"""Live overlay and OBS service: publishing, swap/reset, capture timing, redaction.

The legacy desktop controller does all of this inline against Tk variables: it owns the
local read-only overlay HTTP server (the OBS browser source at ``127.0.0.1:1337``),
normalizes the scoreboard fields, swaps and zeroes the score, asks OBS whether a
recording is running, and decides which clock a captured match gets. This module is
that behaviour with the widgets taken out, so the HTTP layer, the desktop shell and a
test drive one set of rules.

Five rules are load-bearing and each has a test that would fail if it were removed.

*A conflict on the overlay port is a status, never a crash.* The plan is explicit: a
taken 1337 must stay visible in the Live screen and be retryable, and must not stop
VOD editing. ``start_overlay`` therefore catches the bind failure, records a machine
code (``overlay_port_conflict`` / ``overlay_start_failed``) in ``OverlayStatus.error``,
and a later call retries after the port frees. The code -- not the OS text, which
quotes addresses and paths -- is all that surfaces.

*State publication is atomic.* ``OverlayServer.write_state`` swaps ``state.json`` in
with one rename, so the polling browser source never reads a half-written scoreline.
Publication failure propagates and records no history line: nothing was shown.

*Nothing an OBS round trip says comes back out verbatim.* Exception text (an
``ObsError`` comment can echo the authentication the client sent) and even a
server-supplied timecode pass a strict gate: error paths answer with fixed text, a
timecode must match ``H:MM:SS``/``HH:MM:SS[.mmm]`` or it is re-derived from the
duration, and a final check refuses to return any ``message`` or ``timecode`` that
still contains the configured password. Text is never reconstructed by deleting the
password out of it, so a payload crafted so that removing the password re-forms it
("hunhunter2ter2" minus "hunter2") cannot smuggle it back.

*Capture timing keeps the legacy priority.* An active, unpaused OBS recording wins;
otherwise a loaded VOD with a known playhead time; otherwise a 0:00 draft, and only
drafts may stack at the same start. A near-duplicate of an existing start (0.25 s) is
refused with ``match_duplicate_start`` because on the timeline it is the same cut.

*Character memory is only written by a real answer.* An empty character is "unknown",
not a remembered default -- same rule :mod:`tekken_vod_helper.services.brackets`
keeps, same reason: storing it would let a blank silently beat a later observation.

The overlay and OBS clients arrive as constructor factories defaulted to the real
classes, so a test drives the whole service with fakes and no check needs OBS
installed. An instance owns exactly one ``OverlayServer`` and its start/shutdown
ownership (including ``with service:``) lives here; the module keeps no module-level
mutable state, so two services share nothing.
"""

from __future__ import annotations

import errno
import re
from dataclasses import dataclass, replace
from typing import Callable, Optional

from tekken_vod_helper.models import (
    DEFAULT_OVERLAY_ACCENT_COLOR,
    DEFAULT_OVERLAY_OPACITY,
    MatchSegment,
    ObsSettings,
    OverlayState,
    ProjectState,
)
from tekken_vod_helper.obs_client import ObsClient, ObsError
from tekken_vod_helper.overlay_server import OverlayServer
from tekken_vod_helper.util import seconds_to_timestamp, unique_sorted

#: LiveError codes and the HTTP status each answers with (frozen with the packet):
#: ``overlay_port_conflict`` 409, ``overlay_start_failed`` 500, ``obs_unavailable`` 503,
#: ``match_duplicate_start`` 409, ``invalid_overlay_state`` 422. The two overlay codes
#: double as ``OverlayStatus.error`` values; ``obs_unavailable`` is the code the API
#: layer answers with when an ``ObsConnectionStatus`` says ``connected=False`` and the
#: route must fail rather than report.

OVERLAY_PORT_CONFLICT = "overlay_port_conflict"
OVERLAY_START_FAILED = "overlay_start_failed"
OBS_UNAVAILABLE = "obs_unavailable"
MATCH_DUPLICATE_START = "match_duplicate_start"
INVALID_OVERLAY_STATE = "invalid_overlay_state"

#: Fixed outward text. None of it quotes OBS, an OS error or a path, so no redaction
#: of a foreign string is ever trusted to be complete.
_PORT_CONFLICT_MESSAGE = "The overlay port is already in use; free it and start again."
_START_FAILED_MESSAGE = "The overlay server could not be started."
_OBS_REQUEST_FAILED_MESSAGE = "OBS rejected the recording status request."
_OBS_UNAVAILABLE_MESSAGE = "OBS is not reachable with those settings."
_OBS_CONNECTED_MESSAGE = "Connected, not recording"
_OBS_PAUSED_MESSAGE = "Recording paused"
_DUPLICATE_START_MESSAGE = "A match start is already close to this time."
_INVALID_OVERLAY_MESSAGE = "The overlay state could not be published."
_REDACTION = "[redacted]"

#: Two captures this close in time are the same cut on the timeline (legacy rule).
_DUPLICATE_WINDOW_SECONDS = 0.25

#: What an OBS-supplied timecode has to look like to be worth repeating: an optional
#: fractional second over H:MM:SS or MM:SS. Anything else is re-derived from the duration.
_TIMECODE_PATTERN = re.compile(r"\d{1,3}:\d{2}(?::\d{2})?(?:\.\d{1,3})?")


class LiveError(Exception):
    """A live overlay or OBS operation that failed, named by a stable code and an HTTP status.

    ``code`` and ``status`` are what an API layer answers with. The message is fixed text
    written here -- never an OBS exception comment, OS bind error or path -- because the
    OBS handshake can echo the configured password back in error comments and a bind
    failure quotes the filesystem. What actually went out stays chained as ``__cause__``
    for a traceback, not for a response.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class OverlayStatus:
    """One read of the overlay listener: is it up, where, and what went wrong if not.

    ``error`` carries only a machine code (``overlay_port_conflict``,
    ``overlay_start_failed``); the retry path is a plain second ``start_overlay()`` call.
    """

    running: bool
    url: Optional[str]
    port: int
    error: Optional[str]


@dataclass(frozen=True)
class ObsConnectionStatus:
    """What OBS said about recording, after every string in it passed the redaction gate."""

    connected: bool
    recording: bool
    paused: bool
    duration_seconds: float
    timecode: str
    message: str


@dataclass(frozen=True)
class CapturedMatchResult:
    """A captured match plus how it was timed: ``"OBS"``, ``"loaded VOD"`` or ``"draft"``."""

    match: MatchSegment
    source: str
    obs_message: str


def normalize_accent_color(value: Optional[str]) -> str:
    """Legacy accent rule: a full ``#rrggbb`` lowercased, anything else the house default."""
    color = (value or "").strip()
    if len(color) == 7 and color.startswith("#"):
        digits = color[1:]
        if all(character in "0123456789abcdefABCDEF" for character in digits):
            return "#" + digits.lower()
    return DEFAULT_OVERLAY_ACCENT_COLOR


def normalize_opacity(value: Optional[float | int | str]) -> float:
    """Legacy opacity rule, returned as the fraction ``OverlayState.opacity`` stores.

    The settings widget speaks percent -- ``"55"``, ``"55%"``, garbage falling back to
    the default -- and the legacy controller divided by 100 on the way into the model;
    this does both so a caller reading a UI field and a caller building a model agree.
    """
    if isinstance(value, str):
        raw: object = value.strip().rstrip("%").strip()
    elif value is None:
        raw = ""
    else:
        raw = value
    try:
        percent = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_OVERLAY_OPACITY
    return max(0.0, min(100.0, percent)) / 100.0


def redacted_obs_settings(settings: ObsSettings) -> dict[str, object]:
    """The OBS settings an API response may carry: enough to show, never the password."""
    return {
        "host": settings.host,
        "port": settings.port,
        "has_password": bool(settings.password),
    }


def _remember(state: ProjectState, player: str, character: str) -> None:
    """Record what this player is playing, ignoring a half-answer (see the module docstring)."""
    clean_character = (character or "").strip()
    key = state.player_key(player)
    if not key or not clean_character:
        return
    state.player_characters[key] = clean_character


def _safe_duration(value: object) -> float:
    """A duration that is a finite, non-negative number, whatever a server said."""
    try:
        duration = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if duration != duration or duration in (float("inf"), float("-inf")):
        return 0.0
    return max(0.0, duration)


def _safe_timecode(value: object, duration_seconds: float, password: str) -> str:
    """Repeat a server timecode only if it is shaped like one; otherwise re-derive it.

    The timecode is the one OBS string that lands in a message the operator reads, and a
    hostile or confused server could put anything there -- including the password. A
    value that fails the format gate, or that contains the password, is replaced by our
    own rendering of the numeric duration, which cannot carry text it was not given.
    """
    text = str(value or "").strip()
    if _TIMECODE_PATTERN.fullmatch(text) is None or (password and password in text):
        return seconds_to_timestamp(duration_seconds)
    return text


def _clean_outward(text: str, password: str, fallback: str) -> str:
    """A string guaranteed not to hold the password, judged on the value returned.

    Never the password deleted out of the text -- removing a substring from crafted
    input can re-form it (``"hunhunter2ter2"`` without ``"hunter2"`` *is*
    ``"hunter2"``). The fallback is verified against the password too, because a short
    password (a single letter is legal) can be a substring of any fixed text, the
    redaction marker included; ``""`` is the one answer that cannot collide with a
    non-empty password.
    """
    if not password or password not in text:
        return text
    if password not in fallback:
        return fallback
    return ""


def _sealed(status: ObsConnectionStatus, password: str) -> ObsConnectionStatus:
    """Final refusal to return a message or timecode that still contains the password.

    Belt over braces: every field is already built from fixed text or gated values,
    and this seals the actual final fields -- for a non-empty password the returned
    ``message`` and ``timecode`` hold no occurrence of it whatever the inputs said,
    replacing (never deleting) a colliding value and falling back to ``""`` when even
    the replacement would spell the password.
    """
    if not password:
        return status
    message = _clean_outward(status.message, password, _REDACTION)
    timecode = _clean_outward(status.timecode, password,
                              seconds_to_timestamp(status.duration_seconds))
    if (message, timecode) == (status.message, status.timecode):
        return status
    return ObsConnectionStatus(status.connected, status.recording, status.paused,
                               status.duration_seconds, timecode, message)


class LiveService:
    """One operator's live set: the overlay listener, the published scoreboard, OBS timing.

    The service owns the ``OverlayServer`` lifecycle (start, status, shutdown, and
    ``with service:`` which starts on entry and stops on exit); shutdown is idempotent
    and a released port is rebindable. OBS is asked through an injected client factory,
    so tests never need OBS and nothing here caches a password: settings arrive per
    call, exactly as the caller holds them.
    """

    def __init__(
        self,
        static_dir: object,
        *,
        port: int = 1337,
        history_dir: Optional[object] = None,
        runtime_dir: Optional[object] = None,
        overlay_server_factory: Callable[..., OverlayServer] = OverlayServer,
        obs_client_factory: Callable[[ObsSettings], ObsClient] = ObsClient,
    ) -> None:
        self._overlay_server_factory = overlay_server_factory
        self._obs_client_factory = obs_client_factory
        self._port = int(port)
        self._server = overlay_server_factory(
            static_dir, port=self._port, history_dir=history_dir, runtime_dir=runtime_dir
        )
        self._start_error: Optional[str] = None

    redacted_obs_settings = staticmethod(redacted_obs_settings)

    # ------------------------------------------------------------ overlay lifecycle

    def start_overlay(self) -> OverlayStatus:
        """Bind the read-only overlay listener; a conflict is recorded, not raised.

        A live event must keep editing even with port 1337 held by a stale process, so
        the only things this returns for a failed bind are the codes
        ``overlay_port_conflict`` (the port is someone else's right now) and
        ``overlay_start_failed`` (anything else, including a filesystem failure under a
        path that must not be echoed). Retrying is calling again: after the conflicting
        socket closes the same service starts clean.
        """
        try:
            self._server.start()
        except OSError as exc:
            self._start_error = (
                OVERLAY_PORT_CONFLICT
                if getattr(exc, "errno", None) == errno.EADDRINUSE
                else OVERLAY_START_FAILED
            )
        except Exception:
            self._start_error = OVERLAY_START_FAILED
        else:
            self._start_error = None
        return self.overlay_status()

    def stop_overlay(self) -> None:
        """Release the listener. Safe to call twice, or without a matching start.

        Shutdown ownership lives here so exactly one caller closes the socket: a leaked
        listener would hold port 1337 from the next run of the app or of a test.
        """
        self._server.stop()
        self._start_error = None

    def overlay_status(self) -> OverlayStatus:
        """Where the overlay is right now: running and URL, or stopped with a code."""
        if self._is_running():
            return OverlayStatus(True, str(self._server.url), self._port, None)
        return OverlayStatus(False, None, self._port, self._start_error)

    def __enter__(self) -> "LiveService":
        self.start_overlay()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop_overlay()

    def _is_running(self) -> bool:
        return getattr(self._server, "httpd", None) is not None

    # ------------------------------------------------------------------ publishing

    def apply_overlay(
        self,
        state: ProjectState,
        overlay: OverlayState,
        *,
        character1: str = "",
        character2: str = "",
    ) -> OverlayState:
        """Normalize, remember and publish one scoreboard snapshot.

        Publishing is the point: the OBS browser source only ever sees ``state.json``,
        and every visible scoreboard change appends its history line inside
        ``write_state``. Normalization is the legacy rules (accent, opacity, trimmed
        text, defaulted font); a structurally bad snapshot is refused with
        ``invalid_overlay_state`` instead of being quietly zeroed the way a half-typed
        Tk spinbox used to be, because this input arrives from a request, not a widget.
        The returned object is a fresh ``OverlayState``; the caller's is not mutated.
        """
        normalized = self._normalized(overlay)
        state.overlay = normalized
        self._server.write_state(normalized)
        clean1 = (character1 or "").strip()
        clean2 = (character2 or "").strip()
        state.players = unique_sorted(state.players + [normalized.p1name, normalized.p2name])
        state.characters = unique_sorted(state.characters + [clean1, clean2])
        _remember(state, normalized.p1name, clean1)
        _remember(state, normalized.p2name, clean2)
        return normalized

    def swap_players(
        self, state: ProjectState, *, character1: str = "", character2: str = ""
    ) -> tuple[OverlayState, str, str]:
        """Swap the two sides of the scoreboard and publish, returning the swapped characters.

        Name, score and team trade places, as does the character pair; the country
        fields stay put because the legacy swap left them exactly where they were. The
        overlay model carries no character fields, so the swapped characters come back
        for the caller to show.
        """
        overlay = state.overlay
        swapped = replace(
            overlay,
            p1name=overlay.p2name,
            p2name=overlay.p1name,
            p1score=overlay.p2score,
            p2score=overlay.p1score,
            p1team=overlay.p2team,
            p2team=overlay.p1team,
        )
        applied = self.apply_overlay(state, swapped, character1=character2, character2=character1)
        return applied, (character2 or "").strip(), (character1 or "").strip()

    def reset_scores(self, state: ProjectState) -> OverlayState:
        """Zero both scores and publish: a new set starts from nil."""
        return self.apply_overlay(state, replace(state.overlay, p1score=0, p2score=0))

    # -------------------------------------------------------------------------- OBS

    def check_obs(self, settings: ObsSettings) -> ObsConnectionStatus:
        """Ask OBS whether a recording is running, and say so without repeating OBS.

        Transport failures are answers, not exceptions -- the Live screen shows this
        status and the operator retries from there. An ``ObsError`` (the OBS WebSocket
        protocol's own failure type) and anything else the client raises are both
        reported as ``connected=False`` with fixed text, because an error comment from
        OBS can echo the authentication string the client sent. Successes pass through
        the timecode gate and the final password check.
        """
        password = str(getattr(settings, "password", "") or "")
        zero = seconds_to_timestamp(0.0)
        try:
            status = self._obs_client_factory(settings).get_record_status()
        except ObsError:
            return _sealed(
                ObsConnectionStatus(False, False, False, 0.0, zero, _OBS_REQUEST_FAILED_MESSAGE),
                password,
            )
        except Exception:
            return _sealed(
                ObsConnectionStatus(False, False, False, 0.0, zero, _OBS_UNAVAILABLE_MESSAGE),
                password,
            )
        duration = _safe_duration(getattr(status, "duration_seconds", 0.0))
        active = bool(getattr(status, "active", False))
        paused = bool(getattr(status, "paused", False))
        timecode = _safe_timecode(getattr(status, "timecode", ""), duration, password)
        if active and not paused:
            message = "Recording " + timecode
        elif active:
            message = _OBS_PAUSED_MESSAGE
        else:
            message = _OBS_CONNECTED_MESSAGE
        return _sealed(
            ObsConnectionStatus(True, active and not paused, paused, duration, timecode, message),
            password,
        )

    def capture_match(
        self,
        state: ProjectState,
        *,
        obs_settings: Optional[ObsSettings] = None,
        current_vod_time: Optional[float] = None,
        character1: str = "",
        character2: str = "",
    ) -> CapturedMatchResult:
        """Apply the current overlay and capture one match at the best clock available.

        Legacy priority, kept exactly: an active unpaused OBS recording, then a loaded
        VOD with a known playhead time, then a 0:00 draft the operator moves later --
        and only drafts may stack at the same start, because a draft claims no time.
        An OBS failure is not a capture failure: it degrades to the next source and the
        reason stays in ``obs_message``, redaction-gated like every other OBS string.
        OBS settings default to the project's, mirroring how the controller read the
        values it had shown.
        """
        overlay = self.apply_overlay(
            state, state.overlay, character1=character1, character2=character2
        )
        settings = state.obs if obs_settings is None else obs_settings
        obs_status = self.check_obs(settings)
        end: Optional[float] = None
        if obs_status.recording:
            start, source, allow_duplicate = round(obs_status.duration_seconds, 3), "OBS", False
        else:
            vod_time = None
            if state.video_path and current_vod_time is not None:
                try:
                    vod_time = float(current_vod_time)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    vod_time = None
                if vod_time is not None and vod_time != vod_time:
                    vod_time = None
            if vod_time is not None:
                start, source, allow_duplicate = round(vod_time, 3), "loaded VOD", False
            else:
                start, end, source, allow_duplicate = 0.0, 0.0, "draft", True

        if not allow_duplicate:
            for existing in state.matches:
                if abs(existing.start - start) < _DUPLICATE_WINDOW_SECONDS:
                    raise LiveError(409, MATCH_DUPLICATE_START, _DUPLICATE_START_MESSAGE)

        matches = state.sorted_matches()
        previous = None
        for item in matches:
            if item.start < start:
                previous = item
            else:
                break
        if previous is not None and previous.end is None:
            previous.end = start

        clean1 = (character1 or "").strip()
        clean2 = (character2 or "").strip()
        match = MatchSegment(
            start=start,
            end=end,
            player1=overlay.p1name,
            player2=overlay.p2name,
            character1=clean1,
            character2=clean2,
            round_name=overlay.subtitle,
        )
        matches.append(match)
        state.matches = sorted(matches, key=lambda item: item.start)
        state.players = unique_sorted(state.players + [match.player1, match.player2])
        state.characters = unique_sorted(state.characters + [match.character1, match.character2])
        _remember(state, match.player1, match.character1)
        _remember(state, match.player2, match.character2)
        return CapturedMatchResult(match=match, source=source, obs_message=obs_status.message)

    # -------------------------------------------------------------------- internals

    def _normalized(self, overlay: OverlayState) -> OverlayState:
        """Apply the legacy normalization rules, or refuse a structurally bad snapshot."""
        if not isinstance(overlay, OverlayState):
            raise LiveError(422, INVALID_OVERLAY_STATE, _INVALID_OVERLAY_MESSAGE)
        try:
            p1score = int(overlay.p1score)
            p2score = int(overlay.p2score)
        except (TypeError, ValueError):
            raise LiveError(422, INVALID_OVERLAY_STATE, _INVALID_OVERLAY_MESSAGE) from None
        try:
            opacity = float(overlay.opacity)
        except (TypeError, ValueError):
            raise LiveError(422, INVALID_OVERLAY_STATE, _INVALID_OVERLAY_MESSAGE) from None
        if opacity != opacity:
            raise LiveError(422, INVALID_OVERLAY_STATE, _INVALID_OVERLAY_MESSAGE)
        return OverlayState(
            description=str(overlay.description or "").strip(),
            subtitle=str(overlay.subtitle or "").strip(),
            p1name=str(overlay.p1name or "").strip(),
            p1country=str(overlay.p1country or "").strip(),
            p1score=p1score,
            p1team=str(overlay.p1team or "").strip(),
            p2name=str(overlay.p2name or "").strip(),
            p2country=str(overlay.p2country or "").strip(),
            p2score=p2score,
            p2team=str(overlay.p2team or "").strip(),
            font=str(overlay.font or "").strip() or "Bahnschrift",
            accent_color=normalize_accent_color(overlay.accent_color),
            opacity=max(0.0, min(1.0, opacity)),
        )
