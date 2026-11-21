"""Request and response schemas owned by the local API (frozen in packets 02 and 03)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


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
