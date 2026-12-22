"""Owned process execution: one child, its whole process group, bounded output.

``ffmpeg_tools`` runs FFmpeg for the desktop application today and keeps doing exactly
that. What this module adds is the version a background job needs: a child the runner
*owns*, meaning it can be stopped from the outside and cannot outlive the call that
started it. Two rules from the architecture drive the design:

* closing the application "leaves no child FFmpeg processes behind", so stopping means
  stopping the process *tree*, not sending one signal to one pid; and
* "report cancellation only after execution actually stops", so ``ProcessCancelled`` and
  ``ProcessTimeout`` are raised only once the group is gone, the leader is reaped and the
  output readers have finished. A caller that records a cancelled job can then trust that
  the row it writes describes the machine.

Deliberate limits, all of them inherited from the packet contract rather than hidden:

* A grandchild that starts its own session (``setsid``/``CREATE_BREAKAWAY_FROM_JOB``)
  leaves the group we created and is out of reach: only a process that stays in the
  child's group is guaranteed to be stopped. FFmpeg does not detach; the detection worker
  in packet 22 is the caller that has to keep that true.
* Output is bounded, and the caps are asymmetric on purpose: stdout keeps its head (a
  probe answer is complete at the start), stderr keeps its tail (an FFmpeg failure
  explains itself at the end). Draining continues to EOF either way, because a child
  blocked on a full pipe is not stopped, it is stuck. The line callback buffers on its
  own budget too: it keeps at most the prefix it is allowed to show, whatever the
  line's real size, so a multi-megabyte line cannot grow the reader.
* A process that leaves a pipe open without being in the group can keep a reader waiting;
  the reader joins before any exception is raised, which is the honest order and the same
  trade-off the caps make.
* "Stopped" is enforced, not asserted: after the leader is reaped, every *running*
  member of the group is SIGKILLed and waited for, and a member still running once
  that window closes raises ``ProcessError`` instead of the result, cancellation or
  timeout it would otherwise have replaced — none of those may be reported while
  something the runner started keeps going. A killed grandchild's corpse belongs to
  whichever process inherits it (the runner reaps only its own child); a zombie runs
  nothing and holds no pipe, so the guarantee is about the living.
* The Windows branch is written against a small injectable API object so its calls are
  testable without Windows. Ownership fails closed: a job object that cannot be
  created, limited or assigned raises after the launched child has been stopped and
  reaped and any handle made on the way has been closed — the child is never run
  unowned — and a ``TerminateJobObject`` that says no is reported, not assumed away.
  It has not been run on Windows: see the packet 11 entry in
  ``docs/full-stack-progress.md``.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import math
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- limits

#: The contract's caps. 16 MiB of stdout is far more than an ffprobe answer; 1 MiB of
#: stderr is far more than anyone reads from a failure, and the tail is the part that
#: names the codec or the missing stream.
MAX_STDOUT_BYTES = 16 * 1024 * 1024
MAX_STDERR_BYTES = 1024 * 1024

#: How much of a stopped process's stderr travels with the exception.
STDERR_TAIL_CHARACTERS = 4000

#: One line handed to ``on_stderr_line``, which usually becomes one job log line.
LINE_CHARACTERS = 2000

#: Worst-case UTF-8 size of that many characters, which is exactly how much of a
#: line the callback buffer may ever hold. The bound belongs to the callback, not to
#: the stream caps and not to the line: four bytes is the longest a character takes,
#: so the kept prefix can never decode to fewer characters than the callback may show.
_LINE_KEEP_BYTES = LINE_CHARACTERS * 4

#: One read from a pipe. ``read1`` means a line callback is not held until this fills.
READ_CHUNK_BYTES = 65536

#: How long a straggler may take to die after SIGKILL. Past the window the stop is
#: reported as failed (``ProcessError``) rather than warned away: the caller is told
#: the tree survived, because that is the truth.
_STRAGGLER_WAIT_SECONDS = 5.0

#: The same window where ``/proc`` is absent and the group cannot be enumerated: the
#: runner keeps signalling it until ``killpg`` answers ESRCH or the window closes, and
#: then logs that the stop could not be verified.
_BLIND_GROUP_WAIT_SECONDS = 1.0
_BLIND_GROUP_POLL_SECONDS = 0.05

# ----------------------------------------------------------------------- platform bits

#: ``subprocess`` and ``signal`` only define these on Windows, and the Windows branch has
#: to be importable, and testable, on Linux. The values are the SDK constants.
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CTRL_BREAK_EVENT = getattr(signal, "CTRL_BREAK_EVENT", 1)

#: Job_Object_Extended_Limit_Information and JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

# ----------------------------------------------------------------------------- values


@dataclass(frozen=True)
class ProcessResult:
    """One finished process: what it was, what it said, and what was thrown away.

    A non-zero ``returncode`` is a result, not an error. The caller decides whether
    ffmpeg exiting 1 is a failure or the first attempt at a re-encode.
    """

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    seconds: float


# ----------------------------------------------------------------------------- errors


class ProcessError(Exception):
    """Base of every failure this module raises."""


class ProcessStartError(ProcessError):
    """The executable could not be started: missing, or not an executable.

    The message names only the base name. A caller may show this text to a user, and a
    full path is both a media library's layout and someone's home directory.
    """


class _StoppedProcessError(ProcessError):
    """Shared shape of the two exceptions that mean "execution actually stopped"."""

    def __init__(self, message: str, stderr_tail: str, seconds: float) -> None:
        super().__init__(message)
        self.stderr_tail = str(stderr_tail or "")[-STDERR_TAIL_CHARACTERS:]
        self.seconds = float(seconds)


class ProcessTimeout(_StoppedProcessError):
    """The run outlived its ``timeout`` and the whole tree has now been stopped."""


class ProcessCancelled(_StoppedProcessError):
    """``cancel_requested`` answered true and the whole tree has now been stopped."""


# ------------------------------------------------------------------- output draining


class _PipeReader:
    """Drains one pipe to EOF, keeping its head or its tail, on a thread.

    Nothing about a child's exit depends on this thread: it reads until the OS says
    there is nothing more, which is also what keeps a chatty FFmpeg from blocking on a
    full pipe while the runner waits for the process to finish.
    """

    def __init__(
        self,
        stream,
        limit: int,
        *,
        keep: str = "head",
        on_line: Callable[[str], None] | None = None,
    ) -> None:
        self._stream = stream
        self._limit = max(0, int(limit))
        self._keep_tail = keep == "tail"
        self._on_line = on_line
        self._kept = bytearray()
        self._pending = bytearray()
        self._total = 0
        self.text = ""
        self.truncated = False

    # ------------------------------------------------------------------ thread body

    def drain(self) -> None:
        read = getattr(self._stream, "read1", self._stream.read)
        try:
            while True:
                try:
                    chunk = read(READ_CHUNK_BYTES)
                except (OSError, ValueError) as exc:
                    logger.debug("a process output pipe stopped early: %s", exc)
                    break
                if not chunk:
                    break
                self._accept(chunk)
        finally:
            self._finish()

    # -------------------------------------------------------------------- internals

    def _accept(self, chunk: bytes) -> None:
        self._total += len(chunk)
        if self._keep_tail:
            self._kept.extend(chunk)
            if len(self._kept) > self._limit:
                del self._kept[: len(self._kept) - self._limit]
        elif len(self._kept) < self._limit:
            room = self._limit - len(self._kept)
            self._kept.extend(chunk[:room])
        self.truncated = self._total > self._limit
        if self._on_line is not None:
            self._lines(chunk)

    def _lines(self, chunk: bytes) -> None:
        """Deliver complete lines without ever buffering one whole.

        Only the prefix the callback may show is kept; bytes past it are dropped
        while the newline is still recognised, so every complete line produces
        exactly one callback, in order, with the same text a whole-line decode
        would have started with (a full ``_LINE_KEEP_BYTES`` prefix always holds
        at least ``LINE_CHARACTERS`` characters). Draining is untouched either
        way: every byte still leaves the pipe, however long the line is or stays.
        """
        pos = 0
        size = len(chunk)
        while pos < size:
            index = chunk.find(b"\n", pos)
            if index < 0:
                self._keep_prefix(chunk, pos, size)
                return
            self._keep_prefix(chunk, pos, index)
            self._emit_line()
            pos = index + 1

    def _keep_prefix(self, chunk: bytes, start: int, stop: int) -> None:
        room = _LINE_KEEP_BYTES - len(self._pending)
        if room > 0:
            self._pending.extend(chunk[start:min(stop, start + room)])

    def _emit_line(self) -> None:
        assert self._on_line is not None
        raw = bytes(self._pending)
        del self._pending[:]
        text = raw.decode("utf-8", errors="replace").rstrip("\r")
        try:
            self._on_line(text[:LINE_CHARACTERS])
        except Exception:  # noqa: BLE001 - a callback is not allowed to stop a job
            logger.exception("the stderr line callback raised; draining continues")

    def _finish(self) -> None:
        self.text = bytes(self._kept).decode("utf-8", errors="replace")
        with contextlib.suppress(OSError, ValueError):
            self._stream.close()


# ---------------------------------------------------------------------- process trees


def _proc_state(pid: int) -> str | None:
    """The Linux state letter of one process, or None when it is not there to ask."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as handle:
            raw = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:  # pragma: no cover - a proc entry this user may not read
        return "?"
    # comm is wrapped in parentheses and may hold spaces and parentheses of its own.
    fields = raw.rsplit(b")", 1)[-1].split()
    return fields[0].decode("ascii", "replace") if fields else None


def _running_group_members(pgid: int) -> tuple[int, ...] | None:
    """Every running process whose group is ``pgid``, or None where ``/proc`` is absent.

    A zombie is a process that already stopped: it cannot run, write or hold a pipe, and
    reaping it belongs to whoever inherited it, which is not us.
    """
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    members = []
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == os.getpid():
            continue
        if _proc_state(pid) in (None, "Z"):
            continue
        try:
            if os.getpgid(pid) == pgid:
                members.append(pid)
        except OSError:
            continue
    return tuple(members)


class _PosixProcessTree:
    """Owns one child's process group on POSIX.

    ``start_new_session=True`` makes the child the leader of a new session and process
    group, so its pid *is* its group id and every process it spawns without detaching
    belongs to us as well.
    """

    def popen_kwargs(self) -> dict:
        return {"start_new_session": True}

    def attach(self, proc: subprocess.Popen) -> None:
        # Nothing to hand over: the session was made by the popen flags above.
        return None

    def request_stop(self, proc: subprocess.Popen, grace_seconds: float,
                     poll_seconds: float) -> None:
        """Asks the group to stop, then forces it. Never returns a live group."""
        self._signal_group(proc, signal.SIGTERM)
        self._wait_for_exit(proc, grace_seconds, poll_seconds)
        if proc.poll() is None:
            self._signal_group(proc, signal.SIGKILL)

    def kill_stragglers(self, proc: subprocess.Popen) -> None:
        """SIGKILL anything still in the group once the leader has been reaped.

        Leaving a live member means leaving the tree running, so a group that
        will not die is reported: the caller gets ``ProcessError`` naming the
        survivors instead of a result, a cancellation or a timeout that would
        each claim execution stopped.
        """
        members = _running_group_members(proc.pid)
        if members is None:  # pragma: no cover - a system without /proc
            self._signal_group(proc, signal.SIGKILL)
            self._signal_group_until_gone(proc)
            return
        for pid in members:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        self._wait_group_empty(proc.pid, poll_seconds=0.01)

    def close(self) -> None:
        return None

    # -------------------------------------------------------------------- internals

    def _signal_group(self, proc: subprocess.Popen, signal_number: int) -> None:
        try:
            os.killpg(proc.pid, signal_number)
        except ProcessLookupError:
            return None
        except PermissionError:  # pragma: no cover - not our group any more
            logger.warning("the process group of pid %s could not be signalled", proc.pid)

    def _wait_for_exit(self, proc: subprocess.Popen, grace_seconds: float,
                       poll_seconds: float) -> None:
        pause = threading.Event()
        deadline = time.monotonic() + max(0.0, float(grace_seconds))
        while proc.poll() is None and time.monotonic() < deadline:
            pause.wait(max(0.001, float(poll_seconds)))

    def _wait_group_empty(self, pgid: int, poll_seconds: float) -> None:
        """Wait for the group to hold no *running* member, or say that it does.

        A zombie is already stopped — it runs nothing and holds no pipe — and only
        its inheriting parent may collect it, so it is not a survivor and never a
        reason to wait. A *running* member past the window is: the stop failed, and
        that is what the caller hears, rather than a warning in somebody's log.
        """
        pause = threading.Event()
        deadline = time.monotonic() + _STRAGGLER_WAIT_SECONDS
        while True:
            members = _running_group_members(pgid) or ()
            if not members:
                return
            if time.monotonic() >= deadline:
                raise ProcessError(
                    "%d process(es) of the child's process group were still "
                    "running after being killed." % len(members)
                )
            for pid in members:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            pause.wait(max(0.001, poll_seconds))

    def _signal_group_until_gone(self, proc: subprocess.Popen) -> None:  # pragma: no cover
        """Best effort where the group cannot be enumerated (no ``/proc``).

        ``killpg(pgid, 0)`` answers ESRCH once no trace of the group is left; while
        any member remains — including a zombie this runner may not reap — it does
        not, so this re-signals for a bounded window and then logs that the stop
        could not be verified. Only Linux can enumerate and prove emptiness, which
        is why the group-shape tests are Linux-only checks and not POSIX ones.
        """
        pause = threading.Event()
        deadline = time.monotonic() + _BLIND_GROUP_WAIT_SECONDS
        while True:
            try:
                os.killpg(proc.pid, 0)
            except OSError:
                return
            if time.monotonic() >= deadline:
                logger.warning(
                    "the process group of the child could not be enumerated, so its "
                    "stop was signalled repeatedly but could not be verified"
                )
                return
            pause.wait(_BLIND_GROUP_POLL_SECONDS)
            self._signal_group(proc, signal.SIGKILL)


class _WindowsProcessTree:
    """Owns one child through a Job Object created with KILL_ON_JOB_CLOSE.

    Every Win32 call goes through the small ``api`` object, which is what lets the Linux
    tests replace them; ``_win32_api()`` is the real one. A job also contains every
    process the child spawns, so a grandchild cannot outlive it: terminating the job
    stops the tree and closing the handle kills whatever is left.

    Ownership fails closed. A job that cannot be created, given its limit or assigned
    the child raises after releasing any handle the failed path had made, and the
    runner stops and reaps the launched child rather than letting it run unowned —
    the process nothing promised to stop is exactly what the close rule forbids. A
    ``TerminateJobObject`` that answers false is reported the same way, never assumed
    away. The handle is ``Popen``'s own ``_handle``: there is no public ``handle``.
    """

    def __init__(self, api=None) -> None:
        self._api = api
        self._job: int | None = None
        self._terminated = False

    def popen_kwargs(self) -> dict:
        return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}

    def attach(self, proc) -> None:
        api = self._api if self._api is not None else _win32_api()
        self._api = api
        job = api.create_job_object()
        if not job:
            raise ProcessError(
                "a job object could not be created, so the child could not be owned."
            )
        self._job = job
        if not api.set_information_job_object(
            job,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        ):
            self.close()
            raise ProcessError(
                "the child's job object could not be given its kill-on-close limit, "
                "so the child was stopped instead of run unowned."
            )
        if not api.assign_process_to_job_object(job, proc._handle):
            self.close()
            raise ProcessError(
                "the child could not be assigned to its job object, so it was "
                "stopped instead of run unowned."
            )

    def request_stop(self, proc, grace_seconds: float, poll_seconds: float) -> None:
        """A CTRL_BREAK grace period, then the whole job is terminated."""
        if self._api is not None and self._job:
            with contextlib.suppress(OSError):
                self._api.generate_ctrl_break(proc.pid)
            pause = threading.Event()
            deadline = time.monotonic() + max(0.0, float(grace_seconds))
            while proc.poll() is None and time.monotonic() < deadline:
                pause.wait(max(0.001, float(poll_seconds)))
        if proc.poll() is None:
            # Ownership never completed (attach failed before a usable job), or the
            # job refused: whatever the tree answer ends up being, the runner still
            # stops the child it started itself.
            with contextlib.suppress(OSError):
                proc.kill()
        if self._api is not None and self._job:
            self.kill_stragglers(proc)

    def kill_stragglers(self, proc) -> None:
        """Terminate the job: that is how a job object stops a tree."""
        if self._api is not None and self._job and not self._terminated:
            if not self._api.terminate_job_object(self._job, 1):
                raise ProcessError(
                    "the child's job object could not be terminated, so its process "
                    "tree was not stopped."
                )
            self._terminated = True

    def close(self) -> None:
        if self._api is not None and self._job:
            if not self._api.close_handle(self._job):
                logger.warning(
                    "the job object handle of the child could not be closed"
                )
        self._job = None


def _process_tree():
    """The tree backend this platform needs. One seam, so the tests have one to pull."""
    if os.name == "nt":
        return _WindowsProcessTree()
    return _PosixProcessTree()


def _win32_api():
    """The six kernel32 calls ``_WindowsProcessTree`` makes, bound to the real API.

    Nothing here runs, or can run, off Windows: ``ctypes.windll`` does not exist there,
    which is exactly why it is reached for inside a function instead of at import time.
    """
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

    class _BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.SetInformationJobObject.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    kernel32.TerminateJobObject.restype = ctypes.c_int
    kernel32.TerminateJobObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)

    class _Kernel32:
        def create_job_object(self) -> int:
            return kernel32.CreateJobObjectW(None, None) or 0

        def set_information_job_object(self, job, information_class, limit_flags) -> bool:
            info = _ExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = limit_flags
            return bool(
                kernel32.SetInformationJobObject(
                    job,
                    information_class,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                )
            )

        def assign_process_to_job_object(self, job, process_handle) -> bool:
            return bool(kernel32.AssignProcessToJobObject(job, process_handle))

        def generate_ctrl_break(self, pid) -> bool:
            os.kill(pid, CTRL_BREAK_EVENT)
            return True

        def terminate_job_object(self, job, exit_code) -> bool:
            return bool(kernel32.TerminateJobObject(job, exit_code))

        def close_handle(self, handle) -> bool:
            return bool(kernel32.CloseHandle(handle))

    return _Kernel32()


# ------------------------------------------------------------------------- the runner


class ProcessRunner:
    """Runs one owned process at a time and stops its whole tree when asked.

    A runner holds configuration only: a cancellation source, how long a polite stop may
    take, how often to look, and the two output caps. Nothing is shared between runners
    and nothing is remembered between runs, so an executor can build one per job, hand
    ``JobContext.cancel_requested`` straight to it, and let two jobs race without
    interfering.

    ``cancel_requested`` is any zero-argument callable returning a bool;
    :meth:`tekken_vod_helper.runtime.jobs.JobContext.cancel_requested` is the one the
    job lane passes.
    """

    def __init__(
        self,
        cancel_requested: Callable[[], bool] | None = None,
        *,
        grace_seconds: float = 2.0,
        poll_seconds: float = 0.05,
        max_stdout_bytes: int = MAX_STDOUT_BYTES,
        max_stderr_bytes: int = MAX_STDERR_BYTES,
    ) -> None:
        if cancel_requested is not None and not callable(cancel_requested):
            raise ValueError(
                "cancel_requested must be a zero-argument callable or None."
            )
        self.cancel_requested = cancel_requested
        self.grace_seconds = float(grace_seconds)
        self.poll_seconds = float(poll_seconds)
        self.max_stdout_bytes = int(max_stdout_bytes)
        self.max_stderr_bytes = int(max_stderr_bytes)

    def run(
        self,
        argv,
        *,
        timeout: float | None = None,
        cwd=None,
        env=None,
        on_stderr_line: Callable[[str], None] | None = None,
    ) -> ProcessResult:
        """Runs ``argv`` to completion, or stops it.

        Never a shell, and stdin is DEVNULL: an owned process that waits for input
        nobody intends to send is indistinguishable from a hung one.

        Raises ``ProcessStartError`` if the child could not be started,
        ``ProcessTimeout`` if ``timeout`` passed, and ``ProcessCancelled`` if
        ``cancel_requested`` answered true. The last two are raised only after the group
        has been stopped, the leader reaped and the readers joined. If the tree cannot
        be made to stop — ownership failed to attach, a group member survives the kill
        window, or the job object refuses termination — ``ProcessError`` is raised
        instead of whatever the run was about to report, because a result, a
        cancellation and a timeout all claim execution stopped.
        """
        command = _validated_argv(argv)
        limit = _validated_timeout(timeout)
        started = time.monotonic()
        tree = _process_tree()
        try:
            popen_kwargs = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "cwd": cwd,
                "env": env,
                "shell": False,
                "close_fds": True,
            }
            popen_kwargs.update(tree.popen_kwargs())
            try:
                proc = subprocess.Popen(command, **popen_kwargs)
            except OSError as exc:
                raise ProcessStartError(_start_message(command[0])) from exc

            readers = ()
            threads = ()
            deadline = None if limit is None else started + limit
            stopped = None
            try:
                # Ownership attaches inside the cleanup guard below: an attach that
                # fails must still stop and reap the child it was just handed, never
                # leave it running unowned.
                tree.attach(proc)
                readers = (
                    _PipeReader(proc.stdout, self.max_stdout_bytes, keep="head"),
                    _PipeReader(
                        proc.stderr,
                        self.max_stderr_bytes,
                        keep="tail",
                        on_line=on_stderr_line,
                    ),
                )
                threads = [
                    threading.Thread(target=reader.drain, daemon=True,
                                     name="tvh-process-output")
                    for reader in readers
                ]
                for thread in threads:
                    thread.start()

                pause = threading.Event()
                while proc.poll() is None:
                    if self._cancellation_wanted():
                        stopped = "cancelled"
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        stopped = "timeout"
                        break
                    pause.wait(max(0.001, self.poll_seconds))
                if stopped is not None:
                    tree.request_stop(proc, self.grace_seconds, self.poll_seconds)
                returncode = proc.wait()
            finally:
                # Whatever happened above, nothing here may leave a child behind,
                # and a tree that survives cleanup is never reported as stopped.
                stop_error: ProcessError | None = None
                if proc.poll() is None:
                    try:
                        tree.request_stop(proc, self.grace_seconds, self.poll_seconds)
                    except ProcessError as exc:
                        stop_error = exc
                with contextlib.suppress(OSError):
                    proc.wait()
                try:
                    tree.kill_stragglers(proc)
                except ProcessError as exc:
                    if stop_error is None:
                        stop_error = exc
                for thread in threads:
                    thread.join()
                if stop_error is not None:
                    raise stop_error

            seconds = time.monotonic() - started
            stderr_text = readers[1].text
            if stopped == "cancelled":
                raise ProcessCancelled(
                    "%s was cancelled." % _name(command[0]), stderr_text, seconds
                )
            if stopped == "timeout":
                raise ProcessTimeout(
                    "%s did not finish within %g seconds."
                    % (_name(command[0]), limit),
                    stderr_text,
                    seconds,
                )
            return ProcessResult(
                argv=command,
                returncode=returncode,
                stdout=readers[0].text,
                stderr=stderr_text,
                stdout_truncated=readers[0].truncated,
                stderr_truncated=readers[1].truncated,
                seconds=seconds,
            )
        finally:
            tree.close()

    def _cancellation_wanted(self) -> bool:
        if self.cancel_requested is None:
            return False
        return bool(self.cancel_requested())


# ---------------------------------------------------------------- validation helpers


def _validated_argv(argv) -> tuple[str, ...]:
    """A non-empty list or tuple of str, and nothing else. Never a string to split."""
    if isinstance(argv, (str, bytes)) or not isinstance(argv, (list, tuple)):
        raise ValueError("A command must be a non-empty list or tuple of strings.")
    if not argv:
        raise ValueError("A command must name an executable.")
    if any(not isinstance(part, str) for part in argv):
        raise ValueError("Every part of a command must be a string.")
    return tuple(argv)


def _validated_timeout(timeout) -> float | None:
    if timeout is None:
        return None
    if not isinstance(timeout, (int, float)):
        raise ValueError("A process timeout must be a positive number or None.")
    value = float(timeout)
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError("A process timeout must be a positive finite number or None.")
    return value


def _name(executable: str) -> str:
    """The base name only: a message is not where a media path belongs."""
    return os.path.basename(executable.rstrip("/\\")) or "The process"


def _start_message(executable: str) -> str:
    return "%s could not be started." % _name(executable)
