"""``tvh`` — start the app on loopback and open the built web UI already signed in.

    tvh [--data-dir DIR] [--allowed-root DIR]... [--port N] [--no-browser]

This is the packaged entry point (packet 23a): the same application as
``python -m tekken_vod_helper.server``, with the three things an operator should not have
to know. The data directory is created instead of demanded, the built UI is found by
asking :mod:`tekken_vod_helper.resources` rather than passing a path, and the file roots
default to the home directory so the Editor can open a recording without a command line.
The host is not one of those things: it is loopback, from
:mod:`tekken_vod_helper.server.__main__`, for the same reason that module has no host
option — a non-loopback bind must refuse to start until operator authentication exists.

The one line this prints is a signed-in address carrying a single-use credential, so
printing it at all is a design decision rather than a convenience, and it is bounded by
three rules. It is printed only once, it is printed only after the socket is listening
(which is why :func:`_run_server` announces through a callback instead of letting the
caller guess), and the credential never reaches the access log, which is what
:func:`~tekken_vod_helper.server.__main__.install_access_log_filter` is for. Nothing else
in this module writes it.

``browser_opener`` and ``serve`` are keyword-only injections: a test drives the whole
option surface without opening a browser or a socket, and the one thing they replace is
never faked in production.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn

from . import __version__, resources
from .ffmpeg_tools import resolve_tool
from .server.__main__ import DEFAULT_PORT, HOST, RELOAD, install_access_log_filter
from .server.app import BOOTSTRAP_PATH, ServerSettings, StartupError, create_app

#: The program name, used in the help and in every message: an operator reading
#: ``tvh: ...`` in a scrollback knows which of the two entry points complained.
PROG = "tvh"

#: The per-OS location of the data directory is a promise made in ``docs/install.md``,
#: so it is deliberately not echoed into the help text of an option nobody has to set.
UI_NOT_BUILT = (
    "the built web UI is not here. Build it with `npm ci` and `npm run build` in "
    "frontend/, or install a release wheel, which carries it"
)

#: What the operator has to install alongside the app, and the page that says how.
MEDIA_TOOLS = ("ffmpeg", "ffprobe")
MEDIA_MISSING = (
    "{missing} not found. Clipping and playback need it; see docs/install.md for "
    "how to install it on your system. Continuing without it."
)

#: The environment variable the desktop shell hands this run's native-grant key through:
#: the shell generates a fresh key on every launch and passes it only in the spawn
#: environment, and nothing else carries it. Popped on the way in — before the application
#: is built and before anything this process could start — so no child (FFmpeg included)
#: inherits it, and the native-grant route exists only for the run that was handed the key.
SHELL_GRANT_KEY_ENV = "TVH_SHELL_GRANT_KEY"

#: A browser that will not open is a convenience that failed, not a server that did.
BROWSER_FAILED = (
    "no browser could be opened. Open the address printed above in one to sign in; "
    "the server is running either way."
)


class LauncherError(Exception):
    """A startup problem the operator can fix by reading the message.

    How a failed startup is reported: one line, an exit status, no traceback. The status
    is 2 because that is what the server entry point already answers for settings that
    cannot produce a serving application.
    """

    def __init__(self, message: str, status: int = 2) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ServerHandle:
    """One listening server, as seen by whoever has to tell the operator about it."""

    host: str
    port: int
    shutdown: Callable[[], None]


#: The callback a server implementation calls once, after the socket is listening.
ReadyCallback = Callable[[ServerHandle], None]

#: A server: bind, announce, block until stopped, return.
Serve = Callable[[Any, str, int, ReadyCallback], None]

#: A browser opener: takes the URL, answers whether it got there.
BrowserOpener = Callable[[str,], object]

#: uvicorn sets ``started`` at the end of its own startup. Polling it is how the
#: credential line follows that moment instead of preceding it; the timeout exists so a
#: startup that never finishes is an error line rather than a silent hang.
READY_POLL_SECONDS = 0.01
STARTUP_TIMEOUT_SECONDS = 60.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Run Tekken VOD Helper: a local server on loopback, and its web UI in "
            "your browser, already signed in."
        ),
    )
    parser.add_argument(
        "--data-dir",
        metavar="DIR",
        default=None,
        help="directory for projects, jobs and cached work; created if missing "
        "(default: the per-OS application data directory, see docs/install.md)",
    )
    parser.add_argument(
        "--allowed-root",
        dest="allowed_roots",
        action="append",
        metavar="DIR",
        default=None,
        help="a directory the Editor may open files from; repeatable, and a repeat "
        "replaces the default rather than adding to it (default: the home directory)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="loopback port to bind (default: 0, which asks the operating system "
        "for a free one)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="print the sign-in address and serve, but open nothing",
    )
    parser.add_argument(
        "--exit-with-parent",
        action="store_true",
        help="stop when standard input closes; the desktop app holds a pipe open for its "
        "whole life, so the server goes when the app goes, however the app went",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="print the package version and exit",
    )
    return parser


def missing_media_tools() -> list[str]:
    """The media tools this machine does not have, the way the app itself looks.

    The lookup is :func:`tekken_vod_helper.ffmpeg_tools.resolve_tool` with nothing
    configured, which is also what the app does before it has settings: ``PATH``, then
    the interpreter and bundle directories.
    """
    return [name for name in MEDIA_TOOLS if resolve_tool("", name) is None]


def _prepare_data_dir(value: str | None) -> Path:
    """The data directory, created. ``create_app`` requires an existing one."""
    path = resources.default_data_dir() if value is None else Path(value).expanduser()
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LauncherError(f"the data directory could not be created: {exc}") from exc
    return path


def _prepare_allowed_roots(values: Sequence[str] | None) -> tuple[Path, ...]:
    """Where file registration may reach.

    Without an option the whole home directory is offered, which is what makes the
    Editor usable from a fresh install: the alternative is a server that cannot open a
    video until the operator finds the flag. It is a real consequence and it is why
    ``--allowed-root`` exists — narrow it to the folders with recordings in them.
    Running two ``tvh`` against one data directory is unsupported (see the progress
    entry): the file roots are not the dangerous part, the job lane is.
    """
    roots = [Path(value).expanduser() for value in (values or ())] or [Path.home()]
    unusable = [str(root) for root in roots if not root.is_dir()]
    if unusable:
        raise LauncherError(
            "an allowed file root is not an existing directory: " + ", ".join(unusable)
        )
    return tuple(roots)


def _pop_shell_grant_key() -> str | None:
    """This run's native-grant key, taken out of the environment; ``None`` when unset.

    The shell spawns ``tvh`` with ``TVH_SHELL_GRANT_KEY`` in the environment and nothing
    else carrying it. Reading it here — before the application is built and before
    anything else this process could start — and removing it is what keeps the key out of
    every child process the backend spawns (FFmpeg included) and out of any environment
    dump. A blank value is no key: the route stays absent rather than answering to a
    blank.
    """
    value = os.environ.pop(SHELL_GRANT_KEY_ENV, None)
    return value if value else None


def _build_app(args: argparse.Namespace) -> Any:
    """The application this run serves, or the reason it cannot exist.

    Ordered so a run that cannot serve anything creates nothing: the missing build and
    an unusable file root are both reported before the data directory is made. The media
    warning sits last because it is advisory and everything else in here is fatal.
    """
    web = resources.web_dir()
    if web is None:
        raise LauncherError(UI_NOT_BUILT)
    roots = _prepare_allowed_roots(args.allowed_roots)
    settings = ServerSettings(
        data_dir=_prepare_data_dir(args.data_dir),
        static_dir=web,
        allowed_roots=roots,
        shell_grant_key=_pop_shell_grant_key(),
    )
    _warn_without_media()
    return create_app(settings)


def _open_in_browser(url: str, opener: BrowserOpener) -> None:
    """Opens the URL, and says so in one line if it could not.

    Everything a failed browser looks like is catchable here — no browser configured,
    no display attached, a browser binary that is not there — and none of it says
    anything about the server, which is up and serving. The broad catch is the point:
    an exception that escapes this function would take the process down with it.
    """
    try:
        opened = bool(opener(url))
    except Exception:
        opened = False
    if not opened:
        print(f"{PROG}: {BROWSER_FAILED}", file=sys.stderr)


def _exit_with_parent(ready: ReadyCallback, pipe: Any) -> ReadyCallback:
    """Wraps ``ready`` so the server also stops once ``pipe`` reaches end of file.

    The desktop shell stops this process on quit, but a shell that is killed, or that
    crashes, never gets to. Its end of this pipe closes whatever happened to it, so
    reading to end of file is the one signal that survives every way a parent can die,
    on every platform. Without it the server, and the overlay listener on its fixed
    port, outlive the app.
    """

    def wrapped(handle: ServerHandle) -> None:
        ready(handle)

        def watch() -> None:
            try:
                while pipe.read(4096):
                    pass
            except (OSError, ValueError):
                pass
            handle.shutdown()

        threading.Thread(target=watch, name="tvh-parent-watch", daemon=True).start()

    return wrapped


def _announcer(
    app: Any, browser_opener: BrowserOpener | None
) -> ReadyCallback:
    """The callback that reports a listening server, once.

    The credential is read off the application instance here and nowhere else, and the
    URL it is assembled into is the URL the browser is given, so what the operator reads
    and what the launcher tries to open cannot disagree.
    """
    token = app.state.bootstrap_token

    def ready(handle: ServerHandle) -> None:
        url = f"http://{handle.host}:{handle.port}{BOOTSTRAP_PATH}?token={token}"
        print(f"open: {url}", flush=True)
        if browser_opener is not None:
            _open_in_browser(url, browser_opener)

    return ready


@contextlib.contextmanager
def _quiet_termination():
    """Owns SIGINT and SIGTERM for the life of the server, and reports nothing.

    uvicorn turns the first of either into an orderly shutdown; on its way out it
    restores the handlers it found and re-raises the signal, which is right for a process
    manager that wants to see exit-by-signal and wrong here, where stopping because you
    were asked is a success. So the handlers it finds and restores are these, and ``tvh``
    returns 0. A second Ctrl+C still forces the shutdown, because uvicorn sees that one
    itself.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def ignore(_signum: int, _frame: Any) -> None:
        return None

    saved = {
        sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    for sig in saved:
        signal.signal(sig, ignore)
    try:
        yield
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def _run_server(
    app: Any, host: str, port: int, on_ready: ReadyCallback
) -> None:
    """Serves ``app`` until asked to stop, announcing once the socket is listening.

    The socket is bound here and handed to uvicorn rather than being opened by it, for
    two reasons that are the same reason: the port is not known until it exists, and the
    operator must not be told to open an address before something is listening on it.
    ``server.__main__.WORKERS`` is 1, and one process is what a directly driven
    ``uvicorn.Server`` already is — there is no supervisor here to hand a worker to.
    """
    config = uvicorn.Config(
        app, host=host, port=port, log_level="info", access_log=True, reload=RELOAD
    )
    # Loaded before binding so this is uvicorn's own failure report on a busy port
    # (one line, exit 1) and so its logging configuration is in place for the messages
    # around the bind.
    config.load()
    sock = config.bind_socket()
    server = uvicorn.Server(config)
    bound_port = int(sock.getsockname()[1])

    async def _serve() -> None:
        serving = asyncio.ensure_future(server.serve(sockets=[sock]))
        try:
            deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
            while not server.started:
                if serving.done():
                    # A startup failure is already an exception; do not wait it out.
                    serving.result()
                    return
                if time.monotonic() > deadline:
                    raise LauncherError(
                        f"the server did not finish starting within {STARTUP_TIMEOUT_SECONDS:g}s"
                    )
                await asyncio.sleep(READY_POLL_SECONDS)
            on_ready(
                ServerHandle(
                    host=host,
                    port=bound_port,
                    shutdown=_stopper(server),
                )
            )
            await serving
        finally:
            if not serving.done():
                serving.cancel()
                with contextlib.suppress(BaseException):
                    await serving

    try:
        with _quiet_termination():
            asyncio.run(_serve(), loop_factory=config.get_loop_factory())
    finally:
        sock.close()


def _stopper(server: Any) -> Callable[[], None]:
    """Requests the orderly shutdown a signal would have requested."""

    def stop() -> None:
        server.should_exit = True

    return stop


def _warn_without_media() -> None:
    missing = missing_media_tools()
    if missing:
        print(
            f"{PROG}: {MEDIA_MISSING.format(missing=' and '.join(missing))}",
            file=sys.stderr,
        )


def main(
    argv: Sequence[str] | None = None,
    *,
    browser_opener: BrowserOpener | None = None,
    serve: Serve | None = None,
    parent_pipe: Any = None,
) -> int:
    """Runs ``tvh``. Returns the process exit status; blocks until stopped."""
    args = build_parser().parse_args(argv)
    if args.version:
        print(__version__)
        return 0

    run = _run_server if serve is None else serve
    opener = None if args.no_browser else (
        webbrowser.open if browser_opener is None else browser_opener
    )

    try:
        app = _build_app(args)
        # Before the socket opens: uvicorn configures its logging when the server starts
        # and leaves filters already on a logger alone, so this is the last moment at
        # which the credential can be kept out of the access log.
        install_access_log_filter()
        ready = _announcer(app, opener)
        if args.exit_with_parent:
            ready = _exit_with_parent(
                ready, sys.stdin.buffer if parent_pipe is None else parent_pipe
            )
        run(app, HOST, args.port, ready)
    except LauncherError as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return exc.status
    except StartupError as exc:
        # Already a one-line report of an unusable path; the status matches the other
        # entry point, which answers the same failure with 2.
        print(f"{PROG}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
