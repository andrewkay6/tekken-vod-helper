"""The job API: read the lane, page its log, ask it to stop.

Four routes, all of them reads of state the application already owns or one flag on
that state, and no submission. Job submission is deliberately absent: a packet that
adds a feature (export, detection, playback preparation) is what knows what a job
means, and until then the only caller is in-process. That also means nothing here may
run a job on the event loop, so every handler is a lookup and a translation.

Every route carries packet 03's dependencies, so the checks run before a job id is
resolved: a stranger cannot use a 404 against ``/api/v1/jobs/{job_id}`` to learn
whether an id belongs to this application, and the 405 and unowned-path answers stay
packet 02's. The bodies these routes answer with are the two things the plan freezes
for polling - the record and a page of log - and neither of them has ever seen a
snapshot: the input a job ran on is described by its digest, because a snapshot can
name a recording, a title or a path that no response needs to repeat.

Errors are answered as the frozen ``ErrorBody`` here rather than raised: 404, 409 and
422 are codes of this packet's own, packet 02's status table is not this packet's to
widen, and ``details`` stays empty so nothing a client invented comes back at it.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import Depends, FastAPI, Request
from starlette.responses import JSONResponse, Response

from ..runtime.jobs import (
    DEFAULT_LOG_LIMIT,
    JOB_ID_PATTERN,
    MAX_LOG_LIMIT,
    JobFinished,
    JobNotFound,
    JobService,
)
from .schemas import ErrorBody, JobList, JobLogPage, JobView
from .security import require_session

#: The paths this packet owns. A submission route is not among them.
JOBS_PATH = "/api/v1/jobs"
JOB_PATH = "/api/v1/jobs/{job_id}"
JOB_LOG_PATH = "/api/v1/jobs/{job_id}/log"
JOB_CANCEL_PATH = "/api/v1/jobs/{job_id}/cancel"

#: The list page is fixed: a polling client asks again, it does not widen the window.
LIST_LIMIT = 50

#: The log defaults the contract freezes, as they arrive in a query string.
DEFAULT_CURSOR_TEXT = "0"
DEFAULT_LIMIT_TEXT = str(DEFAULT_LOG_LIMIT)

#: A cursor or limit is ASCII digits, and no longer than this. Twenty characters is
#: already past the largest integer the store can bind, so a longer value is not a
#: cursor anyone meant to send.
MAX_NUMBER_DIGITS = 20
_ASCII_DIGITS = re.compile(rf"\A[0-9]{{1,{MAX_NUMBER_DIGITS}}}\Z")

_JOB_NOT_FOUND_MESSAGE = "No job has this id."
_JOB_FINISHED_MESSAGE = "This job already finished."
_INVALID_WINDOW_MESSAGE = "The log cursor or limit is not valid."


def job_view(job: Any) -> JobView:
    """This module's public name for the record view.

    A feature packet that submits a job answers with the job in exactly the shape
    ``GET /api/v1/jobs/{job_id}`` uses, and a second copy of the field list is how two
    views drift. Importing the one view is the additive alternative to widening this
    packet's routes.
    """
    return _view(job)


def _answer(model: Any) -> JSONResponse:
    """A validated model, serialized once, with no help from the response machinery."""
    return JSONResponse(content=model.model_dump())


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    """The frozen ``ErrorBody``, with no details to give anything back."""
    body = ErrorBody(code=code, message=message, details={}, retryable=False)
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _job_not_found() -> JSONResponse:
    return _error(404, "job_not_found", _JOB_NOT_FOUND_MESSAGE)


def _service(request: Request) -> JobService:
    return request.app.state.jobs


def _view(job: Any) -> JobView:
    """The runtime record as the one shape this API may answer with.

    Field by field rather than by an ORM-style ``from_attributes``: the record grows
    towards whatever a worker needs, and a view that copied whatever it found would
    leak the next field the moment someone adds it.
    """
    return JobView(
        job_id=job.job_id,
        kind=job.kind,
        state=job.state,
        snapshot_digest=job.snapshot_digest,
        snapshot_revision=job.snapshot_revision,
        progress={"phase": job.progress.phase, "fraction": job.progress.fraction},
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        cancel_requested=job.cancel_requested,
        error=(
            None
            if job.error is None
            else {"code": job.error.code, "message": job.error.message}
        ),
        artifacts=list(job.artifacts),
        log_count=job.log_count,
        log_truncated=job.log_truncated,
    )


def _whole_number(text: str) -> int | None:
    """A non-negative integer in ASCII digits, or ``None`` for anything else.

    ``str.isdigit`` is not the question to ask. It is True for a superscript two, which
    ``int`` then refuses with a ValueError, and it is True for the digits of other
    alphabets, which would silently mean something else; Python also refuses to convert
    a digit string longer than 4300 characters at all. All three are a bad request, and
    none of them is a reason to answer 500 or to leak a conversion error. The length cap
    is generous on purpose: it is already past the largest integer the store can bind,
    so a longer value cannot be a cursor anyone meant.
    """
    if not _ASCII_DIGITS.match(text):
        return None
    return int(text)


def _log_window(request: Request) -> tuple[int, int] | None:
    """The requested cursor and limit, or ``None`` for anything outside the contract.

    Read from the query string by hand for the same reason packet 03 reads its body by
    hand: a declared argument is parsed while the route is being solved, and a request
    with no session should be refused, not answered with a validation report about a
    document the server never agreed to look at.
    """
    cursor = _whole_number(request.query_params.get("cursor", DEFAULT_CURSOR_TEXT))
    limit = _whole_number(request.query_params.get("limit", DEFAULT_LIMIT_TEXT))
    if cursor is None or limit is None:
        return None
    if not 1 <= limit <= MAX_LOG_LIMIT:
        return None
    return cursor, limit


async def _list_jobs(request: Request) -> Response:
    jobs = _service(request).list(LIST_LIMIT)
    return _answer(JobList(jobs=[_view(job) for job in jobs]))


async def _read_job(job_id: str, request: Request) -> Response:
    if not JOB_ID_PATTERN.match(job_id):
        return _job_not_found()
    try:
        job = _service(request).get(job_id)
    except JobNotFound:
        return _job_not_found()
    return _answer(_view(job))


async def _read_job_log(job_id: str, request: Request) -> Response:
    window = _log_window(request)
    if window is None:
        return _error(422, "invalid_request", _INVALID_WINDOW_MESSAGE)
    if not JOB_ID_PATTERN.match(job_id):
        return _job_not_found()
    try:
        lines, next_cursor, truncated = _service(request).read_log(
            job_id, cursor=window[0], limit=window[1]
        )
    except JobNotFound:
        return _job_not_found()
    except ValueError:
        return _error(422, "invalid_request", _INVALID_WINDOW_MESSAGE)
    return _answer(
        JobLogPage(lines=lines, next_cursor=next_cursor, truncated=truncated)
    )


async def _cancel_job(job_id: str, request: Request) -> Response:
    if not JOB_ID_PATTERN.match(job_id):
        return _job_not_found()
    try:
        job = _service(request).cancel(job_id)
    except JobNotFound:
        return _job_not_found()
    except JobFinished:
        return _error(409, "job_finished", _JOB_FINISHED_MESSAGE)
    return _answer(_view(job))


def add_job_routes(app: FastAPI) -> None:
    """Attaches the four job routes, each behind the local session checks.

    Registered on the application router the way packet 03 registers its own, so
    ``app.routes`` stays a flat, inspectable list. ``require_session`` is the whole
    access policy for a read; the cancel route is a mutation, so the same dependency
    also demands that session's CSRF header.
    """
    access = (Depends(require_session),)
    app.add_api_route(JOBS_PATH, _list_jobs, methods=["GET"], dependencies=access)
    app.add_api_route(JOB_PATH, _read_job, methods=["GET"], dependencies=access)
    app.add_api_route(JOB_LOG_PATH, _read_job_log, methods=["GET"], dependencies=access)
    app.add_api_route(
        JOB_CANCEL_PATH, _cancel_job, methods=["POST"], dependencies=access
    )


__all__ = [
    "JOB_CANCEL_PATH",
    "JOB_LOG_PATH",
    "JOB_PATH",
    "JOBS_PATH",
    "LIST_LIMIT",
    "add_job_routes",
    "job_view",
]
