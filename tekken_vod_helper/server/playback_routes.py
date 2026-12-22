"""The playback preparation API: queue a preparation, read its state, serve its artifact.

Three routes, and the whole family is a translation of :mod:`tekken_vod_helper.runtime.playback`
into HTTP. ``POST /api/v1/playback/prepare`` queues one cancellable preparation on packet
10's lane and answers 202 with the job and the state it started from; ``GET
/api/v1/playback/{grant_id}`` reads that state at any moment; ``GET``/``HEAD
/api/v1/playback/artifacts/{cache_key}`` serves a finalized cached MP4 with packet 06's
byte-range contract. Progress, logs and cancellation are packet 10's routes over the same
record - this module adds no second way to watch or to stop a job.

Everything that decides *how* a recording becomes playable already lives in the runtime
module: the strategy, the budgeted cache, the source-time mapping and the cancellation
points. This module owns the lane contract around them, and four rules are this packet's,
each with a test that would fail if it were removed.

*The grant is the only address.* A body carries a grant id and nothing else;
``FileGrants`` validates it (404 ``grant_not_found`` for an unknown id) and the executor
resolves it, so no path ever enters through a request and no answer names one. The state
is addressed by the grant id and the artifact by its sha256 cache key - never by a
location - and every string that leaves this module (explanations, errors, job log lines)
has been through redaction, because a preparation failure can quote an FFmpeg complaint.

*One grant, one active job.* ``JobService`` is single-active by construction, so a second
prepare for a grant whose job is still queued or running reuses that job instead of
queueing a duplicate; a submission that collides with some other kind of work is answered
with the lane's own 409 ``job_conflict``. A prepare for an already-ready grant queues a
fresh job on purpose: the runtime re-probes, and a source that changed (or came to
deserve a different strategy) is rebuilt rather than answered from a stale record. While
that re-prepare runs the state briefly reads queued/running with a null playback_url -
the job is re-probing, and the artifact URL is restored the moment it completes; this is
deliberate, not a lost result.

*A cached artifact is served under a hold.* The streaming answer acquires the cache's
active reference before its first existence check and releases it exactly once when the
stream ends - however it ends - so LRU eviction can never take a file out from under a
player. A generator that is never started never runs its ``finally``, so the release is
shared between the streaming generator and a response wrapper whose ``finally`` covers
the case where the client is gone before ``http.response.start`` is sent and the body
never begins; every acquire and release is serialized, so the cache's unlocked hold count
can never lose an update. Unknown, unfinalized and missing keys are one 404; a ``.tmp``
build is unreachable by construction, since only ``<key>.mp4`` is ever addressed.

*The lane is the authority on a job's state.* A cancellation delivered through
``/api/v1/jobs/{job_id}/cancel`` or a failure recorded by the worker never passes through
this service, so a state read reconciles the in-memory record against the lane's row
before answering. The executor mirrors every ending it observes into the record before
it raises the lane's own ``JobCancelled``/``JobFailure``, and the two never disagree.
"""

from __future__ import annotations

import json
import re
import stat
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse, Response, StreamingResponse

from ..runtime.jobs import (
    CANCELLED,
    FAILED,
    GENERIC_CODE,
    GENERIC_MESSAGE,
    INTERRUPTED,
    RUNNING,
    JobCancelled,
    JobConflict,
    JobContext,
    JobErrorInfo,
    JobFailure,
    JobNotFound,
    JobService,
)
from ..runtime.playback import (
    MediaProbe,
    PlaybackCache,
    PlaybackError,
    PlaybackService as RuntimePlaybackService,
    PreparedPlayback,
    SourceTimeMapping,
)
from ..services.detection import redact_text
from ..services.files import FileGrants
# Packet 06 owns the byte-range contract this family serves its artifacts under, so the
# range parser, the frozen header set, the 416 answer and the bounded-chunk reader are
# imported rather than copied: two implementations of one contract is how they drift.
from .media_routes import (
    MEDIA_TYPES,
    _chunks,
    _headers,
    _parse_range,
    _unsatisfiable,
)
from .schemas import (
    ErrorBody,
    JobError,
    PlaybackPrepareRequest,
    PlaybackSourceTimeMapping,
    PlaybackStateView,
)
from .security import require_session

# --------------------------------------------------------------------- the frozen surface

#: The paths this packet owns. The preparation is a POST (it asks for work, and so pays
#: the CSRF header); the state and the artifact are reads.
PLAYBACK_PATH = "/api/v1/playback"
PREPARE_PATH = PLAYBACK_PATH + "/prepare"
ARTIFACT_PATH = PLAYBACK_PATH + "/artifacts/{cache_key}"
STATE_PATH = PLAYBACK_PATH + "/{grant_id}"

#: The URL shapes a ready state names: the original file through packet 06's route, or a
#: cached artifact through this family's.
MEDIA_URL_PREFIX = "/api/v1/media/"
ARTIFACT_URL_PREFIX = PLAYBACK_PATH + "/artifacts/"

#: The lane kind. The store validates this shape, and so does every screen that filters
#: the job list by what it was for; it is not a display string.
JOB_KIND = "playback"

#: Version of the one-field-per-line snapshot document this module writes.
SNAPSHOT_VERSION = 1

#: Where the artifact cache lives under the application data directory, and the budget
#: it keeps within when no seam replaces it. The budget bounds what the cache adds to
#: the disk; the seam ``playback_cache_bytes`` is what a test pins it to.
CACHE_DIRECTORY_NAME = "playback_cache"
DEFAULT_CACHE_BYTES = 10 * 1024 * 1024 * 1024

#: This family's own status vocabulary over the lane's six states. ``ready`` is the only
#: state that carries a ``playback_url``; the vocabulary is deliberately smaller than
#: the lane's (no ``interrupted``) because a restart's orphans are reported as failures
#: with the lane's own interrupted pair beside them.
STATUS_NOT_PREPARED = "not_prepared"
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

#: The artifact handles this family adds to its job records: a name that says which
#: output exists, never where it is - the same shape packets 10, 15a and 22a use.
ARTIFACT_HANDLE_PREFIX = "playback:artifact:"
DIRECT_HANDLE = "playback:direct"

#: The only content type a cached artifact has: both build outputs are MP4.
ARTIFACT_MEDIA_TYPE = MEDIA_TYPES[".mp4"]

#: A cache key is the runtime's sha256 hex digest and nothing else, so the route's own
#: gate refuses every other spelling before the cache is touched.
CACHE_KEY_PATTERN = re.compile(r"\A[0-9a-f]{64}\Z")

#: The answers this packet adds. 202 because a submission queues work rather than doing
#: it; 409 because the lane is single-active by construction; 404 for a key or a grant
#: this application does not hold.
JOB_CONFLICT_MESSAGE = "Another job already owns the worker lane."
ARTIFACT_NOT_FOUND_MESSAGE = "The prepared playback artifact is not available."

#: The fixed, location-free text of every state this family can explain on its own. A
#: ready state's explanation is the preparation's own reason, which the runtime module
#: builds as fixed text and this module redacts on the way out.
NOT_PREPARED_EXPLANATION = "No playback preparation has run for this recording yet."
QUEUED_EXPLANATION = "Playback preparation is queued on the job lane."
RUNNING_EXPLANATION = "Playback preparation is running on the job lane."
CANCELLED_EXPLANATION = "Playback preparation was cancelled."
FAILED_EXPLANATION = "Playback preparation failed."

# ----------------------------------------------------------------------- the answer kit


def _answer(model: BaseModel, status_code: int = 200) -> JSONResponse:
    """A validated model, serialized once, with no help from the response machinery.

    The status is carried here rather than left to ``add_api_route``: a handler that
    returns a response object is answering for itself, and a declared ``status_code``
    on the route would silently do nothing to it.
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
        details=dict(details or {}),
        retryable=False,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _artifact_not_found() -> JSONResponse:
    return _error(404, "artifact_not_found", ARTIFACT_NOT_FOUND_MESSAGE)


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

    Read by hand for the reason packets 03, 09 and 22a state: a declared body argument
    is parsed while the route is being solved, which would let an unauthenticated caller
    trade a malformed document for a validation report about a body the server never
    agreed to look at.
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


def _service(request: Request) -> "PlaybackService":
    return request.app.state.playback


def _grants(request: Request) -> FileGrants:
    return request.app.state.file_grants


# ------------------------------------------------------------------------ the job log


def _job_log(context: JobContext) -> Callable[[str], None]:
    """The job's log channel, with every line redacted before it is stored.

    Packet 10's log route answers stored lines verbatim, so the redaction happens here,
    on the way in. The lines this executor writes are its own fixed text, and the one
    variable part - a failure's message - is the runtime's sanitized text; redaction is
    the belt to that suspenders, because a future stage or a chained error must not be
    able to smuggle a location past the lane.
    """

    def log(line: str) -> None:
        context.log(redact_text(str(line)))

    return log


def _progress_reporter(context: JobContext) -> Callable[[str], None]:
    """The runtime's progress stages, as the lane's progress and log.

    The stage strings are the runtime's fixed vocabulary (``probing``, ``preparing``,
    ``publishing``, ``cache-hit``, ``ready``), so a phase label is never a translation
    key and never carries anything but the stage itself.
    """

    def report(stage: str) -> None:
        context.report_progress(stage, None)
        context.log(redact_text("Playback preparation: {}.".format(stage)))

    return report


# ------------------------------------------------------------------------- the record


@dataclass
class _PreparationRecord:
    """What one application remembers about one grant's latest preparation.

    Deliberately in memory and deliberately behind the service's lock: the lane's own
    row is the durable authority, and this record is what lets a state read answer
    without scanning job history or reading a snapshot back. A restart empties it, and
    a grant whose preparation ran in the previous process simply reads
    ``not_prepared`` until it is prepared again - the cache still holds the artifact,
    so the re-preparation is a hit, not a rebuild.

    The ``_records`` dict grows by one entry per grant ever prepared and is never
    pruned. For a single-operator desktop process that is bounded by the recordings an
    operator opens in one run, and the lane's own job store - not this record - is the
    durable history; a long-lived server would want a cap or a sweep, which is noted
    here rather than solved now.
    """

    job_id: str
    status: str = STATUS_QUEUED
    strategy: str | None = None
    cache_key: str | None = None
    explanation: str = QUEUED_EXPLANATION
    mapping: SourceTimeMapping | None = None
    error: JobErrorInfo | None = None


def _not_prepared(grant_id: str) -> PlaybackStateView:
    return PlaybackStateView(
        grant_id=grant_id,
        status=STATUS_NOT_PREPARED,
        strategy=None,
        explanation=NOT_PREPARED_EXPLANATION,
        playback_url=None,
        source_time_mapping=None,
        job_id=None,
        error=None,
    )


# --------------------------------------------------------------------------- the lane


class PlaybackService:
    """The playback lane: the submission, the running job, the state and the cache.

    ``jobs`` is packet 10's lane, ``grants`` the packet 03 registry the executor
    resolves through, and ``cache`` the budgeted artifact store both this family and the
    runtime policy write to. ``probe`` and ``runner`` are the injection seams: a probe
    callable replaces ffprobe, a ``ProcessRunner``-shaped object replaces the media
    tool, and with neither injected the runtime builds its own owned runner per build,
    exactly as the desktop path always did. One runner instance is safe to share here
    because the lane is single-active: at most one preparation runs at a time.
    """

    def __init__(
        self,
        jobs: JobService,
        grants: FileGrants,
        cache: PlaybackCache,
        *,
        probe: Callable[[Path], MediaProbe] | None = None,
        runner: Any | None = None,
    ) -> None:
        self.jobs = jobs
        self.grants = grants
        self.cache = cache
        self._probe = probe
        self._runner = runner
        self._records: dict[str, _PreparationRecord] = {}
        self._lock = threading.Lock()
        # One lock serializing every artifact hold this module takes, because
        # PlaybackCache's hold count is an unlocked read-modify-write and a release can
        # run on a threadpool worker while the acquire ran on the event loop.
        self._hold_lock = threading.Lock()

    # ------------------------------------------------------------------ registration

    def register(self) -> None:
        """Binds :data:`JOB_KIND` on the lane, once per application."""
        self.jobs.register_executor(JOB_KIND, self.run)

    def run(self, context: JobContext) -> None:
        self.execute(context)

    # ------------------------------------------------------------------- artifact hold

    def artifact_hold(self, cache_key: str) -> _ArtifactHold:
        """A serialized, once-releasing hold for one artifact's cache reference.

        The artifact route acquires it before building the answer, and the streaming
        generator plus the response wrapper then release it exactly once however the
        stream ends. Every acquire and release goes through the one lock the hold
        carries, so the cache's unlocked hold count can never lose an update - a lost
        acquire would let eviction take a file that is still streaming, and a lost
        release would leak a hold that makes the key unevictable until the process ends.
        """
        return _ArtifactHold(self.cache, cache_key, self._hold_lock)

    # ------------------------------------------------------------------- submission

    def submit(self, grant_id: str) -> PlaybackStateView:
        """Queues one preparation, or hands back the one already active for this grant.

        A grant whose job is still queued or running is answered with that job's state
        and queues nothing: a double-clicked button must not spawn duplicate work the
        lane would only serialize. Anything else queues a fresh job - including a grant
        that is already ready, because the runtime re-probes and a source that changed
        (or came to deserve a different strategy) must be rebuilt, not answered from a
        record that has not looked at the file since. A collision with some other kind
        of work is the lane's own ``JobConflict``, which the route answers 409.

        Re-preparing a ready grant therefore shows queued/running - with a null
        playback_url - while its (usually cache-hit) job runs, and the artifact URL
        returns when it completes. Serving the stale ready view through the re-prepare
        was considered and set aside: a changed source must be re-probed, and hiding the
        in-flight job would leave the client polling a job it cannot see.
        """
        with self._lock:
            record = self._records.get(grant_id)
            self._reconcile(record)
            if record is not None and record.status in (STATUS_QUEUED, STATUS_RUNNING):
                return self._view(grant_id, record)
            job = self.jobs.submit(
                JOB_KIND,
                {"version": SNAPSHOT_VERSION, "grant_id": grant_id},
                None,
            )
            self._records[grant_id] = _PreparationRecord(job_id=job.job_id)
            return self._view(grant_id, self._records[grant_id])

    # ------------------------------------------------------------------ state reads

    def state(self, grant_id: str) -> PlaybackStateView:
        """One grant's current prepared playback state, reconciled with the lane."""
        with self._lock:
            record = self._records.get(grant_id)
            if record is None:
                return _not_prepared(grant_id)
            self._reconcile(record)
            return self._view(grant_id, record)

    def _reconcile(self, record: _PreparationRecord | None) -> None:
        """Mirrors the lane's own row for this job into the in-memory record.

        The lane is the authority: a cancellation delivered through the job routes, or
        a failure or an interrupted job recorded by the worker or by restart recovery,
        never passes through this service, so an unfinished record is checked against
        the row before it answers. Only an unfinished record is reconciled; a ready,
        failed or cancelled record is already terminal truth.
        """
        if record is None or record.status not in (STATUS_QUEUED, STATUS_RUNNING):
            return
        try:
            job = self.jobs.get(record.job_id)
        except JobNotFound:
            return
        if job.state == CANCELLED:
            record.status = STATUS_CANCELLED
            record.explanation = CANCELLED_EXPLANATION
        elif job.state in (FAILED, INTERRUPTED):
            record.status = STATUS_FAILED
            record.error = job.error
            record.explanation = FAILED_EXPLANATION
        elif job.state == RUNNING and record.status == STATUS_QUEUED:
            record.status = STATUS_RUNNING
            record.explanation = RUNNING_EXPLANATION

    def _view(self, grant_id: str, record: _PreparationRecord) -> PlaybackStateView:
        """The record as the one shape the API answers with, locations and all."""
        playback_url: str | None = None
        mapping_view: PlaybackSourceTimeMapping | None = None
        if record.status == STATUS_READY:
            if record.strategy == "direct":
                playback_url = MEDIA_URL_PREFIX + grant_id
            elif record.cache_key is not None:
                playback_url = ARTIFACT_URL_PREFIX + record.cache_key
            if record.mapping is not None:
                mapping_view = PlaybackSourceTimeMapping(
                    source_start_time=float(record.mapping.source_start_time),
                    artifact_origin=float(record.mapping.preview_start_time),
                    is_vfr=bool(record.mapping.is_vfr),
                )
        return PlaybackStateView(
            grant_id=grant_id,
            status=record.status,
            strategy=record.strategy,
            explanation=record.explanation,
            playback_url=playback_url,
            source_time_mapping=mapping_view,
            job_id=record.job_id,
            error=(
                None
                if record.error is None
                else JobError(code=record.error.code, message=record.error.message)
            ),
        )

    # -------------------------------------------------------------------- execution

    def execute(self, context: JobContext) -> None:
        """Runs one preparation job over its snapshot and mirrors what happened.

        The runtime service owns every decision - strategy, cache, mapping, the
        cancellation gates - and is handed ``context.cancel_requested`` straight down;
        this executor owns the lane contract around it: the record moves to running
        before the first stage, every ending is mirrored before the lane records its
        own, and the log carries only redacted, fixed-shape lines.
        """
        grant_id = str(context.snapshot.get("grant_id") or "")
        log = _job_log(context)
        with self._lock:
            record = self._record_for(context, grant_id)
            record.status = STATUS_RUNNING
            record.explanation = RUNNING_EXPLANATION
        log("Playback preparation started.")
        try:
            prepared = self._runtime().prepare(
                grant_id,
                cancel_check=context.cancel_requested,
                on_progress=_progress_reporter(context),
            )
        except PlaybackError as exc:
            if exc.code == "preparation_cancelled" and context.cancel_requested():
                with self._lock:
                    record = self._record_for(context, grant_id)
                    record.status = STATUS_CANCELLED
                    record.explanation = CANCELLED_EXPLANATION
                    record.error = None
                log("Playback preparation was cancelled.")
                raise JobCancelled from exc
            with self._lock:
                record = self._record_for(context, grant_id)
                record.status = STATUS_FAILED
                record.error = JobErrorInfo(exc.code, exc.message)
                record.explanation = FAILED_EXPLANATION
            log("Playback preparation failed.")
            raise JobFailure(exc.code, exc.message) from exc
        except Exception:
            # The lane owns the generic pair this becomes; the record mirrors it so the
            # state route and the job route never disagree about why this ended.
            with self._lock:
                record = self._record_for(context, grant_id)
                record.status = STATUS_FAILED
                record.error = JobErrorInfo(GENERIC_CODE, GENERIC_MESSAGE)
                record.explanation = FAILED_EXPLANATION
            raise
        with self._lock:
            record = self._record_for(context, grant_id)
            record.status = STATUS_READY
            record.strategy = prepared.strategy
            record.cache_key = prepared.cache_key
            record.mapping = prepared.time_mapping
            record.explanation = redact_text(prepared.reason)
            record.error = None
        if prepared.cache_key is not None:
            context.add_artifact(ARTIFACT_HANDLE_PREFIX + prepared.cache_key)
        else:
            context.add_artifact(DIRECT_HANDLE)
        log(
            "Playback preparation is ready with the {} strategy.".format(
                prepared.strategy
            )
        )

    def _record_for(self, context: JobContext, grant_id: str) -> _PreparationRecord:
        """The record for this run, created if this job is not the one the record holds.

        Called under the lock from the executor only: a record replaced by a newer
        submission between this job's queueing and its run keeps its own ending here
        rather than writing over the newer job's state.
        """
        record = self._records.get(grant_id)
        if record is None or record.job_id != context.job_id:
            record = _PreparationRecord(job_id=context.job_id)
            self._records[grant_id] = record
        return record

    def _runtime(self) -> RuntimePlaybackService:
        """The policy service for one run, built over the injected seams."""
        return RuntimePlaybackService(
            self.grants,
            self.cache,
            runner=self._runner,
            prober=self._probe,
        )


# ------------------------------------------------------------------- artifact delivery


class _ArtifactHold:
    """One artifact's active cache reference, held for the life of a stream.

    The hold is acquired before the answer is built and released exactly once, no matter
    how the stream ends: normally from the streaming generator's ``finally`` when the
    body is exhausted, from that same ``finally`` when a client drops mid-body, and -
    when the body never starts because the ``http.response.start`` send failed or the
    response task was cancelled before the first chunk - from the
    :class:`_HeldStreamingResponse` wrapper's ``finally``. A Python generator that is
    never started never runs its ``finally``, so the wrapper is what makes the release
    unconditional; the once-only flag is what keeps the two callers from releasing the
    same hold twice.

    Every acquire and release is serialized through ``lock``. ``PlaybackCache``'s hold
    count is an unlocked read-modify-write, and a sync iterator is consumed via
    ``iterate_in_threadpool``, so a release can run on a worker thread while the acquire
    ran on the event loop; without the lock two streams of the same key can lose an
    update, which either leaks a hold - making the key unevictable for the life of the
    process, and enough of those starve the LRU budget into ``disk_full`` - or drops one,
    letting eviction take a file that is still being streamed.
    """

    def __init__(self, cache: PlaybackCache, cache_key: str, lock: threading.Lock) -> None:
        self._cache = cache
        self._cache_key = cache_key
        self._lock = lock
        self._released = False

    def acquire(self) -> None:
        with self._lock:
            self._cache.acquire(self._cache_key)

    def release(self) -> None:
        with self._lock:
            if not self._released:
                self._released = True
                self._cache.release(self._cache_key)


class _HeldStreamingResponse(StreamingResponse):
    """A ``StreamingResponse`` that releases its cache hold even if the body never starts.

    Starlette sends ``http.response.start`` before it iterates the body, so a client that
    disconnects at that moment - or a response task cancelled before the first chunk -
    leaves the streaming generator never started, and a generator that is never started
    never runs its ``finally``. Wrapping ``super().__call__`` in a ``try/finally``
    releases the hold unconditionally: the generator's own ``finally`` still releases it
    at the earliest correct moment for a stream that does run, and the shared hold's
    once-only flag turns whichever caller gets there second into a no-op. Any exception
    still propagates untouched.
    """

    def __init__(self, content: Any, *, hold: _ArtifactHold, **kwargs: Any) -> None:
        super().__init__(content, **kwargs)
        self._hold = hold

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._hold.release()


def _artifact_chunks(
    hold: _ArtifactHold, path: Path, start: int, length: int
) -> Iterator[bytes]:
    """The held slice of one finalized artifact, in packet 06's bounded chunks.

    The hold was acquired by the handler before the answer was built; this releases it
    when the stream ends - however it ends - so an LRU eviction can never take the file
    out from under a player, and a client that goes away mid-stream cannot leak the hold.
    If the body never starts this generator never runs, and the response wrapper releases
    the hold instead; the once-only flag makes the two safe. The reads themselves are
    packet 06's, so the chunk bound and the seek behaviour are the same bytes its media
    route serves.
    """
    try:
        yield from _chunks(path, start, length)
    finally:
        hold.release()


async def _read_artifact(cache_key: str, request: Request) -> Response:
    """Serves a finalized cached artifact, whole or as one byte range, under a hold.

    The key is this family's own sha256 shape and nothing else: any other spelling is
    the same 404 as a key whose artifact was never published or has since been evicted,
    and a ``.tmp`` build is unreachable by construction because only ``<key>.mp4`` is
    ever addressed. The hold is acquired before the first existence check; a refusal path
    releases it here, and the streaming answer hands it to a generator and a response
    wrapper that together release it exactly once however the stream ends - including the
    case where the client is gone before ``http.response.start`` is even sent and the
    generator never starts. ``HEAD`` answers with the exact header set of the equivalent
    ``GET`` and no body, and opens no handle.
    """
    if not CACHE_KEY_PATTERN.match(cache_key):
        return _artifact_not_found()
    service: PlaybackService = _service(request)
    hold = service.artifact_hold(cache_key)
    hold.acquire()
    handed_off = False
    try:
        path = service.cache.artifact_path(cache_key)
        try:
            info = path.stat()
        except OSError:
            return _artifact_not_found()
        if not stat.S_ISREG(info.st_mode):
            return _artifact_not_found()
        total = info.st_size

        raw_range = request.headers.get("range")
        if raw_range is None:
            status_code, start, length = 200, 0, total
        else:
            parsed = _parse_range(raw_range, total)
            if parsed is None:
                return _unsatisfiable(total)
            start, end = parsed
            status_code, length = 206, end - start + 1
        headers = _headers(ARTIFACT_MEDIA_TYPE, length)
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{start + length - 1}/{total}"

        if request.method == "HEAD":
            return Response(status_code=status_code, headers=headers)
        response = _HeldStreamingResponse(
            _artifact_chunks(hold, path, start, length),
            hold=hold,
            status_code=status_code,
            headers=headers,
        )
        handed_off = True
        return response
    finally:
        if not handed_off:
            hold.release()


# --------------------------------------------------------------------------- the routes


async def _prepare_playback(request: Request) -> Response:
    """Queues one preparation and answers with the job's state, never with a result.

    The order is the contract: the body is read after the access checks, the grant is
    validated before the lane is asked for anything, and a busy lane is answered by the
    lane's own conflict rather than by a second rule invented here about what
    "concurrent" means.
    """
    body = await _body(request, PlaybackPrepareRequest)
    _grants(request).grant(body.grant_id)
    try:
        view = _service(request).submit(body.grant_id)
    except JobConflict as conflict:
        return _error(
            409,
            "job_conflict",
            JOB_CONFLICT_MESSAGE,
            {"active_job_id": conflict.active_job_id},
        )
    return _answer(view, 202)


async def _read_playback_state(grant_id: str, request: Request) -> Response:
    """One grant's prepared playback state, or ``not_prepared`` for a granted file."""
    _grants(request).grant(grant_id)
    return _answer(_service(request).state(grant_id))


def add_playback_routes(app: FastAPI) -> None:
    """Attaches the playback routes behind the local session checks.

    Registered the way packets 03, 09, 10 and 22a register theirs, so ``app.routes``
    stays a flat, inspectable list. Every route carries ``require_session``: the reads
    need it for themselves, and the submission needs it for the CSRF demand it enforces.
    The submission route answers 202 - a queued job is an accepted request, not a
    created resource. The state route is registered last because it is the family's one
    single-segment shape; the two-segment artifact path and the fixed prepare path can
    never be shadowed by it.
    """
    access = (Depends(require_session),)
    app.add_api_route(
        PREPARE_PATH,
        _prepare_playback,
        methods=["POST"],
        status_code=202,
        dependencies=access,
    )
    app.add_api_route(
        ARTIFACT_PATH, _read_artifact, methods=["GET", "HEAD"], dependencies=access
    )
    app.add_api_route(STATE_PATH, _read_playback_state, methods=["GET"], dependencies=access)


__all__ = [
    "ARTIFACT_PATH",
    "CACHE_DIRECTORY_NAME",
    "DEFAULT_CACHE_BYTES",
    "JOB_CONFLICT_MESSAGE",
    "JOB_KIND",
    "PLAYBACK_PATH",
    "PREPARE_PATH",
    "STATE_PATH",
    "PlaybackService",
    "add_playback_routes",
]