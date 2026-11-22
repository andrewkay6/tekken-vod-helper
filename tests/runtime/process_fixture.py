#!/usr/bin/env python3
"""A small harmless child process for :mod:`tests.runtime.test_processes`.

Everything the process-runner contract needs to observe is reproducible here without
network, media, ffmpeg or a display: fixed byte-count output on either stream, an exit
code, stderr lines, a SIGTERM this process refuses to honor, a sleep long enough to be
cancelled or timed out, and a grandchild that stays in the same process group.

Run it with ``sys.executable`` and the flags below. Every flag is optional; the default
behaviour is "print nothing, exit 0".

``--pid-file FILE``
    Write this process's own pid to ``FILE`` **last**, after the SIGTERM handler is
    installed, the output is flushed and any grandchild has reported itself. A test that
    sees this file therefore knows the process is in the state the test meant to create,
    which is what lets it assert "the tree was alive when the runner stopped it" instead
    of hoping a race landed its way.
``--stdout-bytes N`` / ``--stderr-bytes N``
    Write exactly ``N`` bytes to stdout / stderr, with a first-line and a last-line
    marker, so a truncated capture shows which end survived.
``--stdout-text TEXT``
    Print ``TEXT`` to stdout.
``--stderr-lines N``
    Write ``N`` complete ``line <i>`` lines to stderr, flushing each one, so a callback
    order test sees all of them even when the process is killed next.
``--stderr-long-line N``
    Write one stderr line of ``N`` ``L`` characters, terminated by a newline unless
    ``--stderr-no-newline`` is also given — which is how a arbitrarily large
    *unterminated* line is reproducible for the callback-buffer checks.
``--stderr-wide-line N``
    Write one complete stderr line of ``N`` characters that take three bytes each in
    UTF-8, so a byte-bounded prefix and a character-bounded one disagree.
``--stderr-tail TEXT`` with ``--stderr-no-newline``
    Write ``TEXT`` to stderr, with or without the closing newline. The no-newline case is
    the incomplete final line a line callback must not report.
``--bad-utf8``
    Write bytes that are not valid UTF-8 to both streams.
``--ignore-term`` with ``--term-file FILE``
    Install a SIGTERM handler that appends ``term`` to ``FILE`` and keeps running: only
    SIGKILL stops this process.
``--sleep SECONDS``
    Stand still, which is what makes a cancellation or a timeout observable.
``--grandchild FILE``
    Spawn a child of ours in the same process group and do not continue until that
    grandchild has written its own pid to ``FILE``. Its streams go to DEVNULL so a
    leftover grandchild cannot hold our pipes open: the test then fails on "still
    running" instead of hanging.
``--exit CODE``
    Exit with ``CODE``.
``--argv-file FILE`` with ``--extra A B C``
    Write the extra arguments one per line, so a test can prove an argument containing
    shell metacharacters reached the child unchanged.
``--fd0-file FILE`` / ``--cwd-file FILE`` / ``--env-file FILE --env NAME``
    Report ``/proc/self/fd/0``, the working directory and one environment variable.
"""

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

#: Sleeps long enough that no honest test waits for it to finish by itself.
LONG_SLEEP = 120.0


def _payload(first: str, total: int) -> bytes:
    """Exactly ``total`` bytes whose first and last lines name their own stream."""
    head = ("FIRST-%s\n" % first).encode("utf-8")
    tail = ("LAST-%s\n" % first).encode("utf-8")
    if len(head) + len(tail) >= total:
        return (head + tail)[:total]
    pattern = b"0123456789abcdef"
    middle = total - len(head) - len(tail)
    filler = (pattern * (middle // len(pattern) + 1))[:middle]
    return head + filler + tail


def _write(path: str, text: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _wait_for_file(path: Path, timeout: float = 20.0) -> bool:
    """Bounded wait so the grandchild exists before this process goes quiet."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if path.read_text(encoding="utf-8").strip():
                return True
        except OSError:
            pass
        time.sleep(0.01)
    return False


def _spawn_grandchild(pid_file: str) -> None:
    """Start a process in *our* process group and wait until it reports its pid."""
    target = Path(pid_file)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    subprocess.Popen(
        [
            sys.executable,
            os.path.abspath(__file__),
            "--grandchild-pid-file",
            str(target),
            "--sleep",
            str(LONG_SLEEP),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_for_file(target)


def _install_term_handler(record: str | None) -> None:
    def handler(signum, frame):  # noqa: ARG001 - the signature signal handlers need
        if record:
            with open(record, "a", encoding="utf-8") as handle:
                handle.write("term\n")
        return None

    signal.signal(signal.SIGTERM, handler)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--pid-file")
    parser.add_argument("--grandchild-pid-file")
    parser.add_argument("--grandchild")
    parser.add_argument("--stdout-bytes", type=int)
    parser.add_argument("--stderr-bytes", type=int)
    parser.add_argument("--stdout-text")
    parser.add_argument("--stderr-lines", type=int)
    parser.add_argument("--stderr-long-line", type=int)
    parser.add_argument("--stderr-wide-line", type=int)
    parser.add_argument("--stderr-tail")
    parser.add_argument("--stderr-no-newline", action="store_true")
    parser.add_argument("--bad-utf8", action="store_true")
    parser.add_argument("--ignore-term", action="store_true")
    parser.add_argument("--term-file")
    parser.add_argument("--sleep", type=float)
    parser.add_argument("--exit", type=int, default=0)
    parser.add_argument("--argv-file")
    parser.add_argument("--extra", nargs="*", default=[])
    parser.add_argument("--fd0-file")
    parser.add_argument("--cwd-file")
    parser.add_argument("--env-file")
    parser.add_argument("--env", default="TVH_FIXTURE_VAR")
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)

    if args.grandchild_pid_file:
        # This branch *is* the grandchild: it reports its own pid, then sleeps.
        _write(args.grandchild_pid_file, "%d\n" % os.getpid())

    if args.fd0_file:
        try:
            _write(args.fd0_file, os.readlink("/proc/self/fd/0"))
        except OSError as exc:
            _write(args.fd0_file, "error: %s" % exc)
    if args.cwd_file:
        _write(args.cwd_file, os.getcwd())
    if args.env_file:
        _write(args.env_file, os.environ.get(args.env, "<unset>"))
    if args.argv_file:
        _write(args.argv_file, "\n".join(args.extra))

    if args.stdout_text:
        print(args.stdout_text, flush=True)
    if args.stdout_bytes:
        sys.stdout.buffer.write(_payload("OUT", args.stdout_bytes))
        sys.stdout.buffer.flush()
    if args.stderr_bytes:
        sys.stderr.buffer.write(_payload("ERR", args.stderr_bytes))
        sys.stderr.buffer.flush()
    if args.stderr_lines:
        for index in range(1, args.stderr_lines + 1):
            sys.stderr.buffer.write(b"line %d\n" % index)
            sys.stderr.buffer.flush()
    if args.stderr_long_line:
        sys.stderr.buffer.write(b"L" * args.stderr_long_line)
        if not args.stderr_no_newline:
            sys.stderr.buffer.write(b"\n")
        sys.stderr.buffer.flush()
    if args.stderr_wide_line:
        sys.stderr.buffer.write(
            ("漢" * args.stderr_wide_line).encode("utf-8") + b"\n")
        sys.stderr.buffer.flush()
    if args.stderr_tail:
        sys.stderr.buffer.write(args.stderr_tail.encode("utf-8"))
        if not args.stderr_no_newline:
            sys.stderr.buffer.write(b"\n")
        sys.stderr.buffer.flush()
    if args.bad_utf8:
        # A stray continuation byte and an over-long sequence: neither is valid UTF-8.
        sys.stdout.buffer.write(b"out caf\xc3\xa9\x80\x81\n")
        sys.stdout.buffer.flush()
        sys.stderr.buffer.write(b"err na\xc3\xafve\xff\xfe\n")
        sys.stderr.buffer.flush()

    if args.ignore_term:
        _install_term_handler(args.term_file)
    if args.grandchild:
        _spawn_grandchild(args.grandchild)
    # Last, so a test that sees this file knows all of the above already happened.
    if args.pid_file:
        _write(args.pid_file, "%d\n" % os.getpid())

    if args.sleep:
        time.sleep(args.sleep)
    try:
        sys.stdout.buffer.flush()
        sys.stderr.buffer.flush()
    except (OSError, ValueError):
        pass
    return args.exit


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
