"""Detection jobs: run boundary detection, hold its proposal, apply it only on request.

``boundary_workflow.detect`` is the oldest part of this application and it is read-only
here: this module wraps it as a job of packet 10's lane and answers one question about
its output - *what would this change?* - without ever changing it. That separation is the
whole packet. A detection run writes into its own directory under the application data
directory, and the active project is untouched until an operator Applies the proposal at
the current revision of the current project. Read it, re-read it, reject it, or crash
halfway through, and ``EditingSession`` has never been called.

Three rules shape the file.

* **Nothing is applied implicitly.** A proposal is a document built from the run's own
  ``run.json``/``review.json``/``predictions.json``. :meth:`DetectionService.apply` is
  the only code path that reaches :meth:`EditingSession.import_matches_json`, it reaches
  it after every check has passed, and a check that fails has read nothing but files.
* **A host path never leaves the process.** Snapshots are never answered (the lane
  digests them), artifacts are named handles rather than locations, and every string that
  came from a child process or a run document goes through :func:`redact_text` before it
  can reach a log line, an error message or a response body.
* **The detector is injected.** The default runs the real pipeline in an owned child
  process, because a model loop has no reason to notice a cancellation flag; a test hands
  in a callable. Either way the executor builds one :class:`DetectionCall`, and the
  options inside it are the options the client sent, field for field.

Deliberate limits, reported rather than hidden:

* The default worker can report only the phases it actually knows - ``preparing`` before
  the pipeline starts and ``finalizing`` after it writes its run record. ``detect`` takes
  no progress callback and this packet may not change it, so ``sampling``,
  ``classifying`` and ``refining`` come from a detector that reports them, and the
  fraction stays ``None`` whenever nobody measured it.
* The child's stderr is its live channel because ``ProcessRunner`` hands back a line
  callback for stderr and for nothing else. Its stdout is bounded and logged once the
  process is gone, so a worker that prints as it goes still reaches the job log.
* Re-applying an applied proposal at a fresh revision succeeds, because replacing a match
  list with the same rows changes nothing. The decision record exists so a screen can show
  what already happened, and only a rejection changes what Apply is allowed to do.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..runtime.jobs import (
    CANCELLED,
    FAILED,
    INTERRUPTED,
    QUEUED,
    RUNNING,
    JobCancelled,
    JobContext,
    JobFailure,
    JobNotFound,
    JobService,
)
from ..runtime.processes import (
    ProcessCancelled,
    ProcessError,
    ProcessRunner,
    ProcessStartError,
    ProcessTimeout,
)
from ..services.files import FILE, FileGrantError, FileGrants

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------------ the contract

#: The job kind this service registers on the lane.
JOB_KIND = "detection"

#: Where a run lives, under the application data directory.
DIRECTORY_NAME = "detection"

#: Inside the per-job directory: the pipeline's own output, and this service's record.
RUN_DIRECTORY = "run"
DECISION_FILENAME = "decision.json"

#: Artifact handles. A handle names an output; it never says where it is.
ARTIFACT_RUN = "detection:run.json"
ARTIFACT_REVIEW = "detection:review.json"

#: The run files ``boundary_workflow.finalize_run`` writes, keyed by the name the API uses.
RUN_FILENAMES: Mapping[str, str] = {
    "run": "run.json",
    "review": "review.json",
    "predictions": "predictions.json",
    "project": "project.tvh.json",
}

#: The run-artifact flags a proposal answers with, in the order a screen shows them.
ARTIFACT_NAMES = ("run", "review", "predictions", "project")

#: The phases this packet knows. An unrecognised phase is logged instead of presented as
#: one of these five, so a screen can translate every label it is ever shown.
PHASE_PREPARING = "preparing"
PHASE_SAMPLING = "sampling"
PHASE_CLASSIFYING = "classifying"
PHASE_REFINING = "refining"
PHASE_FINALIZING = "finalizing"
PHASES = (
    PHASE_PREPARING,
    PHASE_SAMPLING,
    PHASE_CLASSIFYING,
    PHASE_REFINING,
    PHASE_FINALIZING,
)

#: The proposal statuses. ``running`` covers queued and running; ``incomplete`` is a
#: succeeded run whose pipeline gave up part-way, which is a warning rather than a failure
#: because its review items are still worth reading.
STATUS_RUNNING = "running"
STATUS_COMPLETE = "complete"
STATUS_INCOMPLETE = "incomplete"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

#: The three failure codes a detection job may end on.
CODE_DETECTION_FAILED = "detection_failed"
CODE_SOURCE_UNAVAILABLE = "source_unavailable"
CODE_INVALID_OPTIONS = "invalid_options"

#: The values a decision record may hold.
DECISION_APPLIED = "applied"
DECISION_REJECTED = "rejected"

#: How long a cancelled worker may take to stop before the tree is forced.
DEFAULT_GRACE_SECONDS = 5.0
DEFAULT_POLL_SECONDS = 0.05

_INVALID_OPTIONS_MESSAGE = "The detection options are not valid."
_SOURCE_MESSAGE = "The selected video is no longer available."
_FAILED_MESSAGE = "The detection run failed."
_NO_RUN_MESSAGE = "The detection run wrote no run record."
_INCOMPLETE_MESSAGE = (
    "Detection finished incomplete: the review items are available and nothing is "
    "proposed to apply."
)
_STARTED_MESSAGE = "Detection started for "

# --------------------------------------------------------------------------- redaction

#: What replaces a location, a URL and a credential respectively.
PATH_PLACEHOLDER = "[path]"
URL_PLACEHOLDER = "[url]"
SECRET_PLACEHOLDER = "[redacted]"

#: Key fragments that mean "never show this value" - the same list the access layer uses.
_SECRET_KEY_MARKERS = ("password", "secret", "token", "credential", "api_key")

#: Matched in this order: the URL first, so its ``://`` is not read as a path; then the
#: three path shapes; then a credential that arrived as ``key=value`` text. A POSIX path
#: needs a non-word character before its first slash, so ``run/review`` in prose survives
#: while ``/var/tmp/frame.png`` does not.
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"']+", re.IGNORECASE)
_UNC_PATH = re.compile(r"\\\\[^\s\"']*")
_WINDOWS_PATH = re.compile(r"(?<![\w])[A-Za-z]:[\\/][^\s\"']*")
_POSIX_PATH = re.compile(r"(?<![\w~])(/[^\s\"'=/\\)]+)+/?")
_SECRET_PAIR = re.compile(
    r"(?i)(\S*(?:password|secret|token|credential|api[_-]?key)\S*)(\s*[=:]\s*)\S+"
)
_DOUBLED_PATH = re.compile(r"(?:\[path\]){2,}")


def redact_text(text: Any, extra: Sequence[str] = ()) -> str:
    """Every filesystem location and credential in ``text``, replaced by a placeholder.

    Applied to a child process's output and to a run document's free text - both written
    by code that has no reason to be careful about what it names. A line's meaning
    survives ("the frame at /var/tmp/x.png failed" becomes "the frame at [path] failed");
    its location does not.

    ``extra`` holds the literals the caller can prove matter - the data directory, a job
    directory, a source path - and they go first, so a path no generic shape recognises
    (a relative one under a root, an odd quoting) is still removed.
    """
    if not isinstance(text, str):
        text = str(text)
    for literal in sorted({value for value in extra if value}, key=len, reverse=True):
        text = text.replace(literal, PATH_PLACEHOLDER)
    text = _URL.sub(URL_PLACEHOLDER, text)
    text = _UNC_PATH.sub(PATH_PLACEHOLDER, text)
    text = _WINDOWS_PATH.sub(PATH_PLACEHOLDER, text)
    text = _POSIX_PATH.sub(PATH_PLACEHOLDER, text)
    text = _SECRET_PAIR.sub(r"\1\2" + SECRET_PLACEHOLDER, text)
    # A known literal inside a longer path leaves the placeholders touching each other,
    # which reads as a redaction bug and is only ever noise.
    return _DOUBLED_PATH.sub(PATH_PLACEHOLDER, text)


def _plain(value: Any, extra: Sequence[str] = ()) -> Any:
    """A run document as JSON-safe plain data, with locations and credentials removed.

    Non-finite numbers become ``None`` rather than ``NaN``: a run record is machine
    output, and a body that is not valid JSON is a bug no client can recover from.
    Unrecognised keys are kept - they are the pipeline's own provenance - unless the key
    names a credential, in which case the key stays and the value goes.
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if isinstance(value, str):
        return redact_text(value, extra)
    if isinstance(value, Mapping):
        return {
            # A key is as much a string as a value is: ``finalize_run`` writes frame and
            # output paths, and a dict keyed by path would answer one in full while
            # redacting its value. Two keys that redact alike collapse to the last one -
            # losing a detail is the acceptable failure, repeating a location is not.
            redact_text(str(key), extra): (
                SECRET_PLACEHOLDER
                if any(marker in str(key).lower() for marker in _SECRET_KEY_MARKERS)
                else _plain(item, extra)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_plain(item, extra) for item in value]
    return redact_text(str(value), extra)


def _read_json(path: Path) -> Any:
    """A JSON document, or ``None`` when it is missing or unreadable.

    A proposal endpoint has to answer about a run that stopped halfway; a half-written
    artifact is that case, and "not there" is the honest reading of it.
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ----------------------------------------------------------------------------- options

#: ``boundary_workflow.detect``'s own defaults for the ten options this packet offers.
#: Mirrored on purpose: importing the boundary package here would drag Pillow and the
#: media stack into a service the API needs at request time. The tests read the real
#: signature and pin the two against each other, so a drift is a failing test.
OPTION_DEFAULTS: Mapping[str, Any] = {
    "interval": 5,
    "fine_step": 1,
    "max_frames": 2000,
    "batch_size": 8,
    "max_requests": 300,
    "cache_fine": False,
    "max_cache_frames": 12000,
    "temporal": False,
    "adjudication_requests": None,
    "duration": None,
}

#: ``boundary_reasoning.DEFAULT_ADJUDICATION_REQUESTS``: what a temporal run reserves for
#: adjudication when the caller names no number, and therefore what must stay out of
#: ``max_requests`` before a single frame is classified.
DEFAULT_ADJUDICATION_ALLOWANCE = 4

_INTEGER_OPTIONS = (
    "interval",
    "fine_step",
    "max_frames",
    "batch_size",
    "max_requests",
    "max_cache_frames",
)
_BOOLEAN_OPTIONS = ("cache_fine", "temporal")


@dataclass(frozen=True)
class DetectionOptions:
    """The budget and cache options ``detect`` already takes, as one validated value.

    Frozen and fully checked before a job exists, because these numbers are the only
    thing between an operator and a run that spends the afternoon calling a model. The
    two ``None`` fields mean "not asked for", not "zero": ``adjudication_requests=None``
    takes the pipeline's own reservation, and ``duration=None`` processes the whole
    source.

    ``as_document`` is the snapshot spelling and also exactly ``detect``'s keyword
    spelling; they are the same ten names because the packet adds no vocabulary of its
    own between the request and the pipeline.
    """

    interval: int = 5
    fine_step: int = 1
    max_frames: int = 2000
    batch_size: int = 8
    max_requests: int = 300
    cache_fine: bool = False
    max_cache_frames: int = 12000
    temporal: bool = False
    adjudication_requests: int | None = None
    duration: float | None = None

    def as_document(self) -> dict[str, Any]:
        """All ten options, in the order they are declared, with defaults filled in."""
        return {name: getattr(self, name) for name in OPTION_DEFAULTS}

    def as_detect_kwargs(self) -> dict[str, Any]:
        """The keyword arguments handed to ``boundary_workflow.detect``, unchanged."""
        return self.as_document()

    @property
    def adjudication_allowance(self) -> int:
        """Requests reserved out of ``max_requests``, mirroring ``_adjudication_allowance``."""
        if not self.temporal:
            return 0
        if self.adjudication_requests is None:
            return DEFAULT_ADJUDICATION_ALLOWANCE
        return self.adjudication_requests


class DetectionOptionsError(Exception):
    """Options a caller sent that ``detect`` would refuse, and which field said so.

    ``status``/``code`` are the answer the route gives, and ``details`` names the
    offending options so a form can mark them in one round trip. The message is fixed
    text: an invalid option is a shape problem, and echoing the caller's value back is
    not information a response should carry.
    """

    status = 422
    code = "invalid_request"

    def __init__(self, fields: Sequence[Mapping[str, Any]]) -> None:
        super().__init__(_INVALID_OPTIONS_MESSAGE)
        self.message = _INVALID_OPTIONS_MESSAGE
        self.fields = [dict(field) for field in fields]
        self.details = {"fields": self.fields}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_options(payload: Any) -> DetectionOptions:
    """Every rule ``detect`` enforces on these ten options, applied before a job exists.

    All the errors are collected rather than raised on the first one, because a form that
    highlights one bad field per request is a form nobody fills in. The rules are the
    pipeline's own: positive integers for the six budgets, ``max_requests`` strictly
    greater than the adjudication allowance, an allowance only alongside ``temporal``, and
    a duration clamp that is a finite positive number.
    """
    if payload is None:
        return DetectionOptions()
    if not isinstance(payload, Mapping):
        raise DetectionOptionsError([{"field": "options", "type": "object"}])

    fields: list[dict[str, Any]] = []
    values: dict[str, Any] = {}
    for name in sorted(str(key) for key in payload if str(key) not in OPTION_DEFAULTS):
        fields.append({"field": name, "type": "unknown"})

    for name in _INTEGER_OPTIONS:
        if name not in payload:
            values[name] = OPTION_DEFAULTS[name]
            continue
        value = payload[name]
        if not _is_int(value):
            fields.append({"field": name, "type": "integer"})
        elif value < 1:
            fields.append({"field": name, "type": "positive"})
        else:
            values[name] = value

    for name in _BOOLEAN_OPTIONS:
        if name not in payload:
            values[name] = OPTION_DEFAULTS[name]
            continue
        value = payload[name]
        if not isinstance(value, bool):
            fields.append({"field": name, "type": "boolean"})
        else:
            values[name] = value

    # ``detect`` allows a non-temporal run to send 0 or nothing at all and a temporal run
    # to send nothing or a positive count. Both shapes are preserved exactly: an option
    # this service rewrote would not be an option passed through unchanged.
    temporal = bool(values.get("temporal", False))
    if "adjudication_requests" not in payload:
        values["adjudication_requests"] = None
    else:
        value = payload["adjudication_requests"]
        if not temporal:
            if value is None or value == 0:
                values["adjudication_requests"] = value
            else:
                fields.append({"field": "adjudication_requests", "type": "needs_temporal"})
                values["adjudication_requests"] = None
        elif value is None:
            values["adjudication_requests"] = None
        elif _is_int(value) and value >= 1:
            values["adjudication_requests"] = value
        else:
            fields.append({"field": "adjudication_requests", "type": "positive"})
            values["adjudication_requests"] = None

    if "duration" not in payload:
        values["duration"] = None
    else:
        value = payload["duration"]
        if value is None:
            values["duration"] = None
        elif not _is_number(value) or not math.isfinite(float(value)) or not (
            float(value) > 0.0
        ):
            fields.append({"field": "duration", "type": "positive_number"})
            values["duration"] = None
        else:
            values["duration"] = float(value)

    if not fields:
        allowance = 0
        if values["temporal"]:
            allowance = (
                DEFAULT_ADJUDICATION_ALLOWANCE
                if values["adjudication_requests"] in (None, 0)
                else values["adjudication_requests"]
            )
        if values["max_requests"] <= allowance:
            fields.append({"field": "max_requests", "type": "leaves_no_room"})

    if fields:
        raise DetectionOptionsError(fields)
    return DetectionOptions(**values)


# ------------------------------------------------------------------------------ errors


class DetectionError(Exception):
    """Why a detection job gave up, in the two parts a job record may carry.

    ``code`` is one of the three stable codes this packet froze and ``message`` is fixed
    text naming no path, so the executor can hand the pair straight to ``JobFailure``,
    which validates the same shape again on its way into the record.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProposalNotReady(Exception):
    """A refusal about a proposal's own state, rather than about the request.

    Carries its status and stable code the way the other service errors do:
    ``proposal_not_ready`` for a run with nothing to apply, ``proposal_rejected`` for one
    an operator already turned down, and ``proposal_stale`` for a proposal made against a
    different project than the one now active.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------- the call


@dataclass(frozen=True)
class DetectionCall:
    """One detector's whole input: a resolved source, validated options, and channels.

    The two callbacks are a detector's only way to talk to the job, and both are safe to
    call from a reader thread: ``progress`` filters unrecognised phases and unmeasured
    fractions, ``log`` redacts before anything is stored. A detector that never calls
    either is not failing anything - a run that cannot say where it is says nothing.
    """

    source: Path
    output_dir: Path
    options: DetectionOptions
    progress: Callable[[str, float | None], None]
    log: Callable[[str], None]
    cancel_requested: Callable[[], bool]


Detector = Callable[[DetectionCall], Any]


# -------------------------------------------------------------------- default detector

#: The child's entry point, run with ``-m`` so that it is a process and not a thread.
WORKER_MODULE = "tekken_vod_helper.runtime.detection_worker"

#: The pipeline the child calls. A server-side setting and never a request field: what a
#: caller could name here is an import path, which is why no route reaches it.
DEFAULT_DETECT_TARGET = "tekken_vod_helper.boundary_workflow.detect"

#: The prefix of a structured event on the child's stderr. Anything else is a log line.
EVENT_PREFIX = "TVH1 "

#: The repository root, so a ``-m`` child can import this package however it was started.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class BoundaryWorker:
    """The default detector: ``detect`` in an owned child process.

    ``detect`` spends minutes to hours inside a model loop with no cancellation point,
    which is the case packet 11 was written for. :class:`ProcessRunner` owns the child's
    whole process group, so a cancelled job means the group is gone before the job is
    recorded ``cancelled` - not "a flag was set somewhere a worker may look".

    The child reports on its stderr, one line per event: a line starting with
    :data:`EVENT_PREFIX` is a JSON event, anything else is a log line.
    """

    def __init__(
        self,
        *,
        detect_target: str = DEFAULT_DETECT_TARGET,
        python_path: Sequence[str] = (),
        executable: str | None = None,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        timeout_seconds: float | None = None,
        runner: Any | None = None,
    ) -> None:
        self.detect_target = detect_target
        self.python_path = tuple(str(entry) for entry in python_path)
        self.executable = executable or sys.executable
        self.grace_seconds = grace_seconds
        self.poll_seconds = poll_seconds
        self.timeout_seconds = timeout_seconds
        self._runner = runner

    def result_paths(self, call: DetectionCall) -> dict[str, Path]:
        """The child's bookkeeping files: beside the run directory, never inside it.

        ``detect`` refuses a non-empty output directory, so the file it is told to read
        cannot live where it is told to write.
        """
        sibling = call.output_dir.with_name(call.output_dir.name + ".worker")
        return {
            "arguments": sibling / "arguments.json",
            "result": sibling / "result.json",
            "log": sibling / "progress.ndjson",
        }

    def argument_document(self, call: DetectionCall, paths: Mapping[str, Path]) -> dict:
        """The argument file's content: paths this process chose, and the options.

        ``detect_kwargs`` is the validated options document, unchanged and in full, so
        what a child runs with is exactly what the request asked for.
        """
        return {
            "source": str(call.source),
            "output_dir": str(call.output_dir),
            "detect_kwargs": call.options.as_detect_kwargs(),
            "detect_target": self.detect_target,
            "result_path": str(paths["result"]),
            "log_path": str(paths["log"]),
        }

    def __call__(self, call: DetectionCall) -> Any:
        paths = self.result_paths(call)
        paths["arguments"].parent.mkdir(parents=True, exist_ok=True)
        document = self.argument_document(call, paths)
        paths["arguments"].write_text(json.dumps(document), encoding="utf-8")

        runner = self._runner or ProcessRunner(
            cancel_requested=call.cancel_requested,
            grace_seconds=self.grace_seconds,
            poll_seconds=self.poll_seconds,
        )
        argv = [self.executable, "-m", WORKER_MODULE, str(paths["arguments"])]
        try:
            result = runner.run(
                argv,
                env=self._environment(),
                timeout=self.timeout_seconds,
                on_stderr_line=_stderr_handler(call),
            )
        except ProcessCancelled as exc:
            call.log(redact_text(str(exc)))
            raise JobCancelled from exc
        except (ProcessStartError, ProcessTimeout, ProcessError) as exc:
            raise DetectionError(CODE_DETECTION_FAILED, redact_text(str(exc))) from exc

        _drain_stdout(call, result)
        return _child_result(call, paths, result)

    def _environment(self) -> dict[str, str]:
        """A child that reports as it goes and can import this package."""
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        entries = [str(_PROJECT_ROOT), *self.python_path]
        existing = env.get("PYTHONPATH")
        if existing:
            entries.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(entries))
        return env


def _stderr_handler(call: DetectionCall) -> Callable[[str], None]:
    """Turns one stderr line into a progress report, a log line, or nothing."""

    def handle(line: str) -> None:
        text = line.rstrip("\r")
        if not text.strip():
            return
        if text.startswith(EVENT_PREFIX):
            try:
                event = json.loads(text[len(EVENT_PREFIX) :])
            except ValueError:
                call.log(redact_text(text))
                return
            _apply_event(call, event)
            return
        call.log(redact_text(text))

    return handle


def _apply_event(call: DetectionCall, event: Any) -> None:
    if not isinstance(event, Mapping):
        return
    kind = event.get("event")
    if kind == "progress":
        phase = event.get("phase")
        fraction = event.get("fraction")
        measured = (
            float(fraction)
            if _is_number(fraction) and 0.0 <= float(fraction) <= 1.0
            else None
        )
        call.progress(phase if isinstance(phase, str) else "", measured)
    elif kind == "log":
        call.log(redact_text(event.get("line", "")))


def _drain_stdout(call: DetectionCall, result: Any) -> None:
    """The child's stdout, line by line, once it has finished writing it."""
    stdout = getattr(result, "stdout", None)
    if not isinstance(stdout, str):
        return
    for line in stdout.splitlines():
        if line.strip():
            call.log(redact_text(line))


def _child_result(call: DetectionCall, paths: Mapping[str, Path], result: Any) -> Any:
    """What the child said about itself, or the failure its exit status implies.

    A child that dies without a result file says nothing usable, so the exit status is
    the report; a child that wrote ``status: error`` is trusted for the fact and not for
    the text, which is redacted on the way out.
    """
    returncode = getattr(result, "returncode", None)
    document = _read_json(paths["result"])
    if isinstance(document, Mapping) and document.get("status") == "error":
        message = document.get("message")
        raise DetectionError(
            CODE_DETECTION_FAILED,
            redact_text(message) if isinstance(message, str) and message else _FAILED_MESSAGE,
        )
    if returncode not in (0, None):
        raise DetectionError(CODE_DETECTION_FAILED, _FAILED_MESSAGE)
    return document


# ------------------------------------------------------------------------------ service


class DetectionService:
    """The detection lane's one entry point: submit, describe, apply, reject.

    Built by ``create_app`` over the same data directory and file-grant policy as the
    application that owns it, with no module-level state: two applications have two lanes,
    two job trees, and no way to read each other's proposals.

    The workspace arrives per call rather than per constructor. It is not this service's
    to own - packet 09 owns the active project - and taking it as an argument is what
    makes "a proposal does not touch the project" readable in the one place a reviewer has
    to check.

    ``detector`` is a public attribute because it is the seam: ``create_app`` builds the
    service with the real worker, and a caller that must not start a model loop (a test, or
    the desktop shell in a later packet) replaces it. Assigning ``None`` is not a legal
    value, and every submit reads the attribute at run time rather than closing over what it
    was at construction, so swapping it is safe before a job is claimed.
    """

    def __init__(
        self,
        jobs: JobService,
        grants: FileGrants,
        data_dir: Path | str,
        *,
        detector: Detector | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._jobs = jobs
        self._grants = grants
        self._data_dir = Path(data_dir)
        self._clock = clock
        self.detector: Detector = BoundaryWorker() if detector is None else detector

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    # -------------------------------------------------------------------- registration

    def register(self, jobs: JobService | None = None) -> None:
        """Binds the ``detection`` executor to a lane."""
        (self._jobs if jobs is None else jobs).register_executor(JOB_KIND, self._execute)

    # -------------------------------------------------------------------------- submit

    def submit(
        self,
        *,
        grant_id: str,
        options: DetectionOptions,
        project_id: str,
        revision: int,
    ) -> Any:
        """Queues one detection, or refuses without creating a job.

        Options first, then the grant: an operator who sent both a bad budget and a bad
        file should hear about the budget, and neither answer leaves a job behind. The
        lane's single-active index is what enforces "one detection at a time", so a second
        submit is ``JobConflict`` and nothing else here has to look.
        """
        grant = self._grants.grant(grant_id)
        if grant.kind != FILE:
            raise FileGrantError(422, "invalid_grant", _SOURCE_MESSAGE)
        job_dir = self._data_dir / DIRECTORY_NAME / uuid.uuid4().hex
        snapshot = {
            "grant_id": grant_id,
            "source_name": grant.name,
            "options": options.as_document(),
            "project_id": project_id,
            "project_revision": revision,
            "job_dir": str(job_dir),
            "submitted_at": self._clock(),
        }
        return self._jobs.submit(JOB_KIND, snapshot, revision)

    # ----------------------------------------------------------------------- execution

    def _execute(self, context: JobContext) -> None:
        """Runs one detection job, raising only the exceptions the lane understands."""
        snapshot = context.snapshot
        try:
            options = parse_options(snapshot.get("options"))
        except DetectionOptionsError as exc:
            raise JobFailure(CODE_INVALID_OPTIONS, _INVALID_OPTIONS_MESSAGE) from exc

        job_dir = Path(str(snapshot.get("job_dir") or ""))
        if not snapshot.get("job_dir"):
            raise JobFailure(CODE_DETECTION_FAILED, _FAILED_MESSAGE)
        try:
            source = self._resolve_source(context)
        except DetectionError as exc:
            raise JobFailure(exc.code, redact_text(exc.message)) from exc

        output_dir = job_dir / RUN_DIRECTORY
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.exception("the detection output directory could not be created")
            raise JobFailure(
                CODE_DETECTION_FAILED, "The detection output could not be prepared."
            ) from exc

        def progress(phase: str, fraction: float | None) -> None:
            if phase in PHASES:
                context.report_progress(phase, fraction)
            elif phase:
                context.log(redact_text("unrecognised phase: " + phase))
            else:
                context.report_progress(None, None)

        def log(line: str) -> None:
            context.log(redact_text(line, (str(self._data_dir), str(job_dir))))

        call = DetectionCall(
            source=source,
            output_dir=output_dir,
            options=options,
            progress=progress,
            log=log,
            cancel_requested=context.cancel_requested,
        )
        log(_STARTED_MESSAGE + str(snapshot.get("source_name") or ""))
        context.report_progress(PHASE_PREPARING, None)

        try:
            self.detector(call)
        except JobCancelled:
            raise
        except DetectionError as exc:
            raise JobFailure(exc.code, redact_text(exc.message)) from exc
        except Exception as exc:
            logger.exception("detection job %s failed", context.job_id)
            raise JobFailure(
                CODE_DETECTION_FAILED,
                redact_text(_FAILED_MESSAGE + " " + type(exc).__name__),
            ) from exc

        if context.cancel_requested():
            # The detector finished anyway. The lane records what the executor did, so
            # saying nothing here would let a job that was asked to stop claim success.
            raise JobCancelled
        self._collect(context, call)

    def _collect(self, context: JobContext, call: DetectionCall) -> None:
        """Records the run's artifacts, and says out loud when the run was incomplete."""
        run = _read_json(call.output_dir / RUN_FILENAMES["run"])
        if not isinstance(run, Mapping):
            raise JobFailure(CODE_DETECTION_FAILED, _NO_RUN_MESSAGE)
        if not (call.output_dir / RUN_FILENAMES["review"]).is_file():
            raise JobFailure(CODE_DETECTION_FAILED, _NO_RUN_MESSAGE)
        context.add_artifact(ARTIFACT_RUN)
        context.add_artifact(ARTIFACT_REVIEW)
        if str(run.get("status") or "") != STATUS_COMPLETE:
            call.log(_INCOMPLETE_MESSAGE)
            context.report_progress(None, None)

    def _resolve_source(self, context: JobContext) -> Path:
        """The grant's path, re-checked now rather than trusted from submit time.

        A recording can be moved between asking and running, and "the file is gone" is a
        job failure an operator can act on, not a stack trace out of FFmpeg.
        """
        grant_id = str(context.snapshot.get("grant_id") or "")
        try:
            path = self._grants.resolve(grant_id)
        except FileGrantError as exc:
            raise DetectionError(CODE_SOURCE_UNAVAILABLE, _SOURCE_MESSAGE) from exc
        if not path.is_file():
            raise DetectionError(CODE_SOURCE_UNAVAILABLE, _SOURCE_MESSAGE)
        return path

    # ------------------------------------------------------------------------ proposal

    def _job(self, job_id: str) -> Any:
        """A detection job, or nothing. A job of another kind has no proposal here.

        ``job_not_found`` is the existing code for "this resource has no such id", which
        is exactly right: the lane has the job, and this packet's view of it does not.
        """
        job = self._jobs.get(job_id)
        if job.kind != JOB_KIND:
            raise JobNotFound(job_id)
        return job

    def proposal(self, job_id: str) -> dict[str, Any]:
        """What this run would change, and what it is entitled to say about itself.

        Never a mutation: reading a proposal cannot move a match, a revision or a job.
        Before a run finishes the answer is ``running`` with nothing to show, which is what
        lets a screen poll one endpoint.
        """
        job = self._job(job_id)
        snapshot = self._jobs.snapshot(job_id)
        job_dir = self._job_dir(snapshot)
        output_dir = job_dir / RUN_DIRECTORY
        extra = (str(self._data_dir), str(job_dir))
        run = _read_json(output_dir / RUN_FILENAMES["run"])
        review = _read_json(output_dir / RUN_FILENAMES["review"])
        run = run if isinstance(run, Mapping) else {}
        review = review if isinstance(review, Mapping) else {}
        status = self.status_of(job.state, run.get("status"))

        document: dict[str, Any] = {
            "job_id": job.job_id,
            "state": job.state,
            "status": status,
            "based_on": {
                "project_id": str(snapshot.get("project_id") or ""),
                "project_revision": snapshot.get("project_revision"),
            },
            "matches": [],
            "review_items": [],
            "provenance": self._provenance(job, run, review, extra),
            "artifacts": {name: False for name in ARTIFACT_NAMES},
            "decision": self._decision(job_dir, extra),
            "error": (
                None
                if job.error is None
                else {"code": job.error.code, "message": redact_text(job.error.message)}
            ),
        }
        if status == STATUS_RUNNING:
            return document

        for name in ARTIFACT_NAMES:
            document["artifacts"][name] = bool((output_dir / RUN_FILENAMES[name]).is_file())
        items = review.get("items")
        if isinstance(items, list):
            document["review_items"] = [_plain(item, extra) for item in items]
        if status == STATUS_COMPLETE:
            document["matches"] = [
                _proposed_match(row, extra) for row in self._rows(output_dir, extra)
            ]
        return document

    def status_of(self, state: str, run_status: Any) -> str:
        """The job state and the run's own status, as the one proposal status.

        A succeeded run that reported ``incomplete`` is a warning, not a failure: its
        review items are the reason to open it. An interrupted job is reported failed,
        because nothing about what it left behind can be trusted to be whole.
        """
        if state in (QUEUED, RUNNING):
            return STATUS_RUNNING
        if state == CANCELLED:
            return STATUS_CANCELLED
        if state in (FAILED, INTERRUPTED):
            return STATUS_FAILED
        return (
            STATUS_COMPLETE
            if str(run_status or "") == STATUS_COMPLETE
            else STATUS_INCOMPLETE
        )

    def _provenance(
        self, job: Any, run: Mapping[str, Any], review: Mapping[str, Any], extra: Sequence[str]
    ) -> dict[str, Any]:
        """Where the proposal came from, in the fields a reviewer can act on.

        ``run.json`` carries paths - its own output directory, one entry per frame - so
        nothing is copied wholesale. Each value below is named, and the source identity is
        reduced to a file name.
        """
        source_id = run.get("source_id") or review.get("source_id") or ""
        return {
            "policy_hash": _text(
                run.get("policy_hash") or review.get("policy_hash"), extra
            ),
            "model": _text(review.get("model") or run.get("model"), extra),
            "proposal_algorithm": _text(run.get("proposal_algorithm"), extra),
            "counts": _plain(run.get("counts") or review.get("counts") or {}, extra),
            "model_calls": run.get("model_calls") if _is_int(run.get("model_calls")) else None,
            "refinement_status": _text(run.get("refinement_status"), extra),
            "source_name": _basename(source_id, extra),
            "created_at": job.created_at,
            "finished_at": job.finished_at,
        }

    def _decision(self, job_dir: Path, extra: Sequence[str]) -> Any:
        document = _read_json(job_dir / DECISION_FILENAME)
        if not isinstance(document, Mapping):
            return None
        decision = document.get("decision")
        if decision not in (DECISION_APPLIED, DECISION_REJECTED):
            return None
        return {"decision": decision, "at": _plain(document.get("at"), extra)}

    def _rows(self, output_dir: Path, extra: Sequence[str] = ()) -> list[dict]:
        """The predicted rows with every response-visible field redacted.

        This is the one place a run's rows become this application's rows, and it is
        shared by the proposal view and by Apply so that the two cannot disagree: what
        the operator was shown is what gets written. Redacting only the view would mean
        a row that reads ``notes: ""`` on the way in and carries an evidence path on the
        way out, because :meth:`EditingSession.import_matches_json` puts these same
        strings into the project, where the packet 09 envelope echoes them - and folds the
        player and character names into the rosters it echoes too.

        ``recovery`` and ``review`` are deliberately left whole. The envelope answers them
        as ``has_recovery``/``has_review`` flags and never as text, so their frame paths
        and machine reasoning stay where the plan puts them: on the row, on the server.
        """
        predictions = _read_json(output_dir / RUN_FILENAMES["predictions"])
        if not isinstance(predictions, list):
            return []
        return [_sanitized_row(row, extra) for row in predictions if isinstance(row, Mapping)]

    @staticmethod
    def _job_dir(snapshot: Mapping[str, Any]) -> Path:
        return Path(str(snapshot.get("job_dir") or ""))

    # --------------------------------------------------------------------------- apply

    def apply(self, job_id: str, workspace: Any, expected_revision: int) -> None:
        """Replace the active match list with this proposal's rows. The only mutation.

        The refusals are the contract's three, in the order a caller can act on them:
        packet 09's own ``revision_conflict`` on the revision the client sent, then
        ``proposal_stale`` for a proposal made against another project, then
        ``proposal_not_ready`` for one with nothing to apply, with ``proposal_rejected``
        answering the operator who already turned it down. The project check comes before
        the readiness check because ``proposal_stale`` is the more specific answer: a
        different project is always at its own revision 1, so a revision rule placed
        before it would report ``revision_conflict`` about a project that is simply not
        the one this run looked at.

        ``based_on`` is reported and never re-checked, which is deliberate. The guard
        against overwriting work done during a run is the caller's ``expected_revision``:
        whoever read this proposal at revision 1 and sends revision 1 after an edit is
        refused exactly as packet 09 refuses any other stale write, and whoever sends the
        now-current revision has re-read the project and is applying with the edit in
        front of them. A second, hidden comparison against the submit-time revision would
        refuse that second caller too - with a ``current_revision`` equal to the number
        they just sent, which is an answer no client can act on and a proposal nobody
        could ever apply after a single edit.
        """
        document, rows, job_dir = self._readable(job_id)
        workspace.check(expected_revision)
        if document["based_on"]["project_id"] != workspace.project_id:
            raise ProposalNotReady(
                409, "proposal_stale", "This proposal was made for a different project."
            )
        decision = document["decision"]
        if isinstance(decision, Mapping) and decision.get("decision") == DECISION_REJECTED:
            raise ProposalNotReady(
                409, "proposal_rejected", "This proposal was already rejected."
            )
        if document["status"] != STATUS_COMPLETE:
            raise ProposalNotReady(409, "proposal_not_ready", "This proposal has nothing to apply.")
        workspace.session.import_matches_json(json.dumps(rows))
        workspace.accept_command()
        self._record(job_dir, DECISION_APPLIED)

    def reject(self, job_id: str) -> dict[str, Any]:
        """Turn a proposal down. Touches no project state and never reopens the job."""
        _document, _rows, job_dir = self._readable(job_id)
        self._record(job_dir, DECISION_REJECTED)
        return self.proposal(job_id)

    def _readable(self, job_id: str) -> tuple[dict[str, Any], list[dict], Path]:
        """The proposal document, the rows it would apply, and the job's directory.

        The rows come from :meth:`_rows`, so they are the redacted rows the operator was
        shown, not the run's raw ones; ``extra`` is rebuilt here rather than trusted from
        the document because this is the value that goes into the project.
        """
        document = self.proposal(job_id)
        snapshot = self._jobs.snapshot(job_id)
        job_dir = self._job_dir(snapshot)
        rows: list[dict] = []
        if document["status"] == STATUS_COMPLETE:
            rows = self._rows(
                job_dir / RUN_DIRECTORY, (str(self._data_dir), str(job_dir))
            )
        return document, rows, job_dir

    def _record(self, job_dir: Path, decision: str) -> None:
        """Writes the job's decision record. Fixed text, because a rejection is the only
        decision that changes what a later Apply may do, and losing it silently would let
        a turned-down proposal back in."""
        if not str(job_dir):
            raise ProposalNotReady(409, "proposal_not_ready", "This proposal has nothing to apply.")
        payload = json.dumps({"decision": decision, "at": self._clock()})
        try:
            job_dir.mkdir(parents=True, exist_ok=True)
            (job_dir / DECISION_FILENAME).write_text(payload, encoding="utf-8")
        except OSError as exc:
            logger.exception("a detection proposal decision could not be recorded")
            raise ProposalNotReady(
                500, "proposal_not_ready", "The decision could not be recorded."
            ) from exc


# --------------------------------------------------------------------------- row views


def _text(value: Any, extra: Sequence[str] = ()) -> str | None:
    """A provenance string, or ``None`` for anything that is not one.

    Every field this is used for - ``policy_hash``, ``model``, ``proposal_algorithm``,
    ``refinement_status`` - is a label the pipeline writes, and a label is a string a
    model path or a checkpoint directory can arrive inside. A local model identifier is
    routinely a filesystem location, so there is no version of this field that is safe
    precisely *because* it is short: it goes through the same redaction as the free text.
    """
    if not isinstance(value, str) or not value:
        return None
    return redact_text(value, extra) or None


def _number(value: Any) -> float | None:
    if not _is_number(value):
        return None
    number = float(value)
    return number if number == number and abs(number) != float("inf") else None


def _basename(value: Any, extra: Sequence[str] = ()) -> str | None:
    """A source identity as its file name, and nothing in front of it.

    ``source_id`` is whatever ``resolve_source`` was handed: a POSIX path, a Windows path,
    or a ``yt:<id>`` marker. A name is the most any of them can mean in a response, and it
    is already public - a grant answered with the same base name.
    """
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("yt:"):
        return redact_text(value, extra) or None
    tail = re.split(r"[\\/]", value)[-1]
    return redact_text(tail, extra) or None


#: The row fields a project response echoes as text. ``MatchSegment.from_dict`` reads
#: these under both spellings it accepts, and ``import_matches_json`` folds the first four
#: into the rosters ``ProjectStateView`` answers, so a value that skips one of the aliases
#: is a value that survives redaction. ``recovery`` and ``review`` are not here on purpose:
#: the envelope flags them and never prints them.
VISIBLE_ROW_FIELDS = (
    "player1",
    "player2",
    "character1",
    "character2",
    "round_name",
    "notes",
    "char1",
    "char2",
    "round",
)


def _sanitized_row(row: Mapping[str, Any], extra: Sequence[str]) -> dict[str, Any]:
    """One predicted row, redacted on every field the API will show, evidence intact.

    Everything the row holds that is not response-visible - the two evidence blocks above
    all - is copied unchanged, because Apply is packet 08's import and an import that
    quietly dropped a run's evidence would be a data loss no redaction rule asks for.
    """
    clean = dict(row)
    for name in VISIBLE_ROW_FIELDS:
        if name in clean:
            clean[name] = str(_plain(clean[name], extra) or "")
    return clean


def _proposed_match(row: Mapping[str, Any], extra: Sequence[str]) -> dict[str, Any]:
    """One predicted row in the field names the project API already uses.

    The id is missing on purpose: packet 08 mints those, and a proposal has not been
    applied, so it has no address in the session yet. ``review_flags`` is a row's own list
    of reasons a person should look at it - the pipeline writes no such key today, and a
    screen that shows an empty list costs nothing.
    """
    start = _number(row.get("start", row.get("start_time")))
    end = _number(row.get("end", row.get("end_time")))
    flags = row.get("flags") if isinstance(row.get("flags"), list) else []
    return {
        "start": 0.0 if start is None else start,
        "end": end,
        "player1": str(_plain(row.get("player1", ""), extra) or ""),
        "player2": str(_plain(row.get("player2", ""), extra) or ""),
        "character1": str(_plain(row.get("character1", ""), extra) or ""),
        "character2": str(_plain(row.get("character2", ""), extra) or ""),
        "round_name": str(_plain(row.get("round_name", ""), extra) or ""),
        "notes": str(_plain(row.get("notes", ""), extra) or ""),
        "has_recovery": bool(row.get("recovery")),
        "has_review": bool(row.get("review")),
        "review_flags": [str(_plain(flag, extra) or "") for flag in flags],
    }


__all__ = [
    "ARTIFACT_NAMES",
    "ARTIFACT_REVIEW",
    "ARTIFACT_RUN",
    "BoundaryWorker",
    "CODE_DETECTION_FAILED",
    "CODE_INVALID_OPTIONS",
    "CODE_SOURCE_UNAVAILABLE",
    "DECISION_APPLIED",
    "DECISION_REJECTED",
    "DEFAULT_ADJUDICATION_ALLOWANCE",
    "DEFAULT_DETECT_TARGET",
    "DIRECTORY_NAME",
    "DetectionCall",
    "DetectionError",
    "DetectionOptions",
    "DetectionOptionsError",
    "DetectionService",
    "EVENT_PREFIX",
    "JOB_KIND",
    "OPTION_DEFAULTS",
    "PHASES",
    "ProposalNotReady",
    "RUN_FILENAMES",
    "STATUS_CANCELLED",
    "STATUS_COMPLETE",
    "STATUS_FAILED",
    "STATUS_INCOMPLETE",
    "STATUS_RUNNING",
    "WORKER_MODULE",
    "parse_options",
    "redact_text",
]
