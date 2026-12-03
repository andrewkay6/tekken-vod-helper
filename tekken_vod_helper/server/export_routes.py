"""The export API: plan a cut, run it as a job, and read back what it left on disk.

Three routes. ``POST /api/v1/export/plan`` answers what an export *would* write and writes
nothing; ``POST /api/v1/export`` queues one export on packet 10's lane and answers with the
job; ``GET /api/v1/export/{job_id}/result`` answers what a job did write, including the
partial truth of a cancelled or failed one. Progress, logs, cancellation and restart
recovery are packet 10's routes over the same record -- this module adds no second way to
watch or to stop a job, and no second job table that could disagree with the lane.

Everything the export *means* already lives in :mod:`tekken_vod_helper.services.exports`:
which rows become clips, which stay held, which sidecar goes where, what the manifest
carries. This module translates that into HTTP in the shape packets 09, 10 and 22a froze:
the four access checks as route dependencies, bodies read by hand after them, packet 09's
revision check before any work of its own, and the frozen ``ErrorBody`` for every refusal.

Five rules are this packet, and each has a test that would fail if it were removed.

*The source is the original video.* An export cuts ``ProjectState.video_path``, the same
string the desktop app cut from, and nothing else. A prepared playback proxy is a
transcoded copy made so a browser can play a file a browser cannot, and a clip cut from one
would inherit the proxy's own idea of where a frame is. Nothing here asks the playback lane
for anything.

*The snapshot is the input.* A submission writes the project into the job's snapshot and the
worker plans from that document, never from the live workspace. An operator who adds a match
while a two-hour export runs is not surprised to find the run produced exactly the clips they
approved, and an edit made mid-run cannot split the folder down the middle.

*One lane, one job.* ``JobService.submit`` refuses a second active job, so a double-clicked
button answers ``409 job_conflict`` naming the job that already owns the lane rather than
starting a second FFmpeg over the same output directory.

*Nothing a response says is a location.* Clips, folders and sidecars travel as base names,
the export root as its base name, and every string that came out of the export service --
which logs full paths by design -- is redacted before it reaches a body or the job log. The
log is the leak that matters most, because packet 10 answers stored lines verbatim, so the
redaction happens on the way *in*, in the logger this executor hands the service.

*A stopped export reports what exists.* Cancellation is not a rollback. The outcome lists
the clips that were cut, the sidecars that were written, whether the manifest was reached,
and how much of the plan never started.

:class:`ExportMedia` is the seam that keeps a test of these routes out of FFmpeg: the
slicer, the thumbnail maker and the process-runner factory are replaceable, and
``ServerSettings`` accepts the replacement so an application is built with it from its first
request rather than having one swapped in afterwards.

``ProjectApiError`` (the revision conflict and the no-project answer) and ``FileGrantError``
(a grant that is not one) are answered by the handlers ``create_app`` already installed for
packets 09 and 03; this module adds a handler only for the refusals it introduces.
"""

from __future__ import annotations

import contextlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse, Response

from ..ffmpeg_tools import FfmpegError, slice_clip
from ..models import ExportJob, ProjectState
from ..runtime.jobs import (
    CANCELLED,
    FAILED,
    INTERRUPTED,
    JOB_ID_PATTERN,
    MAX_SNAPSHOT_BYTES,
    SUCCEEDED,
    JobCancelled,
    JobConflict,
    JobContext,
    JobFailure,
    JobNotFound,
    JobService,
)
from ..runtime.processes import ProcessCancelled, ProcessError, ProcessRunner
from ..services import exports as export_service
from ..services.detection import redact_text
from ..services.files import FileGrants
from ..thumbnails import make_thumbnail
from .job_routes import job_view
from .project_routes import ProjectApiError, ProjectWorkspace
from .schemas import (
    ErrorBody,
    ExportBasedOn,
    ExportCounts,
    ExportHeldClip,
    ExportIncompleteView,
    ExportManifestView,
    ExportOutputView,
    ExportPlanRequest,
    ExportPlanView,
    ExportPlannedClip,
    ExportResultView,
    ExportSkippedClip,
    ExportSubmitRequest,
    ExportUnplacedInterval,
    ExportWrittenClip,
    JobError,
)
from .security import redact, require_session

# --------------------------------------------------------------------- the frozen surface

#: The paths this packet owns. The dry run and the submission are both POSTs (each asks for
#: work over the active project, and so both pay the CSRF header); the result is a read.
EXPORT_PATH = "/api/v1/export"
EXPORT_PLAN_PATH = EXPORT_PATH + "/plan"
EXPORT_RESULT_PATH = EXPORT_PATH + "/{job_id}/result"

#: The lane kind. The store validates this shape, and so does every screen that filters the
#: job list by what it was for; it is not a display string.
JOB_KIND = "export"

#: Where one job's outcome record lives, under the application data directory: one
#: directory per job id, beside ``detection/`` and the job database.
DIRECTORY_NAME = "export"
RESULT_FILENAME = "result.json"

#: Artifact handles, in the shape packet 10's record and packet 22a's proposal use them: a
#: name that says which output exists, never where it is.
ARTIFACT_MANIFEST = "export:manifest.json"
ARTIFACT_RESULT = "export:result.json"

#: The phases this packet reports. ``manifest`` is the last one and carries the whole
#: export's completion; ``metadata`` is the phase of a run that never cuts anything, so a
#: progress bar can say what the buttons said it was doing.
PHASE_PLANNING = "planning"
PHASE_CUTTING = "cutting"
PHASE_METADATA = "metadata"
PHASE_MANIFEST = "manifest"

#: The result route's own status vocabulary, over the lane's six states. ``running`` covers
#: queued and running so a polling client sees one shape from the first answer to the last.
STATUS_RUNNING = "running"
STATUS_COMPLETE = "complete"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"

#: The codes a failed export ends on. ``JobFailure`` validates each shape; the message
#: beside it is bounded text with every location taken out of it.
CODE_EXPORT_FAILED = "export_failed"
CODE_SOURCE_MISSING = "export_source_missing"
CODE_SOURCE_UNAVAILABLE = "export_source_unavailable"
CODE_OUTPUT_MISSING = "export_output_dir_missing"

#: Versions of the two documents this module writes and reads, so a future layout change can
#: tell an old record from a new one instead of mis-reading it.
SNAPSHOT_VERSION = 1
RECORD_VERSION = 1

#: How long an FFmpeg child may take to stop before its process tree is forced, and how
#: often the cancellation flag is consulted while waiting. Packet 11's defaults are aimed at
#: a detector that spends minutes per frame; a stream copy deserves at least the same grace.
EXPORT_GRACE_SECONDS = 5.0
EXPORT_POLL_SECONDS = 0.05

#: A ``JobFailure`` message is bounded by the lane at 500 characters; redaction can only
#: lengthen a string, so the cut happens with room to spare.
MAX_FAILURE_CHARACTERS = 400

#: How many decimal places an exported second ever travels with.
PRECISION = 3

# ----------------------------------------------------------------------------- messages

JOB_NOT_FOUND_MESSAGE = "No job has this id."
JOB_CONFLICT_MESSAGE = "Another job already owns the worker lane."

#: Packet 09's answer, reused verbatim and for the same reason packet 18a reused it: a
#: workspace that has never opened a project file is not a condition this packet names for
#: the first time, and one code for one meaning beats a rival code in every family.
NO_PROJECT_MESSAGE = "There is no path to save this project to."

SOURCE_MISSING_MESSAGE = "The project has no source video to export from."
SOURCE_UNAVAILABLE_MESSAGE = "The source video is no longer readable."
OUTPUT_MISSING_MESSAGE = "There is no output directory to export into."
OUTPUT_NOT_DIRECTORY_MESSAGE = "That output directory grant is not a directory."
SNAPSHOT_TOO_LARGE_MESSAGE = "This project is too large to snapshot for an export."

_NO_END_REASON = "The plan gives no end after the start."
_CANCELLED_LINE = "Export stopped; the clips already written are left in place."

# --------------------------------------------------------------------------- refusals


class ExportApiError(Exception):
    """A refusal this packet makes itself, in the three parts an answer needs.

    The shape is packet 09's ``ProjectApiError`` for the reason that matters: the message is
    fixed text naming no path, no id and no value the caller sent, and the details carry only
    what a client can act on -- a limit, a count, a revision.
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


# ----------------------------------------------------------------------- the answer kit


def _answer(model: BaseModel, status_code: int = 200) -> JSONResponse:
    """A validated model, serialized once, with no help from the response machinery.

    The status is carried here rather than left to ``add_api_route``: a handler that returns
    a response object is answering for itself, and a declared ``status_code`` on the route
    would silently do nothing to it.
    """
    return JSONResponse(status_code=status_code, content=model.model_dump())


def _error(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    retryable: bool = False,
) -> JSONResponse:
    """The frozen ``ErrorBody``, with every detail run through redaction first."""
    body = ErrorBody(
        code=code,
        message=message,
        details=redact(dict(details or {})),
        retryable=retryable,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _job_not_found() -> JSONResponse:
    return _error(404, "job_not_found", JOB_NOT_FOUND_MESSAGE)


def _refusal_handler(request: Request, exc: ExportApiError) -> Response:
    return _error(exc.status_code, exc.code, exc.message, exc.details)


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

    Read by hand for the reason packets 03, 09 and 22a state: a declared body argument is
    parsed while the route is being solved, which would let an unauthenticated caller trade a
    malformed document for a validation report about a body it was never entitled to send.
    """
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


def _service(request: Request) -> "ExportService":
    return request.app.state.export


def _workspace(request: Request) -> ProjectWorkspace:
    return request.app.state.project_workspace


def _grants(request: Request) -> FileGrants:
    return request.app.state.file_grants


def _shaped(job_id: str) -> bool:
    return bool(JOB_ID_PATTERN.match(job_id))


def _active_project(request: Request) -> ProjectState:
    """The live project, or packet 09's existing answer for there not being one."""
    workspace = _workspace(request)
    if workspace.source_path is None:
        raise ProjectApiError(422, "save_path_required", NO_PROJECT_MESSAGE)
    return workspace.session.state


# ------------------------------------------------------------------ the plan as a view


def _number_or_none(value: Any) -> float | None:
    """A real number, or ``None``: a plan reports a missing bound as a missing bound."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _word_or_none(value: Any) -> str | None:
    """A short label from the plan, redacted like every other string this route answers."""
    if value is None:
        return None
    text = redact_text(str(value))
    return text or None


def _base_name(path: Any) -> str | None:
    """The last component of a path, or ``None`` when there is no path to speak of."""
    if not path:
        return None
    return redact_text(Path(str(path)).name) or None


def _text_list(values: Any, extra: Sequence[str] = ()) -> list[str]:
    """Free text from the plan, with every location in it gone."""
    return [redact_text(str(value), extra) for value in (values or [])]


def _output_view(output_dir: str) -> ExportOutputView:
    """The export root as a response may describe it: a presence flag and a name."""
    return ExportOutputView(
        has_output_dir=bool(output_dir),
        output_name=_base_name(output_dir),
        upload_directory=export_service.YOUTUBE_UPLOAD_DIRNAME,
    )


def _clip_fields(job: ExportJob) -> dict[str, Any]:
    """One clip's identity and its file names, every one of them a base name.

    The service builds absolute paths because that is what a cut needs; a response has no use
    for the directory they hang off, and these are exactly the names the manifest and the
    sidecars write beside each other.
    """
    return {
        "match_index": job.index,
        "upload_id": redact_text(job.upload_id),
        "folder_name": redact_text(job.folder_name),
        "clip_name": redact_text(Path(job.clip_path).name),
        "thumbnail_name": redact_text(Path(job.thumbnail_path).name),
        "metadata_name": redact_text(Path(job.metadata_path).name),
        "title_name": redact_text(Path(job.title_path).name),
        "description_name": redact_text(Path(job.description_path).name),
        "youtube_metadata_name": redact_text(Path(job.youtube_metadata_path).name),
        "start": float(job.start),
        "end": float(job.end),
        "duration": round(float(job.end) - float(job.start), PRECISION),
    }


def _planned_clip(job: ExportJob) -> ExportPlannedClip:
    return ExportPlannedClip(**_clip_fields(job))


def _held_entries(
    plan: dict[str, Any], extra: Sequence[str] = ()
) -> list[ExportHeldClip]:
    """Every clip the plan holds, with the reasons the plan gives for holding it."""
    return [
        ExportHeldClip(
            match_index=int(clip["index"]) + 1,
            start=_number_or_none(clip.get("start")),
            end=_number_or_none(clip.get("end")),
            reasons=_text_list(clip.get("reasons"), extra),
            severity=_word_or_none(clip.get("severity")),
            review_kind=_word_or_none(clip.get("review_kind")),
        )
        for clip in plan.get("held") or []
    ]


def _skipped_reason(clip: dict[str, Any]) -> str:
    end = _number_or_none(clip.get("end"))
    start = _number_or_none(clip.get("start"))
    if end is not None and start is not None and end <= start:
        return "End {:.3f} is not after start {:.3f}.".format(end, start)
    return _NO_END_REASON


def _skipped_entries(
    plan: dict[str, Any], jobs: Sequence[ExportJob], extra: Sequence[str] = ()
) -> list[ExportSkippedClip]:
    """The rows the plan offered and the job builder produced no clip for.

    Read as a difference rather than as a second copy of the rule: a held clip is answered by
    :func:`_held_entries` and never appears here, and anything else that left no ``ExportJob``
    behind is arithmetic that failed. If the service ever widens its own skip rule, this list
    widens with it instead of disagreeing about which clips exist.
    """
    planned = {job.index for job in jobs}
    entries: list[ExportSkippedClip] = []
    for clip in plan.get("clips") or []:
        index = int(clip["index"]) + 1
        if clip.get("held") or index in planned:
            continue
        entries.append(
            ExportSkippedClip(
                match_index=index,
                start=_number_or_none(clip.get("start")),
                end=_number_or_none(clip.get("end")),
                reason=redact_text(_skipped_reason(clip), extra),
            )
        )
    return entries


def _unplaced(plan: dict[str, Any]) -> list[ExportUnplacedInterval]:
    return [
        ExportUnplacedInterval(
            start=float(row["from"]), end=float(row["to"]), seconds=float(row["seconds"])
        )
        for row in plan.get("unplaced_play") or []
    ]


def _counts(
    plan: dict[str, Any],
    jobs: Sequence[ExportJob],
    *,
    skipped: int,
    clips_written: int = 0,
    metadata_written: int = 0,
) -> ExportCounts:
    """The one arithmetic both answers share, every number countable from the plan.

    ``clip_seconds`` is the footage an export would cut and ``unplaced_seconds`` the footage
    it would not touch at all; the two are not the same number and a screen that showed one
    for the other would be describing a different export.
    """
    unplaced = plan.get("unplaced_play") or []
    return ExportCounts(
        segments=len(plan.get("clips") or []),
        clips_planned=len(jobs),
        clips_written=clips_written,
        metadata_written=metadata_written,
        held=len(plan.get("held") or []),
        skipped=skipped,
        clip_seconds=round(
            sum(float(job.end) - float(job.start) for job in jobs), PRECISION
        ),
        unplaced_intervals=len(unplaced),
        unplaced_seconds=round(
            sum(_number_or_none(row.get("seconds")) or 0.0 for row in unplaced), PRECISION
        ),
    )


# ------------------------------------------------------------------------ the outcome


class _Record:
    """What one running export has done, as the document the result route answers from.

    Written before the first clip and rewritten after every one, so a client that polls
    during a long export sees the clips that exist rather than an empty shape, and a job
    killed mid-clip leaves a record that stops where the run stopped. It carries base names
    and flags only -- never the export root -- so the file on disk is as unlocationary as the
    body built from it.
    """

    __slots__ = (
        "project_id",
        "metadata_only",
        "output_dir",
        "literals",
        "jobs",
        "plan",
        "held",
        "skipped",
        "unplaced",
        "manifest_written",
    )

    def __init__(
        self,
        project_id: str,
        metadata_only: bool,
        output_dir: str,
        literals: Sequence[str] = (),
    ) -> None:
        self.project_id = project_id
        self.metadata_only = bool(metadata_only)
        self.output_dir = output_dir
        self.literals = tuple(literals)
        self.jobs: tuple[ExportJob, ...] = ()
        self.plan: dict[str, Any] = {"clips": [], "held": [], "unplaced_play": []}
        self.held: list[ExportHeldClip] = []
        self.skipped: list[ExportSkippedClip] = []
        self.unplaced: list[ExportUnplacedInterval] = []
        self.manifest_written = False

    def note_plan(
        self, planned: export_service.ExportPlanResult, skipped: list[ExportSkippedClip]
    ) -> None:
        """Adopts the plan the job is about to write, holds and gaps included."""
        self.jobs = tuple(planned.jobs)
        self.plan = planned.plan
        self.held = _held_entries(planned.plan, self.literals)
        self.skipped = skipped
        self.unplaced = _unplaced(planned.plan)

    @property
    def manifest_path(self) -> Path | None:
        if not self.output_dir:
            return None
        return (
            Path(self.output_dir)
            / export_service.YOUTUBE_UPLOAD_DIRNAME
            / export_service.YOUTUBE_MANIFEST_FILENAME
        )

    def _written(self, job: ExportJob) -> tuple[bool, bool]:
        """What this clip left on disk right now: its footage, and its ``match.json``.

        Read off the filesystem rather than counted off callbacks, because the question the
        route is asked is "what is there", and a counter would claim a clip whose write the
        service swallowed.
        """
        return (
            Path(job.clip_path).is_file(),
            Path(job.metadata_path).is_file(),
        )

    def document(self) -> dict[str, Any]:
        clips_written = 0
        metadata_written = 0
        clips = []
        for job in self.jobs:
            cut, metadata = self._written(job)
            clips_written += int(cut)
            metadata_written += int(metadata)
            clips.append(
                ExportWrittenClip(**_clip_fields(job), cut=cut, metadata_written=metadata)
            )
        manifest_present = bool(self.manifest_written) or (
            self.manifest_path is not None and self.manifest_path.is_file()
        )
        return {
            "version": RECORD_VERSION,
            "project_id": self.project_id,
            "metadata_only": self.metadata_only,
            "output_name": _base_name(self.output_dir),
            "has_output_dir": bool(self.output_dir),
            "upload_directory": export_service.YOUTUBE_UPLOAD_DIRNAME,
            "counts": _counts(
                self.plan,
                self.jobs,
                skipped=len(self.skipped),
                clips_written=clips_written,
                metadata_written=metadata_written,
            ).model_dump(),
            "clips": [clip.model_dump() for clip in clips],
            "held": [entry.model_dump() for entry in self.held],
            "skipped": [entry.model_dump() for entry in self.skipped],
            "unplaced_play": [row.model_dump() for row in self.unplaced],
            "manifest": {
                "written": manifest_present,
                "name": export_service.YOUTUBE_MANIFEST_FILENAME,
                "entries": len(self.jobs),
                "held": len(self.held),
                "unplaced_intervals": len(self.unplaced),
            },
        }


# --------------------------------------------------------------------- the media seam


def _default_runner(cancel_requested: Callable[[], bool]) -> ProcessRunner:
    """An owned FFmpeg that stops when the job is cancelled.

    Packet 11's runner owns the child's whole process group, which is the difference between
    a cancelled export that has stopped and one that merely set a flag a running ``ffmpeg``
    never reads.
    """
    return ProcessRunner(
        cancel_requested=cancel_requested,
        grace_seconds=EXPORT_GRACE_SECONDS,
        poll_seconds=EXPORT_POLL_SECONDS,
    )


@dataclass(frozen=True)
class ExportMedia:
    """The three outside calls one export makes, as one injectable value.

    Every default is the real thing, so an application built with no injection cuts footage
    exactly as the desktop app always did. A test hands in a ``slicer`` and a
    ``thumbnail_maker`` and never reaches FFmpeg: both are called with the positional shape
    the export service uses, and the slicer's return value is passed straight on as the cut
    receipt written beside the clip. ``runner_factory`` replaces the owned-process runner
    itself -- a two-argument-per-call fake is how a test proves a cancellation reached the
    child rather than only the flag beside it.
    """

    slicer: Callable[..., Any] = slice_clip
    thumbnail_maker: Callable[..., Any] = make_thumbnail
    runner_factory: Callable[[Callable[[], bool]], Any] | None = None

    def runner(self, cancel_requested: Callable[[], bool]) -> Any:
        return (self.runner_factory or _default_runner)(cancel_requested)


# --------------------------------------------------------------------------- the lane


class ExportService:
    """The export lane: the dry run, the submission, the running job and its outcome.

    ``media`` is the seam every outside call goes through; ``executor`` replaces the whole
    run. The latter exists for the application that must not cut anything at all -- a server
    with no FFmpeg in front of it still owns a job lane, and a caller that knows what an
    export means elsewhere can hand that to the lane under the same kind, the same
    cancellation and the same job routes.
    """

    def __init__(
        self,
        jobs: JobService,
        grants: FileGrants,
        data_dir: Path | str,
        *,
        media: ExportMedia | None = None,
        executor: Callable[[JobContext], None] | None = None,
    ) -> None:
        self.jobs = jobs
        self.grants = grants
        self.data_dir = Path(data_dir)
        self.directory = self.data_dir / DIRECTORY_NAME
        self.media = media if media is not None else ExportMedia()
        self.executor = executor

    # ------------------------------------------------------------------ registration

    def register(self) -> None:
        """Binds :data:`JOB_KIND` on the lane, once per application."""
        self.jobs.register_executor(JOB_KIND, self.run)

    def run(self, context: JobContext) -> None:
        if self.executor is not None:
            self.executor(context)
            return
        self.execute(context)

    # -------------------------------------------------------------------- the dry run

    def plan_view(
        self,
        state: ProjectState,
        *,
        project_id: str,
        revision: int,
        output_dir: str,
        metadata_only: bool,
    ) -> ExportPlanView:
        """What an export of ``state`` into ``output_dir`` would write.

        The service's own planner does the arithmetic -- ``plan_export_jobs`` opens no file
        and writes no file -- so the confirmation and the job cannot disagree about which
        clips exist, which is the same single-object rule :mod:`services/exports` states for
        the manifest.
        """
        planned = export_service.plan_export_jobs(state, output_dir or ".")
        extra = _literals(state, output_dir, self.directory)
        skipped = _skipped_entries(planned.plan, planned.jobs, extra)
        return ExportPlanView(
            project_id=project_id,
            revision=revision,
            metadata_only=bool(metadata_only),
            output=_output_view(output_dir),
            counts=_counts(planned.plan, planned.jobs, skipped=len(skipped)),
            planned=[_planned_clip(job) for job in planned.jobs],
            held=_held_entries(planned.plan, extra),
            skipped=skipped,
            unplaced_play=_unplaced(planned.plan),
            held_report=redact_text(planned.held_report, extra),
        )

    # ------------------------------------------------------------------- submission

    def snapshot_document(
        self,
        state: ProjectState,
        *,
        project_id: str,
        output_dir: str,
        metadata_only: bool,
    ) -> dict[str, Any]:
        """The input document one export job runs on.

        ``project`` is the project exactly as a save would write it, because the plan a job
        obeys is the plan the service builds from those rows: dropping the review journal or
        the sequence evidence here would make the running job plan a different export from the
        one the operator approved. ``output_dir`` travels beside it rather than inside it
        because a grant may name a directory the project does not.
        """
        return {
            "version": SNAPSHOT_VERSION,
            "project_id": project_id,
            "metadata_only": bool(metadata_only),
            "output_dir": str(output_dir or ""),
            "project": state.to_dict(),
        }

    def submit(
        self,
        state: ProjectState,
        *,
        project_id: str,
        revision: int,
        output_dir: str,
        metadata_only: bool,
    ) -> Any:
        """Queues one export against the project as it is at this instant.

        The snapshot is the whole input and is never answered -- the lane digests it, and this
        package's routes answer names instead -- which is what lets it carry the source path
        and the export root that a real cut needs. The size check is the lane's own cap
        applied before the lane is asked for anything, so the answer for a project too large
        to snapshot is a refusal that queued nothing rather than a 500 out of a store.
        """
        snapshot = self.snapshot_document(
            state,
            project_id=project_id,
            output_dir=output_dir,
            metadata_only=metadata_only,
        )
        size = len(
            json.dumps(
                snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        if size > MAX_SNAPSHOT_BYTES:
            raise ExportApiError(
                413,
                "export_snapshot_too_large",
                SNAPSHOT_TOO_LARGE_MESSAGE,
                {"snapshot_bytes": size, "limit_bytes": MAX_SNAPSHOT_BYTES},
            )
        return self.jobs.submit(JOB_KIND, snapshot, revision)

    # ------------------------------------------------------------------- execution

    def execute(self, context: JobContext) -> None:
        """Runs one export job against its snapshot and records what it left behind.

        The order is a cancellation gate at every boundary this lane owns: before planning,
        before each clip, and after each clip. ``execute_export`` takes no progress callback
        of its own, so the two wrapped calls below are what this job can honestly say about
        how far it has got.
        """
        snapshot = context.snapshot
        state = ProjectState.from_dict(snapshot.get("project") or {})
        metadata_only = bool(snapshot.get("metadata_only"))
        output_dir = str(snapshot.get("output_dir") or "")
        extra = _literals(state, output_dir, self.directory)
        log = _logging(context, extra)
        record = _Record(
            str(snapshot.get("project_id") or ""), metadata_only, output_dir, extra
        )

        # A record before the first decision, so the route has an answer for a job that dies
        # in its own planning phase as well as for one that dies with clips on disk.
        self._write_record(context.job_id, record, log)
        context.report_progress(PHASE_PLANNING, 0.0)
        if context.cancel_requested():
            raise JobCancelled
        if not state.video_path:
            raise JobFailure(CODE_SOURCE_MISSING, SOURCE_MISSING_MESSAGE)
        if not Path(state.video_path).is_file():
            raise JobFailure(CODE_SOURCE_UNAVAILABLE, SOURCE_UNAVAILABLE_MESSAGE)
        if not output_dir:
            raise JobFailure(CODE_OUTPUT_MISSING, OUTPUT_MISSING_MESSAGE)

        planned = export_service.plan_export_jobs(state, output_dir, logger=log)
        record.note_plan(planned, _skipped_entries(planned.plan, planned.jobs, extra))
        self._write_record(context.job_id, record, log)
        if planned.held_report:
            log(planned.held_report)

        try:
            manifest = export_service.execute_export(
                state,
                planned.jobs,
                output_dir,
                metadata_only=metadata_only,
                portrait_dir=state.portrait_dir,
                plan=planned.plan,
                logger=log,
                slicer=self._cutting(context, log),
                thumbnail_maker=self._artifacts(context, record, log),
                runner=self.media.runner(context.cancel_requested),
            )
        except JobCancelled:
            log(_CANCELLED_LINE)
            self._finish(context, record)
            raise
        except JobFailure:
            self._finish(context, record)
            raise
        except Exception as exc:
            # The lane owns the generic pair this becomes; what this packet still controls is
            # what the log and the record say, and neither repeats an exception's text before
            # its locations have been taken out of it.
            log("Export failed: {}".format(redact_text(str(exc), extra)))
            self._finish(context, record)
            raise
        record.manifest_written = Path(manifest).is_file()
        self._finish(context, record)
        context.report_progress(PHASE_MANIFEST, 1.0)

    def _cutting(self, context: JobContext, log: Callable[[str], None]) -> Callable[..., Any]:
        """Wraps the slicer: one cancellation gate and one guarded call.

        The gate is before the call, because a cancelled job must not start a child nobody
        asked for it to start any more.
        """

        def slicer(*args: Any, **kwargs: Any) -> Any:
            if context.cancel_requested():
                raise JobCancelled
            with _media_call(log):
                return self.media.slicer(*args, **kwargs)

        return slicer

    def _artifacts(
        self, context: JobContext, record: _Record, log: Callable[[str], None]
    ) -> Callable[..., Any]:
        """Wraps the thumbnail maker, which is this export's per-clip heartbeat.

        One thumbnail is rendered per clip in both modes, so the end of that call is the one
        honest place between the request and a finished folder to say "this clip is done".
        The gate *before* it belongs to a metadata-only run only: with no clip to cut, that
        call is the start of the work on the row, while in a full export the footage is
        already cut and abandoning a half-written folder answers a cancellation worse than
        finishing the clip that was already under way. A failed render is as much this
        packet's ``export_failed`` as a failed cut is, for the same reason the record cannot
        be allowed to carry a thumbnailer's command line.
        """
        state = {"done": 0}

        def thumbnail_maker(*args: Any, **kwargs: Any) -> Any:
            if record.metadata_only and context.cancel_requested():
                raise JobCancelled
            with _media_call(log):
                result = self.media.thumbnail_maker(*args, **kwargs)
            state["done"] += 1
            total = len(record.jobs)
            context.report_progress(
                PHASE_METADATA if record.metadata_only else PHASE_CUTTING,
                min(1.0, state["done"] / total) if total else 1.0,
            )
            self._write_record(context.job_id, record, log)
            return result

        return thumbnail_maker

    def _finish(self, context: JobContext, record: _Record) -> None:
        """Rewrites the record and names the handles this job owns."""
        self._write_record(context.job_id, record, _silent)
        if record.manifest_path is not None and record.manifest_path.is_file():
            context.add_artifact(ARTIFACT_MANIFEST)
        if self.record_path(context.job_id).is_file():
            context.add_artifact(ARTIFACT_RESULT)

    # ----------------------------------------------------------------------- record

    def record_path(self, job_id: str) -> Path:
        return self.directory / job_id / RESULT_FILENAME

    def _write_record(
        self, job_id: str, record: _Record, log: Callable[[str], None]
    ) -> None:
        """Puts the outcome document where the result route will find it.

        A record this job cannot write is reported in the log and is not the job's failure:
        the export is what the operator asked for, and failing a run that wrote its clips
        correctly because a progress file could not be created would punish the wrong thing.
        """
        path = self.record_path(job_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(record.document(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            log("Could not write the export record: {}".format(redact_text(str(exc))))

    def read_record(self, job_id: str) -> dict[str, Any] | None:
        """The stored outcome document, or ``None`` when this job wrote none."""
        try:
            document = json.loads(self.record_path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return document if isinstance(document, dict) else None

    def result_view(self, job_id: str) -> ExportResultView:
        """One job's outcome, in the same shape whatever the lane is doing.

        A job of another kind is this resource's ``job_not_found`` rather than a fifth code:
        the lane has the job, and this family has no business describing it. A job that never
        wrote a record -- cancelled in the queue, or killed before its first clip -- answers
        the lane's truth with an empty outcome rather than an invented one.
        """
        job = self.jobs.get(job_id)
        if job.kind != JOB_KIND:
            raise JobNotFound(job_id)
        document = self.read_record(job_id) or self._empty_document(job_id)
        return _result_view(job, document)

    def _empty_document(self, job_id: str) -> dict[str, Any]:
        """The record of a job that wrote nothing, described from the snapshot it was given."""
        try:
            snapshot = self.jobs.snapshot(job_id)
        except JobNotFound:
            snapshot = {}
        empty = {"clips": [], "held": [], "unplaced_play": []}
        return {
            "version": RECORD_VERSION,
            "project_id": str(snapshot.get("project_id") or ""),
            "metadata_only": bool(snapshot.get("metadata_only")),
            "output_name": _base_name(snapshot.get("output_dir")),
            "has_output_dir": bool(snapshot.get("output_dir")),
            "upload_directory": export_service.YOUTUBE_UPLOAD_DIRNAME,
            "counts": _counts(empty, [], skipped=0).model_dump(),
            "clips": [],
            "held": [],
            "skipped": [],
            "unplaced_play": [],
            "manifest": {
                "written": False,
                "name": export_service.YOUTUBE_MANIFEST_FILENAME,
                "entries": 0,
                "held": 0,
                "unplaced_intervals": 0,
            },
        }


@contextlib.contextmanager
def _media_call(log: Callable[[str], None]) -> Iterator[None]:
    """Runs one media call, translating a stopped or failed child into the lane's pair.

    ``ProcessCancelled`` becomes ``JobCancelled`` because the runner raises it only after it
    really stopped an owned process tree the job asked to stop, and the lane records that as a
    cancellation rather than a failure. Every other transport failure -- an FFmpeg that exited
    non-zero, a binary that could not be started, an output directory that refused the file --
    becomes this packet's own code with redacted text beside it, because an FFmpeg failure
    message is a command line and a command line is nothing but paths.
    """
    try:
        yield
    except ProcessCancelled as exc:
        log(redact_text("The FFmpeg process was stopped."))
        raise JobCancelled from exc
    except (ProcessError, FfmpegError, OSError) as exc:
        raise JobFailure(CODE_EXPORT_FAILED, _failure_text(exc)) from exc


def _silent(line: str) -> None:
    """The logger of a job that is already too late to report anything."""
    return None


def _literals(
    state: ProjectState, output_dir: str, directory: Path
) -> tuple[str, ...]:
    """The paths this job knows, handed to every redaction as literals.

    The generic shapes catch the usual spellings; these are the exact strings this project
    could print, including an export root that is relative or lives under a root whose name
    says nothing about being one.
    """
    candidates = (
        output_dir,
        state.output_dir,
        state.video_path,
        state.portrait_dir,
        state.thumbnail_background_path,
        state.ffmpeg_path,
        state.ffprobe_path,
        str(directory),
    )
    return tuple(value for value in dict.fromkeys(candidates) if value)


def _logging(context: JobContext, extra: Sequence[str]) -> Callable[[str], None]:
    """The logger the export service is handed: every line redacted before it is stored.

    :mod:`services/exports` logs full sidecar paths because that is what an operator reading
    the desktop app's progress line has always seen, and packet 10's log route answers stored
    lines verbatim. So the redaction happens here, on the way in, and not in a route that
    would then have to guess which of a job's lines had been paths.
    """

    def log(line: str) -> None:
        context.log(redact_text(str(line), extra))

    return log


def _failure_text(exc: BaseException) -> str:
    """One exception's text, redacted and short enough for a job record."""
    return redact_text(str(exc))[:MAX_FAILURE_CHARACTERS]


# --------------------------------------------------------------------- the result view


_STATUS_BY_STATE = {
    SUCCEEDED: STATUS_COMPLETE,
    FAILED: STATUS_FAILED,
    CANCELLED: STATUS_CANCELLED,
    INTERRUPTED: STATUS_INTERRUPTED,
}

_INCOMPLETE_BY_STATE = {
    CANCELLED: STATUS_CANCELLED,
    FAILED: STATUS_FAILED,
    INTERRUPTED: STATUS_INTERRUPTED,
}


def _result_view(job: Any, document: dict[str, Any]) -> ExportResultView:
    """The lane's record and this job's outcome document, as one validated body."""
    counts = ExportCounts.model_validate(document.get("counts") or {})
    reason = _INCOMPLETE_BY_STATE.get(job.state)
    metadata_only = bool(document.get("metadata_only"))
    clips = [
        ExportWrittenClip.model_validate(row) for row in document.get("clips") or []
    ]
    detail = None if job.error is None else redact_text(job.error.message)
    return ExportResultView(
        job_id=job.job_id,
        state=job.state,
        status=_STATUS_BY_STATE.get(job.state, STATUS_RUNNING),
        metadata_only=metadata_only,
        based_on=ExportBasedOn(
            project_id=str(document.get("project_id") or ""),
            project_revision=job.snapshot_revision,
        ),
        output=ExportOutputView(
            has_output_dir=bool(document.get("has_output_dir")),
            output_name=_word_or_none(document.get("output_name")),
            upload_directory=str(
                document.get("upload_directory")
                or export_service.YOUTUBE_UPLOAD_DIRNAME
            ),
        ),
        counts=counts,
        clips=clips,
        held=[
            ExportHeldClip.model_validate(row) for row in document.get("held") or []
        ],
        skipped=[
            ExportSkippedClip.model_validate(row)
            for row in document.get("skipped") or []
        ],
        manifest=ExportManifestView.model_validate(document.get("manifest") or {}),
        incomplete=ExportIncompleteView(
            incomplete=reason is not None,
            reason=reason,
            detail=detail,
            # "Never touched", not "planned minus cut": a cancelled full export that wrote a
            # clip but none of its sidecars started that clip, and saying otherwise would
            # tell an operator to redo work that is already on disk.
            clips_not_started=len(
                [clip for clip in clips if not (clip.cut or clip.metadata_written)]
            ),
        ),
        error=(
            None
            if job.error is None
            else JobError(code=job.error.code, message=redact_text(job.error.message))
        ),
    )


# ------------------------------------------------------------------------- the routes


def _output_dir(request: Request, state: ProjectState, grant_id: str | None) -> str:
    """The export root: the grant the caller named, or the project's own directory.

    A grant is resolved by packet 03's policy, so an unknown id is that packet's
    ``grant_not_found`` 404 and an unapproved path was never reachable from here. A grant that
    names a file rather than a directory is refused by this packet, because an export root is
    somewhere files get created under it.
    """
    if grant_id is None:
        return str(state.output_dir or "")
    target = _grants(request).resolve(grant_id)
    if not target.is_dir():
        raise ExportApiError(422, "export_output_dir_invalid", OUTPUT_NOT_DIRECTORY_MESSAGE)
    return str(target)


async def _plan_export(request: Request) -> Response:
    """The dry run: packet 09's checks, the service's planner, and no file opened."""
    body = await _body(request, ExportPlanRequest)
    workspace = _workspace(request)
    workspace.check(body.expected_revision)
    state = _active_project(request)
    output_dir = _output_dir(request, state, None)
    view = _service(request).plan_view(
        state,
        project_id=workspace.project_id,
        revision=workspace.revision,
        output_dir=output_dir,
        metadata_only=body.metadata_only,
    )
    return _answer(view)


async def _submit_export(request: Request) -> Response:
    """Queues one export and answers with the job, not with a result.

    The order is the contract: the revision first, so a stale view cannot start work it never
    saw; then the project and its source, because a job that could only fail should never own
    the lane; then the snapshot, then the lane. Every refusal above the lane leaves no job
    behind, and a busy lane is answered by the lane's own conflict rather than by a second
    rule invented here about what "concurrent" means.
    """
    body = await _body(request, ExportSubmitRequest)
    workspace = _workspace(request)
    workspace.check(body.expected_revision)
    state = _active_project(request)
    if not state.video_path:
        raise ExportApiError(422, CODE_SOURCE_MISSING, SOURCE_MISSING_MESSAGE)
    output_dir = _output_dir(request, state, body.output_dir_grant_id)
    if not output_dir:
        raise ExportApiError(422, CODE_OUTPUT_MISSING, OUTPUT_MISSING_MESSAGE)
    service = _service(request)
    try:
        job = service.submit(
            state,
            project_id=workspace.project_id,
            revision=workspace.revision,
            output_dir=output_dir,
            metadata_only=body.metadata_only,
        )
    except JobConflict as conflict:
        return _error(
            409,
            "job_conflict",
            JOB_CONFLICT_MESSAGE,
            {"active_job_id": conflict.active_job_id},
        )
    return _answer(job_view(job), 202)


async def _export_result(job_id: str, request: Request) -> Response:
    """What this export wrote -- or was writing, or managed to write before it stopped."""
    if not _shaped(job_id):
        return _job_not_found()
    try:
        view = _service(request).result_view(job_id)
    except JobNotFound:
        return _job_not_found()
    return _answer(view)


def add_export_routes(app: FastAPI) -> None:
    """Attaches the three export routes behind the local session checks.

    Registered the way packets 03, 09, 10 and 22a register theirs, so ``app.routes`` stays a
    flat, inspectable list. Every route carries ``require_session``: the read needs it for
    itself, and the two POSTs need it for the CSRF demand it enforces. Submission answers 202
    because a queued job is an accepted request and not a created resource.
    """
    access = (Depends(require_session),)
    app.add_api_route(
        EXPORT_PLAN_PATH, _plan_export, methods=["POST"], dependencies=access
    )
    app.add_api_route(
        EXPORT_PATH, _submit_export, methods=["POST"], status_code=202, dependencies=access
    )
    app.add_api_route(
        EXPORT_RESULT_PATH, _export_result, methods=["GET"], dependencies=access
    )
    app.add_exception_handler(ExportApiError, _refusal_handler)


__all__ = [
    "ARTIFACT_MANIFEST",
    "ARTIFACT_RESULT",
    "DIRECTORY_NAME",
    "EXPORT_PATH",
    "EXPORT_PLAN_PATH",
    "EXPORT_RESULT_PATH",
    "JOB_KIND",
    "ExportApiError",
    "ExportMedia",
    "ExportService",
    "add_export_routes",
]
