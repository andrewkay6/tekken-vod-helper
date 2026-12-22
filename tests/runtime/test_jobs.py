"""Packet 10 — the persisted job state machine.

Everything here drives the Python API in :mod:`tekken_vod_helper.runtime.jobs`
directly: a ``JobStore`` over a real SQLite file in ``tmp_path`` and a
``JobService`` with executors this file controls. No HTTP, no FFmpeg, no media and no
free-running time. The synchronization primitives are ``threading.Event`` waits with
generous timeouts, so no test sleeps and none passes because a race happened to land
its way; where a thread has to finish its work, the test joins it (or asks
``stop_worker`` to) instead of guessing how long that takes.

The contract these checks hold to:

* States ``queued/running/succeeded/failed/cancelled/interrupted``. The only legal
  moves are ``queued -> running|cancelled|interrupted`` and ``running ->
  succeeded|failed|cancelled|interrupted``; nothing may ever leave a terminal state,
  and ``interrupted`` is reachable only from restart recovery, never from a caller.
* One SQLite file at ``<data_dir>/runtime/jobs.sqlite3``, stdlib only, with every
  state change, progress update and log line committed before the call returns.
* A store opened on an existing database marks every unfinished job ``interrupted``
  once, sets ``finished_at``, and never runs anything again.
* One heavy lane: while a job is queued or running, ``submit`` refuses with
  ``JobConflict`` naming the active job instead of queueing behind it.
* Snapshots are canonicalized and hashed once, never handed out by reference, and the
  record carries the digest rather than the body.
* Completion and cancellation are recorded only after the executor actually returned
  or raised, so a late cancel still leaves a succeeded job succeeded, and
  ``JobCancelled`` with nothing requested is a failure.
* Failure text is the frozen generic pair unless the executor raised ``JobFailure``;
  an exception's own text never reaches a record, a log line or a response, only the
  server log.
"""

import contextlib
import dataclasses
import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tekken_vod_helper.runtime import jobs as jobs_module
from tekken_vod_helper.runtime.jobs import (
    IllegalTransition,
    Job,
    JobCancelled,
    JobConflict,
    JobErrorInfo,
    JobFailure,
    JobFinished,
    JobNotFound,
    JobProgress,
    JobService,
    JobStore,
    UnknownJobKind,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The GUI dependencies a headless runtime import must never need (the same list as
#: tests/test_headless_imports.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: ``runtime`` has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")

STATES = ("queued", "running", "succeeded", "failed", "cancelled", "interrupted")
TERMINAL = ("succeeded", "failed", "cancelled", "interrupted")
UNFINISHED = ("queued", "running")

#: The frozen transition table, transcribed from the packet contract.
LEGAL = {
    "queued": {"running", "cancelled", "interrupted"},
    "running": {"succeeded", "failed", "cancelled", "interrupted"},
    "succeeded": set(),
    "failed": set(),
    "cancelled": set(),
    "interrupted": set(),
}

#: The one destination no caller may choose. Recovery owns those two edges of the
#: frozen table, which is what the restart checks below pin from the other side.
RECOVERY_ONLY = "interrupted"

INTERRUPTED_ERROR = JobErrorInfo(
    "interrupted", "The application stopped before this job finished."
)

GENERIC_FAILURE = JobErrorInfo("job_failed", "The job failed.")

#: The job fields the contract freezes, in order.
JOB_FIELDS = [
    "job_id",
    "kind",
    "state",
    "snapshot_digest",
    "snapshot_revision",
    "progress",
    "created_at",
    "started_at",
    "finished_at",
    "cancel_requested",
    "error",
    "artifacts",
    "log_count",
    "log_truncated",
]

JOB_ID_PATTERN = re.compile(r"\A[0-9a-f]{32}\Z")
KIND = "probe"
MARK = "Matt-vs-Spit-Grand-Final-Do-Not-Leak"

#: The frozen 256 KiB, counted in canonical bytes.
SNAPSHOT_LIMIT = 256 * 1024


def canonical(snapshot: dict) -> bytes:
    """The canonical form the contract spells out, computed here independently."""
    return json.dumps(
        snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


class FakeClock:
    """A clock the tests advance, so every timestamp is a known number."""

    def __init__(self, start: float = 1000.0, step: float = 1.0) -> None:
        self.value = float(start)
        self.step = float(step)
        self.calls = 0

    def __call__(self) -> float:
        value = self.value + self.calls * self.step
        self.calls += 1
        return value


def make_service(tmp_path: Path, *, start: float = 1000.0, kind: str = KIND):
    """A store plus a service with one do-nothing executor registered."""
    clock = FakeClock(start)
    store = JobStore(tmp_path, clock=clock)
    service = JobService(store, clock=clock)
    calls: list[str] = []
    service.register_executor(kind, lambda context: calls.append(context.job_id))
    return store, service, calls


def open_store(tmp_path: Path, *, start: float = 9000.0) -> JobStore:
    """A second ``JobStore`` over the same database: this is the restart."""
    return JobStore(tmp_path, clock=FakeClock(start))


def run_in_thread(fn):
    """Calls ``fn`` on a helper thread; returns (thread, done, outcome)."""
    done = threading.Event()
    outcome: dict = {}

    def target():
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised by joiner()
            outcome["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, done, outcome


def joiner(entry, timeout: float = 30.0):
    """Waits for a helper thread to finish and returns its value (or re-raises)."""
    _thread, done, outcome = entry
    assert done.wait(timeout), "the helper thread never finished"
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def raw_row(store: JobStore, job_id: str) -> tuple:
    """The stored row, read over a connection the store knows nothing about."""
    with contextlib.closing(sqlite3.connect(str(store.path))) as other:
        cursor = other.execute(
            "SELECT state, started_at, finished_at, cancel_requested, error_code,"
            " error_message, phase, fraction FROM jobs WHERE job_id = ?",
            (job_id,),
        )
        return cursor.fetchone()


def raw_log_lines(store: JobStore, job_id: str) -> list[str]:
    with contextlib.closing(sqlite3.connect(str(store.path))) as other:
        cursor = other.execute(
            "SELECT line FROM job_log_lines WHERE job_id = ? ORDER BY seq", (job_id,)
        )
        return [row[0] for row in cursor]


def drive_to(store: JobStore, job_id: str, state: str, at: float = 1234.0) -> None:
    """Moves a job to ``state`` from wherever it is, using only legal transitions."""
    current = store.get(job_id).state
    if current == state:
        return
    if state == "queued":
        raise AssertionError("a job never goes back to queued")
    if current == "queued":
        if state == "cancelled":
            store.set_state(job_id, "cancelled", at)
            return
        store.set_state(job_id, "running", at)
    if state == "running":
        return
    if state == "succeeded":
        store.set_state(job_id, "succeeded", at)
    elif state == "failed":
        store.set_state(job_id, "failed", at, JobErrorInfo("boom_code", "boom"))
    elif state == "cancelled":
        store.set_state(job_id, "cancelled", at)
    else:
        raise AssertionError(f"cannot reach {state} through the public API")


def clear_lane(store: JobStore, service: JobService, job_id: str) -> None:
    """Ends a job the admission rules would otherwise keep counting as active.

    A running job is ended through the store rather than ``cancel``, because cancelling
    a running job only requests it and the lane would still be busy.
    """
    state = store.get(job_id).state
    if state in TERMINAL:
        return
    if state == "queued":
        service.cancel(job_id)
    else:
        store.set_state(job_id, "cancelled", 2500.0)


# ---------------------------------------------------------------------------- shapes


def test_the_record_is_the_frozen_immutable_value(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})

    assert isinstance(job, Job) and dataclasses.is_dataclass(job)
    assert [field.name for field in dataclasses.fields(job)] == JOB_FIELDS
    assert JOB_ID_PATTERN.match(job.job_id), job.job_id
    assert job.kind == KIND
    assert job.state == "queued"
    assert job.snapshot_digest == hashlib.sha256(canonical({"a": 1})).hexdigest()
    assert job.snapshot_revision is None
    assert job.progress == JobProgress(None, None)
    assert job.created_at == 1000.0, "the injected clock stamps creation"
    assert job.started_at is None
    assert job.finished_at is None
    assert job.cancel_requested is False
    assert job.error is None
    assert job.artifacts == ()
    assert job.log_count == 0
    assert job.log_truncated is False

    with pytest.raises(dataclasses.FrozenInstanceError):
        job.state = "succeeded"
    with pytest.raises(dataclasses.FrozenInstanceError):
        job.progress.phase = "liar"
    with pytest.raises((AttributeError, TypeError)):
        job.artifacts.append("extra")

    assert [field.name for field in dataclasses.fields(job.progress)] == [
        "phase",
        "fraction",
    ]
    assert service.get(job.job_id) == job, "reads are values, not live handles"


def test_the_database_lives_at_the_frozen_path_and_creates_the_runtime_dir(tmp_path):
    store = JobStore(tmp_path, clock=FakeClock())
    assert store.path == tmp_path / "runtime" / "jobs.sqlite3"
    assert (tmp_path / "runtime").is_dir()
    assert store.path.is_file()
    assert sorted(entry.name for entry in (tmp_path / "runtime").iterdir()) == [
        "jobs.sqlite3"
    ], "one file, no sidecars"
    store.close()


def test_an_unknown_or_malformed_job_id_is_job_not_found(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    for candidate in ("", "1", "not-a-uuid", "A" * 32, "0" * 31, "0" * 33):
        with pytest.raises(JobNotFound):
            service.get(candidate)
        with pytest.raises(JobNotFound):
            service.snapshot(candidate)
        with pytest.raises(JobNotFound):
            service.read_log(candidate)
        with pytest.raises(JobNotFound):
            service.cancel(candidate)


def test_list_is_newest_first_and_honours_the_limit(tmp_path):
    store, service, _calls = make_service(tmp_path)
    ids = []
    for index in range(4):
        job = service.submit(KIND, {"n": index})
        ids.append(job.job_id)
        store.set_state(job.job_id, "running", 2000.0 + index)
        store.set_state(job.job_id, "succeeded", 2100.0 + index)

    assert [entry.job_id for entry in service.list()] == list(reversed(ids))
    assert [entry.job_id for entry in service.list(limit=2)] == list(reversed(ids))[:2]
    for bad in (0, -1, "50", None, True):
        with pytest.raises(ValueError):
            service.list(limit=bad)


# ------------------------------------------------------------------------ transitions


@pytest.mark.parametrize("state", STATES)
def test_from_every_state_only_the_frozen_destinations_are_legal(tmp_path, state):
    store, service, _calls = make_service(tmp_path)
    if state == RECOVERY_ONLY:
        # Recovery owns that edge, so recovery is how this row reaches its state.
        job_id = service.submit(KIND, {"s": state}).job_id
        store.close()
        store = open_store(tmp_path)
        assert store.get(job_id).state == RECOVERY_ONLY
        for destination in STATES:
            with pytest.raises(IllegalTransition):
                store.set_state(
                    job_id,
                    destination,
                    3000.0,
                    JobErrorInfo("code_x", "a message")
                    if destination == "failed"
                    else None,
                )
        return

    for destination in STATES:
        job_id = service.submit(KIND, {"d": destination}).job_id
        drive_to(store, job_id, state)
        error = JobErrorInfo("code_x", "a message") if destination == "failed" else None
        allowed = destination in LEGAL[state] and destination != RECOVERY_ONLY
        if allowed:
            moved = store.set_state(job_id, destination, 3000.0, error)
            assert moved.state == destination
            assert store.get(job_id).state == destination
            if destination == "failed":
                assert moved.error == error
                assert moved.finished_at == 3000.0
        else:
            with pytest.raises(IllegalTransition):
                store.set_state(job_id, destination, 3000.0, error)
            assert store.get(job_id).state == state, "a refused move changed nothing"
        clear_lane(store, service, job_id)


@pytest.mark.parametrize(
    "state", ["queued", "running", "succeeded", "failed", "cancelled"]
)
def test_interrupted_is_unreachable_from_any_state(tmp_path, state):
    store, service, _calls = make_service(tmp_path)
    job_id = service.submit(KIND, {"a": 1}).job_id
    drive_to(store, job_id, state)
    with pytest.raises(IllegalTransition):
        store.set_state(job_id, RECOVERY_ONLY, 1700.0)
    assert store.get(job_id).state == state


def test_no_public_name_offers_a_way_into_interrupted(tmp_path):
    make_service(tmp_path)
    # The only writer of that state is the recovery pass inside JobStore.__init__, so
    # neither surface may name it.
    names = {name for name in dir(JobStore)} | {name for name in dir(JobService)}
    assert not [name for name in names if "interrupt" in name.lower()], sorted(names)


def test_terminal_states_never_change(tmp_path):
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    store.set_state(job.job_id, "running", 1500.0)
    store.set_state(job.job_id, "succeeded", 1600.0)
    before = service.get(job.job_id)

    for destination in STATES:
        with pytest.raises(IllegalTransition):
            store.set_state(
                job.job_id,
                destination,
                1700.0,
                JobErrorInfo("code_x", "a message")
                if destination == "failed"
                else None,
            )
        with pytest.raises(IllegalTransition):
            store.set_progress(job.job_id, "late", 0.5)
        assert service.get(job.job_id) == before

    with pytest.raises(JobFinished):
        service.cancel(job.job_id)


def test_queued_cannot_skip_straight_to_a_result(tmp_path):
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    for destination in ("succeeded", "failed"):
        error = JobErrorInfo("c", "m") if destination == "failed" else None
        with pytest.raises(IllegalTransition):
            store.set_state(job.job_id, destination, 1500.0, error)
    with pytest.raises(ValueError):
        store.set_state(job.job_id, "running", 1500.0, JobErrorInfo("c", "m"))
    with pytest.raises(ValueError):
        store.set_state(job.job_id, "failed", 1500.0, None)
    assert store.get(job.job_id).state == "queued"


@pytest.mark.parametrize("bad_state", ["RUNNING", "waiting", "", None, "interrupted "])
def test_a_state_this_contract_does_not_name_is_refused(tmp_path, bad_state):
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    with pytest.raises((IllegalTransition, ValueError)):
        store.set_state(job.job_id, bad_state, 1500.0)
    assert store.get(job.job_id).state == "queued"
    clear_lane(store, service, job.job_id)


# --------------------------------------------------------------------------- admission


def test_admission_refuses_a_second_job_while_one_is_queued(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    first = service.submit(KIND, {"a": 1})
    with pytest.raises(JobConflict) as excinfo:
        service.submit(KIND, {"b": 2})
    assert excinfo.value.active_job_id == first.job_id
    assert service.list() == [first], "nothing was queued behind it"

    service.cancel(first.job_id)
    second = service.submit(KIND, {"b": 2})
    assert second.state == "queued"
    assert [job.job_id for job in service.list()] == [second.job_id, first.job_id]


def test_admission_refuses_while_a_job_is_running(tmp_path):
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    store.set_state(job.job_id, "running", 1500.0)
    with pytest.raises(JobConflict) as excinfo:
        service.submit(KIND, {"b": 2})
    assert excinfo.value.active_job_id == job.job_id


@pytest.mark.parametrize("state", TERMINAL)
def test_admission_allows_again_once_the_lane_is_clear(tmp_path, state):
    store, service, _calls = make_service(tmp_path)
    first = service.submit(KIND, {"a": 1})
    if state == RECOVERY_ONLY:
        store.close()
        store = open_store(tmp_path)
        service = JobService(store, clock=FakeClock(9500.0))
        service.register_executor(KIND, lambda context: None)
    else:
        drive_to(store, first.job_id, state)
    assert service.get(first.job_id).state == state
    assert service.submit(KIND, {"b": 2}).state == "queued"


def test_admission_races_resolve_to_exactly_one_winner(tmp_path):
    """Two threads submit at once: the database, not a lucky read, decides."""
    _store, service, _calls = make_service(tmp_path)
    gate = threading.Event()

    def submit():
        assert gate.wait(10)
        try:
            return service.submit(KIND, {"a": 1})
        except JobConflict as exc:
            return exc

    entries = [run_in_thread(submit) for _ in range(2)]
    gate.set()
    results = [joiner(entry) for entry in entries]
    assert sum(isinstance(value, Job) for value in results) == 1, results
    assert sum(isinstance(value, JobConflict) for value in results) == 1, results
    assert len([job for job in service.list() if job.state in UNFINISHED]) == 1


# --------------------------------------------------------------------------- snapshot


def test_the_digest_is_the_canonical_sha256_and_unicode_survives(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    snapshot = {"z": 1, "a": [1, 2, {"b": "\u00e9\u7981"}], "title": MARK}
    job = service.submit(KIND, snapshot, snapshot_revision=7)
    assert job.snapshot_digest == hashlib.sha256(canonical(snapshot)).hexdigest()
    assert job.snapshot_revision == 7
    stored = service.snapshot(job.job_id)
    assert stored == snapshot
    assert MARK not in repr(job), "the record carries a digest, never the body"
    # The characters survive as themselves: the canonical form is not escaped, and the
    # key order is the sorted one, not whichever order the caller happened to use.
    assert "\\u" not in json.dumps(stored, ensure_ascii=False)
    assert canonical(stored) == canonical(snapshot)
    assert list(json.loads(canonical(stored))) == ["a", "title", "z"]


def test_the_snapshot_is_never_handed_out_by_reference(tmp_path):
    store, service, _calls = make_service(tmp_path)
    snapshot = {"list": [1, 2], "nested": {"deep": ["x"]}, "title": MARK}
    job = service.submit(KIND, snapshot)
    snapshot["list"].append(3)
    snapshot["nested"]["deep"] = "replaced"
    snapshot["added"] = True

    assert service.snapshot(job.job_id) == {
        "list": [1, 2],
        "nested": {"deep": ["x"]},
        "title": MARK,
    }
    assert service.get(job.job_id).snapshot_digest == job.snapshot_digest

    first = service.snapshot(job.job_id)
    second = service.snapshot(job.job_id)
    assert first is not second and first["nested"] is not second["nested"]
    first["nested"]["deep"] = ["liar"]
    assert service.snapshot(job.job_id)["nested"]["deep"] == ["x"]

    with contextlib.closing(sqlite3.connect(str(store.path))) as other:
        stored = other.execute(
            "SELECT snapshot_json FROM jobs WHERE job_id = ?", (job.job_id,)
        ).fetchone()[0]
    body = stored.encode("utf-8") if isinstance(stored, str) else stored
    assert body == canonical({"list": [1, 2], "nested": {"deep": ["x"]}, "title": MARK})


def test_the_copy_handed_to_an_executor_is_disposable(tmp_path):
    store, service, _calls = make_service(tmp_path)
    seen: dict = {}

    def executor(context):
        context.snapshot["nested"]["deep"].append("liar")
        context.snapshot["top"] = 1
        seen["snapshot"] = dict(context.snapshot)

    service.register_executor("mutator", executor)
    job = service.submit("mutator", {"nested": {"deep": ["x"]}})
    record = service.run_next()
    assert record.state == "succeeded"
    assert seen["snapshot"]["nested"]["deep"] == ["x", "liar"]
    assert service.snapshot(job.job_id) == {"nested": {"deep": ["x"]}}
    assert service.get(job.job_id).snapshot_digest == job.snapshot_digest
    assert raw_row(store, job.job_id)[0] == "succeeded"


@pytest.mark.parametrize(
    "snapshot",
    ([{"a": 1}], ["not", "a", "dict"], "text", 1, None, True, {"fn": lambda: None}),
)
def test_a_snapshot_must_be_a_json_serializable_dict(tmp_path, snapshot):
    _store, service, _calls = make_service(tmp_path)
    with pytest.raises(ValueError):
        service.submit(KIND, snapshot)
    assert service.list() == []


def test_a_snapshot_may_be_exactly_256_kib_and_no_more(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    padding = '{"k":""}'
    fitting = {"k": "x" * (SNAPSHOT_LIMIT - len(padding))}
    assert len(canonical(fitting)) == SNAPSHOT_LIMIT
    job = service.submit(KIND, fitting)
    assert job.snapshot_digest == hashlib.sha256(canonical(fitting)).hexdigest()

    service.cancel(job.job_id)
    too_big = {"k": "x" * (SNAPSHOT_LIMIT - len(padding) + 1)}
    assert len(canonical(too_big)) == SNAPSHOT_LIMIT + 1
    with pytest.raises(ValueError):
        service.submit(KIND, too_big)
    assert [entry.job_id for entry in service.list()] == [job.job_id]


def test_kind_must_match_the_frozen_pattern(tmp_path):
    store, service, _calls = make_service(tmp_path)
    assert service.register_executor("a", lambda context: None) is None
    assert service.register_executor("z" * 64, lambda context: None) is None
    for bad in ("", "A", "1a", "a-b", "a b", "\u00e9", "a" * 65, "a.b", "a\n"):
        with pytest.raises(ValueError):
            service.register_executor(bad, lambda context: None)
        with pytest.raises(ValueError):
            service.submit(bad, {})
    with pytest.raises(ValueError):
        store.new_job("Bad Kind", {}, None, created_at=1000.0)


def test_registering_a_kind_twice_is_a_value_error(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    with pytest.raises(ValueError):
        service.register_executor(KIND, lambda context: None)
    assert service.register_executor("other", lambda context: None) is None
    with pytest.raises(UnknownJobKind):
        service.submit("never_registered", {})
    assert service.list() == []


@pytest.mark.parametrize("revision", (True, "1", 1.5, [], {}))
def test_snapshot_revision_is_an_int_or_none(tmp_path, revision):
    _store, service, _calls = make_service(tmp_path)
    with pytest.raises(ValueError):
        service.submit(KIND, {"a": 1}, snapshot_revision=revision)


def test_an_int_revision_round_trips(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1}, snapshot_revision=0)
    assert service.get(job.job_id).snapshot_revision == 0
    clear_lane(_store, service, job.job_id)
    assert service.submit(KIND, {"a": 1}, snapshot_revision=-4).snapshot_revision == -4


# ------------------------------------------------------------------------------- log


def test_log_lines_are_ordered_and_paged_by_cursor(tmp_path):
    store, service, _calls = make_service(tmp_path)

    def executor(context):
        for index in range(5):
            context.log(f"line {index}")

    service.register_executor("logger", executor)
    job = service.submit("logger", {})
    service.run_next()

    lines, cursor, truncated = service.read_log(job.job_id)
    assert lines == [f"line {index}" for index in range(5)]
    assert cursor == 5
    assert truncated is False
    assert service.read_log(job.job_id, cursor=2, limit=2) == (
        ["line 2", "line 3"],
        4,
        False,
    )
    assert service.read_log(job.job_id, cursor=5) == ([], 5, False)
    assert service.read_log(job.job_id, cursor=99) == ([], 99, False)
    assert service.get(job.job_id).log_count == 5
    assert raw_log_lines(store, job.job_id) == [f"line {index}" for index in range(5)]


@pytest.mark.parametrize(
    "cursor,limit",
    [
        (-1, 200),
        ("x", 200),
        (1.5, 200),
        (None, 200),
        (True, 200),
        (0, 0),
        (0, 1001),
        (0, "x"),
        (0, None),
        (0, -3),
        (0, 2.5),
    ],
)
def test_a_cursor_or_limit_outside_the_contract_is_a_value_error(
    tmp_path, cursor, limit
):
    _store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {})
    with pytest.raises(ValueError):
        service.read_log(job.job_id, cursor=cursor, limit=limit)
    assert service.read_log(job.job_id, cursor=0, limit=1) == ([], 0, False)
    assert service.read_log(job.job_id, cursor=0, limit=1000)[1] == 0


def test_an_overlong_line_is_cut_at_2000_characters(tmp_path):
    store, service, _calls = make_service(tmp_path)

    def executor(context):
        context.log("x" * 2000)
        context.log("y" * 2001)
        context.log("")

    service.register_executor("chatty", executor)
    job = service.submit("chatty", {})
    service.run_next()
    lines, _cursor, truncated = service.read_log(job.job_id)
    assert lines == ["x" * 2000, "y" * 2000, ""]
    assert truncated is False
    assert service.get(job.job_id).log_count == 3
    assert raw_log_lines(store, job.job_id)[1] == "y" * 2000


def test_a_cursor_past_sqlites_own_integers_reads_an_empty_page(tmp_path):
    """The public API takes a Python int, so a huge one is a far page, not an error."""
    _store, service, _calls = make_service(tmp_path)

    def executor(context):
        for index in range(3):
            context.log(f"line {index}")

    service.register_executor("talker", executor)
    job_id = service.submit("talker", {}).job_id
    service.run_next()
    assert service.read_log(job_id, cursor=2) == (["line 2"], 3, False)
    assert service.read_log(job_id, cursor=3) == ([], 3, False)

    for huge in (2**63 - 1, 2**63, 2**64, 10**25, 2**256):
        lines, cursor, truncated = service.read_log(job_id, cursor=huge)
        assert (lines, cursor, truncated) == ([], huge, False), huge
    assert service.read_log(job_id, cursor=10**25, limit=1000)[:2] == ([], 10**25)


def test_only_the_first_10000_lines_are_kept(tmp_path):
    store, service, _calls = make_service(tmp_path)
    total = 10002

    def executor(context):
        for index in range(total):
            context.log(f"line {index}")

    service.register_executor("flood", executor)
    job = service.submit("flood", {})
    record = service.run_next()

    assert record.log_count == 10000
    assert record.log_truncated is True
    lines, cursor, truncated = service.read_log(job.job_id, cursor=9998)
    assert lines == ["line 9998", "line 9999"]
    assert cursor == 10000
    assert truncated is True
    assert service.read_log(job.job_id, cursor=0, limit=1000)[2] is True
    stored = raw_log_lines(store, job.job_id)
    assert len(stored) == 10000 and stored[-1] == "line 9999"


def test_a_log_line_must_be_text(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    outcomes: list[str] = []

    def executor(context):
        for bad in (42, None, b"bytes", ["a"]):
            try:
                context.log(bad)
            except ValueError:
                outcomes.append("refused")

    service.register_executor("wrong_type", executor)
    service.submit("wrong_type", {})
    record = service.run_next()
    assert record.state == "succeeded"
    assert outcomes == ["refused"] * 4
    assert record.log_count == 0


def test_log_writes_happen_through_the_context_only(tmp_path):
    """The service offers no log-append of its own, so nothing bypasses the caps."""
    _store, service, _calls = make_service(tmp_path)
    assert not [
        name
        for name in dir(service)
        if "log" in name and not name.startswith("read_log")
    ], sorted(dir(service))


# --------------------------------------------------------------------------- progress


@pytest.mark.parametrize(
    "phase,fraction",
    [
        ("a", 0.0),
        ("a", 1.0),
        (None, 0.5),
        ("a" * 64, None),
        (None, None),
        ("", 0.0),
        ("a", 1),
        ("a", 0),
    ],
)
def test_progress_accepts_values_inside_its_bounds(tmp_path, phase, fraction):
    store, service, _calls = make_service(tmp_path)

    def executor(context):
        context.report_progress(phase, fraction)

    service.register_executor("progress", executor)
    job = service.submit("progress", {})
    record = service.run_next()
    assert record.state == "succeeded"
    assert record.progress.phase == phase
    expected = None if fraction is None else float(fraction)
    assert record.progress.fraction == expected
    assert raw_row(store, job.job_id)[6:8] == (phase, expected)


@pytest.mark.parametrize(
    "phase,fraction",
    [
        ("a" * 65, None),
        (1, None),
        (["a"], None),
        ("a", 1.5),
        ("a", -0.5),
        ("a", float("nan")),
        ("a", float("inf")),
        ("a", "0.5"),
        ("a", True),
        ("a", [0.5]),
    ],
)
def test_progress_refuses_values_outside_its_bounds(tmp_path, phase, fraction):
    _store, service, _calls = make_service(tmp_path)
    outcomes: list[str] = []

    def executor(context):
        try:
            context.report_progress(phase, fraction)
        except ValueError:
            outcomes.append("refused")
        else:
            outcomes.append("accepted")

    service.register_executor("bad_progress", executor)
    service.submit("bad_progress", {})
    record = service.run_next()
    assert outcomes == ["refused"], (outcomes, record.state)


def test_progress_updates_are_the_latest_pair(tmp_path):
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {})
    store.set_state(job.job_id, "running", 1500.0)
    store.set_progress(job.job_id, "probing", 0.1)
    assert store.get(job.job_id).progress == JobProgress("probing", 0.1)
    store.set_progress(job.job_id, None, None)
    assert store.get(job.job_id).progress == JobProgress(None, None)
    with pytest.raises(ValueError):
        store.set_progress(job.job_id, "x" * 65, None)
    assert store.get(job.job_id).progress == JobProgress(None, None)
    clear_lane(store, service, job.job_id)


# ------------------------------------------------------------------------ artifacts


def test_artifact_references_are_stored_in_order(tmp_path):
    _store, service, _calls = make_service(tmp_path)

    def executor(context):
        context.add_artifact("grant:abc")
        context.add_artifact("z" * 256)

    service.register_executor("artifacts", executor)
    job = service.submit("artifacts", {})
    record = service.run_next()
    assert record.artifacts == ("grant:abc", "z" * 256)
    assert record.state == "succeeded"
    assert service.get(job.job_id).artifacts == record.artifacts


def test_an_artifact_reference_must_be_short_text(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    outcomes: list[str] = []

    def executor(context):
        for bad in ("", "z" * 257, 1, None, "\u00e9" * 257):
            try:
                context.add_artifact(bad)
            except ValueError:
                outcomes.append("refused")
        context.add_artifact("fine")

    service.register_executor("bad_artifacts", executor)
    service.submit("bad_artifacts", {})
    record = service.run_next()
    assert record.artifacts == ("fine",)
    assert outcomes == ["refused"] * 5


def test_at_most_100_artifact_references_are_kept(tmp_path):
    _store, service, _calls = make_service(tmp_path)
    outcomes: list[str] = []

    def executor(context):
        for index in range(100):
            context.add_artifact(f"ref-{index}")
        try:
            context.add_artifact("one-too-many")
        except ValueError:
            outcomes.append("refused")

    service.register_executor("many_artifacts", executor)
    service.submit("many_artifacts", {})
    record = service.run_next()
    assert record.artifacts == tuple(f"ref-{index}" for index in range(100))
    assert record.state == "succeeded"
    assert outcomes == ["refused"]


# ------------------------------------------------------------------ failure reporting


def test_job_failure_reports_exactly_its_own_code_and_message(tmp_path):
    _store, service, _calls = make_service(tmp_path)

    def executor(context):
        raise JobFailure("source_missing", "The recording is gone.")

    service.register_executor("fails", executor)
    service.submit("fails", {})
    record = service.run_next()
    assert record.state == "failed"
    assert record.error == JobErrorInfo("source_missing", "The recording is gone.")
    assert record.finished_at > record.started_at


def test_a_generic_failure_never_carries_the_exception_text(tmp_path, caplog):
    _store, service, _calls = make_service(tmp_path)
    text = f"RuntimeError: /home/owner/{MARK} token=do-not-log"

    def executor(context):
        context.log("a line the executor chose to write")
        raise RuntimeError(text)

    service.register_executor("boom", executor)
    job = service.submit("boom", {"secret": MARK})
    with caplog.at_level(logging.DEBUG, logger="tekken_vod_helper.runtime.jobs"):
        record = service.run_next()

    assert record.state == "failed"
    assert record.error == GENERIC_FAILURE
    assert record.log_count == 1
    lines, _cursor, _truncated = service.read_log(job.job_id)
    assert lines == ["a line the executor chose to write"]
    dumped = repr(dataclasses.asdict(record))
    assert MARK not in dumped
    assert "Traceback" not in dumped
    assert "RuntimeError" not in dumped
    assert "do-not-log" not in dumped

    logged = [entry for entry in caplog.records if entry.exc_info is not None]
    assert logged, "the exception has to reach the server log"
    assert logged[0].name.startswith("tekken_vod_helper.runtime")


def test_a_failure_must_be_described_by_the_frozen_shapes():
    with pytest.raises(ValueError):
        JobFailure("Bad Code", "message")
    with pytest.raises(ValueError):
        JobFailure("", "message")
    with pytest.raises(ValueError):
        JobFailure("1code", "message")
    with pytest.raises(ValueError):
        JobFailure("a" * 65, "message")
    with pytest.raises(ValueError):
        JobFailure("code", "x" * 501)
    with pytest.raises(ValueError):
        JobFailure("code", 5)
    with pytest.raises(ValueError):
        JobFailure("code", None)
    assert JobFailure("code", "x" * 500).message == "x" * 500
    assert JobFailure("job_failed", "The job failed.").code == "job_failed"


def test_an_executor_failure_with_an_invalid_description_stays_generic(tmp_path):
    _store, service, _calls = make_service(tmp_path)

    def executor(context):
        raise JobFailure("Not A Code", "This description will never be stored.")

    service.register_executor("bad_failure", executor)
    service.submit("bad_failure", {})
    record = service.run_next()
    assert record.state == "failed"
    assert record.error == GENERIC_FAILURE
    assert "Not A Code" not in repr(dataclasses.asdict(record))


def test_run_next_without_a_queued_job_is_none(tmp_path):
    _store, service, calls = make_service(tmp_path)
    assert service.run_next() is None
    assert service.run_next() is None
    assert calls == []
    job = service.submit(KIND, {})
    assert service.run_next().job_id == job.job_id
    assert service.run_next() is None
    assert calls == [job.job_id], "one run per job"


# --------------------------------------------------------------------- cancellation


def test_cancel_of_a_queued_job_stops_it_ever_running(tmp_path):
    _store, service, calls = make_service(tmp_path)
    job = service.submit(KIND, {})
    cancelled = service.cancel(job.job_id)
    assert cancelled.state == "cancelled"
    assert cancelled.cancel_requested is True
    assert cancelled.finished_at is not None
    assert cancelled.error is None
    assert service.run_next() is None
    assert calls == []
    assert service.list() == [cancelled]


def test_cancel_of_a_running_job_waits_for_the_executor(tmp_path):
    store, service, _calls = make_service(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    asked: list[bool] = []

    def executor(context):
        entered.set()
        assert release.wait(20)
        asked.append(context.cancel_requested())
        raise JobCancelled

    service.register_executor("slow", executor)
    job = service.submit("slow", {})
    runner = run_in_thread(service.run_next)
    assert entered.wait(20), "the executor never started"
    assert service.get(job.job_id).state == "running"

    during = service.cancel(job.job_id)
    assert during.state == "running", "cancellation waits for the executor to stop"
    assert during.cancel_requested is True
    assert during.finished_at is None
    assert service.get(job.job_id).state == "running"
    assert raw_row(store, job.job_id)[3] == 1, "the request is persisted"

    release.set()
    returned = joiner(runner)
    assert returned.state == "cancelled"
    assert returned.cancel_requested is True
    assert returned.finished_at is not None
    assert asked == [True]
    assert service.get(job.job_id).state == "cancelled"


def test_a_late_cancel_on_a_successful_executor_still_succeeds(tmp_path):
    store, service, _calls = make_service(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def executor(context):
        entered.set()
        assert release.wait(20)

    service.register_executor("quick", executor)
    job = service.submit("quick", {})
    runner = run_in_thread(service.run_next)
    assert entered.wait(20)
    during = service.cancel(job.job_id)
    assert during.state == "running"
    assert during.cancel_requested is True
    release.set()
    record = joiner(runner)
    assert record.state == "succeeded"
    assert record.cancel_requested is True
    assert store.get(job.job_id).error is None


def test_job_cancelled_without_a_request_is_a_failure(tmp_path):
    _store, service, _calls = make_service(tmp_path)

    def executor(context):
        raise JobCancelled

    service.register_executor("rude", executor)
    service.submit("rude", {})
    record = service.run_next()
    assert record.state == "failed"
    assert record.error == GENERIC_FAILURE
    assert record.cancel_requested is False


def test_a_cooperative_executor_may_stop_itself_after_a_request(tmp_path):
    _store, service, _calls = make_service(tmp_path)

    def executor(context):
        service.cancel(context.job_id)
        raise JobCancelled

    service.register_executor("polite", executor)
    service.submit("polite", {})
    assert service.run_next().state == "cancelled"


def test_cancel_of_a_terminal_job_is_refused(tmp_path):
    store, service, _calls = make_service(tmp_path)
    succeeded = service.submit(KIND, {})
    store.set_state(succeeded.job_id, "running", 1500.0)
    store.set_state(succeeded.job_id, "succeeded", 1600.0)
    cancelled = service.submit(KIND, {"b": 1})
    store.set_state(cancelled.job_id, "cancelled", 1700.0)
    interrupted = service.submit(KIND, {"c": 1})
    store.set_state(interrupted.job_id, "running", 1800.0)
    store.close()

    store = open_store(tmp_path)
    service = JobService(store, clock=FakeClock(9500.0))
    assert store.get(interrupted.job_id).state == RECOVERY_ONLY
    for job_id in (succeeded.job_id, cancelled.job_id, interrupted.job_id):
        with pytest.raises(JobFinished):
            service.cancel(job_id)
    assert store.get(succeeded.job_id).cancel_requested is False
    store.close()


# ----------------------------------------------------------------------------- restart


@pytest.mark.parametrize("left", UNFINISHED)
def test_reopening_interrupts_the_job_the_shutdown_left_behind(tmp_path, left):
    store, service, calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    if left == "running":
        store.set_state(job.job_id, "running", 1500.0)
    store.close()

    reopened = open_store(tmp_path, start=9876.0)
    interrupted = reopened.get(job.job_id)
    assert interrupted.state == RECOVERY_ONLY
    assert interrupted.error == INTERRUPTED_ERROR
    assert interrupted.finished_at == 9876.0, "recovery stamps the end"
    assert interrupted.started_at == (1500.0 if left == "running" else None)
    assert interrupted.cancel_requested is False
    assert interrupted.kind == KIND and interrupted.snapshot_digest == job.snapshot_digest

    # Nothing is replayed, now or later.
    replay = JobService(reopened, clock=FakeClock(12000.0))
    replay.register_executor(KIND, lambda context: calls.append(context.job_id))
    assert replay.run_next() is None
    assert calls == []
    assert replay.stop_worker(0.01) is True
    reopened.close()


def test_reopening_leaves_every_finished_job_exactly_as_it_was(tmp_path):
    store, service, _calls = make_service(tmp_path)
    before = {}
    for state in TERMINAL:
        job = service.submit(KIND, {"s": state})
        if state == RECOVERY_ONLY:
            store.close()
            store = open_store(tmp_path, start=4000.0)
            before[state] = store.get(job.job_id)
            continue
        drive_to(store, job.job_id, state)
        before[state] = store.get(job.job_id)
    store.close()

    reopened = open_store(tmp_path, start=9876.0)
    for state in TERMINAL:
        assert reopened.get(before[state].job_id) == before[state], state
    reopened.close()


def test_recovery_happens_once_per_open_and_never_twice(tmp_path):
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    store.close()

    first = open_store(tmp_path, start=9876.0)
    assert first.get(job.job_id).finished_at == 9876.0
    first.close()

    # A later open has nothing unfinished to find, so the first stamp survives.
    second = open_store(tmp_path, start=11111.0)
    assert second.get(job.job_id).finished_at == 9876.0
    assert second.get(job.job_id).error == INTERRUPTED_ERROR
    second.close()


def test_records_survive_a_reopen(tmp_path):
    store, service, _calls = make_service(tmp_path)

    def executor(context):
        context.report_progress("cutting", 0.5)
        context.log("one")
        context.log("two")
        context.add_artifact("grant:clip-1")

    service.register_executor("worker", executor)
    job = service.submit(
        "worker", {"source": "grant:abc", "title": MARK}, snapshot_revision=3
    )
    before = service.run_next()
    assert before.state == "succeeded"
    store.close()

    reopened = open_store(tmp_path)
    after = reopened.get(job.job_id)
    assert after == before
    assert after.progress == JobProgress("cutting", 0.5)
    assert after.log_count == 2
    assert after.artifacts == ("grant:clip-1",)
    assert after.snapshot_digest == job.snapshot_digest
    assert after.snapshot_revision == 3
    assert after.created_at == 1000.0
    assert reopened.snapshot(job.job_id) == {"source": "grant:abc", "title": MARK}
    assert reopened.read_log(job.job_id) == (["one", "two"], 2, False)
    reopened.close()


def test_every_write_is_committed_before_the_method_returns(tmp_path):
    """A stranger connection must see each change the moment the call returns."""
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    assert raw_row(store, job.job_id)[0] == "queued"

    store.set_state(job.job_id, "running", 1500.0)
    assert raw_row(store, job.job_id)[:2] == ("running", 1500.0)

    store.set_progress(job.job_id, "phase", 0.25)
    assert raw_row(store, job.job_id)[6:8] == ("phase", 0.25)

    store.append_log(job.job_id, "committed")
    assert raw_log_lines(store, job.job_id) == ["committed"]

    store.add_artifact(job.job_id, "grant:x")
    assert store.get(job.job_id).artifacts == ("grant:x",)

    store.cancel(job.job_id, 1800.0)
    assert raw_row(store, job.job_id)[3] == 1

    store.set_state(job.job_id, "failed", 1900.0, JobErrorInfo("code_y", "message"))
    row = raw_row(store, job.job_id)
    state, _started, finished_at, _cancel, code, message = row[:6]
    assert (state, finished_at, code, message) == (
        "failed",
        1900.0,
        "code_y",
        "message",
    )
    store.close()


def test_a_closed_store_refuses_further_work(tmp_path):
    store, service, _calls = make_service(tmp_path)
    job = service.submit(KIND, {"a": 1})
    store.close()
    with pytest.raises(sqlite3.ProgrammingError):
        service.get(job.job_id)


# --------------------------------------------------------------------- the worker lane


def test_the_worker_runs_submitted_jobs_on_one_daemon_thread(tmp_path):
    store = JobStore(tmp_path, clock=FakeClock())
    service = JobService(store, clock=FakeClock(5000.0))
    entered = threading.Event()
    release = threading.Event()
    ran: list[str] = []

    def executor(context):
        ran.append(context.job_id)
        entered.set()
        assert release.wait(20)

    service.register_executor(KIND, executor)

    before = set(threading.enumerate())
    assert service.start_worker() is None
    workers = set(threading.enumerate()) - before
    assert len(workers) == 1, workers
    worker = workers.pop()
    assert worker.daemon is True
    assert service.start_worker() is None
    assert set(threading.enumerate()) - before == {worker}, "one lane only"

    first = service.submit(KIND, {"a": 1})
    assert entered.wait(20), "submitting did not wake the worker"
    assert service.get(first.job_id).state == "running"
    release.set()
    assert service.stop_worker(20) is True
    assert service.get(first.job_id).state == "succeeded"
    assert worker not in set(threading.enumerate())

    # A restarted lane works again, which is only true if the loop waited rather than
    # running once and falling out.
    release.clear()
    entered.clear()
    assert service.start_worker() is None
    second = service.submit(KIND, {"b": 2})
    assert entered.wait(20)
    release.set()
    assert service.stop_worker(20) is True
    assert service.get(second.job_id).state == "succeeded"
    assert [job.job_id for job in service.list()] == [second.job_id, first.job_id]
    assert len(ran) == 2
    store.close()


def test_stop_worker_requests_cancel_of_a_running_job(tmp_path):
    store = JobStore(tmp_path, clock=FakeClock())
    service = JobService(store, clock=FakeClock(5000.0))
    entered = threading.Event()
    release = threading.Event()
    asked: list[bool] = []

    def executor(context):
        entered.set()
        assert release.wait(20)
        asked.append(context.cancel_requested())
        raise JobCancelled

    service.register_executor("slow", executor)
    service.start_worker()
    job = service.submit("slow", {})
    assert entered.wait(20)

    too_short = run_in_thread(lambda: service.stop_worker(0.25))
    assert joiner(too_short) is False, "a lane that cannot stop is not reported stopped"
    assert service.get(job.job_id).state == "running"
    assert service.get(job.job_id).cancel_requested is True, (
        "stop_worker has to ask the running job to stop"
    )

    release.set()
    assert service.stop_worker(20) is True
    assert asked == [True]
    assert service.get(job.job_id).state == "cancelled"
    store.close()


def test_stop_worker_without_a_worker_is_true(tmp_path):
    store, service, calls = make_service(tmp_path)
    assert service.stop_worker(0.01) is True
    job = service.submit(KIND, {})
    assert job.state == "queued"
    assert calls == [], "no lane ran anything"
    store.close()


def test_a_requested_stop_claims_no_further_job(tmp_path):
    """Round 2, P1: after a stop is asked for, nothing new is started.

    The job stays queued, which is what the plan wants: the next start drains it, or
    the next restart marks it interrupted. It must not be run by a lane on its way out.
    """
    store = JobStore(tmp_path, clock=FakeClock())
    service = JobService(store, clock=FakeClock(5000.0))
    ran = threading.Event()
    service.register_executor(KIND, lambda context: ran.set())
    job_id = service.submit(KIND, {"a": 1}).job_id

    assert service.stop_worker(0.01) is True
    assert service.run_next() is None, "a stopped lane claims nothing"
    assert ran.is_set() is False
    assert service.get(job_id).state == "queued"

    # A fresh lane clears the stop request and drains what the last one left.
    service.start_worker()
    assert ran.wait(20), "the restarted lane never picked up the queued job"
    assert service.stop_worker(20) is True
    assert service.get(job_id).state == "succeeded"
    store.close()


def test_a_job_claimed_during_a_stop_starts_already_cancelled(tmp_path, monkeypatch):
    """Round 2, P1: the stop/claim window cannot run a fresh job to success.

    ``claim_next`` is held open by a gate so that ``stop_worker`` lands exactly inside
    it - the moment the review reproduced. The claim then has to notice the stop it
    raced and flag the row it just started, so the executor is never told nothing
    happened while the application closes underneath it.
    """
    store = JobStore(tmp_path, clock=FakeClock())
    service = JobService(store, clock=FakeClock(5000.0))
    real_claim = store.claim_next
    at_claim = threading.Event()
    hold = threading.Event()

    def gated(at):
        at_claim.set()
        assert hold.wait(20)
        return real_claim(at)

    monkeypatch.setattr(store, "claim_next", gated)
    entered = threading.Event()
    seen: list[bool] = []

    def executor(context):
        entered.set()
        seen.append(context.cancel_requested())
        raise JobCancelled

    service.register_executor("gated", executor)
    service.start_worker()
    job_id = service.submit("gated", {"a": 1}).job_id
    assert at_claim.wait(20), "the lane never reached the claim"

    stopping = run_in_thread(lambda: service.stop_worker(0.25))
    assert joiner(stopping) is False, "the lane is still inside the claim"
    hold.set()
    assert entered.wait(20)
    assert service.stop_worker(20) is True, "the lane must come back after the claim"

    assert seen == [True], "a job claimed during a shutdown starts already cancelled"
    assert service.get(job_id).state == "cancelled"
    store.close()


# ------------------------------------------------------------------ no module state


def test_two_stores_over_different_directories_share_nothing(tmp_path):
    first_dir = tmp_path / "one"
    second_dir = tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()
    store_a, service_a, _calls = make_service(first_dir)
    store_b, service_b, _calls_b = make_service(second_dir)
    job = service_a.submit(KIND, {"a": 1})
    assert [entry.job_id for entry in service_b.list()] == []
    with pytest.raises(JobNotFound):
        service_b.get(job.job_id)
    assert service_b.stop_worker(0.01) is True
    store_a.close()
    store_b.close()


def test_the_runtime_module_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(jobs_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (JobStore, JobService) + locks), (
            f"{name} is module-level state"
        )
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
    assert callable(JobStore) and callable(JobService)


# ------------------------------------------------------------------ headless imports


def _run_blocked(body: str, blocked: tuple[str, ...]) -> subprocess.CompletedProcess:
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/runtime/test_jobs.py: " + name)
        return None


sys.meta_path.insert(0, _DependencyBlocker(%r))
""" % (list(blocked),)
    return subprocess.run(
        [sys.executable, "-c", source + "\n" + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _assert_ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


def test_the_runtime_package_imports_with_gui_dependencies_blocked():
    _assert_ok(
        _run_blocked(
            "import importlib\n"
            "importlib.import_module('tekken_vod_helper.runtime')\n"
            "jobs = importlib.import_module('tekken_vod_helper.runtime.jobs')\n"
            "assert jobs.JobStore and jobs.JobService\n"
            "print('OK')\n",
            BLOCKED_GUI,
        )
    )


def test_the_runtime_package_needs_no_http_layer_or_legacy_controller():
    _assert_ok(
        _run_blocked(
            "import importlib, sys, tempfile\n"
            "from pathlib import Path\n"
            "jobs = importlib.import_module('tekken_vod_helper.runtime.jobs')\n"
            "with tempfile.TemporaryDirectory() as raw:\n"
            "    store = jobs.JobStore(Path(raw))\n"
            "    service = jobs.JobService(store)\n"
            "    service.register_executor('probe', lambda context: context.log('hi'))\n"
            "    job = service.submit('probe', {'a': 1})\n"
            "    assert service.run_next().state == 'succeeded'\n"
            "    assert service.read_log(job.job_id)[0] == ['hi']\n"
            "    assert service.stop_worker(5) is True\n"
            "    store.close()\n"
            "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
            "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
            "assert not [name for name in sys.modules if name in %r], sorted(sys.modules)\n"
            "print('OK')\n" % (list(BLOCKED_WEB) + list(BLOCKED_GUI),),
            BLOCKED_WEB,
        )
    )


def test_the_runtime_package_is_its_own_boundary():
    assert (REPO_ROOT / "tekken_vod_helper" / "runtime" / "__init__.py").is_file()
    assert jobs_module.__name__ == "tekken_vod_helper.runtime.jobs"
    assert jobs_module.__package__ == "tekken_vod_helper.runtime"
