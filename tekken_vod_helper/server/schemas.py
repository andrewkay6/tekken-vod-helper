"""Request and response schemas owned by the local API (frozen in packets 02, 03 and 09)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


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
