"""Packet 11 — owned process execution (:mod:`tekken_vod_helper.runtime.processes`).

The runner owns one child at a time: it starts it without a shell, drains both of its
pipes concurrently, caps how much output it keeps, and *stops the whole process group*
before it ever reports a cancellation or a timeout. That last rule is the reason this
module exists — the plan's close behaviour ("leaves no child FFmpeg processes behind")
and the job contract ("report cancellation only after execution actually stops") are both
about what happens to the child, not just to the call.

Everything here runs the harmless script in ``process_fixture.py`` with
``sys.executable``: no ffmpeg, no media, no network. Real subprocesses are used because
the behaviour under test is process groups and signals, which a fake cannot show.

Synchronization rule: no test sleeps. A test either waits for a condition with a bounded
Event-based poll or drives cancellation through a ``threading.Event``. The fixture child
may sleep, and it writes its own pid file only once it is fully set up (SIGTERM handler
installed, output flushed, grandchild alive), which is what makes "the tree existed
before the runner stopped it" observable rather than lucky.

The Windows job-object branch is exercised here on Linux with fakes, as the packet
contract requires: the OS calls live in one small class whose methods the tests replace.
The fakes expose the surface the real objects have — Windows ``Popen`` offers
``_handle``, ``kill`` and ``wait``, not ``handle`` — and every job-object failure
(create, limit, assign, terminate) has its own check, because an ownership setup that
logged a warning and carried on is a defect these checks, not a real Windows host, must
catch. They pin the calls this code makes; they are not Windows verification, which the
progress entry records as the owner's.

Anything that inspects ``/proc`` — group membership, process state — is ``linux_only``,
not ``posix_only``: macOS has no ``/proc``, and a check that enumerates it would watch
these assertions pass by finding nothing. The session additionally adopts orphaned
grandchildren (``PR_SET_CHILD_SUBREAPER``), so a killed tree member can be
``waitpid``-ed to full absence from the process table *at the point ``run`` returned or
raised* — the stop guarantee asserted where it is promised, not after a polite wait.
"""

import ctypes
import dataclasses
import io
import logging
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from tekken_vod_helper.runtime import processes as processes_module
from tekken_vod_helper.runtime.processes import (
    ProcessCancelled,
    ProcessError,
    ProcessResult,
    ProcessRunner,
    ProcessStartError,
    ProcessTimeout,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).with_name("process_fixture.py")

#: The GUI dependencies a headless runtime import must never need (the same list as
#: tests/test_headless_imports.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: ``runtime`` has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")

POSIX = os.name != "nt"
posix_only = pytest.mark.skipif(not POSIX, reason="POSIX process groups and signals")
windows_only = pytest.mark.skipif(POSIX, reason="Windows job objects")

#: ``/proc`` is what makes the group's shape and a pid's state observable, and only
#: Linux has it: the checks that read it are Linux-specific, not POSIX-generic.
LINUX = POSIX and Path("/proc").is_dir()
linux_only = pytest.mark.skipif(not LINUX, reason="inspects the Linux /proc")

#: prctl option 36: grandchildren orphaned by the runner reparent to *this* process,
#: so a killed tree member can be reaped and proven gone rather than trusted to
#: whichever reaper the kernel picked.
PR_SET_CHILD_SUBREAPER = 36

#: The frozen Windows values, spelled out from the SDK rather than read back from
#: ``subprocess``/``signal``, because Linux Python does not define those attributes.
WIN_CREATE_NEW_PROCESS_GROUP = 0x00000200
WIN_CREATE_NO_WINDOW = 0x08000000
WIN_EXTENDED_LIMIT_INFORMATION_CLASS = 9
WIN_KILL_ON_JOB_CLOSE = 0x00002000

#: The fields the contract freezes, in order.
RESULT_FIELDS = [
    "argv",
    "returncode",
    "stdout",
    "stderr",
    "stdout_truncated",
    "stderr_truncated",
    "seconds",
]


# --------------------------------------------------------------------------- helpers


def command(*arguments: str) -> list[str]:
    """The fixture as an argv list: never a shell string."""
    return [sys.executable, str(FIXTURE), *[str(item) for item in arguments]]


def ready_command(directory: Path, *arguments: str) -> tuple[list[str], Path]:
    """An argv that reports its own pid once it is fully set up, plus that file."""
    directory.mkdir(parents=True, exist_ok=True)
    pid_file = directory / "child.pid"
    return command("--pid-file", str(pid_file), *arguments), pid_file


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


def joiner(entry, timeout: float = 60.0):
    """Waits for a helper thread to finish and returns its value (or re-raises)."""
    _thread, done, outcome = entry
    assert done.wait(timeout), "the worker thread never finished"
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def wait_until(predicate, timeout: float = 60.0) -> bool:
    """Bounded Event-based poll: waits for a condition, never for a fixed duration."""
    pause = threading.Event()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        pause.wait(0.01)
    return predicate()


def pid_state(pid: int):
    """The single-letter Linux process state, or None when the pid is not visible."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as handle:
            raw = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:  # pragma: no cover - a proc entry this user may not read
        return "?"
    # comm is wrapped in parentheses and may contain spaces: state follows the last ')'.
    fields = raw.rsplit(b")", 1)[-1].split()
    return fields[0].decode("ascii", "replace") if fields else None


def process_not_running(pid: int) -> bool:
    """True once the pid is invisible or a zombie.

    A zombie is a process that already stopped: it runs nothing and holds no pipe,
    but it is still one entry in one process table, and reaping it belongs to
    whoever inherited it. That reaper is this test process (see
    ``adopt_orphaned_group_members``), so ``reap_child`` below turns this
    instantaneous answer into the stronger one.
    """
    state = pid_state(pid)
    return state is None or state == "Z"


def reap_child(pid: int) -> None:
    """Prove a killed tree member is gone for good by reaping it here (Linux only).

    Legal because the session fixture made this process the grandchildren's reaper.
    The poll is bounded and event-driven; a member the runner had left *running*
    would have failed the immediate check before this call, never sat out here.
    """
    assert LINUX, "reaping a reparented grandchild needs PR_SET_CHILD_SUBREAPER"
    pause = threading.Event()
    deadline = time.monotonic() + 30.0
    while True:
        try:
            reaped, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return  # not (or no longer) a child of this process: it is gone
        if reaped == pid:
            return
        assert time.monotonic() < deadline, (
            "pid %d outlived the cleanup that was supposed to precede its report" % pid
        )
        pause.wait(0.01)


@pytest.fixture(scope="session", autouse=True)
def adopt_orphaned_group_members():
    """Reparent this session's orphans here, so we can reap them (Linux only).

    ``prctl`` is process-wide, so teardown turns it back off and collects
    anything a test killed but did not reap: after this module, orphaned
    grandchildren belong to init again, exactly as before it ran.
    """
    if not LINUX:
        yield False
        return
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    adopted = libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    yield adopted
    pause = threading.Event()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        try:
            if os.waitpid(-1, os.WNOHANG)[0] == 0:
                break
        except ChildProcessError:
            break
        pause.wait(0.0)
    libc.prctl(PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0)


def group_members(pgid: int) -> list[int]:
    """Every *running* pid whose process group is ``pgid``.

    A zombie is skipped on purpose: it already stopped, already released its pipes and
    can only be reaped by whichever process inherited it, which is not this test.
    """
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid() or pid_state(pid) in (None, "Z"):
            continue
        try:
            if os.getpgid(pid) == pgid:
                found.append(pid)
        except (OSError, ValueError):  # pragma: no cover - vanished while listing
            continue
    return found


def read_pid(path: Path) -> int:
    """The pid a fixture run reported, which also proves that run finished its setup."""
    assert path.is_file(), "%s never appeared, so the child never finished setup" % path
    return int(path.read_text(encoding="utf-8").strip())


# ---------------------------------------------------------------------- the result


def test_a_successful_run_returns_both_streams_and_no_truncation():
    argv = command("--stdout-text", "hello-out", "--stderr-tail", "hello-err")
    result = ProcessRunner().run(argv)

    assert isinstance(result, ProcessResult)
    assert [field.name for field in dataclasses.fields(result)] == RESULT_FIELDS
    assert result.argv == tuple(argv)
    assert isinstance(result.argv, tuple) and all(
        isinstance(part, str) for part in result.argv
    )
    assert result.returncode == 0
    assert result.stdout == "hello-out\n"
    assert result.stderr == "hello-err\n"
    assert result.stdout_truncated is False
    assert result.stderr_truncated is False
    assert isinstance(result.seconds, float) and result.seconds >= 0.0


def test_the_result_is_the_frozen_immutable_value_with_the_frozen_fields():
    assert [field.name for field in dataclasses.fields(ProcessResult)] == RESULT_FIELDS
    result = ProcessResult(
        argv=("tool",),
        returncode=0,
        stdout="",
        stderr="",
        stdout_truncated=False,
        stderr_truncated=False,
        seconds=1.0,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.returncode = 1
    with pytest.raises((AttributeError, TypeError)):
        result.argv = ()


def test_a_non_zero_exit_is_a_result_rather_than_an_exception():
    argv = command("--exit", "3", "--stderr-tail", "went wrong")
    result = ProcessRunner().run(argv)

    assert result.returncode == 3
    assert result.stderr == "went wrong\n"
    assert result.stderr_truncated is False


def test_the_error_classes_are_a_frozen_hierarchy():
    assert issubclass(ProcessStartError, ProcessError)
    assert issubclass(ProcessTimeout, ProcessError)
    assert issubclass(ProcessCancelled, ProcessError)
    assert issubclass(ProcessError, Exception)
    assert ProcessStartError is not ProcessTimeout
    assert ProcessTimeout is not ProcessCancelled
    for name in ("ProcessError", "ProcessStartError", "ProcessTimeout", "ProcessCancelled"):
        assert getattr(processes_module, name).__name__ == name


# ------------------------------------------------------------------------ the pipes


def test_large_output_on_both_streams_at_once_does_not_deadlock():
    """64 KiB is the Linux pipe buffer: anything above it blocks an unread stream.

    A runner that drained stdout first would sit here forever with a child blocked
    writing stderr, so this runs on a helper thread with a bounded join. Both sizes stay
    inside their own caps, because the point is what survives, not the truncation.
    """
    out_size = 2 * 1024 * 1024
    err_size = 768 * 1024
    entry = run_in_thread(
        lambda: ProcessRunner().run(
            command("--stdout-bytes", str(out_size), "--stderr-bytes", str(err_size))
        )
    )
    result = joiner(entry)

    assert result.returncode == 0
    assert len(result.stdout.encode("utf-8")) == out_size
    assert len(result.stderr.encode("utf-8")) == err_size
    assert result.stdout.startswith("FIRST-OUT\n") and "LAST-OUT" in result.stdout
    assert result.stderr.startswith("FIRST-ERR\n") and "LAST-ERR" in result.stderr
    assert result.stdout_truncated is False and result.stderr_truncated is False


def test_stdout_keeps_its_head_and_says_so():
    result = ProcessRunner(max_stdout_bytes=1024).run(command("--stdout-bytes", "4096"))

    assert result.stdout_truncated is True
    assert result.stdout.startswith("FIRST-OUT\n")
    assert "LAST-OUT" not in result.stdout
    assert 1000 < len(result.stdout.encode("utf-8")) <= 1024
    assert result.stderr_truncated is False
    assert result.stderr == ""


def test_stderr_keeps_its_tail_and_says_so():
    result = ProcessRunner(max_stderr_bytes=256).run(command("--stderr-bytes", "4096"))

    assert result.stderr_truncated is True
    assert result.stderr.endswith("LAST-ERR\n")
    assert "FIRST-ERR" not in result.stderr
    assert 200 < len(result.stderr.encode("utf-8")) <= 256
    assert result.stdout_truncated is False


def test_reading_continues_to_eof_so_the_child_never_blocks():
    """Truncating must not mean closing the pipe: the child still writes everything.

    ``--exit 5`` can only be reached if the child was never blocked on a full pipe, so
    its exit code is the proof that draining continued past the cap.
    """
    result = ProcessRunner(max_stdout_bytes=64, max_stderr_bytes=64).run(
        command("--stdout-bytes", str(512 * 1024), "--stderr-bytes", str(256 * 1024),
                "--exit", "5")
    )

    assert result.returncode == 5
    assert result.stdout_truncated is True and result.stderr_truncated is True


def test_undecodable_bytes_become_replacement_characters():
    result = ProcessRunner().run(command("--bad-utf8"))

    assert "\ufffd" in result.stdout, result.stdout
    assert "\ufffd" in result.stderr, result.stderr
    assert result.stdout.startswith("out caf\u00e9"), result.stdout
    assert result.stderr.startswith("err na\u00efve"), result.stderr
    assert result.returncode == 0


# ------------------------------------------------------------------ the line callback


def test_stderr_lines_reach_the_callback_in_order_without_newlines():
    lines: list[str] = []
    result = ProcessRunner().run(
        command("--stderr-lines", "5", "--stderr-tail", "unterminated",
                "--stderr-no-newline"),
        on_stderr_line=lines.append,
    )

    assert lines == ["line %d" % index for index in range(1, 6)], (
        "a trailing fragment with no newline is not a complete line and must not be "
        "reported as one: %r" % (lines,)
    )
    assert result.stderr == "".join(
        "line %d\n" % index for index in range(1, 6)
    ) + "unterminated"
    assert result.stderr.endswith("unterminated")


def test_an_incomplete_final_stderr_line_is_still_captured_but_not_reported():
    """The two halves of the previous check, apart: the bytes survive, the callback waits."""
    seen: list[str] = []
    result = ProcessRunner().run(
        command("--stderr-tail", "written-but-never-newlined", "--stderr-no-newline"),
        on_stderr_line=seen.append,
    )

    assert seen == []
    assert result.stderr == "written-but-never-newlined"


def test_a_long_stderr_line_is_cut_to_two_thousand_characters():
    seen: list[str] = []
    result = ProcessRunner().run(
        command("--stderr-long-line", "3000"), on_stderr_line=seen.append
    )

    assert len(seen) == 1, seen
    assert len(seen[0]) == 2000
    assert seen[0] == "L" * 2000
    assert len(result.stderr) == 3001


def test_the_callback_buffer_is_bounded_for_a_huge_complete_line():
    """A six-megabyte line gets one 2000-character callback, not a megabyte of buffer.

    The bound belongs to the callback alone: the two runners below differ in
    ``max_stderr_bytes`` and must hand over the identical prefix, so line
    buffering and capture capping are proven independent, not shared limits.
    """
    seen: list[str] = []
    result = ProcessRunner().run(
        command("--stderr-long-line", "6000000"), on_stderr_line=seen.append)

    assert seen == ["L" * 2000], (
        "the callback must get the complete line's 2000-character prefix"
    )
    assert result.stderr_truncated is True
    assert len(result.stderr.encode("utf-8")) == 1024 * 1024
    assert result.stderr.endswith("L" * 64 + "\n")

    other: list[str] = []
    tiny = ProcessRunner(max_stderr_bytes=64).run(
        command("--stderr-long-line", "6000000"), on_stderr_line=other.append)
    assert other == ["L" * 2000], "callback truncation is not the byte cap's truncation"
    assert tiny.stderr_truncated is True
    assert len(tiny.stderr.encode("utf-8")) == 64


def test_a_huge_unterminated_line_reaches_the_callback_never_and_buffers_never():
    """The line that never ends must not hold its bytes hostage until EOF."""
    seen: list[str] = []
    result = ProcessRunner().run(
        command("--stderr-lines", "2", "--stderr-long-line", "4000000",
                "--stderr-no-newline"),
        on_stderr_line=seen.append)

    assert seen == ["line 1", "line 2"], (
        "complete lines keep flowing while an unterminated giant line is drained"
    )
    assert result.stderr_truncated is True
    assert result.stderr.endswith("L" * 64)


def test_a_huge_multibyte_line_is_cut_at_characters_not_bytes():
    """Three-byte characters: the prefix bound is characters, bytes included."""
    seen: list[str] = []
    result = ProcessRunner().run(
        command("--stderr-wide-line", "4000"), on_stderr_line=seen.append)

    assert len(seen) == 1 and seen[0] == "漢" * 2000, seen
    assert result.stderr.endswith("\n")


def test_the_reader_keeps_only_a_bounded_prefix_of_an_unterminated_line():
    """The line buffer is capped by the callback's budget, not by the line.

    A whitebox check on the reader because the bound is about what the reader
    *holds*, which no external callback can distinguish from the correct answer
    until after an unbounded buffer has already eaten the memory: feeding the
    real ``_lines`` an unterminated megabyte line must leave at most the kept
    prefix, and one ordered 2000-character callback when the line finally ends.
    """
    seen: list[str] = []
    reader = processes_module._PipeReader(
        io.BytesIO(b""), 64, keep="tail", on_line=seen.append)

    reader._lines(b"L" * (4 * 1024 * 1024))  # no newline at all
    assert len(reader._pending) <= processes_module._LINE_KEEP_BYTES, (
        "an unterminated line grew the callback buffer past its own cap"
    )

    reader._lines(b"L" * 100_000 + b"\n")  # and then it ends
    assert seen == ["L" * 2000]
    assert len(reader._pending) == 0, "an emitted line left its buffer behind"


def test_a_callback_that_raises_is_logged_and_changes_nothing(caplog):
    seen: list[str] = []

    def callback(line: str) -> None:
        seen.append(line)
        if line == "line 2":
            raise RuntimeError("the callback exploded")

    with caplog.at_level(logging.ERROR, logger="tekken_vod_helper.runtime.processes"):
        result = ProcessRunner().run(
            command("--stderr-lines", "5"), on_stderr_line=callback
        )

    assert seen == ["line %d" % index for index in range(1, 6)], (
        "a raising callback stopped the drain"
    )
    assert result.stderr == "".join("line %d\n" % index for index in range(1, 6))
    assert result.returncode == 0
    assert "the callback exploded" in caplog.text, caplog.text


def test_the_callback_is_optional_and_changes_the_result_not_at_all():
    arguments = command("--stderr-lines", "3")
    without = ProcessRunner().run(arguments)
    seen: list[str] = []
    with_callback = ProcessRunner().run(arguments, on_stderr_line=seen.append)

    assert seen == ["line 1", "line 2", "line 3"]
    assert without.stderr == with_callback.stderr
    assert without.returncode == with_callback.returncode


# --------------------------------------------------------------------- how it starts


@linux_only
def test_stdin_is_devnull_and_no_shell_is_involved(tmp_path):
    """The fd check reads /proc/self/fd/0, so it is a Linux promise kept, not a POSIX one."""
    fd0 = tmp_path / "fd0.txt"
    argv_file = tmp_path / "argv.txt"
    literal = ["*", "$HOME", "`id`", "a b", ";", "|", ">", "not-a-shell-glob"]
    result = ProcessRunner().run(
        command("--fd0-file", str(fd0), "--argv-file", str(argv_file), "--extra",
                *literal)
    )

    assert result.returncode == 0
    assert fd0.read_text(encoding="utf-8") == "/dev/null", (
        "stdin must be DEVNULL, not inherited or a terminal"
    )
    assert argv_file.read_text(encoding="utf-8").splitlines() == literal, (
        "an argument containing shell metacharacters was interpreted rather than passed"
    )


def test_cwd_and_env_reach_the_child(tmp_path):
    other = tmp_path / "somewhere"
    other.mkdir()
    cwd_file = tmp_path / "cwd.txt"
    env_file = tmp_path / "env.txt"
    environment = {
        "TVH_FIXTURE_VAR": "set-by-the-runner",
        "PATH": os.environ.get("PATH", ""),
    }

    result = ProcessRunner().run(
        command("--cwd-file", str(cwd_file), "--env-file", str(env_file), "--env",
                "TVH_FIXTURE_VAR"),
        cwd=str(other),
        env=environment,
    )

    assert result.returncode == 0
    assert Path(cwd_file.read_text(encoding="utf-8")).resolve() == other.resolve()
    assert env_file.read_text(encoding="utf-8") == "set-by-the-runner"


def test_a_missing_executable_is_a_start_error_naming_only_the_base_name():
    with pytest.raises(ProcessStartError) as excinfo:
        ProcessRunner().run(
            ["/home/andy/videos/no-such-tool", "-i", "/home/andy/videos/master.mp4",
             "out.mp4"]
        )

    message = str(excinfo.value)
    assert "no-such-tool" in message, message
    assert "/" not in message and "\\" not in message, message
    assert "master" not in message and "out.mp4" not in message, message
    assert "andys" not in message and "andy" not in message, message
    assert isinstance(excinfo.value, ProcessError)


@posix_only
def test_a_directory_is_not_an_executable(tmp_path):
    with pytest.raises(ProcessStartError) as excinfo:
        ProcessRunner().run([str(tmp_path / "a-directory")])
    assert "a-directory" in str(excinfo.value)
    assert str(tmp_path) not in str(excinfo.value)


# ------------------------------------------------------------------------- arguments


def test_a_command_must_be_a_non_empty_sequence_of_strings():
    runner = ProcessRunner()
    for bad in (None, [], (), "", "echo hi", ["ok", 1], [None], [b"bytes"],
                {"argv": "tool"}, 5, [sys.executable, None], (sys.executable, 1)):
        with pytest.raises(ValueError):
            runner.run(bad)  # type: ignore[arg-type]


def test_a_timeout_must_be_none_or_a_positive_finite_number():
    runner = ProcessRunner()
    assert runner.run(command("--stdout-text", "x"), timeout=None).returncode == 0
    assert runner.run(command("--stdout-text", "x"), timeout=30).returncode == 0
    assert runner.run(command("--stdout-text", "x"), timeout=0.5).returncode == 0

    for bad in (0, -1, -0.5, float("nan"), float("inf"), float("-inf"), "5", [], {}):
        with pytest.raises(ValueError):
            runner.run(command("--stdout-text", "x"), timeout=bad)  # type: ignore[arg-type]


# -------------------------------------------------------------------------- timeout


@linux_only
def test_a_timeout_raises_after_the_whole_tree_is_stopped(tmp_path):
    """The grandchild is the point: a runner that only killed its own child orphans it.

    The fixture will not report itself ready until the grandchild has written its own pid
    file, so if this passes, a two-process tree really was taken down.
    """
    grandchild_file = tmp_path / "grandchild.pid"
    argv, pid_file = ready_command(
        tmp_path,
        "--grandchild",
        str(grandchild_file),
        "--stderr-tail",
        "halfway through a long job",
        "--sleep",
        "120",
    )

    with pytest.raises(ProcessTimeout) as excinfo:
        ProcessRunner(grace_seconds=0.5, poll_seconds=0.01).run(argv, timeout=10.0)

    error = excinfo.value
    assert "halfway through a long job" in error.stderr_tail
    assert isinstance(error.seconds, float) and error.seconds >= 1.0
    assert not isinstance(error, ProcessCancelled)
    assert isinstance(error, ProcessError)
    assert "/" not in str(error) and "process_fixture.py" not in str(error), str(error)
    assert grandchild_file.is_file(), "the grandchild never started, so this proved nothing"
    child_pid = read_pid(pid_file)
    grandchild_pid = read_pid(grandchild_file)
    assert child_pid != grandchild_pid
    # No waiting anywhere below: the runner promises the tree is stopped before it
    # raises, so anything alive at this point is the promise broken, not a race.
    assert pid_state(child_pid) is None, (
        "ProcessTimeout was raised before the runner reaped its own child"
    )
    assert process_not_running(grandchild_pid), (
        "ProcessTimeout was raised while a grandchild was left running"
    )
    assert group_members(child_pid) == [], "the process group outlived the timed-out run"
    reap_child(grandchild_pid)
    assert pid_state(grandchild_pid) is None, "the grandchild was never fully gone"


@linux_only
def test_a_short_timeout_stops_a_child_that_never_ends(tmp_path):
    argv, pid_file = ready_command(tmp_path, "--sleep", "120")
    started_at = time.monotonic()

    with pytest.raises(ProcessTimeout):
        ProcessRunner(poll_seconds=0.01).run(argv, timeout=0.2)

    assert time.monotonic() - started_at < 10.0, "the timeout was not honoured"
    child_pid = read_pid(pid_file)
    assert pid_state(child_pid) is None, "the timed-out run never reaped its child"
    assert group_members(child_pid) == [], "the group outlived the timed-out run"


@posix_only
def test_a_timeout_is_not_cancellation(tmp_path):
    argv, _pid_file = ready_command(tmp_path, "--sleep", "120")
    with pytest.raises(ProcessTimeout) as error:
        ProcessRunner(poll_seconds=0.01).run(argv, timeout=0.2)
    assert not isinstance(error.value, ProcessCancelled)


# ------------------------------------------------------------------------ cancelled


@linux_only
def test_cancellation_stops_the_whole_tree_before_it_reports_itself(tmp_path):
    """The job contract's rule: cancelled only once execution actually stopped."""
    grandchild_file = tmp_path / "grandchild.pid"
    argv, pid_file = ready_command(
        tmp_path,
        "--grandchild",
        str(grandchild_file),
        "--stderr-lines",
        "600",
        "--sleep",
        "120",
    )
    stop = threading.Event()
    runner = ProcessRunner(cancel_requested=stop.is_set, grace_seconds=2.0,
                           poll_seconds=0.01)

    entry = run_in_thread(lambda: runner.run(argv))
    assert wait_until(lambda: pid_file.is_file() and grandchild_file.is_file())
    stop.set()

    with pytest.raises(ProcessCancelled) as excinfo:
        joiner(entry)
    error = excinfo.value
    child_pid = read_pid(pid_file)
    grandchild_pid = read_pid(grandchild_file)
    # At the raise point, with no waiting: the raise follows the stop, and a tree
    # that refused to stop raises ProcessError instead of ProcessCancelled (see
    # test_a_live_group_member_is_never_reported_as_a_stopped_tree).
    assert pid_state(child_pid) is None, (
        "ProcessCancelled was raised before the runner reaped its own child"
    )
    assert process_not_running(grandchild_pid), (
        "ProcessCancelled was raised while a grandchild was left running"
    )
    assert group_members(child_pid) == [], "the group outlived the cancelled run"
    reap_child(grandchild_pid)
    assert pid_state(grandchild_pid) is None, "the grandchild was never fully gone"
    assert isinstance(error.seconds, float) and error.seconds > 0.0
    assert "/" not in str(error), str(error)

    expected_stderr = "".join("line %d\n" % index for index in range(1, 601))
    assert error.stderr_tail == expected_stderr[-4000:], (
        "stderr_tail must be the last at most 4000 characters of what was captured"
    )
    assert len(error.stderr_tail) <= 4000


@linux_only
def test_cancel_requested_is_polled_while_the_child_runs(tmp_path):
    """Nothing may be started and never re-checked: cancel arrives on a later poll."""
    checks: list[int] = []
    argv, pid_file = ready_command(tmp_path, "--sleep", "120")

    def cancel_requested() -> bool:
        # Counting only begins once the child has reported itself, so the polls below are
        # polls of a running child rather than of a process that never got to start.
        if not pid_file.is_file():
            return False
        checks.append(1)
        return len(checks) >= 3

    with pytest.raises(ProcessCancelled):
        ProcessRunner(cancel_requested=cancel_requested, poll_seconds=0.01).run(argv)

    assert len(checks) >= 3, checks
    assert process_not_running(read_pid(pid_file))


def test_no_cancel_callable_means_nothing_cancels():
    result = ProcessRunner(cancel_requested=None).run(
        command("--stdout-text", "no cancel here")
    )
    assert result.returncode == 0 and result.stdout == "no cancel here\n"


@linux_only
def test_a_child_that_ignores_sigterm_is_killed_after_the_grace_period(tmp_path):
    """SIGTERM is a request; the runner's promise is that the child is gone."""
    term_file = tmp_path / "term.txt"
    argv, pid_file = ready_command(
        tmp_path, "--ignore-term", "--term-file", str(term_file), "--sleep", "120"
    )
    stop = threading.Event()
    runner = ProcessRunner(cancel_requested=stop.is_set, grace_seconds=0.4,
                           poll_seconds=0.01)

    entry = run_in_thread(lambda: runner.run(argv))
    assert wait_until(lambda: pid_file.is_file())
    started_at = time.monotonic()
    stop.set()

    with pytest.raises(ProcessCancelled):
        joiner(entry)
    elapsed = time.monotonic() - started_at

    assert term_file.is_file(), "the group was never sent SIGTERM before SIGKILL"
    assert "term" in term_file.read_text(encoding="utf-8")
    child_pid = read_pid(pid_file)
    # At the raise point: SIGTERM was answered, and the grace window ending in
    # SIGKILL is why the pid is gone without any waiting here.
    assert pid_state(child_pid) is None, "a SIGTERM-ignoring child survived"
    assert group_members(child_pid) == [], "the group outlived the cancelled run"
    assert elapsed >= 0.3, (
        "the grace period was skipped: %.3fs is below the 0.4s the runner was given"
        % elapsed
    )


@linux_only
def test_a_grandchild_left_after_a_normal_exit_is_killed(tmp_path):
    """A child that exits takes its grandchildren's supervision with it.

    The runner does not return until the group holds nothing running, so every
    check below is instantaneous: what ``run`` promised on its way out, verified
    at the moment it made the promise.
    """
    grandchild_file = tmp_path / "grandchild.pid"
    argv, pid_file = ready_command(tmp_path, "--grandchild", str(grandchild_file))

    result = ProcessRunner().run(argv)

    assert result.returncode == 0
    child_pid = read_pid(pid_file)
    grandchild_pid = read_pid(grandchild_file)
    assert child_pid != grandchild_pid
    assert pid_state(child_pid) is None, (
        "the runner returned without reaping its own child"
    )
    assert process_not_running(grandchild_pid), (
        "the runner returned while its grandchild was still running"
    )
    assert group_members(child_pid) == [], (
        "the runner returned while its process group still had members"
    )
    reap_child(grandchild_pid)
    assert pid_state(grandchild_pid) is None, "the grandchild was never fully gone"


@linux_only
def test_a_cancelled_run_leaves_no_member_of_the_group(tmp_path):
    """The group, not just the child: no member may survive the raise.

    Checked with no waiting: the runner may not raise while its group still holds
    a member, so an instant ``group_members`` answer is the promise being audited.
    """
    grandchild_file = tmp_path / "grandchild.pid"
    argv, pid_file = ready_command(
        tmp_path, "--grandchild", str(grandchild_file), "--sleep", "120"
    )
    stop = threading.Event()
    runner = ProcessRunner(cancel_requested=stop.is_set, poll_seconds=0.01)

    entry = run_in_thread(lambda: runner.run(argv))
    assert wait_until(lambda: pid_file.is_file() and grandchild_file.is_file())
    child_pid = read_pid(pid_file)
    members_during = group_members(child_pid)
    stop.set()
    with pytest.raises(ProcessCancelled):
        joiner(entry)

    assert child_pid in members_during, (
        "the child was never in its own group, so this test proved nothing"
    )
    grandchild_pid = read_pid(grandchild_file)
    assert grandchild_pid in members_during
    assert group_members(child_pid) == [], group_members(child_pid)
    reap_child(grandchild_pid)
    assert pid_state(grandchild_pid) is None


@linux_only
def test_two_runners_share_nothing(tmp_path):
    """No global process table: one runner's cancellation cannot touch the other."""
    argv_a, pid_a = ready_command(tmp_path / "a", "--sleep", "120")
    argv_b, pid_b = ready_command(tmp_path / "b", "--stdout-text", "unbothered")
    stop = threading.Event()

    entry = run_in_thread(
        lambda: ProcessRunner(cancel_requested=stop.is_set, poll_seconds=0.01).run(argv_a)
    )
    assert wait_until(lambda: pid_a.is_file())
    other = ProcessRunner().run(argv_b)
    assert other.returncode == 0 and other.stdout == "unbothered\n"
    assert not process_not_running(read_pid(pid_a)), (
        "the second runner stopped a process it never started"
    )

    stop.set()
    with pytest.raises(ProcessCancelled):
        joiner(entry)
    assert process_not_running(read_pid(pid_a))


@linux_only
def test_a_live_group_member_is_never_reported_as_a_stopped_tree(tmp_path, monkeypatch):
    """Survivors of the kill window are an error, never a result.

    ``/proc`` is made to answer that one untouchable member is still running —
    a process the runner has no power to reap. Returning the collected result, or
    the cancellation it was asked for, would claim the tree stopped while it did
    not, so the runner must raise ``ProcessError`` instead and only after giving
    the group its full kill window.
    """
    argv, _pid_file = ready_command(tmp_path, "--stdout-text", "leader finished")
    untouchable = 2147483647  # above any pid_max: signalling it can only fail
    monkeypatch.setattr(processes_module, "_running_group_members",
                        lambda pgid: (untouchable,))
    monkeypatch.setattr(processes_module, "_STRAGGLER_WAIT_SECONDS", 0.3)

    started_at = time.monotonic()
    with pytest.raises(ProcessError) as excinfo:
        ProcessRunner().run(argv)

    elapsed = time.monotonic() - started_at
    assert not isinstance(excinfo.value, (ProcessStartError, ProcessTimeout,
                                          ProcessCancelled))
    assert "still running" in str(excinfo.value)
    assert "/" not in str(excinfo.value), str(excinfo.value)
    assert "leader finished" not in str(excinfo.value)
    assert elapsed >= 0.2, (
        "the group was given none of its kill window before being declared stopped"
    )


@linux_only
def test_a_surviving_member_also_replaces_the_cancellation(tmp_path, monkeypatch):
    """A cancel whose tree refused to stop is not a cancel — it is a stop failure."""
    argv, pid_file = ready_command(tmp_path, "--sleep", "120")
    untouchable = 2147483647
    monkeypatch.setattr(processes_module, "_running_group_members",
                        lambda pgid: (untouchable,))
    monkeypatch.setattr(processes_module, "_STRAGGLER_WAIT_SECONDS", 0.3)
    stop = threading.Event()
    runner = ProcessRunner(cancel_requested=stop.is_set, poll_seconds=0.01)

    entry = run_in_thread(lambda: runner.run(argv))
    assert wait_until(lambda: pid_file.is_file())
    stop.set()

    with pytest.raises(ProcessError) as excinfo:
        joiner(entry)
    assert not isinstance(excinfo.value, ProcessCancelled), (
        "cancellation was reported while a group member was still running"
    )


# ------------------------------------------------------------------ module discipline


def test_the_process_module_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(processes_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (ProcessRunner, ProcessResult) + locks), (
            f"{name} is module-level state"
        )
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
    assert callable(ProcessRunner) and callable(ProcessResult)


def test_the_frozen_defaults_are_the_contract_numbers():
    runner = ProcessRunner()
    assert runner.grace_seconds == 2.0
    assert runner.poll_seconds == 0.05
    assert runner.max_stdout_bytes == 16 * 1024 * 1024
    assert runner.max_stderr_bytes == 1024 * 1024
    assert runner.cancel_requested is None


def test_two_runners_do_not_leak_settings_into_each_other():
    small = ProcessRunner(max_stdout_bytes=16)
    large = ProcessRunner()
    arguments = command("--stdout-bytes", "512")

    assert small.max_stdout_bytes == 16
    assert small.run(arguments).stdout_truncated is True
    assert large.run(arguments).stdout_truncated is False
    assert small.run(arguments).stdout_truncated is True


# ------------------------------------------------------------------- the Windows path


class FakeKernel32:
    """Stands in for the six Win32 calls the job-object branch makes.

    The ``fail_*`` flags answer false/zero the way the real API does when a call
    is refused, which is what lets the ownership and termination failures be
    checked here: each one must stop the child, never log and carry on.
    """

    def __init__(self, fail_create: bool = False, fail_limits: bool = False,
                 fail_assign: bool = False, fail_terminate: bool = False) -> None:
        self.calls: list[tuple] = []
        self.process = None
        self.job_handle = 0x1234
        self.fail_create = fail_create
        self.fail_limits = fail_limits
        self.fail_assign = fail_assign
        self.fail_terminate = fail_terminate

    def create_job_object(self) -> int:
        self.calls.append(("create",))
        return 0 if self.fail_create else self.job_handle

    def set_information_job_object(self, job, information_class, limit_flags) -> bool:
        self.calls.append(("limits", job, information_class, limit_flags))
        return not self.fail_limits

    def assign_process_to_job_object(self, job, process_handle) -> bool:
        self.calls.append(("assign", job, process_handle))
        return not self.fail_assign

    def generate_ctrl_break(self, pid) -> bool:
        self.calls.append(("break", pid))
        return True

    def terminate_job_object(self, job, exit_code) -> bool:
        self.calls.append(("terminate", job, exit_code))
        if self.fail_terminate:
            return False
        if self.process is not None:
            self.process.exit_now(exit_code)
        return True

    def close_handle(self, handle) -> bool:
        self.calls.append(("close", handle))
        return True

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def count(self, name: str) -> int:
        return self.names().count(name)


class FakeWindowsProcess:
    """A Popen result whose only life-support is the job object.

    The surface matches what ``subprocess.Popen`` actually exposes on Windows:
    the process handle is ``_handle`` (a private attribute — there is no public
    ``handle`` to invent), and ``kill`` and ``terminate`` stop the process where
    a job object would.

    ``live=False`` stands for a child that had already exited by the time the runner
    looked, which is the normal case; the cancellation and timeout fakes need the child
    to stay alive until the *job* is terminated, so they ask for ``live=True``.
    """

    def __init__(self, argv, kwargs, live: bool = False) -> None:
        self.args = list(argv)
        self.kwargs = kwargs
        self.stdout = io.BytesIO(b"captured-out")
        self.stderr = io.BytesIO(b"captured-err")
        self.returncode = None if live else 0
        self.pid = 42424242
        self._handle = 0xBEEF
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        if self.returncode is None:
            self.returncode = 1

    def terminate(self) -> None:
        self.kill()

    def exit_now(self, code):
        self.returncode = code


def install_windows_fakes(monkeypatch, api, started_processes, live: bool = False):
    """Route the runner through the Windows tree and a fake Popen."""
    built: list = []

    def factory():
        tree = processes_module._WindowsProcessTree(api=api)
        built.append(tree)
        return tree

    def fake_popen(argv, **kwargs):
        process = FakeWindowsProcess(argv, kwargs, live=live)
        api.process = process
        started_processes.append(process)
        return process

    monkeypatch.setattr(processes_module, "_process_tree", factory)
    monkeypatch.setattr(processes_module.subprocess, "Popen", fake_popen)
    return built


def test_the_windows_branch_starts_the_child_in_a_new_process_group_without_a_window(monkeypatch):
    api = FakeKernel32()
    children: list = []
    install_windows_fakes(monkeypatch, api, children)

    result = ProcessRunner().run(command("--stdout-text", "windows-shaped"))

    assert result.returncode == 0
    assert result.stdout == "captured-out"
    assert result.stderr == "captured-err"
    kwargs = children[0].kwargs
    assert kwargs["creationflags"] == (
        WIN_CREATE_NEW_PROCESS_GROUP | WIN_CREATE_NO_WINDOW
    ), kwargs
    assert "start_new_session" not in kwargs, kwargs
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["shell"] is False


def test_the_windows_branch_creates_a_kill_on_close_job_and_assigns_the_child(monkeypatch):
    api = FakeKernel32()
    install_windows_fakes(monkeypatch, api, [])

    ProcessRunner().run(command("--stdout-text", "jobbed"))

    assert api.names()[:3] == ["create", "limits", "assign"], api.calls
    job = api.calls[1][1]
    assert api.calls[1][2] == WIN_EXTENDED_LIMIT_INFORMATION_CLASS, api.calls
    assert api.calls[1][3] == WIN_KILL_ON_JOB_CLOSE, api.calls
    assert api.calls[2] == ("assign", job, 0xBEEF), api.calls
    assert processes_module.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == WIN_KILL_ON_JOB_CLOSE
    assert processes_module.CREATE_NEW_PROCESS_GROUP == WIN_CREATE_NEW_PROCESS_GROUP
    assert processes_module.CREATE_NO_WINDOW == WIN_CREATE_NO_WINDOW


def test_the_windows_branch_uses_the_handle_real_popen_exposes(monkeypatch):
    """Windows ``Popen`` names its process handle ``_handle``; ``handle`` is not there.

    A fake that invented ``handle`` would hide an ``AttributeError`` arriving on
    a real machine *after* the child had started, so the fake matches the class
    and this check pins which attribute the branch reaches for.
    """
    api = FakeKernel32()
    children: list = []
    install_windows_fakes(monkeypatch, api, children)

    ProcessRunner().run(command("--stdout-text", "handle"))

    child = children[0]
    assert not hasattr(child, "handle"), "the fake grew an attribute Popen does not have"
    assert ("assign", api.calls[1][1], child._handle) in api.calls, api.calls


@pytest.mark.parametrize("flag,expected_calls", [
    ("fail_create", ["create"]),
    ("fail_limits", ["create", "limits", "close"]),
    ("fail_assign", ["create", "limits", "assign", "close"]),
])
def test_an_ownership_setup_failure_stops_the_child_instead_of_running_it_unowned(
    monkeypatch, flag, expected_calls
):
    """A child that cannot be owned must not be a child that is not stopped.

    Every job-object call that can answer false — create, limit, assign — raises
    ``ProcessError`` after the runner has killed and reaped the launched child,
    and closes exactly the handles the failed path had opened. Logging a warning
    and continuing unowned is what these checks keep out.
    """
    api = FakeKernel32(**{flag: True})
    children: list = []
    install_windows_fakes(monkeypatch, api, children, live=True)

    # Bounded on purpose: if the branch regressed to "log a warning and run the
    # child unowned", this call would poll the never-ending fake child forever.
    # The timeout turns that regression into a ProcessTimeout that the isinstance
    # checks below reject - a removed fail-closed must fail fast, not hang.
    with pytest.raises(ProcessError) as excinfo:
        ProcessRunner().run(command("--sleep", "120"), timeout=5.0)

    assert not isinstance(excinfo.value, (ProcessStartError, ProcessTimeout,
                                          ProcessCancelled))
    assert "/" not in str(excinfo.value), str(excinfo.value)
    child = children[0]
    assert child.killed, "the launched child was left running after ownership failed"
    assert child.returncode is not None, "the stopped child was never reaped"
    assert api.names() == expected_calls, api.calls
    assert api.count("terminate") == 0, (
        "there is no job to terminate when building or joining it failed"
    )


def test_a_terminate_failure_is_not_reported_as_a_stopped_tree(monkeypatch):
    """``TerminateJobObject`` answered false: kill the child directly, report the failure.

    The cancellation this run was about to raise is replaced by ``ProcessError``
    — nothing stopped the tree — while the job handle is still closed exactly
    once, because a failed stop attempt is no license to leak a handle either.
    """
    api = FakeKernel32(fail_terminate=True)
    children: list = []
    install_windows_fakes(monkeypatch, api, children, live=True)
    stop = threading.Event()
    runner = ProcessRunner(cancel_requested=stop.is_set, grace_seconds=0.05,
                           poll_seconds=0.01)

    entry = run_in_thread(lambda: runner.run(command("--sleep", "120")))
    assert wait_until(lambda: api.count("assign") >= 1)
    stop.set()

    with pytest.raises(ProcessError) as excinfo:
        joiner(entry)
    assert not isinstance(excinfo.value, (ProcessCancelled, ProcessTimeout))
    assert api.count("terminate") >= 1, api.calls
    assert api.count("close") == 1, "the job handle is closed even when terminate fails"
    assert children[0].killed, "a failed terminate must still stop the child directly"


def test_the_windows_branch_breaks_then_terminates_the_job_on_cancellation(monkeypatch):
    api = FakeKernel32()
    install_windows_fakes(monkeypatch, api, [], live=True)
    stop = threading.Event()
    runner = ProcessRunner(cancel_requested=stop.is_set, grace_seconds=0.05,
                           poll_seconds=0.01)

    entry = run_in_thread(lambda: runner.run(command("--sleep", "120")))
    assert wait_until(lambda: api.count("assign") >= 1)
    stop.set()

    with pytest.raises(ProcessCancelled):
        joiner(entry)
    assert api.count("break") >= 1, "a CTRL_BREAK grace period was skipped"
    assert api.count("terminate") >= 1, "the job was never terminated"
    assert api.count("close") == 1, "the job handle must be closed exactly once"
    assert api.names().index("break") < api.names().index("terminate")


def test_the_windows_branch_terminates_the_job_on_timeout(monkeypatch):
    api = FakeKernel32()
    install_windows_fakes(monkeypatch, api, [], live=True)

    with pytest.raises(ProcessTimeout):
        ProcessRunner(grace_seconds=0.05, poll_seconds=0.01).run(
            command("--sleep", "120"), timeout=0.2
        )

    assert api.count("terminate") >= 1, api.calls
    assert api.count("close") == 1, api.calls
    assert api.names().index("assign") < api.names().index("terminate")


def test_the_windows_branch_closes_the_job_handle_after_a_normal_exit(monkeypatch):
    api = FakeKernel32()
    install_windows_fakes(monkeypatch, api, [])

    assert ProcessRunner().run(command("--stdout-text", "ok")).returncode == 0
    assert api.count("close") == 1, api.calls
    assert ("close", api.job_handle) in api.calls, api.calls


def test_a_start_failure_touches_neither_the_job_nor_the_handle(monkeypatch):
    api = FakeKernel32()

    def failing_popen(argv, **kwargs):
        raise OSError(2, "No such file or directory", "/hidden/path/tool")

    def factory():
        return processes_module._WindowsProcessTree(api=api)

    monkeypatch.setattr(processes_module, "_process_tree", factory)
    monkeypatch.setattr(processes_module.subprocess, "Popen", failing_popen)

    with pytest.raises(ProcessStartError):
        ProcessRunner().run(command("--stdout-text", "gone"))
    assert api.names() == [], api.calls


def test_the_windows_tree_never_asks_the_posix_branch_for_help(monkeypatch):
    """If the Windows branch called killpg, this test dies loudly on Linux."""
    api = FakeKernel32()
    install_windows_fakes(monkeypatch, api, [])
    calls: list = []
    monkeypatch.setattr(processes_module.os, "killpg",
                        lambda *args: calls.append(args))

    ProcessRunner().run(command("--stdout-text", "no posix"))
    assert calls == [], calls


def test_the_tree_factory_follows_the_platform(monkeypatch):
    monkeypatch.setattr(processes_module, "os", types.SimpleNamespace(name="nt"))
    assert isinstance(processes_module._process_tree(),
                      processes_module._WindowsProcessTree)
    monkeypatch.setattr(processes_module, "os", types.SimpleNamespace(name="posix"))
    assert isinstance(processes_module._process_tree(),
                      processes_module._PosixProcessTree)


def test_the_windows_tree_is_one_small_class_the_tests_can_replace():
    tree = processes_module._WindowsProcessTree(api=FakeKernel32())
    methods = {name for name in dir(tree) if not name.startswith("__")}
    assert {"popen_kwargs", "attach", "request_stop", "kill_stragglers",
            "close"} <= methods, sorted(methods)
    assert tree.popen_kwargs()["creationflags"] == (
        WIN_CREATE_NEW_PROCESS_GROUP | WIN_CREATE_NO_WINDOW
    )
    # Nothing about the Windows branch may depend on state shared between trees.
    assert tree is not processes_module._WindowsProcessTree(api=FakeKernel32())
    tree.close()


def test_the_host_uses_the_tree_its_platform_names():
    tree = processes_module._process_tree()
    expected = (
        processes_module._PosixProcessTree if POSIX
        else processes_module._WindowsProcessTree
    )
    assert isinstance(tree, expected)
    if POSIX:
        assert tree.popen_kwargs() == {"start_new_session": True}, (
            "POSIX children must lead their own session so the group can be stopped"
        )
    tree.close()


@windows_only
def test_on_windows_the_real_branch_is_what_runs():  # pragma: no cover - Windows only
    result = ProcessRunner().run(command("--stdout-text", "real windows"))
    assert result.returncode == 0 and result.stdout == "real windows\n"


# ------------------------------------------------------------------- headless imports


def _run_blocked(body: str, blocked: tuple[str, ...]) -> subprocess.CompletedProcess:
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/runtime/test_processes.py: " + name)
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


def test_the_process_module_imports_with_gui_dependencies_blocked():
    _assert_ok(
        _run_blocked(
            "import importlib\n"
            "module = importlib.import_module('tekken_vod_helper.runtime.processes')\n"
            "assert module.ProcessRunner and module.ProcessResult\n"
            "assert module.ProcessError and module.ProcessStartError\n"
            "print('OK')\n",
            BLOCKED_GUI,
        )
    )


def test_the_process_module_needs_no_http_layer_or_legacy_controller():
    _assert_ok(
        _run_blocked(
            "import importlib, sys\n"
            "module = importlib.import_module('tekken_vod_helper.runtime.processes')\n"
            "result = module.ProcessRunner().run([sys.executable, '-c', 'print(1)'])\n"
            "assert result.returncode == 0 and result.stdout.strip() == '1', result\n"
            "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
            "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
            "assert not [name for name in sys.modules if name in %r], sorted(sys.modules)\n"
            "print('OK')\n" % (list(BLOCKED_WEB) + list(BLOCKED_GUI),),
            BLOCKED_WEB,
        )
    )


def test_the_process_module_is_stdlib_only():
    """An allowlist, so a third-party or package import cannot arrive quietly."""
    import ast

    source = (REPO_ROOT / "tekken_vod_helper" / "runtime" / "processes.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                imported.add("<relative>")
            elif node.module:
                imported.add(node.module.split(".")[0])

    allowed = {"__future__", "contextlib", "ctypes", "logging", "math", "os", "signal",
               "subprocess", "threading", "time", "collections", "dataclasses"}
    assert imported <= allowed, sorted(imported - allowed)
