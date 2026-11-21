"""Background jobs: one persisted lane, one state machine, no HTTP in sight.

A job is a kind, an immutable input snapshot and a state that only ever moves along
five legal edges. Everything the API and the feature packets need is here: the SQLite
record, the admission rule, the log and progress channels an executor is handed, and
the single worker thread that runs the lane. This module imports nothing from
``server/`` and nothing from Starlette: a job is not an HTTP request, and the desktop
shell has to be able to run one with no web framework loaded.

Two rules shape the whole file. First, *persistence before return*: every state
change, progress update and log line is committed inside a transaction before the
method that made it answers, because the only promise a crash leaves you is the one
you wrote down. Second, *the record follows what actually happened*: a job is not
succeeded, cancelled or failed until the executor has really stopped, which is why a
cancellation request is a flag on the row rather than a new state, and why an
executor that returns normally after a too-late cancel is recorded as succeeded.

One application instance per ``data_dir`` is assumed here: the single-instance lock
that enforces it arrives in packet 05, and until then two processes pointed at the
same directory would interrupt each other's running jobs at startup.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------- frozen vocabulary

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
INTERRUPTED = "interrupted"

#: Every state the contract names. The last four are terminal: nothing leaves them.
JOB_STATES = frozenset({QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED, INTERRUPTED})
TERMINAL_STATES = frozenset({SUCCEEDED, FAILED, CANCELLED, INTERRUPTED})

#: The frozen transition table, in full.
LEGAL_TRANSITIONS = frozenset(
    {
        (QUEUED, RUNNING),
        (QUEUED, CANCELLED),
        (QUEUED, INTERRUPTED),
        (RUNNING, SUCCEEDED),
        (RUNNING, FAILED),
        (RUNNING, CANCELLED),
        (RUNNING, INTERRUPTED),
    }
)

#: The edges of that table that only restart recovery may cross, so that no caller
#: can manufacture an ``interrupted`` job (or clear one).
_RECOVERY_DESTINATIONS = frozenset({INTERRUPTED})

#: The error recovery writes. Fixed text, because a job that outlived its process is
#: reported the same way whatever kind it was.
INTERRUPTED_CODE = "interrupted"
INTERRUPTED_MESSAGE = "The application stopped before this job finished."

#: What an unexpected exception becomes: the frozen generic pair, and nothing of the
#: exception itself.
GENERIC_CODE = "job_failed"
GENERIC_MESSAGE = "The job failed."

# ----------------------------------------------------------------------------- limits

#: The database lives under the application data directory, in its own subdirectory:
#: job history is runtime state, never a user project file.
RUNTIME_DIRECTORY = "runtime"
DATABASE_NAME = "jobs.sqlite3"

#: A snapshot is an input document, not a place to park a file.
MAX_SNAPSHOT_BYTES = 256 * 1024

#: One log line, and one job's worth of them. Past the cap lines are dropped and the
#: record says so instead of pretending the log is complete.
MAX_LOG_LINE_CHARACTERS = 2000
MAX_LOG_LINES = 10000
DEFAULT_LOG_LIMIT = 200
MAX_LOG_LIMIT = 1000

#: Progress is a label and a fraction, so neither needs much room.
MAX_PHASE_CHARACTERS = 64

#: An executor's own description of why it gave up.
MAX_ERROR_MESSAGE_CHARACTERS = 500

#: Artifact references, as issued by the file-grant layer (packet 03) and later by
#: whatever writes the outputs.
MAX_ARTIFACTS = 100
MAX_ARTIFACT_CHARACTERS = 256

#: How far back the job list reads by default, matching the HTTP view.
DEFAULT_LIST_LIMIT = 50

#: SQLite integers are signed 64 bit. A log cursor beyond the largest one cannot name a
#: stored line any more than a cursor one past the end can, so it is clamped to this for
#: the query instead of raising inside the driver.
MAX_BOUND_INTEGER = 2**63 - 1

#: Both the lane kinds and an executor's failure codes use this one shape, so a code
#: is always safe to show and never carries text it did not mean to.
_NAME_PATTERN = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")

#: Job ids are ``uuid4().hex``; the HTTP layer uses this to refuse a malformed id
#: before it is ever used as a query parameter.
JOB_ID_PATTERN = re.compile(r"\A[0-9a-f]{32}\Z")

# --------------------------------------------------------------------------- the schema

_CREATE_JOBS = (
    "CREATE TABLE IF NOT EXISTS jobs ("
    " job_id TEXT PRIMARY KEY NOT NULL,"
    " kind TEXT NOT NULL,"
    " state TEXT NOT NULL,"
    " snapshot_json TEXT NOT NULL,"
    " snapshot_digest TEXT NOT NULL,"
    " snapshot_revision INTEGER,"
    " phase TEXT,"
    " fraction REAL,"
    " created_at REAL NOT NULL,"
    " started_at REAL,"
    " finished_at REAL,"
    " cancel_requested INTEGER NOT NULL DEFAULT 0,"
    " error_code TEXT,"
    " error_message TEXT,"
    " artifacts TEXT NOT NULL DEFAULT '[]',"
    " log_truncated INTEGER NOT NULL DEFAULT 0,"
    " active INTEGER)"
)

#: A unique index over a column that is only ever 1 for an unfinished job. SQLite
#: ignores NULLs in a unique index, so this is the whole admission rule expressed once:
#: two live jobs cannot exist, whatever order the calls arrive in.
_CREATE_ACTIVE_INDEX = "CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_active ON jobs (active)"

_CREATE_LOG_TABLE = (
    "CREATE TABLE IF NOT EXISTS job_log_lines ("
    " job_id TEXT NOT NULL,"
    " seq INTEGER NOT NULL,"
    " line TEXT NOT NULL,"
    " PRIMARY KEY (job_id, seq)"
    ") WITHOUT ROWID"
)

_CREATE_CREATED_INDEX = "CREATE INDEX IF NOT EXISTS jobs_created_at ON jobs (created_at)"

_SCHEMA_STATEMENTS = (_CREATE_JOBS, _CREATE_ACTIVE_INDEX, _CREATE_LOG_TABLE, _CREATE_CREATED_INDEX)

#: A record never reads a snapshot back: the digest is the identity that travels.
_SELECT_JOB = (
    "SELECT jobs.job_id, jobs.kind, jobs.state, jobs.snapshot_digest,"
    " jobs.snapshot_revision, jobs.phase, jobs.fraction, jobs.created_at,"
    " jobs.started_at, jobs.finished_at, jobs.cancel_requested, jobs.error_code,"
    " jobs.error_message, jobs.artifacts, jobs.log_truncated,"
    " (SELECT COUNT(*) FROM job_log_lines AS lines WHERE lines.job_id = jobs.job_id)"
    " AS log_count FROM jobs"
)

# ---------------------------------------------------------------------------- errors


class JobError(Exception):
    """Base of every failure this module raises, so one except covers the lane."""


class IllegalTransition(JobError):
    """This job cannot go from where it is to where you asked."""


class UnknownJobKind(JobError):
    """No executor is registered for this kind, so nothing could ever run it."""


class JobNotFound(JobError):
    """No job in this database has this id."""


class JobConflict(JobError):
    """The lane is busy. ``active_job_id`` names the job that is holding it."""

    def __init__(self, active_job_id: str | None) -> None:
        super().__init__("Another job already owns the worker lane.")
        self.active_job_id = active_job_id


class JobFinished(JobError):
    """A terminal job cannot be cancelled, restarted or corrected."""


class JobFailure(JobError):
    """An executor's own description of why it gave up.

    The pair is validated on the way in, because it is exactly what the record and the
    HTTP view will carry: a code shaped like every other code, and a bounded message.
    A ``JobFailure`` built badly raises here, in the executor's frame, rather than
    putting an unvalidated string in front of a user.
    """

    def __init__(self, code: str, message: str) -> None:
        if not isinstance(code, str) or not _NAME_PATTERN.match(code):
            raise ValueError("A job failure code must match [a-z][a-z0-9_]{0,63}.")
        if not isinstance(message, str):
            raise ValueError("A job failure message must be text.")
        if len(message) > MAX_ERROR_MESSAGE_CHARACTERS:
            raise ValueError(
                f"A job failure message is limited to "
                f"{MAX_ERROR_MESSAGE_CHARACTERS} characters."
            )
        super().__init__(message)
        self.code = code
        self.message = message


class JobCancelled(JobError):
    """An executor stopped because cancellation was requested.

    Only legal after ``JobContext.cancel_requested`` says True. Raised without that
    request, it is a bug in the executor and the job is recorded as failed, because
    nothing asked this lane to stop.
    """


# ----------------------------------------------------------------------------- values


@dataclass(frozen=True)
class JobProgress:
    """What a job says about itself: a phase label and, optionally, a fraction."""

    phase: str | None
    fraction: float | None


@dataclass(frozen=True)
class JobErrorInfo:
    """A terminal job's reason: a stable code and a bounded, code-named message."""

    code: str
    message: str


@dataclass(frozen=True)
class Job:
    """One job, as it was committed. The snapshot body is not here by design."""

    job_id: str
    kind: str
    state: str
    snapshot_digest: str
    snapshot_revision: int | None
    progress: JobProgress
    created_at: float
    started_at: float | None
    finished_at: float | None
    cancel_requested: bool
    error: JobErrorInfo | None
    artifacts: tuple[str, ...]
    log_count: int
    log_truncated: bool


Executor = Callable[["JobContext"], None]


def _canonical(snapshot: Any) -> str:
    """The one JSON spelling a snapshot ever gets: sorted, tight, real characters."""
    if not isinstance(snapshot, dict):
        raise ValueError("A job snapshot must be a JSON object.")
    try:
        return json.dumps(
            snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("A job snapshot must be JSON-serializable.") from exc


def _require_int(value: Any, what: str) -> int:
    """A real int, not a bool and not a numeric string. ``true`` is not 1 here."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{what} must be an integer.")
    return value


def _require_name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _NAME_PATTERN.match(value):
        raise ValueError(
            f"{what} must match [a-z][a-z0-9_]{{0,63}}, and {value!r} does not."
        )
    return value


# ------------------------------------------------------------------------------ store


class JobStore:
    """The SQLite record of every job this application has run.

    One connection, guarded by one lock, in autocommit with explicit ``BEGIN
    IMMEDIATE`` transactions: a job's state, its progress and its log lines are all
    written by whoever holds the lane, and the transaction boundary is what makes
    "committed before the call returned" true rather than aspirational. Opening a
    store over an existing database recovers it first - every unfinished job becomes
    ``interrupted``, once - because this process cannot know what the last one was
    doing when it stopped.
    """

    def __init__(
        self, data_dir: Path | str, clock: Callable[[], float] = time.time
    ) -> None:
        self._clock = clock
        directory = Path(data_dir) / RUNTIME_DIRECTORY
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / DATABASE_NAME
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.isolation_level = None
        self._closed = False
        with self._write() as conn:
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
        self._recover()

    # ------------------------------------------------------------------ plumbing

    def close(self) -> None:
        """Releases the file. A lane still running is the caller's problem, and the
        lifespan stops it before reaching here."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            except sqlite3.Error:  # pragma: no cover - a close that cannot fail twice
                logger.exception("closing the job database failed")

    @contextlib.contextmanager
    def _write(self) -> Iterator[Any]:
        with self._lock:
            self._check_open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.rollback()
                raise
            self._conn.commit()

    @contextlib.contextmanager
    def _read(self) -> Iterator[Any]:
        with self._lock:
            self._check_open()
            yield self._conn

    def _check_open(self) -> None:
        if self._closed:
            raise sqlite3.ProgrammingError("the job store is closed")

    def _row(self, conn: Any, job_id: str) -> sqlite3.Row:
        row = conn.execute(f"{_SELECT_JOB} WHERE jobs.job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFound(job_id)
        return row

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        error = (
            None
            if row["error_code"] is None
            else JobErrorInfo(row["error_code"], row["error_message"])
        )
        return Job(
            job_id=row["job_id"],
            kind=row["kind"],
            state=row["state"],
            snapshot_digest=row["snapshot_digest"],
            snapshot_revision=row["snapshot_revision"],
            progress=JobProgress(row["phase"], row["fraction"]),
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            cancel_requested=bool(row["cancel_requested"]),
            error=error,
            artifacts=tuple(json.loads(row["artifacts"])),
            log_count=row["log_count"],
            log_truncated=bool(row["log_truncated"]),
        )

    def _active_id(self, conn: Any) -> str | None:
        row = conn.execute(
            "SELECT job_id FROM jobs WHERE active = 1 LIMIT 1"
        ).fetchone()
        return None if row is None else row["job_id"]

    # ------------------------------------------------------------------- recovery

    def _recover(self) -> None:
        """Marks everything this process did not finish ``interrupted``. Once.

        Nothing is re-run and nothing is replayed: a job that owned an FFmpeg process,
        an upload or a half-written clip is not safe to start again on a guess, and the
        plan is explicit that a YouTube submission is never repeated automatically. The
        state exists so a person can decide.
        """
        with self._write() as conn:
            if self._active_id(conn) is None:
                return
            conn.execute(
                "UPDATE jobs SET state = ?, error_code = ?, error_message = ?,"
                " finished_at = ?, active = NULL WHERE active = 1",
                (INTERRUPTED, INTERRUPTED_CODE, INTERRUPTED_MESSAGE, self._clock()),
            )

    # ----------------------------------------------------------------------- reads

    def get(self, job_id: str) -> Job:
        with self._read() as conn:
            return self._job(self._row(conn, job_id))

    def list(self, limit: int = DEFAULT_LIST_LIMIT) -> list[Job]:
        _require_int(limit, "A job list limit")
        if limit < 1:
            raise ValueError("A job list limit must be at least 1.")
        with self._read() as conn:
            rows = conn.execute(
                f"{_SELECT_JOB} ORDER BY jobs.created_at DESC, jobs.rowid DESC"
                " LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._job(row) for row in rows]

    def snapshot(self, job_id: str) -> dict[str, Any]:
        """The stored document, freshly parsed: a copy nobody else holds."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT snapshot_json FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise JobNotFound(job_id)
            return json.loads(row["snapshot_json"])

    def read_log(
        self, job_id: str, cursor: int = 0, limit: int = DEFAULT_LOG_LIMIT
    ) -> tuple[list[str], int, bool]:
        """A page of lines, the cursor to ask for the next one, and the truncation flag.

        ``truncated`` is the job's own answer to "were lines dropped", not "is there
        more to read": the caller already knows how to page, and a log that stopped
        being kept is a different problem.

        A cursor past the last line is an empty page, so a cursor larger than SQLite's
        signed 64-bit integers is only the same question asked further out: it is
        clamped for the query rather than refused by the driver, and the caller gets
        the cursor it asked for back. This is a public API, so it has to hold for a
        Python int of any size.
        """
        _require_int(cursor, "A log cursor")
        _require_int(limit, "A log limit")
        if cursor < 0:
            raise ValueError("A log cursor cannot be negative.")
        if not 1 <= limit <= MAX_LOG_LIMIT:
            raise ValueError(f"A log limit must be between 1 and {MAX_LOG_LIMIT}.")
        with self._read() as conn:
            row = self._row(conn, job_id)
            lines = conn.execute(
                "SELECT line FROM job_log_lines WHERE job_id = ? AND seq >= ?"
                " ORDER BY seq LIMIT ?",
                (job_id, min(cursor, MAX_BOUND_INTEGER), limit),
            ).fetchall()
            got = [entry["line"] for entry in lines]
            return got, cursor + len(got), bool(row["log_truncated"])

    def active_job_id(self) -> str | None:
        with self._read() as conn:
            return self._active_id(conn)

    def running_job_id(self) -> str | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT job_id FROM jobs WHERE state = ? LIMIT 1", (RUNNING,)
            ).fetchone()
            return None if row is None else row["job_id"]

    # ---------------------------------------------------------------------- writes

    def new_job(
        self,
        kind: str,
        snapshot: dict[str, Any],
        snapshot_revision: int | None,
        *,
        created_at: float,
    ) -> Job:
        """Stores the snapshot once, next to the digest that stands in for it."""
        name = _require_name(kind, "A job kind")
        document = _canonical(snapshot)
        body = document.encode("utf-8")
        if len(body) > MAX_SNAPSHOT_BYTES:
            raise ValueError(
                f"A job snapshot is limited to {MAX_SNAPSHOT_BYTES} canonical bytes."
            )
        revision = (
            None
            if snapshot_revision is None
            else _require_int(snapshot_revision, "A snapshot revision")
        )
        job_id = uuid.uuid4().hex
        with self._write() as conn:
            try:
                conn.execute(
                    "INSERT INTO jobs (job_id, kind, state, snapshot_json,"
                    " snapshot_digest, snapshot_revision, created_at, active)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        job_id,
                        name,
                        QUEUED,
                        document,
                        hashlib.sha256(body).hexdigest(),
                        revision,
                        created_at,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # The unique active index: the lane is busy, and nothing queues behind it.
                raise JobConflict(self._active_id(conn)) from exc
        return self.get(job_id)

    def set_state(
        self,
        job_id: str,
        state: str,
        at: float,
        error: JobErrorInfo | None = None,
    ) -> Job:
        """Moves a job, if the frozen table allows this move from where it is."""
        if state not in JOB_STATES:
            raise IllegalTransition(f"{state!r} is not a job state.")
        if (state == FAILED) != (error is not None):
            raise ValueError(
                "Only a failed job carries an error, and a failed job needs one."
            )
        if error is not None and not isinstance(error, JobErrorInfo):
            raise ValueError("A job error is a JobErrorInfo.")
        with self._write() as conn:
            row = self._row(conn, job_id)
            current = row["state"]
            if (
                (current, state) not in LEGAL_TRANSITIONS
                or state in _RECOVERY_DESTINATIONS
            ):
                raise IllegalTransition(f"A {current} job cannot become {state}.")
            conn.execute(
                "UPDATE jobs SET state = ?, started_at = COALESCE(started_at, ?),"
                " finished_at = ?, error_code = ?, error_message = ?, active = ?"
                " WHERE job_id = ?",
                (
                    state,
                    at if state == RUNNING else None,
                    at if state in TERMINAL_STATES else None,
                    None if error is None else error.code,
                    None if error is None else error.message,
                    None if state in TERMINAL_STATES else 1,
                    job_id,
                ),
            )
            return self._job(self._row(conn, job_id))

    def claim_next(self, at: float) -> Job | None:
        """Starts the oldest queued job, or says the lane has nothing to do.

        The claim is the transition: one statement moves ``queued`` to ``running`` and
        returns the row, so two callers cannot both hand the same job to an executor.
        """
        with self._write() as conn:
            row = conn.execute(
                "SELECT job_id FROM jobs WHERE state = ? ORDER BY created_at ASC,"
                " rowid ASC LIMIT 1",
                (QUEUED,),
            ).fetchone()
            if row is None:
                return None
            job_id = row["job_id"]
            conn.execute(
                "UPDATE jobs SET state = ?, started_at = ? WHERE job_id = ?",
                (RUNNING, at, job_id),
            )
            return self._job(self._row(conn, job_id))

    def cancel(self, job_id: str, at: float) -> Job:
        """Cancels what has not started, asks what has.

        A queued job is finished here and its executor is never called. A running job
        only gains the flag: the contract records cancellation after execution actually
        stops, so the state changes when the executor does, not when the request did.
        """
        with self._write() as conn:
            row = self._row(conn, job_id)
            if row["state"] in TERMINAL_STATES:
                raise JobFinished(job_id)
            if row["state"] == QUEUED:
                conn.execute(
                    "UPDATE jobs SET state = ?, finished_at = ?, cancel_requested = 1,"
                    " active = NULL WHERE job_id = ?",
                    (CANCELLED, at, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET cancel_requested = 1 WHERE job_id = ?", (job_id,)
                )
            return self._job(self._row(conn, job_id))

    def set_progress(self, job_id: str, phase: Any, fraction: Any) -> Job:
        if phase is not None:
            if not isinstance(phase, str):
                raise ValueError("A job phase must be text or None.")
            if len(phase) > MAX_PHASE_CHARACTERS:
                raise ValueError(
                    f"A job phase is limited to {MAX_PHASE_CHARACTERS} characters."
                )
        if fraction is not None:
            if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
                raise ValueError("A job fraction must be a number between 0 and 1.")
            if not 0.0 <= float(fraction) <= 1.0:
                raise ValueError("A job fraction must be between 0 and 1.")
            fraction = float(fraction)
        with self._write() as conn:
            self._check_open_row(conn, job_id)
            conn.execute(
                "UPDATE jobs SET phase = ?, fraction = ? WHERE job_id = ?",
                (phase, fraction, job_id),
            )
            return self._job(self._row(conn, job_id))

    def _check_open_row(self, conn: Any, job_id: str) -> sqlite3.Row:
        """A write against a finished job is refused like any other state change."""
        row = self._row(conn, job_id)
        if row["state"] in TERMINAL_STATES:
            raise IllegalTransition(
                f"A {row['state']} job cannot report more progress."
            )
        return row

    def append_log(self, job_id: str, line: Any) -> None:
        """Stores one line, cut to length, until the job's log is full.

        The cut is deliberate rather than an error: an executor logging a 40 KB FFmpeg
        complaint should still get its first 2000 characters and a log that says where
        it stopped, instead of losing the whole line to a validation failure.
        """
        if not isinstance(line, str):
            raise ValueError("A job log line must be text.")
        with self._write() as conn:
            self._check_open_row(conn, job_id)
            used = conn.execute(
                "SELECT COUNT(*) AS total FROM job_log_lines WHERE job_id = ?",
                (job_id,),
            ).fetchone()["total"]
            if used >= MAX_LOG_LINES:
                conn.execute(
                    "UPDATE jobs SET log_truncated = 1 WHERE job_id = ?", (job_id,)
                )
                return
            conn.execute(
                "INSERT INTO job_log_lines (job_id, seq, line) VALUES (?, ?, ?)",
                (job_id, used, line[:MAX_LOG_LINE_CHARACTERS]),
            )

    def add_artifact(self, job_id: str, ref: Any) -> Job:
        """Records an output reference. A reference is a handle, not a path."""
        if not isinstance(ref, str) or not ref:
            raise ValueError("An artifact reference must be non-empty text.")
        if len(ref) > MAX_ARTIFACT_CHARACTERS:
            raise ValueError(
                f"An artifact reference is limited to {MAX_ARTIFACT_CHARACTERS}"
                " characters."
            )
        with self._write() as conn:
            row = self._check_open_row(conn, job_id)
            stored = json.loads(row["artifacts"])
            if len(stored) >= MAX_ARTIFACTS:
                raise ValueError(f"A job keeps at most {MAX_ARTIFACTS} artifacts.")
            stored.append(ref)
            conn.execute(
                "UPDATE jobs SET artifacts = ? WHERE job_id = ?",
                (json.dumps(stored, separators=(",", ":"), ensure_ascii=False), job_id),
            )
            return self._job(self._row(conn, job_id))


# --------------------------------------------------------------------------- context


class JobContext:
    """The only way an executor can talk back about its own job.

    It gets the snapshot by copy, never the stored one, so an executor that sorts its
    input in place cannot corrupt what the record says was asked. Every other method
    writes through to the store and is committed before it returns.
    """

    __slots__ = ("_store", "_job_id", "_snapshot")

    def __init__(self, store: JobStore, job_id: str, snapshot: dict[str, Any]) -> None:
        self._store = store
        self._job_id = job_id
        self._snapshot = snapshot

    @property
    def job_id(self) -> str:
        return self._job_id

    @property
    def snapshot(self) -> dict[str, Any]:
        return self._snapshot

    def report_progress(self, phase: str | None, fraction: float | None) -> None:
        self._store.set_progress(self._job_id, phase, fraction)

    def log(self, line: str) -> None:
        self._store.append_log(self._job_id, line)

    def add_artifact(self, ref: str) -> None:
        self._store.add_artifact(self._job_id, ref)

    def cancel_requested(self) -> bool:
        return self._store.get(self._job_id).cancel_requested


# -------------------------------------------------------------------------- service


class JobService:
    """The lane: admission, the executors, and the one worker that runs them.

    ``run_next`` is the whole execution model, synchronous on the calling thread, so a
    test can drive a job start to finish without a thread or a timeout.
    ``start_worker`` puts that same call on a daemon thread that sleeps on a condition
    rather than a clock, and ``stop_worker`` asks the running job to stop and says
    truthfully whether the lane came back.
    """

    def __init__(
        self, store: JobStore, clock: Callable[[], float] = time.time
    ) -> None:
        self._store = store
        self._clock = clock
        self._executors: dict[str, Executor] = {}
        self._condition = threading.Condition()
        self._worker: threading.Thread | None = None
        self._stopping = False
        self._wakeup = False

    @property
    def store(self) -> JobStore:
        return self._store

    # -------------------------------------------------------------------- surface

    def register_executor(self, kind: str, executor: Executor) -> None:
        """Binds a kind to the callable that can run it. Once per kind, ever.

        Registration, not a table of job kinds in this module, is what keeps the lane
        free of features: the export packet says how to export, and nothing here knows.
        """
        name = _require_name(kind, "A job kind")
        if name in self._executors:
            raise ValueError(f"An executor for {name!r} is already registered.")
        self._executors[name] = executor

    def submit(
        self,
        kind: str,
        snapshot: dict[str, Any],
        snapshot_revision: int | None = None,
    ) -> Job:
        """Queues one job, or refuses because the single lane is already busy."""
        name = _require_name(kind, "A job kind")
        if name not in self._executors:
            raise UnknownJobKind(name)
        if snapshot_revision is not None:
            _require_int(snapshot_revision, "A snapshot revision")
        job = self._store.new_job(
            name, snapshot, snapshot_revision, created_at=self._clock()
        )
        self._wake()
        return job

    def get(self, job_id: str) -> Job:
        return self._store.get(job_id)

    def list(self, limit: int = DEFAULT_LIST_LIMIT) -> list[Job]:
        return self._store.list(limit)

    def snapshot(self, job_id: str) -> dict[str, Any]:
        return self._store.snapshot(job_id)

    def read_log(
        self, job_id: str, cursor: int = 0, limit: int = DEFAULT_LOG_LIMIT
    ) -> tuple[list[str], int, bool]:
        return self._store.read_log(job_id, cursor=cursor, limit=limit)

    def cancel(self, job_id: str) -> Job:
        return self._store.cancel(job_id, self._clock())

    # -------------------------------------------------------------------- execution

    def run_next(self) -> Job | None:
        """Runs the oldest queued job on this thread, start to finish.

        The two stop checks are what keeps a shutdown from starting a job. Asking the
        lane to stop has to mean no *new* job begins, but the claim is a write of its
        own: a stop requested while this thread was claiming would otherwise hand a
        fresh job to an executor that never learns it is already cancelled, while the
        application closes underneath it. Checking before the claim covers the normal
        case; checking again after it covers the window, by flagging the row this
        thread just claimed before the executor is called. A flagged job is exactly
        the contract's "cancel a running job" shape: one that stops itself is recorded
        cancelled, and one that ignores the request finishes as whatever it did.
        """
        if self._stopping:
            return None
        job = self._store.claim_next(self._clock())
        if job is None:
            return None
        if self._stopping:
            self._request_cancel(job.job_id)
        context = JobContext(self._store, job.job_id, self._store.snapshot(job.job_id))
        try:
            self._executors[job.kind](context)
        except JobCancelled:
            self._stop_outcome(job.job_id)
        except JobFailure as failure:
            self._store.set_state(
                job.job_id, FAILED, self._clock(), JobErrorInfo(failure.code, failure.message)
            )
        except Exception:
            # The one place an unexpected traceback is allowed to exist: here, in the
            # log, where no response or record can pick it up.
            logger.exception("job %s of kind %s failed", job.job_id, job.kind)
            self._fail_generically(job.job_id)
        else:
            self._store.set_state(job.job_id, SUCCEEDED, self._clock())
        return self._store.get(job.job_id)

    def _stop_outcome(self, job_id: str) -> None:
        """Records what a ``JobCancelled`` means: the request, or a broken executor."""
        if self._store.get(job_id).cancel_requested:
            self._store.set_state(job_id, CANCELLED, self._clock())
            return
        logger.warning(
            "job %s raised JobCancelled without a cancellation request", job_id
        )
        self._fail_generically(job_id)

    def _fail_generically(self, job_id: str) -> None:
        self._store.set_state(
            job_id, FAILED, self._clock(), JobErrorInfo(GENERIC_CODE, GENERIC_MESSAGE)
        )

    # ------------------------------------------------------------------------ lane

    def start_worker(self) -> None:
        """Puts :meth:`run_next` on one daemon thread, idempotently."""
        with self._condition:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stopping = False
            self._wakeup = True
            thread = threading.Thread(
                target=self._lane, name="tvh-job-lane", daemon=True
            )
            self._worker = thread
        thread.start()

    def stop_worker(self, timeout: float) -> bool:
        """Stops the lane, returning whether it actually stopped.

        The running job is asked to cancel, never interrupted: an FFmpeg child or a
        half-finished upload belongs to an executor that has to be allowed to stop
        itself. If it does not, this returns False and the caller decides what a busy
        application means - the close dialog in packet 05, for instance.
        """
        with self._condition:
            self._stopping = True
            self._wakeup = True
            self._condition.notify_all()
            thread = self._worker
        if thread is None:
            return True
        if thread.is_alive():
            running = self._store.running_job_id()
            if running is not None:
                self._request_cancel(running)
        thread.join(timeout)
        stopped = not thread.is_alive()
        if stopped:
            self._worker = None
        return stopped

    def _request_cancel(self, job_id: str) -> None:
        """Asks one job to stop, accepting that it may have just finished itself.

        Both callers of this race the executor: ``stop_worker`` looks the running job
        up and can be a moment late, and ``run_next`` flags a job it claimed during a
        shutdown. Neither is a failure - a job that ended first simply says so.
        """
        with contextlib.suppress(JobFinished, JobNotFound):
            self._store.cancel(job_id, self._clock())

    def _wake(self) -> None:
        with self._condition:
            self._wakeup = True
            self._condition.notify_all()

    def _lane(self) -> None:
        while True:
            with self._condition:
                while not self._stopping and not self._wakeup:
                    self._condition.wait()
                if self._stopping:
                    return
                self._wakeup = False
            try:
                self.run_next()
            except Exception:
                # A lane that died silently would look like an idle application, so the
                # failure is logged and the loop keeps its thread.
                logger.exception("the job lane failed")


__all__ = [
    "CANCELLED",
    "FAILED",
    "INTERRUPTED",
    "QUEUED",
    "RUNNING",
    "SUCCEEDED",
    "IllegalTransition",
    "Job",
    "JobCancelled",
    "JobConflict",
    "JobError",
    "JobErrorInfo",
    "JobFailure",
    "JobFinished",
    "JobNotFound",
    "JobProgress",
    "JobService",
    "JobStore",
    "UnknownJobKind",
]
