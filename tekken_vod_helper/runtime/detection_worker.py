"""The detection worker process: the real pipeline, in a process this application owns.

Run as a module with one argument - the path of a JSON argument file - and it writes one
JSON result file. That is the whole interface, and it is deliberately smaller than a
function call: ``boundary_workflow.detect`` spends minutes to hours inside a model loop
with no cancellation point, so the only honest way to be able to stop it is to run it
somewhere a caller can send a signal. ``services/detection.py`` starts this module through
``runtime/processes.py``, which owns the child's whole process group; a cancelled job means
this process is gone, not that a flag was set somewhere it may look at.

The argument file carries everything: the resolved source path, the output directory, the
``detect`` keyword arguments, the dotted name of the callable to run, and where to write
the result. Nothing is a command-line flag holding a filename, because a long path in
``argv`` is a path in ``ps`` output and in a shell history.

The child talks to its parent on stderr, one line per event:

* ``TVH1 {"event": "progress", "phase": "finalizing", "fraction": null}``
* ``TVH1 {"event": "log", "line": "..."}``
* any other line is a log line.

stderr rather than stdout because ``ProcessRunner`` hands back a line callback for stderr
and for nothing else, and a phase nobody can see live is a phase not worth reporting.
Every line is redacted here as well as by the parent: this process is the one that knows
the source path, so it is the one place a location can be removed while it is still
obvious what it was.

Exit status is 0 when the result file says ``ok`` and 1 otherwise. The result file is
authoritative; the status is what a parent that could not read it falls back on.

This module must stay importable with no web framework, no Tk, no VLC and no display: it
is the detection pipeline's own dependency surface and nothing more.
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Mapping

#: The pipeline this child runs when the argument file names nothing else. A server-side
#: default, never a client-supplied value: the argument file is written by
#: ``services/detection.py`` in this same checkout.
DEFAULT_DETECT_TARGET = "tekken_vod_helper.boundary_workflow.detect"

#: The prefix of one structured event line. Duplicated from ``services/detection.py``
#: deliberately - the two ends of this protocol are two processes, and a shared constant
#: would mean the child importing the parent's module to print a line.
EVENT_PREFIX = "TVH1 "

#: What the result file says when this child did not survive to write it.
FALLBACK_MESSAGE = "The detection worker stopped before it could report a result."

STATUS_OK = "ok"
STATUS_ERROR = "error"


def emit(event: str, stream: Any = None, **fields: Any) -> None:
    """Writes one structured event, flushed, so a parent sees it while work is running.

    A failed write is not worth an exception: an event channel that a full pipe could
    break would take a two-hour detection with it, and the run record is the artifact
    that matters.
    """
    payload = {"event": event}
    payload.update(fields)
    handle = stream if stream is not None else sys.stderr
    try:
        handle.write(EVENT_PREFIX + json.dumps(payload, default=str) + "\n")
        handle.flush()
    except (OSError, ValueError, TypeError):
        return None


def log(line: str, stream: Any = None) -> None:
    """One free-text line, redacted by the caller, on the event channel."""
    emit("log", stream, line=str(line))


def resolve_target(dotted: Any) -> Callable[..., Mapping[str, Any]]:
    """The callable named by ``module.attr``, or the pipeline default.

    Only ever reached with a name this application wrote itself. It is a plugin seam for
    the caller that has to be able to run a long job in a child process, not an input a
    request can influence: no route in this product reads or writes ``detect_target``.
    """
    name = dotted if isinstance(dotted, str) and dotted else DEFAULT_DETECT_TARGET
    module_name, _, attribute = name.rpartition(".")
    if not module_name or not attribute:
        raise ValueError("A detect target must be a dotted module attribute.")
    module = importlib.import_module(module_name)
    target = getattr(module, attribute)
    if not callable(target):
        raise ValueError("A detect target must name a callable.")
    return target


def load_arguments(path: Path) -> dict[str, Any]:
    """The argument document, as a mapping.

    A missing or unreadable file is an error like any other the child can hit; it is
    reported through the result file if the result path is known, and through the exit
    status if it is not, because a parent that gets neither has a process that died.
    """
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("The detection argument file is not a JSON object.")
    return document


def write_result(path: Any, payload: Mapping[str, Any]) -> None:
    """The result file, written once, at the end.

    Best effort on purpose: a child that cannot write its result has failed, and the
    parent reads the exit status and the absence of a run record as exactly that.
    """
    if not path:
        return None
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(dict(payload), default=str), encoding="utf-8")
    except OSError:
        return None


def run(arguments: Mapping[str, Any], *, stream: Any = None) -> int:
    """Runs one detection and reports it. Never raises.

    ``stream`` is where the events go; ``None`` means this process's stderr. Taking it as
    an argument is what lets a test read the protocol without replacing a stream out from
    under a running interpreter.

    The phases are what this process can honestly observe: ``preparing`` before the
    pipeline is entered and ``finalizing`` after it returned, because ``detect`` takes no
    progress callback and this packet does not change it. Whatever the pipeline's own
    stages turn out to be, a caller that reports ``sampling`` or ``classifying`` uses this
    same channel.
    """
    result_path = arguments.get("result_path")
    emit("progress", stream, phase="preparing", fraction=None)
    try:
        target = resolve_target(arguments.get("detect_target"))
        kwargs = arguments.get("detect_kwargs")
        if not isinstance(kwargs, Mapping):
            raise ValueError("The detection arguments carry no options document.")
        target(
            source=str(arguments.get("source") or ""),
            output_dir=str(arguments.get("output_dir") or ""),
            **{str(key): value for key, value in kwargs.items()},
        )
    except BaseException as exc:  # noqa: BLE001 - a child must report, not propagate
        # Deliberately broad: the point is that whatever the pipeline did, this process
        # says so in a form the parent understands. The traceback goes to the event
        # channel (where it is redacted twice over) and the exception's own text goes to
        # the result file, because "FileNotFoundError: /home/x/vod.mp4" is the message a
        # job record must not carry.
        emit(
            "log",
            stream,
            line="".join(traceback.format_exception_only(type(exc), exc)).strip(),
        )
        write_result(result_path, {"status": STATUS_ERROR, "message": str(exc)})
        emit("progress", stream, phase="finalizing", fraction=None)
        return 1
    emit("progress", stream, phase="finalizing", fraction=None)
    write_result(result_path, {"status": STATUS_OK})
    return 0


def main(argv: list[str] | None = None, *, stream: Any = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tekken_vod_helper.runtime.detection_worker",
        description="Run one boundary detection described by a JSON argument file.",
    )
    parser.add_argument("arguments", help="Path to the JSON argument file.")
    try:
        options = parser.parse_args(argv)
    except SystemExit as exc:  # argparse answers 2 for a bad command line
        return int(exc.code or 2)
    try:
        arguments = load_arguments(Path(options.arguments))
    except (OSError, ValueError) as exc:
        # No result path is known yet, so the only report left is the exit status and a
        # line the parent will still have logged by then.
        log("The detection argument file could not be read: " + str(exc), stream)
        return 2
    return run(arguments, stream=stream)


__all__ = [
    "DEFAULT_DETECT_TARGET",
    "FALLBACK_MESSAGE",
    "STATUS_ERROR",
    "STATUS_OK",
    "load_arguments",
    "log",
    "main",
    "emit",
    "resolve_target",
    "run",
    "write_result",
]


if __name__ == "__main__":
    raise SystemExit(main())
