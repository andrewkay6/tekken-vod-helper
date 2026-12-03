"""The overlay, OBS and start.gg API: the Live screen's two windows, over HTTP.

Thirteen paths. Nine of them are one question -- "what does the scoreboard show, and what
happens when I change it" -- and four are the start.gg Bracket Picker's question, "which
set is this". Nothing here answers either of them: :class:`~tekken_vod_helper.services
.live.LiveService` owns the overlay listener, the scoreboard normalization and OBS timing,
:class:`~tekken_vod_helper.services.brackets.BracketService` owns the provider, the
per-slug cache and the bracket layout, and both were extracted in packets 16 and 17 with
exactly this consumer in mind. What this module adds is the HTTP shape of the two windows
the desktop app has always had, so a browser and the Electron shell drive one set of rules
and not two.

The rules that make this packet worth having are all inherited, and each is enforced the
way the project API enforces it:

*Checks.* Every route sits behind packet 03's four checks as a dependency, so a stranger
cannot learn which paths this application owns by watching a 404, and no body is parsed
before the caller has proved it is this browser. Every write also carries the CSRF header,
which ``require_session`` demands of an unsafe method. Bodies are read by hand for the
reason packets 03, 09 and 22a give: a declared argument is parsed while the route is being
solved, which trades a malformed document for a 422 that should have been a 401.

*The revision.* Every write carries ``expected_revision`` and it is checked before anything
is looked up, so a stale view is refused without interpreting the stale command -- the
``revision_conflict`` 409 packet 09 answers with, raised by the same
``ProjectWorkspace.check`` and answered by the handler that module already registered. A
write that lets a service edit the project raises the revision by one, and every answer
carries the revision to write against next. The three writes that change no project (start,
stop, and asking OBS how it is doing) check the revision and leave it where it is, and
``GET .../sets`` is the one read that can move it: the service feeds the player roster from
the sets it just loaded, so that call raises the revision only when the roster grew.

*The revision check is part of the write, not a gate in front of it.* Checked alone, a
revision means nothing: two requests reading the same revision would both be admitted and
both would edit. So every write of this family -- the six whose service call touches only
this process (publish, swap, reset, select, and the two applies) and the OBS settings write
-- runs ``check`` -> mutate -> ``accept_command`` inside ``async with _write_lock(request)``,
one ``asyncio.Lock`` per application, and the local ones additionally leave no await between
the check and the accept so that they hold the loop for the whole of it. That is what makes
two requests at one revision answer exactly one 200 and one 409.
``POST /overlay/capture`` and ``GET .../startgg/sets`` are the two calls that must cross a
socket and then edit, so they hold the same lock across the await: without it a swap admitted
at the revision a capture is still working on would mutate the project from the loop while
the capture's worker thread reads and appends to the very same ``ProjectState``. The
listener's start and stop take the lock too, since both test and assign one reference.
What the lock does *not* cover is packet 09's own project routes, which mutate this same
workspace without it and cannot be changed from this packet: a ``POST /api/v1/project/commands``
edit or a save that lands while a capture or a sets load is off the loop is still a race
between that thread and the loop. Recorded as the owner follow-up the progress entry names,
not claimed closed here.

*No secret in either direction.* The OBS password and the start.gg token are the two values
this family handles and never returns. The password leaves only as ``has_password``, because
the settings answer is built from ``redacted_obs_settings``; a write may set it, and its
response is that same redacted view. The token is read from packet 20's store at the moment
a provider call needs it and is never held by a route, so it cannot appear in a body or be
logged by one. Both services were written to answer with fixed text, and this module keeps
that promise rather than re-deriving it: an error is reported as the code, status and message
the service named, and an exception the service did *not* name becomes a generic 500 whose
chain is dropped instead of kept -- a traceback is a log line, and an upstream failure can
quote the request that carried the credential.

A port conflict is a status and not a failure: the plan's rule is that a busy 1337 stays
visible and retryable without stopping VOD editing, so ``POST /overlay/start`` answers 200
with ``running: false`` and ``error: "overlay_port_conflict"``, and retrying is calling
again. Nor does the listener start with the application: it is started by that route and
stopped by shutdown, which is what keeps a server that never goes live from owning the port
the broadcaster needs.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from typing import Any, Callable, Iterable, Sequence

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from ..models import OverlayState, ProjectState
from ..services.brackets import BracketError, BracketService, LabeledSet, set_state_label
from ..services.credentials import CredentialStoreError
from ..services.live import LiveError, LiveService, redacted_obs_settings
from .project_routes import ProjectApiError, ProjectWorkspace
from .schemas import (
    CapturedMatchView,
    ErrorBody,
    ObsCheckRequest,
    ObsCheckView,
    ObsSettingsView,
    ObsUpdateRequest,
    ObsView,
    OverlayAppliedView,
    OverlayApplyRequest,
    OverlayCaptureRequest,
    OverlayCapturedView,
    OverlayLifecycleRequest,
    OverlayLifecycleView,
    OverlayResetRequest,
    OverlayStateView,
    OverlayStatusView,
    OverlaySwapRequest,
    OverlayView,
    StartggAppliedMatchView,
    StartggAppliedOverlayView,
    StartggApplyMatchRequest,
    StartggApplyOverlayRequest,
    StartggEventView,
    StartggRoundView,
    StartggSectionView,
    StartggSelectionView,
    StartggSelectRequest,
    StartggSetsView,
    StartggSetView,
    StartggTournamentsView,
    StartggTournamentView,
)
from .security import redact, require_session

logger = logging.getLogger(__name__)

#: The overlay family, which the Overlay Control mode owns end to end.
OVERLAY_PATH = "/api/v1/overlay"
OVERLAY_START_PATH = OVERLAY_PATH + "/start"
OVERLAY_STOP_PATH = OVERLAY_PATH + "/stop"
OVERLAY_SWAP_PATH = OVERLAY_PATH + "/swap"
OVERLAY_RESET_SCORES_PATH = OVERLAY_PATH + "/reset-scores"
OVERLAY_CAPTURE_PATH = OVERLAY_PATH + "/capture"

#: The two integrations this packet adds. The OBS endpoint is
#: ``/integrations/obs/settings`` and not the bare ``/integrations/obs`` that the packet
#: text names, because three assertions written before this packet -- packet 09's
#: ``UNOWNED_API_PATHS`` table in tests/server/test_boot.py and packet 20's sibling-404
#: test in tests/server/test_youtube_auth.py -- freeze that exact path as a JSON 404, and
#: this packet may not edit either of them. ``/integrations/obs/check`` is the other
#: sub-path, and the pair keeps the family's shape: the settings are one read-and-write
#: object, the check is an action on it.
OBS_PATH = "/api/v1/integrations/obs/settings"
OBS_CHECK_PATH = "/api/v1/integrations/obs/check"
STARTGG_TOURNAMENTS_PATH = "/api/v1/integrations/startgg/tournaments"
STARTGG_SETS_PATH = "/api/v1/integrations/startgg/sets"
STARTGG_SELECT_PATH = "/api/v1/integrations/startgg/select"
STARTGG_APPLY_OVERLAY_PATH = "/api/v1/integrations/startgg/apply-overlay"
STARTGG_APPLY_MATCH_PATH = "/api/v1/integrations/startgg/apply-match"

#: The OBS host a blank answer falls back to -- the value the desktop panel has always
# substituted for an empty field, and the only default in this module.
_DEFAULT_OBS_HOST = "127.0.0.1"

#: The query text that means yes for ``refresh``. A query string has no booleans, and a
#: value outside this set is a caller that did not mean to pay for a second round trip.
_TRUE_FLAGS = frozenset({"1", "true", "yes", "on"})


#: Packet 02's generic 500, reused for the same reason: one sentence for "a bug", with no
#: exception text, no provider text and no path in it.
_INTERNAL_MESSAGE = "The server failed to handle the request."

#: Failures the services name themselves, plus the two answers this repository already
#: owns a handler for. These propagate to the handler that knows their code; everything
#: else is unexpected, and unexpected is sealed.
_PASSTHROUGH = (LiveError, BracketError, ProjectApiError, CredentialStoreError)


# ------------------------------------------------------------------- the answer machinery


def _answer(model: BaseModel, status_code: int = 200) -> JSONResponse:
    """A validated model, serialized once, with no help from the response machinery."""
    return JSONResponse(status_code=status_code, content=model.model_dump())


def _error(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    """The frozen ``ErrorBody``, with every detail run through redaction first."""
    body = ErrorBody(
        code=code,
        message=message,
        details=redact(dict(details or {})),
        retryable=False,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


async def _live_error_handler(request: Request, exc: LiveError) -> Response:
    """An overlay or OBS failure, answered as the service already named it.

    Both services carry their own status and stable code with fixed text written there, so
    there is no table here to keep in step with them: packet 16's five codes and packet
    17's five are the API's codes the moment they are raised.
    """
    return _error(exc.status, exc.code, exc.message)


async def _bracket_error_handler(request: Request, exc: BracketError) -> Response:
    return _error(exc.status, exc.code, exc.message)


def _json_decode_error(exc: Exception) -> dict[str, Any]:
    return {
        "type": "json_invalid",
        "loc": ("body", getattr(exc, "pos", 0)),
        "msg": "JSON decode error",
        "input": {},
        "ctx": {"error": str(exc)},
    }


def _body_field_error(error: dict[str, Any]) -> dict[str, Any]:
    """One pydantic error, re-based onto ``body`` the way a declared model would be."""
    return {**error, "loc": ("body", *error.get("loc", ()))}


async def _body(request: Request, model: type[BaseModel]) -> Any:
    """The request's JSON, validated by ``model``, after the access checks have run."""
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RequestValidationError([_json_decode_error(exc)]) from exc
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(
            [_body_field_error(error) for error in exc.errors()]
        ) from exc


# ------------------------------------------------------------------------- collaborators


def _workspace(request: Request) -> ProjectWorkspace:
    return request.app.state.project_workspace


def _live(request: Request) -> LiveService:
    return request.app.state.live


def _brackets(request: Request) -> BracketService:
    return request.app.state.brackets


def _require_project(request: Request) -> ProjectState:
    """The working project, saved to a file or not.

    The legacy app runs Overlay Control on an unsaved project from the moment it opens, with
    its autosave keeping a recovery copy, so these routes do the same: no project file is
    needed, and every accepted write refreshes the recovery copy (see ``_accept``).
    """
    return _workspace(request).session.state


def _accept(workspace: ProjectWorkspace) -> None:
    """Count one accepted edit and keep the recovery copy current, as the legacy autosave did.

    The copy is the safety net for unsaved work, not part of the write: a copy that cannot be
    written is logged and the edit still stands, exactly as the Tk app logged it.
    """
    workspace.accept_command()
    try:
        workspace.repository.write_recovery(workspace.session.state, workspace.source_path)
    except Exception:
        logger.warning("could not write the recovery copy after a live edit")


def _seal(function: Callable[..., Any], args: tuple, kwargs: dict) -> Any:
    """Run one service call, turning any failure the service did not name into a 500.

    Each service names the failures it answers with, and those propagate to the handler
    that knows their code. Anything else is a bug, and a bug is answered with packet 02's
    one sentence -- with its chain *dropped*, because a traceback is a log line like any
    other and an upstream failure can quote the request that carried a credential:
    start.gg echoes request details in its HTTP errors and an OBS handshake failure can
    echo the authentication string. Nothing that came from a provider is repeated in
    either direction.
    """
    try:
        return function(*args, **kwargs)
    except _PASSTHROUGH:
        raise
    except Exception:
        logger.error("a live overlay or bracket call could not be completed")
        raise ProjectApiError(500, "internal_error", _INTERNAL_MESSAGE) from None


def _local(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """One service call that touches only this process, made on the event loop.

    Deliberately *not* a thread. Every call made this way reads and writes the one
    ``ProjectState`` the workspace owns, and the packet's rule is that a write happens in
    the same breath as the revision check that admitted it: the route holds the write lock,
    then does ``check`` -> mutate -> ``accept_command`` with no await in between, which makes
    a second request at the same ``expected_revision`` a 409 rather than a second copy of the
    same edit. Awaiting anything in the middle releases the loop and reopens that window.
    This is packet 09's own ordering, where ``_run_command`` calls the command and only then
    the repository; the file I/O it does on the way (``state.json``, a project save) is a
    local write and stays on the loop for the same reason.
    """
    return _seal(function, args, kwargs)


async def _call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """One service call that reaches a socket, made off the event loop.

    The listener binds a socket, OBS is a WebSocket round trip and start.gg is a GraphQL
    one; none of them may hold the loop every other request is being answered on. Because
    the await releases the loop, a route that calls one of these and then edits the project
    is atomic only for as long as it holds the write lock, and both such routes here - the
    capture and the sets load - hold it across check -> call -> accept.
    """
    return await run_in_threadpool(functools.partial(_seal, function, args, kwargs))


def _write_lock(request: Request) -> asyncio.Lock:
    """The one lock that serializes this application's read-modify-write calls.

    Built with the routes in :func:`add_live_routes`, so it exists exactly where the
    routes that use it are registered and belongs to one application.
    """
    return request.app.state.live_write_lock


# ------------------------------------------------------------------------------- views


def _status_view(status: Any) -> OverlayStatusView:
    """An ``OverlayStatus``: running, where, and which machine code if not."""
    return OverlayStatusView(
        running=status.running, url=status.url, port=status.port, error=status.error
    )


def _overlay_view(overlay: OverlayState) -> OverlayStateView:
    """The scoreboard as the model holds it, which is as ``to_dict`` writes it."""
    return OverlayStateView(**overlay.to_dict())


def _remembered(state: ProjectState, player: str) -> str:
    """What this project remembers for one name, which is the honest "if known"."""
    return state.remembered_character(player)


def _characters(
    state: ProjectState, overlay: OverlayState
) -> tuple[str, str]:
    """The two character fields that go with the two names on the scoreboard."""
    return _remembered(state, overlay.p1name), _remembered(state, overlay.p2name)


def _clean(value: str | None) -> str:
    """An offered character as the service takes one: text, trimmed, never ``None``."""
    return (value or "").strip()


def _match_view(match_id: str, segment: Any) -> CapturedMatchView:
    """One match row, addressed by the id the session gave it.

    The legacy fields and nothing else: ``recovery`` and ``review`` are machine evidence
    about the recording, and the project envelope answers them as presence flags for the
    same reason -- they name files and carry reasoning no browser was asked about.
    """
    return CapturedMatchView(
        match_id=match_id,
        start=segment.start,
        end=segment.end,
        player1=segment.player1,
        player2=segment.player2,
        character1=segment.character1,
        character2=segment.character2,
        round_name=segment.round_name,
        notes=segment.notes,
    )


def _match_id_for(workspace: ProjectWorkspace, segment: Any) -> str:
    """The runtime id of a row some service just added to the project.

    ``capture_match`` appends to the project's own match list, and packet 08's session
    numbers whatever is in it, so the row has an id the moment it exists. Returning it is
    what lets the editor select the capture instead of re-reading the envelope to find it.
    """
    for managed in workspace.session.list_matches():
        if managed.segment is segment:
            return managed.match_id
    # Unreachable: the session adopts every segment it is holding, and the caller handed
    # back the one it just appended. A mismatch is a broken invariant, and a broken
    # invariant is a 500 rather than an invented id.
    raise LookupError("the captured match is not in the session")


def _tournament_view(tournament: Any) -> StartggTournamentView:
    return StartggTournamentView(
        name=tournament.name,
        slug=tournament.slug,
        start_at=tournament.start_at,
        label=tournament.label,
    )


def _set_view(entry: LabeledSet, state: ProjectState) -> StartggSetView:
    """One labeled set, with the provider's numbers and the words that explain them."""
    item = entry.bracket_set
    return StartggSetView(
        label=entry.label,
        id=item.id,
        event_name=item.event_name,
        round_name=item.round_name,
        round=item.round,
        identifier=item.identifier,
        player1=item.player1,
        player2=item.player2,
        character1=_remembered(state, item.player1),
        character2=_remembered(state, item.player2),
        state=item.state,
        state_label=set_state_label(item.state),
    )


def _set_list(entries: Iterable[LabeledSet], state: ProjectState) -> list[StartggSetView]:
    return [_set_view(entry, state) for entry in entries]


def _board(groups: Sequence[Any], state: ProjectState) -> list[StartggEventView]:
    """The bracket board, event by event, in the order packet 17 arranged it.

    Reproduced as data rather than re-derived in the browser: the section order, the grand
    final's column and the base-26 identifier ranking are the layout rules of the service,
    and a second copy of them in TypeScript is how the two windows stop agreeing.
    """
    return [
        StartggEventView(
            event_name=event.event_name,
            sections=[
                StartggSectionView(
                    section_name=section.section_name,
                    rounds=[
                        StartggRoundView(
                            round_name=round_group.round_name,
                            sets=_set_list(round_group.sets, state),
                        )
                        for round_group in section.rounds
                    ],
                )
                for section in event.sections
            ],
        )
        for event in groups
    ]


# ----------------------------------------------------------------------- the overlay half


async def _read_overlay(request: Request) -> Response:
    """The listener's status and the snapshot it is serving, at the current revision."""
    workspace = _workspace(request)
    state = _require_project(request)
    status = await _call(_live(request).overlay_status)
    overlay = state.overlay
    character1, character2 = _characters(state, overlay)
    return _answer(
        OverlayView(
            status=_status_view(status),
            overlay=_overlay_view(overlay),
            character1=character1,
            character2=character2,
            revision=workspace.revision,
        )
    )


async def _apply_overlay(request: Request) -> Response:
    """Publish one scoreboard snapshot: normalize, remember, write ``state.json``.

    The normalization is the service's, so the accent colour, the opacity, the trimmed
    names and the defaulted font come back as the answer. Publication is the point of the
    route: the OBS browser source only ever reads the published file, and a snapshot the
    service refuses to publish leaves the project and the revision untouched.
    """
    body = await _body(request, OverlayApplyRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        character1 = _clean(body.character1)
        character2 = _clean(body.character2)
        applied = _local(
            _live(request).apply_overlay,
            state,
            OverlayState(
                description=body.description,
                subtitle=body.subtitle,
                p1name=body.p1name,
                p1country=body.p1country,
                p1score=body.p1score,
                p1team=body.p1team,
                p2name=body.p2name,
                p2country=body.p2country,
                p2score=body.p2score,
                p2team=body.p2team,
                font=body.font,
                accent_color=body.accent_color,
                opacity=body.opacity,
            ),
            character1=character1,
            character2=character2,
        )
        _accept(workspace)
        answer = OverlayAppliedView(
            overlay=_overlay_view(applied),
            character1=character1,
            character2=character2,
            revision=workspace.revision,
        )
    return _answer(answer)


async def _swap_overlay(request: Request) -> Response:
    """Trade the two sides of the scoreboard, characters included.

    The characters come back swapped rather than as the ones sent, because the overlay
    model carries no character fields: the caller's two form values are the only place
    they live, and this is the answer that lets it overwrite them.
    """
    body = await _body(request, OverlaySwapRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        applied, character1, character2 = _local(
            _live(request).swap_players,
            state,
            character1=_clean(body.character1),
            character2=_clean(body.character2),
        )
        _accept(workspace)
        answer = OverlayAppliedView(
            overlay=_overlay_view(applied),
            character1=character1,
            character2=character2,
            revision=workspace.revision,
        )
    return _answer(answer)


async def _reset_scores(request: Request) -> Response:
    """Zero both scores and publish: a new set starts from nil."""
    body = await _body(request, OverlayResetRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        applied = _local(_live(request).reset_scores, state)
        _accept(workspace)
        character1, character2 = _characters(state, applied)
        answer = OverlayAppliedView(
            overlay=_overlay_view(applied),
            character1=character1,
            character2=character2,
            revision=workspace.revision,
        )
    return _answer(answer)


async def _capture_overlay(request: Request) -> Response:
    """Capture one match at the best clock the service can find.

    The priority is packet 16's and this route does not get an opinion about it: an active
    unpaused OBS recording, then a loaded VOD's playhead, then a 0:00 draft. The answer
    says which clock it used and what OBS said, because an OBS failure degrades the
    timing rather than failing the capture and the operator is owed the reason.
    """
    body = await _body(request, OverlayCaptureRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        result = await _call(
            _live(request).capture_match,
            state,
            current_vod_time=body.current_vod_time,
            character1=_clean(body.character1),
            character2=_clean(body.character2),
        )
        match_id = _match_id_for(workspace, result.match)
        _accept(workspace)
        answer = OverlayCapturedView(
            match=_match_view(match_id, result.match),
            source=result.source,
            obs_message=result.obs_message,
            revision=workspace.revision,
        )
    return _answer(answer)


async def _read_or_apply_overlay(request: Request) -> Response:
    """``GET`` reads the overlay and ``PUT`` publishes one, on one path.

    One route object per path is the convention packet 20 states and the two route
    inventories enforce: a second registration would name the path twice in a list that
    has been one-line-per-path since packet 02.
    """
    if request.method == "PUT":
        return await _apply_overlay(request)
    return await _read_overlay(request)


async def _start_overlay(request: Request) -> Response:
    """Bind the listener. A conflict is reported, never raised, and retrying is calling
    again.

    Serialized with the writes even though it edits no project: the listener's own start
    tests ``httpd`` and then assigns it, so two lifecycle calls -- or a stop arriving
    halfway through a start -- is a second race this lock happens to close for free, and a
    start behind a slow capture is the order the Live screen means anyway.
    """
    body = await _body(request, OverlayLifecycleRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        status = await _call(_live(request).start_overlay)
        answer = OverlayLifecycleView(
            status=_status_view(status), revision=workspace.revision
        )
    return _answer(answer)


async def _stop_overlay(request: Request) -> Response:
    """Release the listener. Safe to call twice, or without a matching start."""
    body = await _body(request, OverlayLifecycleRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        live = _live(request)
        await _call(live.stop_overlay)
        status = await _call(live.overlay_status)
        answer = OverlayLifecycleView(
            status=_status_view(status), revision=workspace.revision
        )
    return _answer(answer)


# ---------------------------------------------------------------------- the OBS half


async def _read_obs(request: Request) -> Response:
    """The endpoint, redacted: host, port, and whether a password is set.

    There is no read that answers with the password, in this family or any other -- packet
    09 established ``has_password`` for the project envelope and this is the same promise
    on its own path.
    """
    workspace = _workspace(request)
    state = _require_project(request)
    return _answer(
        ObsView(
            obs=ObsSettingsView(**redacted_obs_settings(state.obs)),
            revision=workspace.revision,
        )
    )


async def _write_obs(request: Request) -> Response:
    """Update the endpoint, one offered field at a time.

    Absent means keep, which is the whole reason a password can be rotated without a form
    that re-types it and the reason no answer has to echo one. An offered blank password
    clears the credential; an offered blank host falls back to the loopback default the
    desktop panel has always substituted, and only an offered *value* is written, so
    keeping a password and wiping a host cannot be confused for the same request.
    """
    body = await _body(request, ObsUpdateRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        offered = body.model_fields_set
        settings = state.obs
        if offered & {"host", "port", "password"}:
            if body.host is not None:
                settings.host = body.host.strip() or _DEFAULT_OBS_HOST
            if body.port is not None:
                settings.port = body.port
            if "password" in offered:
                # Written verbatim: an OBS password may end in a space, and trimming it here
                # would silently disconnect the operator from their own recorder.
                settings.password = body.password or ""
            _accept(workspace)
        answer = ObsView(
            obs=ObsSettingsView(**redacted_obs_settings(settings)),
            revision=workspace.revision,
        )
    return _answer(answer)


async def _check_obs(request: Request) -> Response:
    """Ask OBS how it is doing, with the project's own endpoint.

    ``connected: false`` is a 200. The service turns every transport failure into a status
    rather than an exception -- the Live screen shows it and the operator retries from
    there -- and a route that promoted that status to a 503 would make a laptop with OBS
    closed look like a broken server.
    """
    body = await _body(request, ObsCheckRequest)
    workspace = _workspace(request)
    workspace.check(body.expected_revision)
    state = _require_project(request)
    status = await _call(_live(request).check_obs, state.obs)
    return _answer(
        ObsCheckView(
            connected=status.connected,
            recording=status.recording,
            paused=status.paused,
            duration_seconds=status.duration_seconds,
            timecode=status.timecode,
            message=status.message,
            revision=workspace.revision,
        )
    )


async def _read_or_write_obs(request: Request) -> Response:
    """``GET`` reads the endpoint and ``PUT`` changes it, on one path."""
    if request.method == "PUT":
        return await _write_obs(request)
    return await _read_obs(request)


# ------------------------------------------------------------------- the start.gg half


async def _read_tournaments(request: Request) -> Response:
    """The tournaments this token administers.

    No project and no revision: this reads the provider and the credential store and
    nothing about a recording, which is what lets the Bracket Picker fill its list before
    the operator has opened a VOD.
    """
    tournaments = await _call(_brackets(request).fetch_tournaments)
    return _answer(
        StartggTournamentsView(tournaments=[_tournament_view(item) for item in tournaments])
    )


def _sets_query(request: Request) -> tuple[str, bool]:
    """The slug and the refresh flag, read from the query string by hand.

    Read here rather than declared, for packet 03's reason: a declared argument is parsed
    while the route is being solved, before the checks have run. An absent slug is not
    refused by this module either -- the service's own ``invalid_tournament_slug`` is the
    answer that names the rule, and a second copy of it here would be a second rule.
    """
    slug = request.query_params.get("slug", "")
    refresh = request.query_params.get("refresh", "").strip().lower() in _TRUE_FLAGS
    return slug, refresh


async def _read_sets(request: Request) -> Response:
    """One tournament's sets, as a flat pick list and as the bracket board.

    The service caches per normalized slug, so re-opening the picker costs nothing and
    ``refresh=true`` is the explicit way to pay for a round trip. Loading sets adds every
    entrant to the project's player roster, which is a write to the project by a read, and
    the revision moves exactly when that list grew -- once for the first load of a
    tournament, not again for every cached one after it.
    """
    slug, refresh = _sets_query(request)
    async with _write_lock(request):
        workspace = _workspace(request)
        state = _require_project(request)
        brackets = _brackets(request)
        before = list(state.players)
        entries = await _call(brackets.fetch_sets, slug, state, refresh=refresh)
        if state.players != before:
            _accept(workspace)
        answer = StartggSetsView(
            slug=slug,
            sets=_set_list(entries, state),
            grouped=_board(brackets.grouped_sets(), state),
            revision=workspace.revision,
        )
    return _answer(answer)


async def _select_tournament(request: Request) -> Response:
    """Point the project and the service at one tournament, with no provider call.

    Selection is the part of the legacy flow that must not reach the network: the operator
    browses. The sets come back from the service's cache if they are there and are empty
    if they are not -- never the previous tournament's, which is the rule that keeps a
    stale name off a live scoreboard.
    """
    body = await _body(request, StartggSelectRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        brackets = _brackets(request)
        tournament, entries = _local(
            brackets.select_tournament, body.slug_or_label, state
        )
        _accept(workspace)
        answer = StartggSelectionView(
            tournament=None if tournament is None else _tournament_view(tournament),
            slug=state.startgg.tournament_slug,
            sets=_set_list(entries, state),
            grouped=_board(brackets.grouped_sets(), state),
            revision=workspace.revision,
        )
    return _answer(answer)


async def _apply_set_to_overlay(request: Request) -> Response:
    """Load a set into the scoreboard and publish it, as the legacy picker did.

    The legacy app auto-applies the overlay 120 ms after any scoreboard field changes, so a
    card clicked in its picker was on stream at once. This route does the same: the bracket
    service fills the scoreboard, then the live service publishes it to ``state.json``. The
    characters currently beside the two names are offered because they count as
    observations: a remembered default does not overwrite what somebody already put on the
    scoreboard.
    """
    body = await _body(request, StartggApplyOverlayRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        applied = _local(
            _brackets(request).apply_set_to_overlay,
            body.label,
            state,
            current_character1=_clean(body.current_character1),
            current_character2=_clean(body.current_character2),
        )
        published = _local(
            _live(request).apply_overlay,
            state,
            applied.overlay,
            character1=applied.character1,
            character2=applied.character2,
        )
        _accept(workspace)
        answer = StartggAppliedOverlayView(
            label=applied.label,
            overlay=_overlay_view(published),
            character1=applied.character1,
            character2=applied.character2,
            revision=workspace.revision,
        )
    return _answer(answer)


async def _apply_set_to_match(request: Request) -> Response:
    """Load a set into one match row, addressed by its runtime id.

    An unknown id is packet 08's ``match_not_found`` 404 and is answered before the
    provider's cached sets are touched, because the row is what the caller named: a
    refused address must not look like a refused label.
    """
    body = await _body(request, StartggApplyMatchRequest)
    async with _write_lock(request):
        workspace = _workspace(request)
        workspace.check(body.expected_revision)
        state = _require_project(request)
        managed = workspace.session.get_match(body.match_id)
        applied = _local(
            _brackets(request).apply_set_to_match,
            body.label,
            state,
            managed.segment,
            current_slots=[
                {"player": _clean(slot.player), "character": _clean(slot.character)}
                for slot in body.current_slots
            ],
        )
        _accept(workspace)
        answer = StartggAppliedMatchView(
            label=applied.label,
            event_name=applied.event_name,
            kept_observed_players=list(applied.kept_observed_players),
            match=_match_view(managed.match_id, applied.match),
            revision=workspace.revision,
        )
    return _answer(answer)


# ------------------------------------------------------------------------- registration


def add_live_routes(app: FastAPI) -> None:
    """Attaches the overlay, OBS and start.gg routes behind the local session checks.

    Registered on the application router the way packets 03, 06, 09, 10, 20 and 22a
    register theirs, so ``app.routes`` stays a flat, inspectable list. Every route carries
    ``require_session``, which is the whole access policy for a read and, for a mutation,
    also the CSRF demand. The two service errors are answered by handlers rather than by a
    ``try`` in each route, exactly as the project routes answer theirs; the revision
    conflict and the no-project answer come from packet 09's own exception and handler, so
    there is one implementation of both in this application.

    The one ``asyncio.Lock`` on ``app.state`` is this family's write order: every route that
    moves the project - the six local writes, the OBS settings write, the capture and the
    sets load, and the two lifecycle calls - holds it across check -> call -> accept, so the
    request that arrived second at one revision is the one that is refused. It is built here
    rather than in ``create_app`` because it is this module's own serialization, and it is
    per-application because the project it protects is. Packet 09's project routes do not
    take it and cannot from here; that residual window is recorded in the progress entry.
    """
    access = (Depends(require_session),)
    app.state.live_write_lock = asyncio.Lock()
    app.add_api_route(
        OVERLAY_PATH,
        _read_or_apply_overlay,
        methods=["GET", "PUT"],
        dependencies=access,
    )
    app.add_api_route(
        OVERLAY_START_PATH, _start_overlay, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        OVERLAY_STOP_PATH, _stop_overlay, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        OVERLAY_SWAP_PATH, _swap_overlay, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        OVERLAY_RESET_SCORES_PATH, _reset_scores, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        OVERLAY_CAPTURE_PATH, _capture_overlay, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        OBS_PATH, _read_or_write_obs, methods=["GET", "PUT"], dependencies=access
    )
    app.add_api_route(
        OBS_CHECK_PATH, _check_obs, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        STARTGG_TOURNAMENTS_PATH,
        _read_tournaments,
        methods=["GET"],
        dependencies=access,
    )
    app.add_api_route(
        STARTGG_SETS_PATH, _read_sets, methods=["GET"], dependencies=access
    )
    app.add_api_route(
        STARTGG_SELECT_PATH, _select_tournament, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        STARTGG_APPLY_OVERLAY_PATH,
        _apply_set_to_overlay,
        methods=["POST"],
        dependencies=access,
    )
    app.add_api_route(
        STARTGG_APPLY_MATCH_PATH,
        _apply_set_to_match,
        methods=["POST"],
        dependencies=access,
    )
    app.add_exception_handler(LiveError, _live_error_handler)
    app.add_exception_handler(BracketError, _bracket_error_handler)


__all__ = [
    "OBS_CHECK_PATH",
    "OBS_PATH",
    "OVERLAY_CAPTURE_PATH",
    "OVERLAY_PATH",
    "OVERLAY_RESET_SCORES_PATH",
    "OVERLAY_START_PATH",
    "OVERLAY_STOP_PATH",
    "OVERLAY_SWAP_PATH",
    "STARTGG_APPLY_MATCH_PATH",
    "STARTGG_APPLY_OVERLAY_PATH",
    "STARTGG_SELECT_PATH",
    "STARTGG_SETS_PATH",
    "STARTGG_TOURNAMENTS_PATH",
    "add_live_routes",
]
