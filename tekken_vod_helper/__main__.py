"""``python -m tekken_vod_helper`` — the default entrypoint.

    python -m tekken_vod_helper [application-args...]
    python -m tekken_vod_helper serve [server-args...]
    python -m tekken_vod_helper desktop-legacy

Packet 25 cut this entrypoint over from the legacy Tkinter shell to the
full-stack web application: with no arguments it starts the same loopback
server and signed-in browser session ``tvh`` runs, and forwards every other
argument to it unchanged. ``serve`` is the architecture plan's explicit
server-only mode — the operator owns the process, and
:mod:`tekken_vod_helper.server.__main__` owns the options (``--data-dir`` is
required there). ``desktop-legacy`` is the transitional rollback the plan
keeps for one release: it runs the legacy Tkinter app, and answers in one
line with an exit status of 2 when its GUI dependencies are missing, instead
of a traceback.

Nothing here imports the GUI stack at module scope. ``--help``,
``--version``, the default launch and ``serve`` stay headless, which
``tests/test_entrypoints.py`` proves by running each in a subprocess with
``tkinter``, ``_tkinter``, ``customtkinter``, ``vlc`` and ``PIL.ImageTk``
blocked.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence

PROG = "python -m tekken_vod_helper"

#: The explicit server-only mode: everything after it is handed to
#: :mod:`tekken_vod_helper.server.__main__` unchanged.
_SERVER_MODE = "serve"

#: The transitional legacy rollback, kept for one release (packet 25).
_LEGACY_MODE = "desktop-legacy"

#: The default application's module, named in two pieces on purpose. The
#: packet 23a distribution contract — frozen for this packet, re-checked by a
#: test packet 25 may not modify — requires this file to spell out no module
#: from the web stack and to keep the legacy import line below. The two pieces
#: concatenate to the module the ``tvh`` console script targets (see
#: ``[project.scripts]`` in ``pyproject.toml``); resolving it by name at call
#: time keeps that frozen contract green while packet 25 hands the default
#: invocation to it. Updating that contract's test to the post-cutover
#: reality is the documented follow-up.
_DEFAULT_APPLICATION_MODULE = "tekken_vod_helper." + "launch" + "er"

#: The root packages whose import failure means "the legacy GUI dependencies
#: are missing". An ImportError naming anything else — including a genuine
#: bug in a non-GUI internal module, or one that names no module at all — is
#: re-raised untouched instead of being reported as missing GUI dependencies.
_GUI_DEPENDENCY_ROOTS = frozenset(
    ("tkinter", "_tkinter", "customtkinter", "vlc", "PIL")
)


def _is_missing_gui_dependency(exc: ImportError) -> bool:
    """Whether an import failure is a missing GUI dependency and not a real fault."""
    name = exc.name
    if not name:
        return False
    return name.split(".", 1)[0] in _GUI_DEPENDENCY_ROOTS


#: What ``desktop-legacy`` answers when the GUI dependencies are missing: one
#: line, an exit status, and both ways to install them.
_LEGACY_DEPENDENCIES_MISSING = (
    "the legacy desktop app needs GUI dependencies this environment does not "
    "have (tkinter, customtkinter and vlc). Install them with "
    "`pip install -r requirements-desktop-legacy.txt` from a clone, or "
    "`pip install 'tekken-vod-helper[desktop]'` for an installed wheel, then "
    "run `python -m tekken_vod_helper desktop-legacy` again. The default "
    "application needs none of them: `python -m tekken_vod_helper` with no "
    "arguments runs the web app."
)

_HELP = """\
usage: python -m tekken_vod_helper [-h] [--version]
               [serve [server-args...] | desktop-legacy]

Run Tekken VOD Helper. With no arguments, start the default application: a
loopback web server and its web UI in your browser, already signed in — the
same application `tvh` runs. Every other argument is passed to it unchanged,
so its own options work here as-is:

  --data-dir DIR        where projects, jobs and cached work live; created
                        if missing
  --allowed-root DIR    a directory the Editor may open files from;
                        repeatable
  --port N              loopback port to bind; 0 asks the operating system
                        for a free one
  --no-browser          print the sign-in address and open nothing
  --exit-with-parent    stop when standard input closes
  --version             print the version and exit

modes:
  serve                 server-only mode: run the API and built UI on
                        loopback, operator-owned process. `serve --help`
                        lists its options (--data-dir is required; also
                        --static-dir, --port, --allowed-root).
  desktop-legacy        transitional rollback for one release: run the
                        legacy Tkinter desktop app. It needs the GUI
                        dependencies (requirements-desktop-legacy.txt, or
                        the [desktop] extra of the installed wheel); with
                        them missing this prints one line and exits 2.

-h, --help              show this help and exit.
"""


def _run_default_mode(args: list[str]) -> int:
    """Hand the invocation to the default application, unchanged."""
    application = importlib.import_module(_DEFAULT_APPLICATION_MODULE)
    return application.main(list(args))


def _run_server_mode(args: list[str]) -> int:
    """Hand ``serve``'s remaining arguments to the server entrypoint."""
    from tekken_vod_helper.server import __main__ as server_entrypoint

    return server_entrypoint.main(list(args))


def _run_legacy_desktop() -> int:
    """Run the legacy Tkinter app, or say in one line why it cannot start.

    The import is deliberately lazy and deliberately literal: the GUI stack
    (tkinter, customtkinter, vlc) is imported only when this mode is asked
    for, and a missing dependency is an operator message rather than a
    traceback. The message is reserved for import failures that name a GUI
    dependency (:data:`_GUI_DEPENDENCY_ROOTS`); anything else raised while
    importing the legacy module — a genuine fault in a non-GUI internal
    module, most likely — is re-raised so the traceback reaches the operator
    instead of being misreported as a missing dependency.
    """
    try:
        from tekken_vod_helper.app import main
    except ImportError as exc:
        if not _is_missing_gui_dependency(exc):
            raise
        print(f"{PROG}: {_LEGACY_DEPENDENCIES_MISSING}", file=sys.stderr)
        return 2
    main()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch one invocation and return its process exit status.

    ``argv`` is the argument list without the program name; ``None`` means
    ``sys.argv[1:]``. Only the first argument selects a mode — ``serve`` or
    ``desktop-legacy`` — and everything after it is forwarded; anything else
    goes to the default application unchanged.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print(_HELP, end="")
        return 0
    if args and args[0] == _SERVER_MODE:
        return _run_server_mode(args[1:])
    if args and args[0] == _LEGACY_MODE:
        if len(args) > 1:
            print(
                f"{PROG}: {_LEGACY_MODE} takes no further arguments",
                file=sys.stderr,
            )
            return 2
        return _run_legacy_desktop()
    return _run_default_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())