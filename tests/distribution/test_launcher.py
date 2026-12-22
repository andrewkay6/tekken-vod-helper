"""Packet 23a — the launcher: its options, the one credential line, and no assumptions.

The server half is replaced by a recording stand-in (``FakeServe``) that behaves like
:func:`tekken_vod_helper.launcher._run_server` on one point and is free on the rest: it
calls the ready callback when it is "listening", so the order the contract cares about —
nothing printed before the socket is up, exactly one line after it is — is observable, and
it hands back a port the way a bind on port 0 does. The application behind it is the real
factory over real temporary directories, because the launcher's whole job is wiring those
together.

Two tests reach further and run the real server: one in a thread, which is how the
shutdown callbacks are proved, and one in a child process writing to a pipe, which is how
"printed and flushed" and "SIGTERM exits 0" are proved. Neither opens a browser, and the
browser is injected everywhere else.

No test here touches the real home directory: ``HOME``/``USERPROFILE`` and
``XDG_DATA_HOME`` are pointed at the temporary one.

The web UI is a directory this module builds, and the ``web`` fixture that provides it is
autouse: a checkout has no ``frontend/dist`` until someone runs the frontend build, and
the release checks run this suite before they build it. A test that wants a different
answer from :func:`tekken_vod_helper.resources.web_dir` patches it in its own body, which
necessarily happens after the fixture has run.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from tekken_vod_helper import __version__, launcher, resources

#: The port the stand-in server "binds" when the operating system is asked for one.
FAKE_PORT = 54321

#: Whatever this suite pretends the built UI's id is.
BUILD_ID = "web-0123456789ab"

#: One printed line, and the only shape it is allowed to have.
OPEN_LINE = re.compile(
    r"\Aopen: (?P<url>http://127\.0\.0\.1:(?P<port>\d+)"
    r"/api/v1/session/bootstrap\?token=(?P<token>\S+))\Z"
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def build_web_ui(directory: Path) -> Path:
    """A built UI, as :func:`tekken_vod_helper.resources.web_dir` would report one."""
    web = directory / "_web"
    (web / "assets").mkdir(parents=True, exist_ok=True)
    (web / "index.html").write_text(
        '<!doctype html><script type="module" src="/assets/app.js"></script>\n',
        encoding="utf-8",
    )
    (web / "build.json").write_text(
        json.dumps({"build_id": BUILD_ID}), encoding="utf-8"
    )
    (web / "assets" / "app.js").write_text("console.log('ui')\n", encoding="utf-8")
    return web


class Console:
    """stdout/stderr that can be read *during* the run, remembering every read."""

    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys
        self.parts: list[Any] = []

    def take(self) -> Any:
        part = self._capsys.readouterr()
        self.parts.append(part)
        return part

    def text(self, stream: str) -> str:
        self.take()
        return "".join(getattr(part, stream) for part in self.parts)

    @property
    def out(self) -> str:
        return self.text("out")

    @property
    def err(self) -> str:
        return self.text("err")


class FakeServe:
    """The recording stand-in for the uvicorn half of a run."""

    def __init__(self, console: Console, bound_port: int = FAKE_PORT) -> None:
        self.console = console
        self.bound_port = bound_port
        self.calls: list[tuple[Any, str, int]] = []
        self.output_before_ready = ""
        self.handles: list[launcher.ServerHandle] = []
        self.stop_requests = 0

    def __call__(self, app: Any, host: str, port: int, on_ready) -> None:
        self.calls.append((app, host, port))
        # The console is read here, at the moment the socket would open: whatever the
        # launcher printed before this point was printed before anything was listening.
        self.output_before_ready = self.console.take().out
        handle = launcher.ServerHandle(
            host=host,
            port=self.bound_port if port == 0 else port,
            shutdown=self.stop,
        )
        self.handles.append(handle)
        on_ready(handle)

    def stop(self) -> None:
        self.stop_requests += 1


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private home and data home, on every platform's spelling of "home"."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(home_dir / "AppData" / "Local"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    return home_dir


@pytest.fixture(autouse=True)
def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A packaged web UI for every test, so none depends on a local frontend build.

    The launcher refuses to start without one, so a suite that left the resolution alone
    would pass only in a tree that happened to be built. Tests that are *about* the
    missing or malformed build override this in their own body.
    """
    directory = build_web_ui(tmp_path / "package")
    monkeypatch.setattr(resources, "web_dir", lambda *args, **kwargs: directory)
    return directory


@pytest.fixture(autouse=True)
def media_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """FFmpeg discovery has its own tests; as an autouse default it is not noise."""
    monkeypatch.setattr(launcher, "resolve_tool", lambda _c, name: f"/usr/bin/{name}")


@pytest.fixture
def console(capsys: pytest.CaptureFixture[str]) -> Console:
    return Console(capsys)


def run(
    argv: list[str], console: Console, **kwargs: Any
) -> tuple[int, FakeServe]:
    """Runs ``tvh`` against the stand-in server and returns its status."""
    serve = FakeServe(console, bound_port=kwargs.pop("bound_port", FAKE_PORT))
    status = launcher.main(argv, serve=serve, **kwargs)
    return status, serve


def open_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("open: ")]


def parsed_open_line(console: Console) -> re.Match[str]:
    lines = open_lines(console.out)
    assert len(lines) == 1, f"expected exactly one open line, got {lines!r}"
    match = OPEN_LINE.fullmatch(lines[0])
    assert match is not None, f"unexpected open line: {lines[0]!r}"
    return match


# --- the options that never reach the server ----------------------------------------


def test_version_prints_the_package_version_and_starts_nothing(
    console: Console, home: Path, tmp_path: Path
) -> None:
    status, serve = run(["--version"], console)
    assert status == 0
    assert console.out.splitlines() == [__version__]
    assert serve.calls == []
    assert list(home.rglob("*")) == []
    assert "token=" not in console.out + console.err


def test_help_names_every_option(console: Console) -> None:
    with pytest.raises(SystemExit) as exit_info:
        launcher.main(["--help"], serve=lambda *_: None)
    assert exit_info.value.code == 0
    help_text = console.out
    for option in ("--data-dir", "--allowed-root", "--port", "--no-browser", "--version"):
        assert option in help_text, option
    assert "token" not in help_text


# --- the paths a fresh install has opinions about -----------------------------------


def test_the_data_dir_is_created_in_the_platform_default_place(
    console: Console, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    status, _serve = run(["--no-browser"], console)
    assert status == 0
    assert (xdg / "tvh").is_dir()


def test_the_data_dir_default_without_xdg_is_the_posix_fallback(
    console: Console, home: Path
) -> None:
    status, _serve = run(["--no-browser"], console)
    assert status == 0
    assert (home / ".local" / "share" / "tvh").is_dir()


def test_the_data_dir_option_creates_missing_parents(
    console: Console, tmp_path: Path
) -> None:
    target = tmp_path / "volumes" / "tvh" / "data"
    status, _serve = run(["--no-browser", "--data-dir", str(target)], console)
    assert status == 0
    assert target.is_dir()


def test_without_an_allowed_root_the_home_directory_is_the_root(
    console: Console, home: Path
) -> None:
    status, serve = run(["--no-browser"], console)
    assert status == 0
    app = serve.calls[0][0]
    assert [root.label for root in app.state.file_grants.roots()] == [home.name]


def test_an_allowed_root_replaces_the_default_rather_than_joining_it(
    console: Console, home: Path, tmp_path: Path
) -> None:
    first = tmp_path / "videos"
    second = tmp_path / "captures"
    first.mkdir()
    second.mkdir()
    status, serve = run(
        ["--no-browser", "--allowed-root", str(first), "--allowed-root", str(second)],
        console,
    )
    assert status == 0
    labels = [root.label for root in serve.calls[0][0].state.file_grants.roots()]
    assert labels == ["videos", "captures"]
    assert home.name not in labels


def test_an_allowed_root_that_is_not_a_directory_fails_in_one_line(
    console: Console, home: Path, tmp_path: Path
) -> None:
    status, serve = run(["--no-browser", "--allowed-root", str(tmp_path / "nope")], console)
    assert status == 2
    assert serve.calls == []
    error = console.err
    assert len(error.splitlines()) == 1
    assert "not an existing directory" in error
    assert "Traceback" not in error
    assert not (home / ".local").exists(), "a refused run must not leave a data dir"


# --- the application it serves -------------------------------------------------------


def test_the_static_ui_is_served_from_the_resolved_web_directory(
    console: Console, web: Path, home: Path
) -> None:
    status, serve = run(["--no-browser"], console)
    assert status == 0
    app = serve.calls[0][0]
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["build_id"] == BUILD_ID
        page = client.get("/")
        assert page.status_code == 200
        assert "/assets/app.js" in page.text


def test_the_bind_is_loopback_and_the_port_is_the_one_asked_for(
    console: Console, home: Path
) -> None:
    status, serve = run(["--no-browser", "--port", "8731"], console)
    assert status == 0
    _app, host, port = serve.calls[0]
    assert host == launcher.HOST == "127.0.0.1"
    assert port == 8731


def test_the_access_log_filter_is_installed_before_the_server_runs(
    console: Console, home: Path
) -> None:
    import logging

    from tekken_vod_helper.server.__main__ import BootstrapCredentialFilter

    run(["--no-browser"], console)
    access = logging.getLogger("uvicorn.access")
    assert any(
        isinstance(entry, BootstrapCredentialFilter) for entry in access.filters
    ), "the token would reach the access log"


# --- the one line --------------------------------------------------------------------


def test_nothing_is_printed_before_the_socket_is_listening(
    console: Console, web: Path, home: Path
) -> None:
    status, serve = run(["--no-browser"], console)
    assert status == 0
    assert serve.output_before_ready == ""


def test_exactly_one_line_is_printed_and_it_is_the_sign_in_address(
    console: Console, home: Path
) -> None:
    status, _serve = run(["--no-browser"], console)
    assert status == 0
    lines = console.out.splitlines()
    assert len(lines) == 1, lines
    assert OPEN_LINE.fullmatch(lines[0])


def test_the_port_on_the_line_is_the_one_that_was_bound(
    console: Console, home: Path
) -> None:
    """--port 0 means the operating system chose; the line has to carry its answer."""
    status, serve = run(["--no-browser"], console, bound_port=41234)
    assert status == 0
    assert parsed_open_line(console)["port"] == "41234"
    assert serve.handles[0].port == 41234


def test_the_token_on_the_line_is_that_application_credential_and_appears_once(
    console: Console, home: Path
) -> None:
    status, serve = run(["--no-browser"], console)
    assert status == 0
    match = parsed_open_line(console)
    app = serve.calls[0][0]
    assert match["token"] == app.state.bootstrap_token
    everything = console.out + console.err
    assert everything.count("token=") == 1


def test_the_credential_is_never_written_into_the_data_directory(
    console: Console, home: Path, tmp_path: Path
) -> None:
    data_dir = tmp_path / "data"
    status, serve = run(["--no-browser", "--data-dir", str(data_dir)], console)
    assert status == 0
    token = serve.calls[0][0].state.bootstrap_token
    files = [path for path in data_dir.rglob("*") if path.is_file()]
    assert files, "the run wrote nothing, so this check would prove nothing"
    for path in files:
        assert token.encode() not in path.read_bytes(), path


# --- the browser --------------------------------------------------------------------


def test_the_browser_is_handed_the_address_that_was_printed(
    console: Console, home: Path
) -> None:
    opened: list[str] = []

    def record(url: str) -> bool:
        opened.append(url)
        return True

    status, _serve = run([], console, browser_opener=record)
    assert status == 0
    assert opened == [parsed_open_line(console)["url"]]


def test_no_browser_prints_the_line_and_opens_nothing(console: Console, home: Path) -> None:
    opened: list[str] = []
    status, _serve = run(
        ["--no-browser"], console, browser_opener=lambda url: opened.append(url)
    )
    assert status == 0
    assert opened == []
    assert open_lines(console.out)


def test_a_browser_that_raises_is_one_line_and_the_server_survives(
    console: Console, home: Path
) -> None:
    def explode(_url: str) -> bool:
        raise RuntimeError("no display")

    status, serve = run([], console, browser_opener=explode)
    assert status == 0
    assert len(serve.calls) == 1
    error = console.err
    assert len(error.splitlines()) == 1
    assert "browser" in error
    assert "Traceback" not in error and "no display" not in error
    assert "token=" not in error


def test_a_browser_that_finds_nothing_to_open_says_so(console: Console, home: Path) -> None:
    status, _serve = run([], console, browser_opener=lambda _url: False)
    assert status == 0
    error = console.err
    assert len(error.splitlines()) == 1
    assert "browser" in error


# --- the missing things -------------------------------------------------------------


def test_a_missing_web_ui_exits_2_with_one_line_and_creates_nothing(
    console: Console, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resources, "web_dir", lambda *args, **kwargs: None)
    status, serve = run(["--no-browser"], console)
    assert status == 2
    assert serve.calls == []
    assert console.out == ""
    error = console.err
    assert len(error.splitlines()) == 1
    assert "web UI" in error or "web ui" in error.lower()
    assert "npm run build" in error
    assert "Traceback" not in error
    assert not (home / ".local").exists()


def test_a_startup_error_from_the_application_is_reported_in_one_line(
    console: Console, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "not-a-build"
    empty.mkdir()
    monkeypatch.setattr(resources, "web_dir", lambda *args, **kwargs: empty)
    status, serve = run(["--no-browser"], console)
    assert status == 2
    assert serve.calls == []
    error = console.err
    assert len(error.splitlines()) == 1
    assert "Traceback" not in error


@pytest.mark.parametrize(
    "missing, named, not_named",
    [
        ((), "", None),
        (("ffmpeg", "ffprobe"), "ffmpeg and ffprobe", None),
        (("ffprobe",), "ffprobe", "ffmpeg and"),
        (("ffmpeg",), "ffmpeg", "ffprobe"),
    ],
)
def test_the_media_check_reports_what_is_missing_and_runs_anyway(
    console: Console,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: tuple[str, ...],
    named: str,
    not_named: str | None,
) -> None:
    monkeypatch.setattr(
        launcher, "resolve_tool", lambda _c, name: None if name in missing else f"/usr/bin/{name}"
    )
    status, serve = run(["--no-browser"], console)
    assert status == 0
    assert len(serve.calls) == 1
    error = console.err
    if not missing:
        assert error == ""
        return
    assert len(error.splitlines()) == 1
    assert named in error
    if not_named is not None:
        assert not_named not in error
    assert "docs/install.md" in error
    assert "Traceback" not in error


# --- the signal contract, and a server that is really running ------------------------


def test_termination_handlers_are_installed_and_restored() -> None:
    signals = (signal.SIGINT, signal.SIGTERM)
    saved = {sig: signal.getsignal(sig) for sig in signals}
    with launcher._quiet_termination():
        installed = {sig: signal.getsignal(sig) for sig in signals}
        assert installed != saved
        if os.name == "posix":
            # The point of the shield: uvicorn re-raises the signal it turned into an
            # orderly shutdown, and a KeyboardInterrupt escaping here would be a
            # non-zero exit for the most common way of stopping the app.
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGTERM)
    assert {sig: signal.getsignal(sig) for sig in signals} == saved


def test_run_server_serves_the_application_and_runs_the_cleanups(
    tmp_path: Path, web: Path
) -> None:
    from tekken_vod_helper.server.app import ServerSettings, create_app

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    app = create_app(
        ServerSettings(data_dir=data_dir, static_dir=web, allowed_roots=(root,))
    )
    cleaned: list[str] = []
    app.state.add_cleanup(lambda: cleaned.append("closed"))

    handles: list[launcher.ServerHandle] = []
    stopped: list[bool] = []

    def ready(handle: launcher.ServerHandle) -> None:
        handles.append(handle)

    def serve() -> None:
        try:
            launcher._run_server(app, "127.0.0.1", 0, ready)
        except BaseException as exc:  # pragma: no cover - surfaced by the assertions
            stopped.append(exc)
        else:
            stopped.append(True)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not handles and time.monotonic() < deadline and not stopped:
        time.sleep(0.02)
    assert handles, f"the server never announced itself: {stopped!r}"

    handle = handles[0]
    assert handle.port > 0, "port 0 has to be reported as the port that was bound"
    base = f"http://127.0.0.1:{handle.port}"
    health = json.loads(urllib.request.urlopen(f"{base}/api/v1/health", timeout=10).read())
    assert health["build_id"] == BUILD_ID
    page = urllib.request.urlopen(f"{base}/", timeout=10).read().decode()
    assert "/assets/app.js" in page

    handle.shutdown()
    thread.join(30)
    assert not thread.is_alive(), "the server never stopped"
    assert stopped == [True], stopped
    assert cleaned == ["closed"], "the application's shutdown cleanup did not run"


def test_a_child_process_prints_the_line_on_a_pipe_and_exits_cleanly_on_sigterm(
    tmp_path: Path, home: Path, web: Path
) -> None:
    """Proves the two things only a real process can: that the line is flushed into a
    pipe, and that SIGTERM is a clean exit rather than a killed one."""
    data_home = tmp_path / "xdg"
    script = "\n".join(
        [
            "import sys",
            "from pathlib import Path",
            "from tekken_vod_helper import launcher, resources",
            f"resources.web_dir = lambda *a, **k: Path({str(web)!r})",
            "sys.exit(launcher.main(sys.argv[1:]))",
        ]
    )
    environment = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_DATA_HOME": str(data_home),
        "PYTHONPATH": str(REPO_ROOT),
        "PATH": os.environ.get("PATH", ""),
    }
    process = subprocess.Popen(
        [sys.executable, "-c", script, "--no-browser"],
        cwd=str(tmp_path),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    port = None
    seen: list[str] = []
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and port is None:
            line = process.stdout.readline() if process.stdout else ""
            if not line:
                assert process.poll() is None, f"tvh exited early: {seen}"
                continue
            seen.append(line.rstrip())
            match = OPEN_LINE.fullmatch(line.strip())
            if match:
                port = int(match["port"])
        assert port is not None, f"no open line arrived on the pipe: {seen}"
        assert sum("token=" in entry for entry in seen) == 1
        health = json.loads(
            urllib.request.urlopen(  # the loopback address tvh just printed
                f"http://127.0.0.1:{port}/api/v1/health", timeout=10
            ).read()
        )
        assert health["build_id"] == BUILD_ID
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10).read()
        assert b"/assets/app.js" in page
        assert (data_home / "tvh").is_dir()
    finally:
        if os.name == "posix":
            process.send_signal(signal.SIGTERM)
        else:  # pragma: no cover - Windows has no SIGTERM to deliver
            process.terminate()
        try:
            returned = process.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover - the failure is the report
            process.kill()
            raise
    if os.name == "posix":
        assert returned == 0, f"tvh exited {returned} after SIGTERM, saw: {seen}"
    else:  # pragma: no cover - the release workflow smokes this path on Windows
        assert returned is not None


def test_the_other_entry_points_are_untouched() -> None:
    """`tvh` is an addition. Neither of the two ways in changed, and neither imports it."""
    help_text = subprocess.run(
        [sys.executable, "-m", "tekken_vod_helper.server", "--help"],
        cwd=str(REPO_ROOT),
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "python -m tekken_vod_helper.server" in help_text
    # The server mode still demands its data dir and its static dir by hand: that is
    # what distinguishes it from the launcher, and a shared parser would blur them.
    assert "--data-dir" in help_text and "--static-dir" in help_text
    assert "--no-browser" not in help_text

    legacy = (REPO_ROOT / "tekken_vod_helper" / "__main__.py").read_text(encoding="utf-8")
    assert "from tekken_vod_helper.app import main" in legacy
    assert "launcher" not in legacy


# --- stopping with the desktop app ---------------------------------------------------


class _HeldPipe:
    """A pipe whose writer is still alive until ``close`` is called."""

    def __init__(self) -> None:
        import threading as _threading

        self._closed = _threading.Event()

    def read(self, _size: int) -> bytes:
        self._closed.wait(5)
        return b""

    def close(self) -> None:
        self._closed.set()


def _wait_for(predicate, seconds: float = 5.0) -> bool:
    import time as _time

    deadline = _time.monotonic() + seconds
    while _time.monotonic() < deadline:
        if predicate():
            return True
        _time.sleep(0.01)
    return predicate()


def test_exit_with_parent_stops_the_server_once_the_parent_pipe_closes(
    console: Console, home: Path
) -> None:
    pipe = _HeldPipe()
    status, serve = run(["--no-browser", "--exit-with-parent"], console, parent_pipe=pipe)
    assert status == 0
    # The announcement still comes first, and nothing stops while the parent lives.
    assert len(open_lines(console.out)) == 1
    assert serve.stop_requests == 0
    pipe.close()
    assert _wait_for(lambda: serve.stop_requests == 1)


def test_without_exit_with_parent_the_pipe_is_not_watched(console: Console, home: Path) -> None:
    import io

    status, serve = run(["--no-browser"], console, parent_pipe=io.BytesIO(b""))
    assert status == 0
    assert not _wait_for(lambda: serve.stop_requests > 0, seconds=0.3)
