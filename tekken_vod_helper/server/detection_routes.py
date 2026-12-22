"""The detection API: start a run, read its proposal, apply or reject it explicitly.

Four routes, and the third one is the only reason the other three exist. ``POST
/api/v1/detection`` queues a job; ``GET .../proposal`` describes what it would change;
``POST .../apply`` changes it; ``POST .../reject`` says never mind. Between the second and
the third nothing happens to the active project - not a match, not a revision, not a
roster - which is the rule this whole packet exists to make enforceable in one place.
Packet 22b is the screen that reads it; nothing here renders anything.

The order of checks is the contract, and each route holds to it on its own rather than in
a shared decorator, because what they refuse differs:

1. packet 03's four checks (host, origin, session, CSRF) run as route dependencies, before
   a body is parsed or a job id is resolved, so a stranger cannot use a 404 to learn which
   ids this application owns and cannot trade a malformed document for a 422;
2. the id is shaped like a job id and names a *detection* job, or it is ``job_not_found``;
3. options are validated before a job is created, so a 422 leaves the lane exactly as it
   was;
4. Apply checks the revision, then the project the proposal was made against, then whether
   an operator already rejected it, then whether there is anything to apply - in that
   order, because each is a more specific answer than the one before it.

A conflict is answered with the frozen ``ErrorBody`` and a detail a client can act on:
``current_revision`` for a stale view, ``active_job_id`` for a busy lane. What no response
carries is a filesystem location. ``run.json`` holds an output directory and a path per
frame, a job snapshot holds both of those plus the source, and a child process can print
whatever it likes; every value that reaches a body here has been through the service's
redaction, and the ``GET`` of an unfinished job answers with the proposal's shape anyway so
a client never has to guess whether a field exists yet.

``ProjectApiError`` (for the revision conflict) and ``FileGrantError`` (for a bad grant) are
answered by the handlers ``create_app`` already installed for packets 09 and 03; this module
adds handlers only for the two error types it introduces.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse, Response

from ..runtime.jobs import JOB_ID_PATTERN, JobConflict, JobNotFound
from ..services.detection import (
    DetectionOptionsError,
    DetectionService,
    ProposalNotReady,
    parse_options,
)
from .job_routes import job_view
from .project_routes import ProjectWorkspace
from .schemas import (
    DetectionApplyRequest,
    DetectionProposal,
    DetectionRequest,
    ErrorBody,
)
from .security import redact, require_session

#: The paths this packet owns.
DETECTION_PATH = "/api/v1/detection"
DETECTION_PROPOSAL_PATH = DETECTION_PATH + "/{job_id}/proposal"
DETECTION_APPLY_PATH = DETECTION_PATH + "/{job_id}/apply"
DETECTION_REJECT_PATH = DETECTION_PATH + "/{job_id}/reject"

#: The answers this packet adds. 202 because a submission queues work rather than doing
#: it, and 409 ``job_conflict`` because the lane is single-active by construction.
JOB_NOT_FOUND_MESSAGE = "No job has this id."
JOB_CONFLICT_MESSAGE = "Another job already owns the worker lane."

#: ``Apply`` answers with the whole envelope, so the client never re-reads what it just
#: wrote: packet 09's rule, and this route has no business being the exception.
def _answer(model: BaseModel, status_code: int = 200) -> JSONResponse:
    """A validated model, serialized once, with no help from the response machinery.

    The status is carried here rather than left to ``add_api_route``: a handler that
    returns a response object is answering for itself, and a declared ``status_code`` on
    the route would silently do nothing to it - which is how a 202 contract becomes a 200.
    """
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


def _job_not_found() -> JSONResponse:
    return _error(404, "job_not_found", JOB_NOT_FOUND_MESSAGE)


def _service(request: Request) -> DetectionService:
    return request.app.state.detection


def _workspace(request: Request) -> ProjectWorkspace:
    return request.app.state.project_workspace


def _shaped(job_id: str) -> bool:
    return bool(JOB_ID_PATTERN.match(job_id))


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
    """The request's JSON, validated by ``model``, after the access checks have run.

    Read by hand for the reason packets 03 and 09 state: a declared body argument is
    parsed while the route is being solved, which would answer an unauthenticated caller's
    malformed document with a validation report about a body the server never agreed to
    look at.
    """
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise RequestValidationError([_json_decode_error(exc)]) from exc
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(
            [_body_field_error(error) for error in exc.errors()]
        ) from exc


async def _options_error_handler(request: Request, exc: DetectionOptionsError) -> Response:
    """422 with one entry per offending option, and no job was created."""
    return _error(exc.status, exc.code, exc.message, {"fields": exc.fields})


async def _proposal_error_handler(request: Request, exc: Exception) -> Response:
    """A refusal about a proposal's own state: stale, rejected, or nothing to apply."""
    return _error(exc.status, exc.code, exc.message)


async def _submit_detection(request: Request) -> Response:
    """Queues one detection at most, and says so with the job rather than a result.

    The grant id is the only way a source can be named: ``FileGrants.resolve`` runs on the
    server, in the executor, and a path in this body would be a 422 about a field that does
    not exist. Options are validated here, before the lane is asked for anything, so the
    422 answer provably created no job.
    """
    body = await _body(request, DetectionRequest)
    options = parse_options(body.options)
    workspace = _workspace(request)
    try:
        job = _service(request).submit(
            grant_id=body.grant_id,
            options=options,
            project_id=workspace.project_id,
            revision=workspace.revision,
        )
    except JobConflict as conflict:
        return _error(
            409,
            "job_conflict",
            JOB_CONFLICT_MESSAGE,
            {"active_job_id": conflict.active_job_id},
        )
    return _answer(job_view(job), 202)


async def _read_proposal(job_id: str, request: Request) -> Response:
    """What this run would change - which is never what it did change."""
    if not _shaped(job_id):
        return _job_not_found()
    try:
        document = _service(request).proposal(job_id)
    except JobNotFound:
        return _job_not_found()
    return _answer(DetectionProposal.model_validate(document))


async def _apply_proposal(job_id: str, request: Request) -> Response:
    """The one write this packet makes, and the only way a proposal reaches a project.

    ``workspace.check`` raises packet 09's ``revision_conflict`` with the current revision
    in its details, so a stale view is refused by the same code path every other project
    mutation uses rather than by a second implementation of the same rule here.
    """
    body = await _body(request, DetectionApplyRequest)
    if not _shaped(job_id):
        return _job_not_found()
    workspace = _workspace(request)
    try:
        _service(request).apply(job_id, workspace, body.expected_revision)
    except JobNotFound:
        return _job_not_found()
    return _answer(workspace.envelope())


async def _reject_proposal(job_id: str, request: Request) -> Response:
    """Turns a proposal down. The project is untouched, and so is every other job."""
    if not _shaped(job_id):
        return _job_not_found()
    try:
        document = _service(request).reject(job_id)
    except JobNotFound:
        return _job_not_found()
    return _answer(DetectionProposal.model_validate(document))


def add_detection_routes(app: FastAPI) -> None:
    """Attaches the detection routes behind the local session checks.

    Registered the way packets 03, 09 and 10 register theirs, so ``app.routes`` stays a
    flat, inspectable list. Every route carries ``require_session``: the reads need it for
    themselves, and the three POSTs need it for the CSRF demand it enforces. The submission
    route answers 202 - a queued job is an accepted request, not a created resource.
    """
    access = (Depends(require_session),)
    app.add_api_route(
        DETECTION_PATH,
        _submit_detection,
        methods=["POST"],
        status_code=202,
        dependencies=access,
    )
    app.add_api_route(
        DETECTION_PROPOSAL_PATH, _read_proposal, methods=["GET"], dependencies=access
    )
    app.add_api_route(
        DETECTION_APPLY_PATH, _apply_proposal, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        DETECTION_REJECT_PATH, _reject_proposal, methods=["POST"], dependencies=access
    )
    app.add_exception_handler(DetectionOptionsError, _options_error_handler)
    app.add_exception_handler(ProposalNotReady, _proposal_error_handler)


__all__ = [
    "DETECTION_APPLY_PATH",
    "DETECTION_PATH",
    "DETECTION_PROPOSAL_PATH",
    "DETECTION_REJECT_PATH",
    "add_detection_routes",
]
