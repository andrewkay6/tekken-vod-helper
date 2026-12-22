"""The project API: the active project, its commands, its saves and its recovery.

Six routes and no business rules. Everything the state of a project *means* -- what a
duplicate start is, which end a new mark closes, whether a recovery copy is worth
keeping -- already lives in ``services/projects.py`` and ``services/editing.py``, and
this module's whole job is to translate an HTTP request into a call on them and back
into an answer. That is what makes the two rules the packet exists for enforceable in
one place each: the optimistic-concurrency check is here, because it is about a client
holding an out of date view, and the edit itself is there, because it is about a
timeline.

The envelope is the contract. A client reads ``GET /api/v1/project``, remembers its
``revision``, sends that revision with every write, and gets the whole updated envelope
back rather than a confirmation, so it never has to re-read what it just wrote. A
stale revision is a ``409 revision_conflict`` answered *before* anything is looked up or
run, which is what lets the frontend offer "reload or reapply" instead of silently
overwriting the other view. A refused command -- an unknown name, an edit the service
rejects -- answers without touching the state or the revision either, because the check
comes first and the services refuse before they write.

Nothing here is module-level state. The one active project lives on
``app.state.project_workspace`` as a :class:`ProjectWorkspace`, built by the application
factory over the data directory it was given, so two applications hold two projects, two
revisions and two sets of runtime match ids. ``ProjectWorkspace`` is the only thing in
this module that changes over a request, and it changes only through a route that has
already passed packet 03's checks.

What a response never carries is the other half of the point. A project file names
recording directories on the machine the server runs on and can hold an OBS password;
the envelope answers presence for the paths and ``has_password`` for the credential, so
a browser can show "no source set" or "password saved" without being told either value.
Saving is deliberately *not* symmetric about the password: the file keeps the bytes the
desktop app has always written, because retiring a credential from a user's project is
an explicit migration and not a side effect of the new API reading it.

Request bodies are read by hand for the reason packet 03 states: a declared body
argument is parsed while the route is being solved, which would let an unauthenticated
caller trade a malformed document for a 422 instead of the ``unauthenticated`` 401 the
frozen check order requires.
"""

from __future__ import annotations

import json
import math
import uuid
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse, Response

from ..models import ProjectState
from ..services.editing import EditingError, EditingSession, ManagedMatch
from ..services.files import FileGrants
from ..services.projects import LoadedProject, ProjectError, ProjectRepository
from .schemas import (
    Capabilities,
    ErrorBody,
    ProjectCommandRequest,
    ProjectEnvelope,
    ProjectLoadRequest,
    ProjectMatch,
    ProjectObs,
    ProjectRecovery,
    ProjectRecoveryRequest,
    ProjectSaveRequest,
    ProjectStartgg,
    ProjectStateView,
)
from .security import redact, require_session

#: The paths this packet owns. ``/project`` is the read of the envelope; the four
#: sub-paths are its writes, one per thing an operator does with a project.
CAPABILITIES_PATH = "/api/v1/capabilities"
PROJECT_PATH = "/api/v1/project"
PROJECT_LOAD_PATH = PROJECT_PATH + "/load"
PROJECT_SAVE_PATH = PROJECT_PATH + "/save"
PROJECT_RECOVERY_PATH = PROJECT_PATH + "/recovery"
PROJECT_COMMANDS_PATH = PROJECT_PATH + "/commands"

#: Where the unsaved-work copy lives: this application's own data directory, next to
#: the job database, so a second instance offers a second project's recovery and never
#: this one's.
PROJECT_RECOVERY_FILENAME = "recovery.tvh.json"

#: The project fields that name a file or directory on the machine running the server.
#: Not one of them is ever answered; ``state.paths`` says whether each is set.
_PATH_FIELDS = (
    "video_path",
    "portrait_dir",
    "thumbnail_background_path",
    "output_dir",
    "ffmpeg_path",
    "ffprobe_path",
)

#: The fields ``update_details`` may be offered. Which of them were is read from the
#: body, because "not offered" and "offered as empty" are different requests.
_DETAIL_FIELDS = (
    "player1",
    "player2",
    "character1",
    "character2",
    "round_name",
    "notes",
)

_META_FIELDS = ("event_name", "duration")

_REVISION_CONFLICT = "The project changed since that revision."
_INVALID_COMMAND = "That command is not supported."
_MISSING_ARGUMENT = "The command is missing an argument."
_SAVE_PATH_REQUIRED = "There is no path to save this project to."
_BAD_TIME = "The time is not a usable timestamp."
_RECOVERY_GONE = "There is no recovery copy to dismiss."


class ProjectApiError(Exception):
    """A refusal this route layer makes itself, rather than one a service raised.

    ``code`` and ``status_code`` are the answer; the message is fixed text naming no
    path, no id and no value the client sent, in the same shape as the services' own
    errors. The conflict details carry the revision the server is on, which is the one
    piece of information a client needs in order to do anything other than guess.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = dict(details or {})


class ProjectWorkspace:
    """The one active project of one application, with the revision it is at.

    The workspace owns three things that have to move together: the working
    ``ProjectState``, the ``EditingSession`` numbering its matches, and where the
    project came from, if anywhere. ``project_id`` changes when the workspace takes a
    different project -- a load, an accepted recovery copy -- and with it every runtime
    match id a client could be holding; ``revision`` changes when the state is edited.
    Keeping the two apart is what lets a frontend tell "this row moved" from "somebody
    opened another VOD".

    A save does not raise the revision and neither does writing a recovery copy: both
    persist the state the revision already describes. A reload resets it to 1, because
    revision 1 of a different project is not revision 40 of this one.
    """

    def __init__(self, repository: ProjectRepository) -> None:
        self._repository = repository
        self._project_id = uuid.uuid4().hex
        self._revision = 1
        self._session = EditingSession(ProjectState())
        self._source_path: Path | None = None
        self._missing_media: tuple[str, ...] = ()

    @property
    def repository(self) -> ProjectRepository:
        return self._repository

    @property
    def session(self) -> EditingSession:
        return self._session

    @property
    def project_id(self) -> str:
        return self._project_id

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def source_path(self) -> Path | None:
        """Where this project may be saved without being told where, never a response."""
        return self._source_path

    def replace(self, loaded: LoadedProject) -> None:
        """Take a freshly read project as the active one, at revision 1."""
        self._project_id = uuid.uuid4().hex
        self._revision = 1
        self._session = EditingSession(loaded.state)
        self._source_path = loaded.source_path
        self._missing_media = tuple(loaded.missing_media)

    def saved_to(self, path: Path) -> None:
        """Remember that the project now lives at ``path``.

        Only a save calls this: opening and recovering never move a user's file, which
        is the rule that keeps a crash recovery from promoting a copy over the original.
        """
        self._source_path = Path(path)

    def check(self, expected_revision: int) -> None:
        """Refuse a write built on a revision this workspace is no longer at."""
        if expected_revision != self._revision:
            raise ProjectApiError(
                409,
                "revision_conflict",
                _REVISION_CONFLICT,
                {"current_revision": self._revision},
            )

    def accept_command(self) -> None:
        """Count one accepted edit."""
        self._revision += 1

    def envelope(self) -> ProjectEnvelope:
        """The active project as this API is allowed to describe it.

        Built from scratch on every call, so a read cannot be served from a view that
        drifted from the state, and so the runtime match ids come from the session that
        is actually addressing them.
        """
        status = self._repository.recovery_status()
        return ProjectEnvelope(
            project_id=self._project_id,
            revision=self._revision,
            has_source_path=self._source_path is not None,
            missing_media=list(self._missing_media),
            recovery=ProjectRecovery(
                available=status.available, dismissed_copy=status.dismissed_copy
            ),
            state=_state_view(self._session.state),
            matches=[_match_view(item) for item in self._session.list_matches()],
        )


def _state_view(state: ProjectState) -> ProjectStateView:
    """The working project with every path and credential taken out of it."""
    return ProjectStateView(
        event_name=state.event_name,
        description_boilerplate=state.description_boilerplate,
        reencode=state.reencode,
        duration=state.duration,
        players=list(state.players),
        characters=list(state.characters),
        player_characters=dict(state.player_characters),
        paths={name: bool(getattr(state, name, "")) for name in _PATH_FIELDS},
        # The overlay carries no path and no credential, and ``redact`` is here so that
        # adding one cannot turn into an answer that repeats it.
        overlay=redact(state.overlay.to_dict()),
        obs=ProjectObs(
            host=state.obs.host,
            port=state.obs.port,
            has_password=bool(state.obs.password),
        ),
        startgg=ProjectStartgg(tournament_slug=state.startgg.tournament_slug),
    )


def _match_view(match: ManagedMatch) -> ProjectMatch:
    """One row as the session addresses it, plus the legacy fields a client edits."""
    segment = match.segment
    return ProjectMatch(
        match_id=match.match_id,
        start=segment.start,
        end=segment.end,
        player1=segment.player1,
        player2=segment.player2,
        character1=segment.character1,
        character2=segment.character2,
        round_name=segment.round_name,
        notes=segment.notes,
        has_recovery=bool(segment.recovery),
        has_review=bool(segment.review),
    )


def _answer(model: BaseModel) -> JSONResponse:
    """A validated model, serialized once, with no help from the response machinery."""
    return JSONResponse(content=model.model_dump())


def _error(
    status_code: int, code: str, message: str, details: dict[str, Any] | None = None
) -> JSONResponse:
    """The frozen ``ErrorBody``, with every detail run through redaction first."""
    body = ErrorBody(
        code=code,
        message=message,
        details=redact(dict(details or {})),
        retryable=False,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _refusal(exc: ProjectApiError) -> JSONResponse:
    return _error(exc.status_code, exc.code, exc.message, exc.details)


async def _refusal_handler(request: Request, exc: ProjectApiError) -> Response:
    return _refusal(exc)


async def _service_error_handler(request: Request, exc: Any) -> Response:
    """Answers an ``EditingError`` or a ``ProjectError`` as the error it already is.

    Both carry their own status and stable code with fixed text, so a refused edit and a
    project that cannot be opened need no translation table here: the service said what
    happened, and this repeats it in the one shape an ``/api`` path may answer with.
    """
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


def _workspace(request: Request) -> ProjectWorkspace:
    return request.app.state.project_workspace


def _grants(request: Request) -> FileGrants:
    return request.app.state.file_grants


def _offered(body: ProjectCommandRequest, names: tuple[str, ...]) -> dict[str, Any]:
    """The named fields this document actually carried, empty ones included."""
    present = body.model_fields_set
    return {name: getattr(body, name) for name in names if name in present}


def _required(body: ProjectCommandRequest, name: str) -> Any:
    """A field a command cannot run without, or a ``422`` that wrote nothing.

    ``None`` counts as missing because the body model makes every argument optional: a
    caller that sends ``"start": null`` meant a mark and did not send one. An empty
    string is a value, which is why ``text`` may be offered as ``""`` and still reach
    the service's own answer for it.
    """
    value = _offered(body, (name,)).get(name)
    if value is None:
        raise ProjectApiError(422, "invalid_request", _MISSING_ARGUMENT)
    return value


def _seconds(value: Any) -> float:
    """A duration the project may hold: a real, finite, non-negative count of seconds.

    The service owns the rules for a *mark* and parses the timestamp text a form holds;
    ``duration`` is what a probe measured, so a number is the only honest input, and a
    caller that wants ``HH:MM:SS`` sends the seconds it means.
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ProjectApiError(422, "invalid_timestamp", _BAD_TIME) from exc
    if not math.isfinite(number) or number < 0.0:
        raise ProjectApiError(422, "invalid_timestamp", _BAD_TIME)
    return number


def _mark_start(session: EditingSession, body: ProjectCommandRequest) -> None:
    session.mark_start(_required(body, "start"))


def _set_start(session: EditingSession, body: ProjectCommandRequest) -> None:
    session.set_start(_required(body, "match_id"), _required(body, "start"))


def _set_end(session: EditingSession, body: ProjectCommandRequest) -> None:
    # No ``_required`` here: an end that is absent or null is the request's way of
    # saying this set is still running, which is what the service clears the field for.
    session.set_end(_required(body, "match_id"), body.end)


def _update_details(session: EditingSession, body: ProjectCommandRequest) -> None:
    session.update_details(
        _required(body, "match_id"), **_offered(body, _DETAIL_FIELDS)
    )


def _swap_players(session: EditingSession, body: ProjectCommandRequest) -> None:
    session.swap_players(_required(body, "match_id"))


def _delete_match(session: EditingSession, body: ProjectCommandRequest) -> None:
    session.delete_match(_required(body, "match_id"))


def _import_matches(session: EditingSession, body: ProjectCommandRequest) -> None:
    session.import_matches_json(_required(body, "text"))


def _update_project_meta(session: EditingSession, body: ProjectCommandRequest) -> None:
    """Write the project-level fields, leaving whatever was not offered alone.

    Both values are computed before either is assigned, because this is the one command
    that carries two of them and the refusal contract does not care which field a bad
    argument arrived on: a refused command writes neither. Every other command in the
    table makes a single call into a service that refuses before it writes, so only this
    handler has to hold that rule itself.
    """
    offered = _offered(body, _META_FIELDS)
    duration = _seconds(offered["duration"]) if "duration" in offered else None
    event_name = (
        (offered["event_name"] or "").strip() if "event_name" in offered else None
    )
    state = session.state
    if event_name is not None:
        state.event_name = event_name
    if duration is not None:
        state.duration = duration


#: What one command needs: the session it edits and the arguments it was offered. Seven
#: of the eight are one call into a service that refuses before it writes, which is
#: packet 08's guarantee rather than this packet's hope; the eighth validates everything
#: it was offered before it assigns any of it.
_Command = Callable[[EditingSession, ProjectCommandRequest], None]

#: The eight commands this packet supports. A name that is not in here is refused before
#: the state is read, so a typo can never become a partial edit.
_COMMANDS: Mapping[str, _Command] = MappingProxyType(
    {
        "mark_start": _mark_start,
        "set_start": _set_start,
        "set_end": _set_end,
        "update_details": _update_details,
        "swap_players": _swap_players,
        "delete_match": _delete_match,
        "import_matches_json": _import_matches,
        "update_project_meta": _update_project_meta,
    }
)


async def _read_capabilities(request: Request) -> Response:
    grants: FileGrants = _grants(request)
    return _answer(Capabilities(has_roots=bool(grants.roots())))


async def _read_project(request: Request) -> Response:
    return _answer(_workspace(request).envelope())


async def _load_project(request: Request) -> Response:
    """Open the project a grant names, reading and writing nothing else.

    The grant is resolved through packet 03's policy rather than from a path in the
    body, so this route cannot be asked to open a file the operator did not pick; and
    the load itself is the repository's read-only one, so opening a project the desktop
    app still has open cannot lose a change.
    """
    body = await _body(request, ProjectLoadRequest)
    workspace = _workspace(request)
    loaded = workspace.repository.load(_grants(request).resolve(body.grant_id))
    workspace.replace(loaded)
    return _answer(workspace.envelope())


async def _save_project(request: Request) -> Response:
    """Put the working project on disk, where the caller says or where it came from."""
    body = await _body(request, ProjectSaveRequest)
    workspace = _workspace(request)
    workspace.check(body.expected_revision)
    target = (
        _grants(request).resolve(body.grant_id)
        if body.grant_id is not None
        else workspace.source_path
    )
    if target is None:
        raise ProjectApiError(422, "save_path_required", _SAVE_PATH_REQUIRED)
    workspace.repository.save(
        workspace.session.state, target, allow_replace=body.allow_replace
    )
    workspace.saved_to(target)
    return _answer(workspace.envelope())


async def _recover_project(request: Request) -> Response:
    """The four recovery actions, each of them the repository's own.

    ``expected_revision`` is optional because the operator may answer the copy's prompt
    before touching a project: dismissing what a previous session left behind is not a
    write against this one. When it is sent, it is honoured, so a prompt opened against
    an old view cannot act on the copy of a project the operator has since loaded.
    """
    body = await _body(request, ProjectRecoveryRequest)
    workspace = _workspace(request)
    if body.expected_revision is not None:
        workspace.check(body.expected_revision)
    repository = workspace.repository
    if body.action == "accept":
        workspace.replace(repository.accept_recovery())
    elif body.action == "dismiss":
        # Asked before the repository is touched, because ``dismiss_recovery`` marks the
        # repository dismissed on its way to answering False: a refused dismiss must
        # leave no trace, and one that found no copy may not silence the recovery copies
        # this application writes afterwards.
        if not repository.recovery_status().available:
            raise ProjectApiError(404, "recovery_not_found", _RECOVERY_GONE)
        repository.dismiss_recovery()
    elif body.action == "delete":
        repository.delete_recovery()
    else:
        repository.write_recovery(workspace.session.state, workspace.source_path)
    return _answer(workspace.envelope())


async def _run_command(request: Request) -> Response:
    """One edit, at the revision the caller believed, answered with the whole envelope.

    The order is the whole contract: revision first, so a stale view is refused without
    interpreting its command; then the name, so an unsupported command is refused
    without reading its arguments; then the service, which refuses any edit it cannot
    make before it makes it. Only a call that returns raises the revision.
    """
    body = await _body(request, ProjectCommandRequest)
    workspace = _workspace(request)
    workspace.check(body.expected_revision)
    command = _COMMANDS.get(body.command)
    if command is None:
        raise ProjectApiError(422, "invalid_command", _INVALID_COMMAND)
    command(workspace.session, body)
    workspace.accept_command()
    return _answer(workspace.envelope())


def add_project_routes(app: FastAPI) -> None:
    """Attaches the project and capabilities routes behind the local session checks.

    Registered on the application router the way packets 03 and 10 register theirs, so
    ``app.routes`` stays a flat, inspectable list. Every route carries
    ``require_session``, which is the whole access policy for a read and, for a
    mutation, also the CSRF demand. The service errors are answered by handlers rather
    than by a try/except in each route because both services raise from inside a loop
    they own, and a route that caught them would have to know that loop.
    """
    access = (Depends(require_session),)
    app.add_api_route(
        CAPABILITIES_PATH, _read_capabilities, methods=["GET"], dependencies=access
    )
    app.add_api_route(PROJECT_PATH, _read_project, methods=["GET"], dependencies=access)
    app.add_api_route(PROJECT_LOAD_PATH, _load_project, methods=["POST"], dependencies=access)
    app.add_api_route(PROJECT_SAVE_PATH, _save_project, methods=["POST"], dependencies=access)
    app.add_api_route(
        PROJECT_RECOVERY_PATH, _recover_project, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        PROJECT_COMMANDS_PATH, _run_command, methods=["POST"], dependencies=access
    )
    app.add_exception_handler(ProjectApiError, _refusal_handler)
    app.add_exception_handler(EditingError, _service_error_handler)
    app.add_exception_handler(ProjectError, _service_error_handler)


__all__ = [
    "CAPABILITIES_PATH",
    "PROJECT_COMMANDS_PATH",
    "PROJECT_LOAD_PATH",
    "PROJECT_PATH",
    "PROJECT_RECOVERY_FILENAME",
    "PROJECT_RECOVERY_PATH",
    "PROJECT_SAVE_PATH",
    "ProjectApiError",
    "ProjectWorkspace",
    "add_project_routes",
]
