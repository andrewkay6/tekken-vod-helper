"""Request and response schemas owned by the local API (frozen in packets 02, 03 and 09)."""

from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from ..models import DEFAULT_OVERLAY_ACCENT_COLOR, DEFAULT_OVERLAY_OPACITY


class Health(BaseModel):
    """Readiness answer, including the two IDs the launcher waits for."""

    status: Literal["ok"] = "ok"
    api_version: Literal[1] = 1
    instance_id: str
    build_id: str | None = None


class ErrorBody(BaseModel):
    """The only error shape an ``/api`` path may return."""

    code: str
    message: str
    details: dict = Field(default_factory=dict)
    retryable: bool = False


class Session(BaseModel):
    """What a bootstrapped frontend needs from its own session, and nothing more.

    The CSRF token is the only field on purpose: the cookie value that authenticates
    the browser is never named in a body, so a page that can read this can submit
    forms without learning how it is authenticated.
    """

    csrf_token: str


class Root(BaseModel):
    """One configured directory, as a caller is allowed to see it."""

    root_id: str
    label: str


class Grant(BaseModel):
    """A path the server agreed it can open, described without saying where it is."""

    grant_id: str
    name: str
    kind: Literal["file", "directory"]
    size: int | None


class GrantRequest(BaseModel):
    """A grant asked for by root id plus a path relative to that root."""

    root_id: str
    path: str


class NativeGrantRequest(BaseModel):
    """A native picker result the desktop shell asks to be granted directly.

    The body shape is all this model owns: that the document carries a ``path`` string.
    Everything else about the path — absolute, an existing regular file, one of the four
    extensions the shell's picker offers — is the native-grant route's policy, answered
    with the frozen ``invalid_path`` 422 that never echoes the path back, because a
    rejection here is about the operator's file, not about a malformed document.
    """

    path: str


class JobProgress(BaseModel):
    """What a job says about itself: a phase label and, optionally, a fraction.

    ``fraction`` is a claim owned by the job, not a promise from the server: a phase
    that cannot be measured says so with ``None`` instead of a made-up number.
    """

    phase: str | None
    fraction: float | None


class JobError(BaseModel):
    """Why a job ended badly, in the two parts a caller can act on."""

    code: str
    message: str


class JobView(BaseModel):
    """One job, as the API is allowed to describe it.

    The snapshot body is deliberately absent: the digest is what identifies the input
    a job ran on, and the body itself can name a recording, a title or a path the
    browser has no reason to re-read. The snapshot is only ever shown by the screen
    that sent it.
    """

    job_id: str
    kind: str
    state: Literal[
        "queued", "running", "succeeded", "failed", "cancelled", "interrupted"
    ]
    snapshot_digest: str
    snapshot_revision: int | None
    progress: JobProgress
    created_at: float
    started_at: float | None
    finished_at: float | None
    cancel_requested: bool
    error: JobError | None
    artifacts: list[str]
    log_count: int
    log_truncated: bool


class JobList(BaseModel):
    """The lane, newest first. An empty list is an idle application, not an error."""

    jobs: list[JobView]


class JobLogPage(BaseModel):
    """One page of a job's log, plus where to ask for the next one.

    ``truncated`` is the job's own flag: lines were dropped because the log is full.
    Whether more pages exist is ``next_cursor`` against the record's ``log_count``, so
    a polling client never has to remember a count of its own.
    """

    lines: list[str]
    next_cursor: int
    truncated: bool


class ProjectFeatures(BaseModel):
    """What this build of the server can do, one flag per API family.

    Every key is a promise that the family answers rather than a 404, so a frontend can
    hide a screen instead of failing on it. A capability that needs an operator first
    (start.gg, YouTube) is reported by the packet that owns it, next to ``has_roots``.
    """

    project: bool = True
    editing: bool = True
    jobs: bool = True
    file_grants: bool = True


class Capabilities(BaseModel):
    """How this process is running, and what it is therefore able to offer.

    ``mode`` is ``"server"`` for every HTTP answer: the legacy Tk shell has no API, and
    a browser client that can read this route is by definition talking to the server.
    ``has_roots`` is the one honest answer a client can get about file picking: with no
    configured root there is no picker to open, only native grants.
    """

    mode: Literal["server"] = "server"
    features: ProjectFeatures = Field(default_factory=ProjectFeatures)
    has_roots: bool


class ProjectObs(BaseModel):
    """The OBS endpoint, minus the credential.

    ``has_password`` is the whole secret story a browser is allowed to know: the
    password stays in the project the server holds and in the legacy file it writes, and
    is never repeated in a response, because a response is something a page can read.
    """

    host: str
    port: int
    has_password: bool


class ProjectStartgg(BaseModel):
    """The start.gg selection. The API token is not part of the project file and so
    is not part of this answer either."""

    tournament_slug: str


class ProjectStateView(BaseModel):
    """The working project, as the API is allowed to describe it.

    A whitelist rather than a copy of ``ProjectState.to_dict``, for three reasons that
    each have a test: the media paths name directories on the machine the server runs on
    and a browser has no use for them, so they are answered as presence flags in
    ``paths``; the OBS password is a credential; and the review journal and the sequence
    rows carry evidence paths and machine reasoning that belong to the packets that own
    them. Nothing is lost by the redaction -- the server holds the real state and is the
    only thing that saves it, so a field a response does not carry is still written.
    """

    event_name: str
    description_boilerplate: str
    reencode: bool
    duration: float
    players: list[str]
    characters: list[str]
    player_characters: dict[str, str]
    paths: dict[str, bool]
    overlay: dict[str, Any]
    obs: ProjectObs
    startgg: ProjectStartgg


class ProjectMatch(BaseModel):
    """One match row, addressed by the id the running session gave it.

    The id is a session detail and appears in no project file, which is why a reload
    mints a new set of them; ``start``/``end`` are the values packet 08 stored, already
    rounded and trimmed. The row's ``recovery`` and ``review`` blocks are answered as
    flags only: the evidence is machine reasoning about the recording, and the packet
    that reads it owns showing it.
    """

    match_id: str
    start: float
    end: float | None
    player1: str
    player2: str
    character1: str
    character2: str
    round_name: str
    notes: str
    has_recovery: bool
    has_review: bool


class ProjectRecovery(BaseModel):
    """Whether unsaved work is on offer, and whether it was already refused."""

    available: bool
    dismissed_copy: bool


class ProjectEnvelope(BaseModel):
    """The active project: what it is, which revision it is at, and what it holds.

    ``project_id`` changes whenever the workspace takes a different project (a load, an
    accepted recovery copy), which is the client's cue that every id it holds is stale;
    ``revision`` changes whenever the state is edited, and a write carries the revision
    it believed it was editing. ``has_source_path`` says whether this project has a file
    to be saved back to without being told where, and ``missing_media`` names the fields
    whose paths are set but no longer point anywhere.
    """

    project_id: str
    revision: int
    has_source_path: bool
    missing_media: list[str]
    recovery: ProjectRecovery
    state: ProjectStateView
    matches: list[ProjectMatch]


class ProjectLoadRequest(BaseModel):
    """The one argument a load takes: a grant naming the project file to open."""

    grant_id: str = Field(min_length=1)


class ProjectSaveRequest(BaseModel):
    """Where to put the project, and which revision the caller thinks it is saving.

    ``grant_id`` is optional because a project that came from a file has somewhere to
    go already; ``allow_replace`` stays ``True`` for the same reason the desktop app
    autosaves over its own file, and a caller writing a copy elsewhere can say otherwise.
    """

    expected_revision: int
    grant_id: str | None = None
    allow_replace: bool = True


class ProjectRecoveryRequest(BaseModel):
    """One of the four recovery actions, and optionally the revision it was chosen at."""

    action: Literal["accept", "dismiss", "delete", "write"]
    expected_revision: int | None = None


class ProjectCommandRequest(BaseModel):
    """A single editing command.

    One model covers the family because a command is one action on one project, and the
    fields a command does not use are simply absent. That has a consequence worth
    stating: an omitted field is not a field offered as empty, which is why ``end`` and
    ``notes`` can be sent as ``null`` to clear them and why the routes read
    ``model_fields_set`` rather than testing for ``None`` when deciding what was offered.
    Timestamps stay open to the text a form holds (``MM:SS``, ``HH:MM:SS``, seconds)
    because parsing that text is packet 08's rule and this packet does not own a second,
    divergent copy of it.
    """

    expected_revision: int
    command: str
    match_id: str | None = None
    start: float | str | None = None
    end: float | str | None = None
    player1: str | None = None
    player2: str | None = None
    character1: str | None = None
    character2: str | None = None
    round_name: str | None = None
    notes: str | None = None
    text: str | None = None
    event_name: str | None = None
    duration: float | None = None


# ------------------------------------------------------------------ packet 22a: detection


class DetectionRequest(BaseModel):
    """One detection: a granted video, and the budget to run it with.

    ``options`` is deliberately untyped here and validated in
    ``services/detection.py`` instead. ``detect`` owns the ten numbers, and a client that
    sends a string where a budget belongs should get the same ``{"fields": [...]}`` answer
    it would get for a budget of the wrong sign, not a second error shape invented by the
    HTTP layer. A non-object ``options`` is reported as field ``options``.
    """

    grant_id: str = Field(min_length=1)
    options: Any | None = None


class DetectionApplyRequest(BaseModel):
    """The revision the proposal was read against, and nothing else.

    There is no ``matches`` field on purpose. What gets applied is what the run proposed;
    a client that wants different rows edits the project after applying.
    """

    expected_revision: int


class ProposalBasedOn(BaseModel):
    """Which project, at which revision, this proposal was made against.

    Both halves are needed to refuse an Apply: the revision says somebody edited since the
    run started, and the project id says the operator opened a different VOD while it ran.
    """

    project_id: str
    project_revision: int | None


class ProposalMatch(BaseModel):
    """One proposed row: ``ProjectMatch`` without its session address.

    No ``match_id`` because a proposal has not been applied, and packet 08 mints ids only
    for rows that are in the session. ``review_flags`` is the run's own reason to look at a
    row; the current pipeline writes none, so it is empty and stays worth rendering.
    """

    start: float
    end: float | None
    player1: str
    player2: str
    character1: str
    character2: str
    round_name: str
    notes: str
    has_recovery: bool
    has_review: bool
    review_flags: list[str]


class ProposalProvenance(BaseModel):
    """How a proposal came to be, in the fields that make it comparable to another run.

    ``source_name`` is the source reduced to a file name, because ``source_id`` in the run
    record is a filesystem path or a ``yt:`` marker and a response says neither.
    ``created_at``/``finished_at`` are the job's own clock, not the run's: the run record
    keeps no timestamps.
    """

    policy_hash: str | None
    model: str | None
    proposal_algorithm: str | None
    counts: dict[str, Any]
    model_calls: int | None
    refinement_status: str | None
    source_name: str | None
    created_at: float
    finished_at: float | None


class ProposalArtifacts(BaseModel):
    """Which run outputs exist. Names, never locations.

    A ``True`` is a promise that the file is in the run directory, which is all a client
    may know. Nothing here can be fetched: the packet that serves a run artifact owns a
    path, and this one does not.
    """

    run: bool
    review: bool
    predictions: bool
    project: bool


class ProposalDecision(BaseModel):
    """What an operator already did with this proposal, if anything."""

    decision: Literal["applied", "rejected"]
    at: float | None


class DetectionProposal(BaseModel):
    """The whole review document for one detection job.

    One endpoint answers a running job and a finished one, which is what lets 22b poll it
    without a second route: ``status`` is ``running`` until the job is terminal, and then it
    is the run's own verdict. ``incomplete`` is a succeeded run that stopped part-way - a
    warning, with review items and nothing to apply.
    """

    job_id: str
    state: Literal[
        "queued", "running", "succeeded", "failed", "cancelled", "interrupted"
    ]
    status: Literal["running", "complete", "incomplete", "failed", "cancelled"]
    based_on: ProposalBasedOn
    matches: list[ProposalMatch]
    review_items: list[dict[str, Any]]
    provenance: ProposalProvenance
    artifacts: ProposalArtifacts
    decision: ProposalDecision | None
    error: JobError | None


# ------------------------------------------------------------------ packet 20: integrations


#: A generous ceiling on what a credential document can hold, and a ceiling all the
#: same: these values are pasted by a person, and a caller that sends a megabyte is
#: asking for a memory problem rather than a credential.
_SECRET_MAX = 4096
_DOCUMENT_MAX = 16384
_URL_MAX = 8192


def _secret(value: str) -> str:
    """A stored value, trimmed, or nothing at all: blank is not a credential."""
    stripped = value.strip()
    if not stripped:
        # No reason text: pydantic puts the exception message in ``ctx``, and the value
        # that failed validation is never far from it in anyone's log.
        raise ValueError("blank")
    return stripped


class CredentialStatusView(BaseModel):
    """What is configured, as three booleans and the kind of provider that answered.

    No value, no length, no prefix, no filename. This is the whole answer a settings
    screen needs to show a tick, and everything it does not show is deliberate: a body
    that carried a token would put that token in a browser cache, a proxy log and any
    screenshot the operator takes.
    """

    provider_kind: str
    startgg_token: bool
    youtube_client: bool
    youtube_authorized: bool


class StartggTokenRequest(BaseModel):
    """The token, and nothing else. There is no read that would answer with it."""

    token: str = Field(min_length=1, max_length=_SECRET_MAX)

    _trimmed = field_validator("token")(_secret)


class YouTubeClientRequest(BaseModel):
    """One client, in either shape a caller has it in.

    A caller that downloaded ``client_secret_*.json`` pastes the file as text, which is
    what the legacy setup script takes on the command line; a caller that has the two
    values types them. Sending both shapes at once is refused rather than guessed, and a
    document that cannot be read is ``youtube_client_invalid`` - the code the route owns,
    not a validation report about a secret-bearing body.
    """

    client_id: str | None = Field(default=None, max_length=_SECRET_MAX)
    client_secret: str | None = Field(default=None, max_length=_SECRET_MAX)
    client_json: str | None = Field(default=None, max_length=_DOCUMENT_MAX)


class YouTubeAuthorizeRequest(BaseModel):
    """Whether to also ask the operating system for a browser.

    Default ``False``, because this server may have no desktop to open one on and a UI
    that renders the link has already done the job. The answer never depends on it: the
    link comes back either way.
    """

    open_system_browser: bool = False


class YouTubeAuthorization(BaseModel):
    """The consent link and the moment it stops working.

    ``authorization_url`` is the only place the state value may appear, because it is
    the only thing that can carry it to Google; ``expires_at`` is a wall-clock second,
    and after it the link is refused without a request to Google at all.
    """

    authorization_url: str
    expires_at: float


class YouTubeCompleteRequest(BaseModel):
    """The whole address the browser landed on, pasted.

    Only its query is read, and only to find ``state`` and ``code``; the host is not
    trusted for anything, so an operator who pastes the wrong address gets the same
    answer as anyone who guesses a state wrong.
    """

    redirect_url: str = Field(min_length=1, max_length=_URL_MAX)


# ------------------------------------------------- packet 18a: overlay, OBS and start.gg


class OverlayStatusView(BaseModel):
    """What the overlay listener says about itself, and the only shape that answers.

    ``error`` is one of the service's two machine codes (``overlay_port_conflict``,
    ``overlay_start_failed``) or ``None``. The OS bind text names the address it could
    not take and a start failure can name a filesystem path, so the code is all of it
    that comes out. A conflict is a *status* rather than a failed request: the plan's
    rule is that a busy 1337 stays visible and retryable without stopping VOD editing,
    which is why ``start`` answers 200 with ``running: false``.
    """

    running: bool
    url: str | None
    port: int
    error: str | None


class OverlayStateView(BaseModel):
    """The published scoreboard, field for field as ``OverlayState.to_dict`` writes it.

    Typed rather than a bare dict so a client can rely on all thirteen being present:
    the project envelope answers the same object as a redacted dict, and this is the
    route the Overlay Control mode writes through, so it needs the field names, not a
    bag. Nothing here is a path or a credential -- the scoreboard is text a viewer sees.
    """

    description: str
    subtitle: str
    p1name: str
    p1country: str
    p1score: int
    p1team: str
    p2name: str
    p2country: str
    p2score: int
    p2team: str
    font: str
    accent_color: str
    opacity: float


class OverlayView(BaseModel):
    """The whole Live screen's overlay half: the listener, the snapshot, the characters.

    ``character1``/``character2`` are what the project remembers for the two names
    currently on the scoreboard, because the overlay model carries no character fields
    and the desktop panel kept them in its own widgets. They are read, never written
    here: a character becomes known by being sent with a write.
    """

    status: OverlayStatusView
    overlay: OverlayStateView
    character1: str
    character2: str
    revision: int


class OverlayAppliedView(BaseModel):
    """A scoreboard change, answered as the normalized state the service published.

    The client sent what it meant; this is what the overlay will show, with the legacy
    normalization already applied (accent, opacity, trimmed text, defaulted font), so a
    form never has to re-implement a rule it just handed over.
    """

    overlay: OverlayStateView
    character1: str
    character2: str
    revision: int


class OverlayLifecycleRequest(BaseModel):
    """Start or stop the listener, at the revision the caller was looking at.

    The revision is honoured rather than needed -- starting a listener edits no project
    -- but every write in this family is answered the same way, so a client never has to
    know which POSTs are the exception.
    """

    expected_revision: int


class OverlayLifecycleView(BaseModel):
    """What the listener is doing now, after the start or stop that asked.

    A refused start is still a 200: the plan's rule is that a port another process holds
    stays visible and retryable instead of becoming a failed request, and the only way the
    Live screen can show "free 1337 and try again" is if this answer carries the code.
    """

    status: OverlayStatusView
    revision: int


class OverlayApplyRequest(BaseModel):
    """One full scoreboard snapshot, plus the two characters beside it.

    Every field defaults to what an empty ``OverlayState`` holds, because this is a PUT
    of the whole scoreboard and an omitted field is the caller agreeing to the default.
    The types are deliberately wider than the model's own: a score accepts the text a
    form holds and ``opacity`` accepts a string, because which values are *usable* is
    packet 16's rule, and a snapshot the service cannot read is
    ``invalid_overlay_state`` rather than a second, divergent validation report.

    ``opacity`` is the fraction the overlay stores (0 to 1), the same number a read
    answered with, not the percent a settings widget displays.
    """

    expected_revision: int
    description: str | None = ""
    subtitle: str | None = ""
    p1name: str | None = ""
    p1country: str | None = ""
    p1score: int | str | None = 0
    p1team: str | None = ""
    p2name: str | None = ""
    p2country: str | None = ""
    p2score: int | str | None = 0
    p2team: str | None = ""
    font: str | None = "Bahnschrift"
    accent_color: str | None = DEFAULT_OVERLAY_ACCENT_COLOR
    opacity: float | str | None = DEFAULT_OVERLAY_OPACITY
    character1: str | None = ""
    character2: str | None = ""


class OverlaySwapRequest(BaseModel):
    """Swap the two sides, carrying the characters that have to cross with them.

    The overlay model has no character fields, so the pair the caller is looking at is
    what gets swapped and returned; an absent one swaps as the empty side it is.
    """

    expected_revision: int
    character1: str | None = ""
    character2: str | None = ""


class OverlayResetRequest(BaseModel):
    """Zero both scores. No other field is offered, because none else moves."""

    expected_revision: int


class OverlayCaptureRequest(BaseModel):
    """Capture one match at the best clock the service can find.

    ``current_vod_time`` is the playhead in seconds, offered only when a VOD is loaded;
    with it absent the service applies its own priority (an active OBS recording, then
    this playhead, then a 0:00 draft) and the answer says which one it used. A value
    that is not a number is the same as not offering one, exactly as the service treats
    it, because a stalled player reporting nothing is a draft and not a bad request.
    """

    expected_revision: int
    current_vod_time: float | str | None = None
    character1: str | None = ""
    character2: str | None = ""


class CapturedMatchView(BaseModel):
    """One match row as this family answers it: the legacy fields and the session's id.

    ``match_id`` is the runtime id packet 08 mints, which is what lets the editor select
    the row a capture just created. The row's ``recovery`` and ``review`` blocks are
    absent as they are in the project envelope: they are machine evidence about the
    recording, and the packet that reads them owns answering it.
    """

    match_id: str
    start: float
    end: float | None
    player1: str
    player2: str
    character1: str
    character2: str
    round_name: str
    notes: str


class OverlayCapturedView(BaseModel):
    """The capture, how it was timed, and what OBS said.

    ``source`` is the service's own word (``"OBS"``, ``"loaded VOD"`` or ``"draft"``) and
    ``obs_message`` is the redacted status line: an OBS failure degrades the timing and
    still captures, so the operator reads why the start is not what they expected.
    """

    match: CapturedMatchView
    source: str
    obs_message: str
    revision: int


class ObsSettingsView(BaseModel):
    """The OBS endpoint, exactly as ``redacted_obs_settings`` describes it.

    ``has_password`` is the whole secret story: the password is what authenticates to the
    recording machine, and a response is something a page, a cache and a screenshot can
    all keep.
    """

    host: str
    port: int
    has_password: bool


class ObsView(BaseModel):
    """The project's OBS endpoint and the revision it was read at."""

    obs: ObsSettingsView
    revision: int


class ObsUpdateRequest(BaseModel):
    """The endpoint, field by field.

    A field that is absent keeps what the project holds; that is what makes a password
    rotatable without a form that has to re-type it, and it is why the answer can never
    echo one. ``password`` is the exception to "absent means default": offered as ``""``
    it clears the credential, offered as nothing it stays, which are the only two things
    a settings screen can honestly mean.
    """

    expected_revision: int
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    password: str | None = None


class ObsCheckRequest(BaseModel):
    """Ask OBS how it is doing, with the endpoint the project already holds.

    Nothing else is offered: the settings under test are the project's, which is what
    makes the check answer the same question the next capture will ask. The revision is
    here because the check reads those settings out of the project.
    """

    expected_revision: int


class ObsCheckView(BaseModel):
    """What OBS said, after every string in it passed the service's redaction gate.

    ``connected: false`` is an answer and not a failure: the Live screen shows the status
    and the operator retries from there, so a machine with OBS closed gets this at 200
    rather than a 503 that would read as a broken server.
    """

    connected: bool
    recording: bool
    paused: bool
    duration_seconds: float
    timecode: str
    message: str
    revision: int


class StartggTournamentView(BaseModel):
    """One tournament the token administers, including the label it was picked by.

    ``label`` is ``"Name (slug)"``, the text the pick list shows and the text
    ``POST .../select`` accepts back, so a client never has to rebuild it.
    """

    name: str
    slug: str
    start_at: int
    label: str


class StartggTournamentsView(BaseModel):
    """The tournament list, as the provider just answered it.

    No revision: this reads the provider and nothing about the project.
    """

    tournaments: list[StartggTournamentView]


class StartggSetView(BaseModel):
    """One bracket set as the picker draws its card.

    ``label`` is the disambiguated pick text the two apply routes take back, and
    ``state_label`` is the provider's numeric state as the legacy word. The characters
    are what the project remembers for those two names -- "if known" means a remembered
    default, because a bracket listing says who is playing and nothing about which side
    played which character.
    """

    label: str
    id: str
    event_name: str
    round_name: str
    round: int
    identifier: str
    player1: str
    player2: str
    character1: str
    character2: str
    state: int
    state_label: str


class StartggRoundView(BaseModel):
    """One column of the bracket board."""

    round_name: str
    sets: list[StartggSetView]


class StartggSectionView(BaseModel):
    """Winners, Losers, Finals or Other, with its rounds in bracket order."""

    section_name: str
    rounds: list[StartggRoundView]


class StartggEventView(BaseModel):
    """One event's whole bracket, grouped the way the legacy picker renders it."""

    event_name: str
    sections: list[StartggSectionView]


class StartggSetsView(BaseModel):
    """The flat pick list and the board, from one call.

    Both because the window shows both: the combo box needs the flat labeled list in the
    service's order and the canvas needs the event/section/round grouping, and deriving
    the second from the first in TypeScript would be a second copy of packet 17's layout
    rules.
    """

    slug: str
    sets: list[StartggSetView]
    grouped: list[StartggEventView]
    revision: int


class StartggSelectRequest(BaseModel):
    """The tournament to point at, by label or by slug.

    Either spelling, because that is what ``select_tournament`` takes: the label the pick
    list showed, the bare slug, or a pasted start.gg URL.
    """

    expected_revision: int
    slug_or_label: str = Field(min_length=1)


class StartggSelectionView(BaseModel):
    """What is selected now, and what that loaded.

    ``tournament`` is ``None`` for a bare slug no fetched tournament matched, which is a
    success and not a failure -- the slug is recorded and the sets come from a cache or a
    later fetch. ``slug`` is what the project now holds, which is the only answer that
    says which tournament the next ``/sets`` would read.
    """

    tournament: StartggTournamentView | None
    slug: str
    sets: list[StartggSetView]
    grouped: list[StartggEventView]
    revision: int


class StartggApplyOverlayRequest(BaseModel):
    """Load a labeled set into the scoreboard.

    ``current_character1``/``current_character2`` are the characters beside the two names
    *already* on the overlay. They are offered because they count as observations: a
    character somebody put on this scoreboard deliberately is not replaced by a
    remembered default, which is packet 17's rule and this is the route that has to
    carry it.
    """

    expected_revision: int
    label: str = Field(min_length=1)
    current_character1: str | None = ""
    current_character2: str | None = ""


class StartggAppliedOverlayView(BaseModel):
    """The scoreboard as the set filled it, and the characters to show beside it.

    This is the *form* the Overlay Control mode shows, not yet the published snapshot:
    loading a bracket set moves the operator's scoreboard, and Apply publishes it. That
    is the legacy order, and a route that published on the operator's behalf would put a
    bracket listing on stream without the click that means it.
    """

    label: str
    overlay: OverlayStateView
    character1: str
    character2: str
    revision: int


class StartggSlotView(BaseModel):
    """One (player, character) pair offered as evidence about this recording."""

    player: str | None = ""
    character: str | None = ""


class StartggApplyMatchRequest(BaseModel):
    """Load a labeled set into one match row, addressed by its runtime id.

    ``current_slots`` are the pairs currently on screen; with the characters already on
    the row they are what an observed placement is measured against, so a remembered
    default cannot quietly overwrite either.
    """

    expected_revision: int
    label: str = Field(min_length=1)
    match_id: str = Field(min_length=1)
    current_slots: list[StartggSlotView] = Field(default_factory=list)


class StartggAppliedMatchView(BaseModel):
    """The row as the set filled it, and which keeps were made.

    ``kept_observed_players`` names the players whose observed character beat a different
    remembered default, because a familiar name paired with an unfamiliar character has
    to read as evidence from the tape rather than as a stale default nobody checked.
    """

    label: str
    event_name: str
    kept_observed_players: list[str]
    match: CapturedMatchView
    revision: int


# ------------------------------------------------------------------ packet 15a: export


class ExportPlanRequest(BaseModel):
    """A dry run of the export the active project would write.

    ``expected_revision`` is here because a plan is a statement about one view of the
    project: a plan built against revision 3 and shown beside revision 9's rows is a lie
    about clips that may no longer exist. ``metadata_only`` changes what the same plan
    would leave on disk -- the folders, thumbnail and every sidecar either way, the clips
    only when it is false -- so the screen that offers both buttons asks one question.
    """

    expected_revision: int
    metadata_only: bool = False


class ExportSubmitRequest(BaseModel):
    """The export to queue, at the revision the caller was looking at.

    ``output_dir_grant_id`` is the only way to name a directory that is not the project's
    own, and it is a grant rather than a path for packet 03's reason: a browser-side
    string is not a location this server agreed it may write into. Omitted, the project's
    ``output_dir`` is the export root, which is what the desktop app has always done.
    """

    expected_revision: int
    metadata_only: bool = False
    output_dir_grant_id: str | None = Field(default=None, min_length=1)


class ExportOutputView(BaseModel):
    """Where an export writes, as a response is allowed to say.

    ``output_name`` is the base name of the export root and never its path: an operator's
    recording share is a fact about the machine the server runs on, in the same way a
    project's media path is, and packet 09 answers those as presence flags.
    ``upload_directory`` is the fixed folder inside that root that holds the clips and the
    manifest -- a layout constant from the export service, not a location.
    """

    has_output_dir: bool
    output_name: str | None
    upload_directory: str


class ExportPlannedClip(BaseModel):
    """One clip an export would write, by name and by bounds.

    Every name is a base name relative to the export root, so a screen can show what the
    manifest will list without learning where the operator keeps it. ``match_index`` is
    the 1-based ordinal the manifest and the sidecars use, not the session's ``match_id``:
    an export is addressed by the row it came from, and a runtime id is a fact about the
    workspace that no longer owns the job once it is submitted.
    """

    match_index: int
    upload_id: str
    folder_name: str
    clip_name: str
    thumbnail_name: str
    metadata_name: str
    title_name: str
    description_name: str
    youtube_metadata_name: str
    start: float
    end: float
    duration: float


class ExportWrittenClip(ExportPlannedClip):
    """A planned clip plus what the job actually left behind.

    The two flags are read off the export root after the job stopped rather than counted
    while it ran, so they say what is on disk -- which is the only thing a cancelled
    export's operator can act on.
    """

    cut: bool
    metadata_written: bool


class ExportHeldClip(BaseModel):
    """A clip the plan refuses to cut, with the reasons the plan gives.

    A held clip is reported and never silently dropped: ``services/exports.py`` carries the
    same rule into the manifest, and this is the answer that lets a screen say *why* before
    anybody exports.
    """

    match_index: int
    start: float | None
    end: float | None
    reasons: list[str]
    severity: str | None
    review_kind: str | None


class ExportSkippedClip(BaseModel):
    """A clip the plan could not give a usable end for.

    Distinct from a hold on purpose: a hold is a reviewer's decision that has to be
    answered, and this is arithmetic that failed -- an end that is missing or sits at or
    before the start. The legacy export logs one line per skip; this is the same fact with
    a place to put it.
    """

    match_index: int
    start: float | None
    end: float | None
    reason: str


class ExportUnplacedInterval(BaseModel):
    """A stretch of the recording no clip claims."""

    start: float
    end: float
    seconds: float


class ExportCounts(BaseModel):
    """The one arithmetic both the plan and the result answer with.

    ``clips_written`` and ``metadata_written`` are the two a dry run can only answer 0 for,
    which is why they live in the same model rather than in a second one a client would
    have to keep in step field by field.
    """

    segments: int
    clips_planned: int
    clips_written: int
    metadata_written: int
    held: int
    skipped: int
    clip_seconds: float
    unplaced_intervals: int
    unplaced_seconds: float


class ExportPlanView(BaseModel):
    """What an export would write, and what it would leave out.

    Nothing was created to answer this: the plan is the same ``boundary_review.export_plan``
    result the export itself obeys, so the confirmation and the export cannot disagree about
    which clips exist. ``held_report`` is the service's own human text, redacted like every
    other string here.
    """

    project_id: str
    revision: int
    metadata_only: bool
    output: ExportOutputView
    counts: ExportCounts
    planned: list[ExportPlannedClip]
    held: list[ExportHeldClip]
    skipped: list[ExportSkippedClip]
    unplaced_play: list[ExportUnplacedInterval]
    held_report: str


class ExportBasedOn(BaseModel):
    """Which project, at which revision, this export was submitted against.

    The snapshot is the answer to "what did this job read?"; these two fields are the
    answer to "was that the project I was looking at?", because the job never re-reads the
    workspace and an edit made while it ran is deliberately not in it.
    """

    project_id: str
    project_revision: int | None


class ExportManifestView(BaseModel):
    """Summary of ``_youtube_uploads/manifest.json``, without its paths.

    ``entries`` is the upload queue's length and ``held`` the block the manifest carries
    beside it: a folder that quietly omits a held match is the failure this whole family
    reports instead of hiding.
    """

    written: bool
    name: str
    entries: int
    held: int
    unplaced_intervals: int


class ExportIncompleteView(BaseModel):
    """The notice that an export stopped before it was through.

    A cancelled or failed export leaves real files behind -- a clip, its sidecars, no
    manifest -- and "it stopped" is not the same answer as "it wrote nothing".
    ``clips_not_started`` is what the operator has left to do before retrying.
    """

    incomplete: bool
    reason: Literal["cancelled", "failed", "interrupted"] | None
    detail: str | None
    clips_not_started: int


class ExportResultView(BaseModel):
    """One export job's outcome, answered the same way whatever it did.

    ``state`` is the lane's own record and ``status`` this packet's reading of it, so a
    client polling this route sees one shape from the first response to the last:
    ``running`` until the job is terminal, then ``complete``, ``failed``, ``cancelled`` or
    ``interrupted``. The counts and per-clip flags come from the export root, the holds and
    skips from the plan the job was built from, and no field here is a filesystem location.
    """

    job_id: str
    state: Literal[
        "queued", "running", "succeeded", "failed", "cancelled", "interrupted"
    ]
    status: Literal["running", "complete", "failed", "cancelled", "interrupted"]
    metadata_only: bool
    based_on: ExportBasedOn
    output: ExportOutputView
    counts: ExportCounts
    clips: list[ExportWrittenClip]
    held: list[ExportHeldClip]
    skipped: list[ExportSkippedClip]
    manifest: ExportManifestView
    incomplete: ExportIncompleteView
    error: JobError | None


# --------------------------------------------------------------- packet 21a: upload review


class UploadVideoSnapshot(BaseModel):
    """One channel video, as this API accepts and describes it.

    The request direction carries only what automatic matching reads (``video_id``, ``title``,
    and optionally a bare ``video_file`` name for the export-ID-in-filename rule); a directory
    or a host path in ``video_file`` is reduced to its last component, because a name is
    evidence about a clip and a path is a fact about the machine the server runs on. The
    response direction adds the provider status fields the review screen shows beside a title.
    ``thumbnail_url`` is the provider's own public thumbnail address, never a local one.
    """

    video_id: str = Field(min_length=1, max_length=64)
    title: str = ""
    description: str = ""
    tags: list[str] | str = []
    privacy_status: str = ""
    upload_status: str = ""
    processing_status: str = ""
    published_at: str = ""
    channel_title: str = ""
    thumbnail_url: str = ""
    video_file: str = ""

    @field_validator("video_file")
    @classmethod
    def _base_video_file(cls, value: str) -> str:
        """Keep the last path component of a clip name, however the caller spelled it."""
        text = str(value or "").strip()
        if not text:
            return ""
        for candidate in (PureWindowsPath(text), PurePosixPath(text)):
            try:
                name = candidate.name
            except (ValueError, IndexError):
                continue
            if name:
                return name
        return ""


class UploadLoadRequest(BaseModel):
    """Load one export's upload manifest, by grant.

    ``grant_id`` is the only way to name a folder here, for packet 03's reason: a browser-side
    path is not a location this server agreed it may read. ``videos`` carries a video list the
    caller already holds (the Match YouTube Video window keeps one), and ``fetch_videos`` asks
    this server to read the channel itself instead. Both a list and ``fetch_videos`` is refused:
    two answers to "which videos?" is a question this server does not settle by precedence.
    """

    grant_id: str = Field(min_length=1)
    videos: list[UploadVideoSnapshot] | None = None
    fetch_videos: bool = False


class UploadVideosRequest(BaseModel):
    """Refresh the channel's recent videos and re-run automatic matching.

    ``max_results`` is bounded by the provider at 50. Playlists come back with the videos
    because the two are read by the same screen in the same breath, and a second round trip to
    list them would be a second provider call for nothing.
    """

    max_results: int = Field(default=50, ge=1, le=50)
    include_playlists: bool = True


class UploadMatchRequest(BaseModel):
    """Assign or clear the one video a row is.

    ``video_id`` omitted or empty clears the row's confirmed pairing, which returns it to
    automatic matching; a value assigns it, and is refused if that video is already confirmed
    against a different row.
    """

    expected_revision: int
    video_id: str | None = None


class UploadDefaultsRequest(BaseModel):
    """The submission-wide choices a row falls back to.

    ``null`` means "unset, so the review service's own per-row default applies" -- including
    the legacy rule that a matched row with export metadata is treated as public rather than
    demoted to the ``private`` its sidecar says. An empty ``playlist_id`` clears the choice.
    """

    visibility: Literal["private", "unlisted", "public"] | None = None
    playlist_id: str | None = None


class UploadRowEditRequest(BaseModel):
    """Stage one row's edits, and/or the submission defaults. In memory only.

    Every field is optional and an omitted field is left alone; ``thumbnail_choice`` and
    ``thumbnail_grant_id`` are the two shapes of one intent and are refused together, as are
    row edits sent to the ``_defaults`` address, which owns no row. Nothing here can reach
    YouTube: a staged edit is a fact about this workspace until ``save`` writes the local file
    or ``preview`` puts the value in front of the operator to confirm.
    """

    expected_revision: int
    title: str | None = None
    description: str | None = None
    tags: list[str] | str | None = None
    visibility: Literal["private", "unlisted", "public"] | None = None
    playlist_id: str | None = None
    thumbnail_choice: Literal["keep", "clear", "export"] | None = None
    thumbnail_grant_id: str | None = Field(default=None, min_length=1)
    defaults: UploadDefaultsRequest | None = None


class UploadSaveRequest(BaseModel):
    """Write the staged edits to the local files.

    ``upload_ids`` narrows the save to named rows; omitted, every dirty row is written. The
    rows are independent files, so a row that cannot be written is reported and its
    neighbours are still saved.
    """

    expected_revision: int
    upload_ids: list[str] | None = None


class UploadRevertRequest(BaseModel):
    """Throw away staged edits, per row or everywhere. Writes nothing anywhere."""

    expected_revision: int
    upload_ids: list[str] | None = None


class UploadPreviewRequest(BaseModel):
    """Ask for the exact payload a submission would send.

    ``upload_ids`` narrows the preview to named rows; omitted, every row that can be submitted
    is included. A preview is a confirmation of one payload at one revision, so it changes no
    state and asks no question of the provider.
    """

    expected_revision: int
    upload_ids: list[str] | None = None


class UploadSubmitRequest(BaseModel):
    """Submit the preview that was just reviewed.

    There is no payload on this request, deliberately: what gets submitted is the document the
    ``preview_id`` was minted for, and a body that could carry different rows is how a
    confirmation stops meaning the thing it confirmed.
    """

    preview_id: str = Field(min_length=1, max_length=128)
    expected_revision: int


class UploadManifestView(BaseModel):
    """The loaded manifest, named and never located."""

    grant_id: str
    name: str
    export_name: str | None
    upload_directory: str
    entries: int
    videos_provided: int


class UploadPlaylistView(BaseModel):
    """One of the channel's playlists, as a dropdown needs it."""

    playlist_id: str
    title: str


class UploadYouTubeStatusView(BaseModel):
    """What the provider says about the matched video, and nothing else.

    ``upload_status``/``processing_status`` decide whether a metadata update will stick, which
    is why the review screen shows them beside a title; ``thumbnail_url`` is the provider's
    public address for the video's current thumbnail.
    """

    upload_status: str
    processing_status: str
    privacy_status: str
    published_at: str
    channel_title: str
    thumbnail_url: str


class UploadYouTubeView(BaseModel):
    """What this application can currently ask of YouTube.

    Two booleans and a provider kind: whether an OAuth client is stored, whether a channel is
    authorized, and which credential provider answered. Never a token, a client id, a secret or
    the file a provider keeps them in.
    """

    client_configured: bool
    authorized: bool
    provider_kind: str
    videos_loaded: bool
    video_count: int
    playlists: list[UploadPlaylistView]


class UploadDefaultsView(BaseModel):
    """The submission-wide choices, with the selected playlist's title beside its id."""

    visibility: str | None
    playlist_id: str | None
    playlist_name: str | None


class UploadMetadataView(BaseModel):
    """One view of one row's metadata, in the shape a submission sends.

    ``thumbnail_name`` is the base name of the file a thumbnail update would upload and
    ``has_thumbnail`` says whether there is one at all: the path itself belongs to the export
    folder and is not this response's to repeat.
    """

    title: str
    description: str
    tags: list[str]
    visibility: str
    thumbnail_name: str | None
    has_thumbnail: bool
    playlist_id: str | None
    playlist_name: str | None


class UploadRowView(BaseModel):
    """One export row: how it matched, what is staged, and what would be sent.

    ``match_status`` is the screen's one-word answer (``matched``, ``ambiguous``,
    ``unmatched``, or ``unassigned`` for a row the manifest never gave an export ID);
    ``addressable`` says whether ``upload_id`` can be used in a path at all, which a row
    without an ID cannot. ``pending``, ``saved``, ``live`` and ``effective`` are the four
    views the Upload Manager puts side by side: what is staged, what the local file says, what
    the channel says, and what a submission would send. ``blockers`` names why a row is not
    submittable, in the same vocabulary every route refuses by.
    """

    upload_id: str
    addressable: bool
    clip_name: str | None
    folder_name: str | None
    match_status: Literal["matched", "ambiguous", "unmatched", "unassigned"]
    matched_video_id: str
    saved_video_id: str
    match_method: str
    ambiguous: bool
    ambiguity_reason: str
    ambiguity_detail: str
    candidates: list[str]
    dirty: bool
    saved_locally: bool
    reverted: bool
    pending: dict[str, Any]
    saved: UploadMetadataView
    live: UploadMetadataView | None
    effective: UploadMetadataView
    video: UploadYouTubeStatusView | None
    submittable: bool
    blockers: list[str]


class UploadCountsView(BaseModel):
    """The row arithmetic the queue summary shows."""

    rows: int
    matched: int
    ambiguous: int
    unmatched: int
    dirty: int
    submittable: int


class UploadReviewView(BaseModel):
    """The whole upload review session as this server holds it.

    One answer for both screens: the Upload Manager reads the rows and the queue summary, and
    the Match YouTube Video window reads the same rows against the same video list. ``revision``
    is what every mutation here has to name, and a reload of a different manifest starts again
    at 1 for packet 09's reason -- revision 1 of one export is not revision 40 of another.
    """

    revision: int
    loaded: bool
    manifest: UploadManifestView | None
    youtube: UploadYouTubeView
    defaults: UploadDefaultsView
    counts: UploadCountsView
    rows: list[UploadRowView]


class UploadSaveRowResult(BaseModel):
    """One row's local save: written, or refused with the review service's own code."""

    upload_id: str
    saved: bool
    code: str
    message: str


class UploadMutationView(BaseModel):
    """What an accepted mutation now holds: the rows, the counts, the new revision.

    Every writing route answers with the state it produced rather than a bare acknowledgement,
    which is packet 09's rule and the reason a screen never has to guess whether its own edit
    is in the copy it is showing.
    """

    revision: int
    counts: UploadCountsView
    rows: list[UploadRowView]
    results: list[UploadSaveRowResult] = Field(default_factory=list)


class UploadRevertView(BaseModel):
    """Which rows were reverted and what is left staged."""

    revision: int
    reverted: list[str]
    counts: UploadCountsView
    rows: list[UploadRowView]


class UploadPreviewRow(BaseModel):
    """One row exactly as a submission would send it.

    The value the operator is being asked to confirm is the value that goes out: the resolved
    title, description, tags, visibility, thumbnail and playlist, with the local thumbnail
    reduced to its base name.
    """

    upload_id: str
    video_id: str
    clip_name: str | None
    title: str
    description: str
    tags: list[str]
    visibility: str
    thumbnail_name: str | None
    has_thumbnail: bool
    playlist_id: str | None
    playlist_name: str | None


class UploadPreviewView(BaseModel):
    """A confirmation: the payload, the revision it was read at, and its handle.

    ``preview_id`` is a capability, not a label: it is minted here, held only in this process,
    spent by the first submission that names it, and bound to ``payload_sha256`` -- the digest
    of the exact payload below. ``expires_at`` is the deadline after which it is refused.
    """

    preview_id: str
    revision: int
    expires_at: float
    payload_sha256: str
    row_count: int
    warnings: list[str]
    rows: list[UploadPreviewRow]


class UploadSubmissionStepView(BaseModel):
    """One outside call one row made.

    ``kind`` names the call (``metadata``, ``thumbnail`` or ``playlist``) and ``status`` says
    what became of it: ``deduplicated`` means the video was already in that playlist or that
    this submission already added it, so nothing was sent and nothing failed.
    """

    kind: Literal["metadata", "thumbnail", "playlist"]
    status: Literal[
        "succeeded", "failed", "uncertain", "skipped", "deduplicated"
    ]
    retryable: bool
    code: str
    detail: str


class UploadSubmissionRowView(BaseModel):
    """One row's outcome, and whether asking again is a good idea.

    ``uncertain`` is the answer that matters most and the reason it is not folded into
    ``failed``: the call left this process and its outcome is unknown, so a blind retry can
    double-apply a description or a playlist entry. The row is still retryable, but the screen
    has to say the word ``uncertain`` rather than offering a quiet "try again".
    """

    upload_id: str
    video_id: str
    title: str
    status: Literal["succeeded", "failed", "uncertain", "not_started"]
    retryable: bool
    code: str
    detail: str
    steps: list[UploadSubmissionStepView]
    thumbnail_name: str | None = None
    playlist_id: str | None = None


class UploadSubmissionCountsView(BaseModel):
    """The one arithmetic the result route and a retry decision both need."""

    rows: int
    succeeded: int
    failed: int
    uncertain: int
    not_started: int
    retryable: int


class UploadSubmissionBasedOn(BaseModel):
    """What a submission was confirmed against.

    ``payload_sha256`` is the digest the preview minted, so an operator comparing two runs can
    tell a retry of the same payload from a re-review of a changed one.
    """

    revision: int
    payload_sha256: str
    manifest_name: str | None


class UploadSubmissionResultView(BaseModel):
    """One submission job's per-row outcome, answered the same way at every stage.

    ``status`` is this packet's reading of the lane and the rows together: ``running`` until
    the job is terminal, then ``complete`` (every row succeeded), ``partial`` (some rows did
    not), ``failed`` (nothing was applied or the job itself failed), ``cancelled`` or
    ``interrupted``. A job that applied nine of ten rows is ``partial`` and not ``failed``,
    because the nine are on YouTube and saying otherwise would invite an operator to redo them.
    """

    job_id: str
    state: Literal[
        "queued", "running", "succeeded", "failed", "cancelled", "interrupted"
    ]
    status: Literal[
        "running", "complete", "partial", "failed", "cancelled", "interrupted"
    ]
    based_on: UploadSubmissionBasedOn
    counts: UploadSubmissionCountsView
    rows: list[UploadSubmissionRowView]
    error: JobError | None


# ------------------------------------------------------------------ packet 12b: playback


class PlaybackPrepareRequest(BaseModel):
    """The one argument a playback preparation takes: a granted recording.

    A grant id, never a path: :meth:`FileGrants.resolve` is the only way a source path
    enters the playback lane, so a body that named a location would be a 422 about a
    field that does not exist.
    """

    grant_id: str = Field(min_length=1)


class PlaybackSourceTimeMapping(BaseModel):
    """How preview seconds turn back into source seconds, as a response may say it.

    ``source_start_time`` is the timestamp origin of the original recording and
    ``artifact_origin`` the origin of the playable file as measured from that file -
    the source's own for direct playback, the built artifact's for a remux or proxy.
    A preview mark at ``p`` therefore names source time
    ``p - artifact_origin + source_start_time``. ``is_vfr`` is the source's own
    variable-frame-rate verdict; the exact review frames always come from the
    original source, which this mapping points back at without ever naming it.
    """

    source_start_time: float
    artifact_origin: float
    is_vfr: bool


class PlaybackStateView(BaseModel):
    """One grant's prepared playback state, the same shape from a submission and a read.

    ``status`` is this family's own vocabulary over the lane's six states:
    ``not_prepared`` (no preparation has run), ``queued``/``running`` (a job owns the
    lane for this grant), ``ready`` (the strategy is decided and the playable file
    exists), ``failed`` and ``cancelled`` (the job ended without a playable file).
    ``strategy`` is ``direct``, ``remux`` or ``proxy`` once decided and ``null``
    before. ``playback_url`` is ``/api/v1/media/{grant_id}`` for a direct source and
    ``/api/v1/playback/artifacts/{cache_key}`` for a cached artifact once ready, and
    ``null`` otherwise. ``source_time_mapping`` travels with it, ``null`` until the
    file is ready. ``error`` is the failed job's own pair, ``null`` for every other
    state. Nothing here is a filesystem location: the state is addressed by the grant
    id and the artifact by its cache key, and the explanation is the preparation's
    own reason in fixed, redacted text.
    """

    grant_id: str
    status: Literal[
        "not_prepared", "queued", "running", "ready", "failed", "cancelled"
    ]
    strategy: Literal["direct", "remux", "proxy"] | None
    explanation: str
    playback_url: str | None
    source_time_mapping: PlaybackSourceTimeMapping | None
    job_id: str | None
    error: JobError | None
