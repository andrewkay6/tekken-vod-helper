"""Packet 24 — the headless server-mode acceptance suite: real processes, real sockets.

Everything here runs the real entry points as real subprocesses — ``python -m
tekken_vod_helper.server`` and ``python -m tekken_vod_helper.launcher --no-browser`` —
with the GUI dependencies (``tkinter``, ``_tkinter``, ``customtkinter``, ``vlc``)
refused for the whole life of each interpreter by a ``sitecustomize.py`` on the child's
``PYTHONPATH``, and talks to them the way a browser would: loopback HTTP, the one-use
bootstrap credential, the session cookie, the CSRF header, grants instead of paths.

The contract these tests hold to, one test per promise:

* The server boots with no GUI packages available, reports a listening loopback URL,
  serves ``/api/v1/health`` and the built frontend (``/``, ``/editor``, ``/live``,
  ``/upload``, ``/window/bracket-picker``), and answers unknown ``/api/v1/*`` paths
  with JSON 404s — never the SPA's ``index.html``.
* Configured roots and access control hold over a real socket: the bootstrap credential
  is one-use, writes carry the CSRF header, a grant inside the allowed root serves its
  bytes from ``/api/v1/media/{grant_id}``, and a file outside the root or reached
  through a symlink escape is refused.
* Project state and its revision survive a disconnect: a fresh HTTP client holding the
  same session cookie reads back exactly what the previous client wrote.
* A real background job (a metadata-only export, so no FFmpeg is needed) runs over
  ``/api/v1/jobs``, its status and log are readable over HTTP, it completes cleanly,
  and cancelling it afterwards is the lane's own clean refusal.
* ``SIGTERM`` is a clean stop: exit code 0 inside a bounded wait, the bound port
  immediately rebindable, and no child process left behind.
* Neither entry point accepts a non-loopback ``--host``, and the bootstrap credential
  never reaches the access log: the request line is redacted.

The frontend build is a precondition, not a fixture: the suite reads the built UI from
``TVH_FRONTEND_DIST`` (or ``frontend/dist``) and fails loudly when it is missing,
because a packet 24 acceptance run that could not serve the real build proves nothing.
Nothing here skips: an unmet precondition is a failure with the fix named in it.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The GUI dependencies the acceptance suite refuses for every server it starts. The
#: list is repeated here, as the other contracts do, so this suite stays independent
#: of the ones it verifies alongside.
BLOCKED_GUI_MODULES = ("tkinter", "_tkinter", "customtkinter", "vlc")

#: The marker the blocker raises with, so a probe can tell a refusal from an absence.
BLOCKER_MARKER = "blocked by tests/e2e/test_server_mode.py"

_SITECUSTOMIZE_SOURCE = """\
# Packet 24 acceptance: refuse the GUI dependencies for this whole interpreter.
import sys

_BLOCKED = frozenset(__BLOCKED__)
_BLOCKED_PREFIXES = ("tkinter.", "_tkinter.", "customtkinter.", "vlc.")


class _GuiDependencyBlocker:
    # Refuse every GUI dependency, wherever in the import graph it is reached.

    def find_spec(self, name, path=None, target=None):
        if name in _BLOCKED or name.startswith(_BLOCKED_PREFIXES):
            raise ImportError("__MARKER__: " + name)
        return None

    def load_module(self, name):
        raise ImportError("__MARKER__: " + name)


sys.meta_path.insert(0, _GuiDependencyBlocker())
""".replace("__BLOCKED__", repr(list(BLOCKED_GUI_MODULES))).replace(
    "__MARKER__", BLOCKER_MARKER
)

#: The line the server entry point prints, on stdout, once per process, before the
#: socket opens. It is the only place the credential is ever written down.
SERVER_BOOTSTRAP_LINE = re.compile(
    r"\Abootstrap: /api/v1/session/bootstrap\?token=(?P<token>\S+)\Z"
)

#: The one line the launcher prints once the socket is listening, carrying the whole
#: sign-in address: host, port and credential together, in that order.
LAUNCHER_OPEN_LINE = re.compile(
    r"\Aopen: http://(?P<host>[^:/]+):(?P<port>\d+)"
    r"/api/v1/session/bootstrap\?token=(?P<token>\S+)\Z"
)

#: uvicorn's own line naming the address it bound; the server entry point prints no
#: address of its own, so this is where "a listening loopback URL" is read from.
UVICORN_BOUND_LINE = re.compile(
    r"Uvicorn running on http://(?P<host>[^:\s]+):(?P<port>\d+)"
)

#: What the redacted access log says instead of the credential, the one word that
#: hides the secret everywhere this codebase writes one.
REDACTED_TOKEN_MARK = "token=[redacted]"

HEALTH_PATH = "/api/v1/health"
BOOTSTRAP_QUERY = "/api/v1/session/bootstrap?token="
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
MEDIA_PATH = "/api/v1/media/"
PROJECT_PATH = "/api/v1/project"
EXPORT_PATH = "/api/v1/export"
JOBS_PATH = "/api/v1/jobs"

#: The SPA deep links packet 24 names, plus the front door. Each must answer with the
#: built index.html over a real socket, not a JSON error and not a 503.
SPA_PATHS = ("/", "/editor", "/live", "/upload", "/window/bracket-picker")

#: Paths no route owns: each must answer the frozen JSON ``not_found`` 404.
UNOWNED_API_PATHS = ("/api/v1/nope", "/api/v1/projects", "/api/v1/session/extra")

#: Bytes of the fake recording every project here points at. An export that only
#: writes metadata never reads it; its existence is what the job's source check asks.
RECORDING_BYTES = b"tvh-packet-24-fake-recording\n" * 64

#: How long any bounded wait in this suite may take. Generous for a cold import on a
#: loaded machine, bounded so a hung server is a failure report rather than a hang.
READY_TIMEOUT_SECONDS = 60.0
STOP_TIMEOUT_SECONDS = 30.0
JOB_TIMEOUT_SECONDS = 90.0
POLL_SECONDS = 0.05


# --------------------------------------------------------------------- the HTTP client


class HttpResponse:
    """One response as the tests read it: status, lowercased headers, raw body."""

    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


class Client:
    """A minimal loopback HTTP client: one cookie jar, no redirect following.

    Deliberately built on :mod:`http.client` rather than a library client: the
    bootstrap answer is a 303 that must be inspected rather than followed, the cookie
    is read off one header, and every request here decides for itself which credentials
    it carries. A fresh ``Client`` is a fresh connection set, which is how "a fresh
    HTTP client with the session cookie" is expressed without any other machinery.
    """

    def __init__(self, base_url: str) -> None:
        parsed = urlparse(base_url)
        self.base_url = base_url
        self.host = parsed.hostname or ""
        self.port = parsed.port
        self.cookies: dict[str, str] = {}

    def with_cookie(self, name: str, value: str) -> "Client":
        fresh = Client(self.base_url)
        fresh.cookies[name] = value
        return fresh

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        sent = dict(headers or {})
        if self.cookies:
            sent["Cookie"] = "; ".join(
                f"{name}={value}" for name, value in sorted(self.cookies.items())
            )
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            sent.setdefault("Content-Type", "application/json")
        connection = http.client.HTTPConnection(self.host, self.port, timeout=60)
        try:
            connection.request(method, path, body=payload, headers=sent)
            response = connection.getresponse()
            raw = response.read()
            status = response.status
            out = {key.lower(): value for key, value in response.getheaders()}
            set_cookie = response.getheader("Set-Cookie")
        finally:
            connection.close()
        if set_cookie:
            name, _, rest = set_cookie.partition("=")
            self.cookies[name.strip()] = rest.split(";")[0].strip()
        return HttpResponse(status, out, raw)

    def get(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("GET", path, **kwargs)

    def head(self, path: str, **kwargs: Any) -> HttpResponse:
        return self.request("HEAD", path, **kwargs)


def open_session(base_url: str, token: str) -> tuple[Client, str]:
    """Bootstrap one session the way the launcher's printed link does, and read CSRF."""
    client = Client(base_url)
    response = client.get(BOOTSTRAP_QUERY + token)
    assert response.status == 303, (response.status, response.text)
    assert response.headers.get("location") == "/", response.headers
    cookie = client.cookies.get("tvh_session")
    assert cookie, "the bootstrap answer must carry the session cookie"
    session = client.get(SESSION_PATH, headers={"Origin": base_url})
    assert session.status == 200, session.text
    return client, session.json()["csrf_token"]


#: "Send the default" is not the same as "send nothing": the sentinels below keep a
#: mutation that carries every credential distinct from one that deliberately withholds
#: a single header, which is the whole point of the access-order tests.
OMIT = object()


def write(
    client: Client,
    base_url: str,
    csrf: str,
    method: str,
    path: str,
    *,
    body: Any = None,
    origin: Any = OMIT,
    csrf_value: Any = OMIT,
) -> HttpResponse:
    """One mutation with exactly the credentials asked for.

    By default the request carries this run's Origin and the session's CSRF token —
    what a same-origin browser mutation looks like. ``origin=None`` sends no Origin at
    all and ``csrf_value=None`` sends no CSRF header: the two shapes a cross-origin
    form post takes. Anything else replaces the header's value outright.
    """
    headers: dict[str, str] = {}
    origin_value = base_url if origin is OMIT else origin
    if origin_value is not None:
        headers["Origin"] = str(origin_value)
    csrf_sent = csrf if csrf_value is OMIT else csrf_value
    if csrf_sent is not None:
        headers["X-TVH-CSRF"] = str(csrf_sent)
    return client.request(method, path, body=body, headers=headers)


def assert_json_error(response: HttpResponse, status: int, code: str) -> dict:
    """Right status, JSON and nothing else, in the frozen ``ErrorBody`` shape."""
    assert response.status == status, (
        response.status,
        response.headers.get("content-type"),
        response.text,
    )
    assert response.headers.get("content-type", "").startswith("application/json")
    assert "<html" not in response.text.lower(), response.text
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    return body


# ------------------------------------------------------------------- the child process


class ServerProcess:
    """One real server subprocess, with its two output streams drained as they come.

    The ready line is flushed before the socket opens, so waiting on the streams —
    never on a sleep — is what orders "started" against "reachable". Both streams are
    kept in full because the acceptance contract reads them: the credential line must
    appear exactly once, the access log must never carry the credential, and a refused
    ``--host`` must say so and bind nothing.
    """

    def __init__(self, argv: list[str], *, env: dict[str, str]) -> None:
        self.argv = argv
        self.proc = subprocess.Popen(
            argv,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._stdout: list[str] = []
        self._stderr: list[str] = []
        self._lock = threading.Lock()
        self._threads = [
            threading.Thread(
                target=self._drain, args=(self.proc.stdout, self._stdout), daemon=True
            ),
            threading.Thread(
                target=self._drain, args=(self.proc.stderr, self._stderr), daemon=True
            ),
        ]
        for thread in self._threads:
            thread.start()

    def _drain(self, stream: Any, sink: list[str]) -> None:
        for line in stream:
            with self._lock:
                sink.append(line.rstrip("\n"))

    def _lines(self, which: str) -> list[str]:
        with self._lock:
            return list(self._stdout if which == "stdout" else self._stderr)

    def text(self, which: str) -> str:
        return "\n".join(self._lines(which))

    def wait_for(
        self,
        match: Callable[[str], Any],
        *,
        stream: str = "stdout",
        timeout: float = READY_TIMEOUT_SECONDS,
        what: str = "",
    ) -> Any:
        """The first line this stream has that ``match`` accepts, or the failure report."""
        deadline = time.monotonic() + timeout
        while True:
            for line in self._lines(stream):
                found = match(line)
                if found:
                    return found
            if self.proc.poll() is not None:
                # Let the dying process's last lines land, then report with them.
                time.sleep(0.1)
                for line in self._lines(stream):
                    found = match(line)
                    if found:
                        return found
                raise AssertionError(
                    "the %s server exited early with code %s before %s\n"
                    "argv: %s\nstdout:\n%s\nstderr:\n%s"
                    % (
                        stream,
                        self.proc.returncode,
                        what or "announcing itself",
                        " ".join(self.argv),
                        self.text("stdout"),
                        self.text("stderr"),
                    )
                )
            if time.monotonic() > deadline:
                raise AssertionError(
                    "the server never %s within %.0fs\nstdout:\n%s\nstderr:\n%s"
                    % (
                        what or "announced itself",
                        timeout,
                        self.text("stdout"),
                        self.text("stderr"),
                    )
                )
            time.sleep(POLL_SECONDS)

    def stop(self, *, timeout: float = STOP_TIMEOUT_SECONDS) -> int:
        """SIGTERM (where one exists), a bounded wait, and the exit code."""
        if hasattr(signal, "SIGTERM"):
            self.proc.send_signal(signal.SIGTERM)
        else:  # pragma: no cover - Windows has no SIGTERM to deliver
            self.proc.terminate()
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:  # pragma: no cover - the failure is the report
            self.proc.kill()
            self.proc.wait(timeout=timeout)
            raise AssertionError(
                "the server did not stop within %.0fs of SIGTERM\nstdout:\n%s\nstderr:\n%s"
                % (timeout, self.text("stdout"), self.text("stderr"))
            )

    def close(self) -> None:
        """Best-effort stop for cleanup paths; the asserting lives in the tests."""
        if self.proc.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                self.stop()
        for thread in self._threads:
            thread.join(timeout=5)


def child_env(blocker_dir: Path, *, home: Path | None = None) -> dict[str, str]:
    """The environment a server child gets: the blocker first, the repo importable.

    ``sitecustomize.py`` runs at interpreter start-up from ``PYTHONPATH``, so the
    blocker is installed before any application code can import anything, which is
    exactly the window a GUI import would otherwise slip through.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(blocker_dir), str(REPO_ROOT)])
    if home is not None:
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env["XDG_DATA_HOME"] = str(home / "xdg")
    return env


@contextlib.contextmanager
def server_module(
    blocker_dir: Path,
    data_dir: Path,
    *,
    static_dir: Path | None = None,
    allowed_roots: tuple[Path, ...] = (),
    port: int | None = None,
    extra_args: tuple[str, ...] = (),
    home: Path | None = None,
):
    """``python -m tekken_vod_helper.server`` as a real child process."""
    argv = [
        sys.executable,
        "-m",
        "tekken_vod_helper.server",
        "--data-dir",
        str(data_dir),
    ]
    if static_dir is not None:
        argv += ["--static-dir", str(static_dir)]
    for root in allowed_roots:
        argv += ["--allowed-root", str(root)]
    if port is not None:
        argv += ["--port", str(port)]
    argv += list(extra_args)
    proc = ServerProcess(argv, env=child_env(blocker_dir, home=home))
    try:
        yield proc
    finally:
        proc.close()


@contextlib.contextmanager
def launcher(
    blocker_dir: Path,
    data_dir: Path,
    *,
    allowed_root: Path | None = None,
    port: int | None = None,
    extra_args: tuple[str, ...] = ("--no-browser",),
    home: Path | None = None,
):
    """``python -m tekken_vod_helper.launcher`` as a real child process."""
    argv = [
        sys.executable,
        "-m",
        "tekken_vod_helper.launcher",
        "--data-dir",
        str(data_dir),
    ]
    argv += list(extra_args)
    if allowed_root is not None:
        argv += ["--allowed-root", str(allowed_root)]
    if port is not None:
        argv += ["--port", str(port)]
    proc = ServerProcess(argv, env=child_env(blocker_dir, home=home))
    try:
        yield proc
    finally:
        proc.close()


def free_port() -> int:
    """A port the operating system says is free, taken and handed back."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_until_ready(base_url: str, timeout: float = READY_TIMEOUT_SECONDS) -> HttpResponse:
    """Poll health until the socket answers, or report the deadline with both streams."""
    deadline = time.monotonic() + timeout
    last: OSError | None = None
    while time.monotonic() < deadline:
        try:
            response = Client(base_url).get(HEALTH_PATH)
            if response.status == 200:
                return response
        except OSError as exc:
            last = exc
        time.sleep(POLL_SECONDS)
    raise AssertionError(f"the server never answered {HEALTH_PATH} on {base_url}: {last}")


def assert_port_released(port: int) -> None:
    """The bound port must be rebindable, which is what "released" means to the next run."""
    deadline = time.monotonic() + 15.0
    last: OSError | None = None
    while time.monotonic() < deadline:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
            return
        except OSError as exc:
            last = exc
            time.sleep(POLL_SECONDS)
        finally:
            probe.close()
    raise AssertionError(f"port {port} was never released after shutdown: {last}")


def child_pids(pid: int) -> list[int]:
    """The direct children of one process, as the platform's own tools see them."""
    if shutil.which("pgrep") is not None:
        result = subprocess.run(
            ["pgrep", "-P", str(pid)], capture_output=True, text=True, timeout=10
        )
        return [int(value) for value in result.stdout.split()]
    result = subprocess.run(  # pragma: no cover - pgrep is the usual answer
        ["ps", "-o", "pid=", "--ppid", str(pid)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return [int(value) for value in result.stdout.split()]


def processes_matching(needle: str) -> list[str]:
    """Every live process whose command line carries ``needle`` (never this probe's)."""
    if shutil.which("pgrep") is None:  # pragma: no cover - pgrep is the usual answer
        pytest.fail("this suite checks for orphan processes and needs pgrep")
    result = subprocess.run(
        ["pgrep", "-f", needle], capture_output=True, text=True, timeout=10
    )
    return result.stdout.split()


#: uvicorn's own orderly-shutdown lines, as its error log writes them to stderr: the
#: stop was requested, the lifespan ran its cleanup, and the process finished its own
#: way down. A server that crashed on the signal writes none of them.
GRACEFUL_SHUTDOWN_MARKERS = (
    "Shutting down",
    "Application shutdown complete",
    "Finished server process",
)


def assert_graceful_server_stop(proc: ServerProcess, code: int) -> None:
    """What a clean SIGTERM stop means for a server uvicorn drives directly.

    uvicorn's ``capture_signals`` re-raises the signal it shut down on, so the exit
    status of a SIGTERM'd ``server`` module is the signal itself — or 0 if a future
    uvicorn swallows it instead. What must never happen is a crash: a traceback in
    either stream fails this whatever the code says, and the graceful-shutdown lines
    are the evidence that the stop was the orderly one rather than a death on a
    traceback. A server that exited 1 after falling over would pass a bare "is gone"
    check; it fails here twice over.
    """
    if hasattr(signal, "SIGTERM"):
        assert code in (0, -signal.SIGTERM), (
            f"a SIGTERM'd server must exit cleanly (0 or the re-raised signal), got {code}"
        )
    stdout = proc.text("stdout")
    stderr = proc.text("stderr")
    assert "Traceback" not in stderr and "Traceback" not in stdout, (stdout, stderr)
    for marker in GRACEFUL_SHUTDOWN_MARKERS:
        assert marker in stderr, (marker, stderr)


# --------------------------------------------------------------------- the fixtures


def frontend_dist() -> Path:
    """The built UI the suite serves, named by the owner's environment or the checkout."""
    candidate = os.environ.get("TVH_FRONTEND_DIST")
    dist = Path(candidate) if candidate else REPO_ROOT / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        raise AssertionError(
            "the packet 24 acceptance suite serves the built frontend, and there is "
            f"no build at {dist}. Run `python3 frontend/.offline-npm/run.py ci` and "
            "`... run build` (or set TVH_FRONTEND_DIST at an existing build) first."
        )
    return dist


@pytest.fixture(scope="module")
def dist() -> Path:
    return frontend_dist()


@pytest.fixture
def blocker_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "blocker"
    directory.mkdir()
    (directory / "sitecustomize.py").write_text(
        _SITECUSTOMIZE_SOURCE, encoding="utf-8"
    )
    return directory


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """The configured recording root, with a fake recording and a neighbour to escape to."""
    root = tmp_path / "vault"
    (root / "exports").mkdir(parents=True)
    (root / "game1.mkv").write_bytes(RECORDING_BYTES)
    elsewhere = tmp_path / "outside"
    elsewhere.mkdir()
    (elsewhere / "elsewhere.bin").write_bytes(b"outside-the-root")
    return root


@pytest.fixture
def project_file(vault: Path) -> Path:
    """A legacy-format project pointing at the vault's recording, with two ended matches."""
    path = vault / "set.tvh.json"
    path.write_text(
        json.dumps(
            {
                "video_path": str(vault / "game1.mkv"),
                "event_name": "Baseline Event",
                "duration": 600.0,
                "matches": [
                    {
                        "start": 10.0,
                        "end": 120.0,
                        "player1": "Matt",
                        "player2": "Spit",
                        "character1": "Reina",
                        "character2": "Nina",
                        "round_name": "Top 8",
                    },
                    {
                        "start": 200.0,
                        "end": 320.0,
                        "player1": "Qudans",
                        "player2": "Arslan",
                        "character1": "Lars",
                        "character2": "Victor",
                        "round_name": "Grand Final",
                    },
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------- the acceptance tests


def test_the_blocker_really_refuses_the_gui_dependencies(blocker_dir: Path) -> None:
    """The contract guard: if the finder stopped working, the boots below prove nothing."""
    probe = (
        "import importlib\n"
        "for name in %r:\n"
        "    try:\n"
        "        importlib.import_module(name)\n"
        "    except ImportError as exc:\n"
        "        assert %r in str(exc), str(exc)\n"
        "    else:\n"
        "        raise SystemExit(name + ' imported despite the blocker')\n"
        "print('BLOCKED-OK')\n" % (list(BLOCKED_GUI_MODULES), BLOCKER_MARKER)
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        env=child_env(blocker_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert result.stdout.strip().splitlines()[-1] == "BLOCKED-OK", result.stdout


def test_server_module_boots_headless_and_serves_api_and_spa(
    blocker_dir: Path, vault: Path, dist: Path, tmp_path: Path
) -> None:
    """The server entry point, with the GUI dependencies refused, serves the whole surface."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = free_port()
    with server_module(
        blocker_dir, data_dir, static_dir=dist, allowed_roots=(vault,), port=port
    ) as proc:
        token = proc.wait_for(SERVER_BOOTSTRAP_LINE.match, what="print the credential").group(
            "token"
        )
        bound = proc.wait_for(
            UVICORN_BOUND_LINE.search, stream="stderr", what="report the bound address"
        )
        # "Reports a listening loopback URL": the address uvicorn names is this machine,
        # this port, and nothing else — no wildcard, no LAN name.
        assert bound.group("host") == "127.0.0.1", bound.group(0)
        assert int(bound.group("port")) == port, bound.group(0)
        base = f"http://127.0.0.1:{port}"

        health = wait_until_ready(base).json()
        assert health["status"] == "ok", health
        assert health["api_version"] == 1, health
        assert isinstance(health["instance_id"], str) and health["instance_id"], health

        client = Client(base)
        index = (dist / "index.html").read_text(encoding="utf-8")
        marker = '<div id="root">'
        assert marker in index, "the fixture build must carry the app's mount point"
        for path in SPA_PATHS:
            page = client.get(path)
            assert page.status == 200, (path, page.status, page.text[:200])
            assert page.headers.get("content-type", "").startswith("text/html"), path
            assert marker in page.text, (path, page.text[:200])

        for path in UNOWNED_API_PATHS:
            assert_json_error(client.get(path), 404, "not_found")
        assert_json_error(client.request("POST", "/api/v1/nope"), 404, "not_found")

        # The session is real over this socket, so the boot was not an empty shell.
        bootstrapped, csrf = open_session(base, token)
        assert bootstrapped.get(SESSION_PATH, headers={"Origin": base}).status == 200
        assert csrf, "the session must hand out its CSRF token"

        # The stop is checked here too: a server that fell over on SIGTERM would not
        # be a server that served everything above. Its exit status gets its own test,
        # where the launcher's clean 0 and uvicorn's re-raise are each stated exactly.
        assert_graceful_server_stop(proc, proc.stop())


def test_launcher_boots_headless_and_reports_one_loopback_url(
    blocker_dir: Path, vault: Path, dist: Path, tmp_path: Path
) -> None:
    """``tvh --no-browser`` over the same blocked interpreter: one address, one credential."""
    home = tmp_path / "home"
    home.mkdir()
    data_dir = tmp_path / "launcher-data"
    port = free_port()
    with launcher(blocker_dir, data_dir, allowed_root=vault, port=port, home=home) as proc:
        match = proc.wait_for(LAUNCHER_OPEN_LINE.match, what="print the sign-in address")
        host, port_text, token = (
            match.group("host"),
            match.group("port"),
            match.group("token"),
        )
        # The address is loopback and it is the one the launcher bound; the data
        # directory was created rather than demanded, as the launcher promises.
        assert host == "127.0.0.1", host
        assert int(port_text) == port, port_text
        assert data_dir.is_dir(), "the launcher must create the data directory"
        base = f"http://{host}:{port_text}"

        health = wait_until_ready(base).json()
        assert health["status"] == "ok", health
        page = Client(base).get("/editor")
        assert page.status == 200 and '<div id="root">' in page.text

        open_session(base, token)
        code = proc.stop()
        if hasattr(signal, "SIGTERM"):
            assert code == 0, code

        # Exactly one line carries the credential, on stdout, and stderr — where every
        # log record of this process lands — never repeats it.
        stdout = proc.text("stdout")
        stderr = proc.text("stderr")
        assert stdout.count(token) == 1, stdout
        assert token not in stderr, stderr


def test_bootstrap_is_one_use_and_writes_need_the_csrf_header(
    blocker_dir: Path, vault: Path, dist: Path, tmp_path: Path
) -> None:
    """The access order over a real socket: one-use credential, cookie, origin, CSRF."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = free_port()
    with server_module(
        blocker_dir, data_dir, static_dir=dist, allowed_roots=(vault,), port=port
    ) as proc:
        token = proc.wait_for(SERVER_BOOTSTRAP_LINE.match).group("token")
        proc.wait_for(UVICORN_BOUND_LINE.search, stream="stderr")
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base)
        stray = Client(base)

        # One use: the credential opens the one and only session of this application.
        client, csrf = open_session(base, token)
        # The spent credential on a fresh socket is already the frozen refusal, body
        # included — the first replay, before the dedicated replay block below.
        assert_json_error(stray.get(BOOTSTRAP_QUERY + token), 403, "bootstrap_invalid")

        # A replay, a wrong token and a missing token are one indistinguishable refusal.
        replay = stray.get(BOOTSTRAP_QUERY + token)
        assert_json_error(replay, 403, "bootstrap_invalid")
        assert "set-cookie" not in replay.headers, replay.headers
        assert_json_error(stray.get(BOOTSTRAP_QUERY + "wrong-token"), 403, "bootstrap_invalid")
        assert_json_error(stray.get(BOOTSTRAP_QUERY), 403, "bootstrap_invalid")

        # No cookie: the capability routes ask for the session before anything else.
        assert_json_error(stray.get(SESSION_PATH), 401, "unauthenticated")

        # With the cookie: the session reads, and a write without the CSRF header is
        # refused — while a write that carries it reaches the policy underneath.
        session = client.get(SESSION_PATH, headers={"Origin": base})
        assert session.status == 200 and session.json()["csrf_token"] == csrf

        body = {"root_id": "x", "path": "y"}
        no_csrf = write(client, base, csrf, "POST", GRANTS_PATH, body=body, csrf_value=None)
        assert_json_error(no_csrf, 403, "csrf_failed")
        wrong_csrf = write(client, base, csrf, "POST", GRANTS_PATH, body=body, csrf_value="nope")
        assert_json_error(wrong_csrf, 403, "csrf_failed")
        bad_origin = write(
            client, base, csrf, "POST", GRANTS_PATH, body=body, origin="http://evil.example"
        )
        assert_json_error(bad_origin, 403, "forbidden_origin")
        no_origin = write(client, base, csrf, "POST", GRANTS_PATH, body=body, origin=None)
        assert_json_error(no_origin, 403, "forbidden_origin")

        through = write(
            client, base, csrf, "POST", GRANTS_PATH, body={"root_id": "not-a-root", "path": "y"}
        )
        assert_json_error(through, 404, "root_not_found")


def test_granted_files_serve_and_root_escapes_are_refused(
    blocker_dir: Path, vault: Path, dist: Path, tmp_path: Path
) -> None:
    """Configured roots over a real socket: grants serve bytes, escapes are refused."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = free_port()
    with server_module(
        blocker_dir, data_dir, static_dir=dist, allowed_roots=(vault,), port=port
    ) as proc:
        token = proc.wait_for(SERVER_BOOTSTRAP_LINE.match).group("token")
        proc.wait_for(UVICORN_BOUND_LINE.search, stream="stderr")
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base)
        client, csrf = open_session(base, token)

        roots = client.get(ROOTS_PATH, headers={"Origin": base})
        assert roots.status == 200, roots.text
        assert [entry["label"] for entry in roots.json()] == [vault.name], roots.json()
        root_id = roots.json()[0]["root_id"]
        assert str(vault) not in roots.text, "the root's path must never be answered"

        def register(path: str) -> HttpResponse:
            return write(
                client, base, csrf, "POST", GRANTS_PATH, body={"root_id": root_id, "path": path}
            )

        granted = register("game1.mkv")
        assert granted.status == 201, granted.text
        grant = granted.json()
        assert grant["name"] == "game1.mkv" and grant["kind"] == "file", grant
        assert grant["size"] == len(RECORDING_BYTES), grant
        assert str(vault) not in granted.text, granted.text

        # The granted file serves its bytes, whole, ranged and probed.
        whole = client.get(MEDIA_PATH + grant["grant_id"])
        assert whole.status == 200, whole.text
        assert whole.body == RECORDING_BYTES
        assert whole.headers.get("content-type") == "video/x-matroska", whole.headers

        head = client.head(MEDIA_PATH + grant["grant_id"])
        assert head.status == 200 and head.body == b"", head.status
        assert head.headers.get("content-length") == str(len(RECORDING_BYTES))

        ranged = client.get(MEDIA_PATH + grant["grant_id"], headers={"Range": "bytes=0-9"})
        assert ranged.status == 206, ranged.text
        assert ranged.body == RECORDING_BYTES[:10]
        assert ranged.headers.get("content-range") == (
            f"bytes 0-9/{len(RECORDING_BYTES)}"
        ), ranged.headers

        # A symlink inside the root that resolves outside it is refused, and so is any
        # path shape that is not a plain relative path inside the root.
        escape = vault / "escape.mkv"
        os.symlink(vault.parent / "outside" / "elsewhere.bin", str(escape))
        assert_json_error(register("escape.mkv"), 403, "path_outside_root")
        assert_json_error(register("../outside/elsewhere.bin"), 422, "invalid_path")
        assert_json_error(register("/etc/passwd"), 422, "invalid_path")
        assert_json_error(client.get(MEDIA_PATH + "not-a-grant"), 404, "grant_not_found")


def test_project_state_and_revision_survive_a_reconnect(
    blocker_dir: Path, vault: Path, dist: Path, project_file: Path, tmp_path: Path
) -> None:
    """Disconnect, return with the same cookie: the project and its revision are still there."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = free_port()
    with server_module(
        blocker_dir, data_dir, static_dir=dist, allowed_roots=(vault,), port=port
    ) as proc:
        token = proc.wait_for(SERVER_BOOTSTRAP_LINE.match).group("token")
        proc.wait_for(UVICORN_BOUND_LINE.search, stream="stderr")
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base)
        client, csrf = open_session(base, token)

        root_id = client.get(ROOTS_PATH, headers={"Origin": base}).json()[0]["root_id"]

        def grant_of(path: str) -> str:
            granted = write(
                client, base, csrf, "POST", GRANTS_PATH,
                body={"root_id": root_id, "path": path},
            )
            assert granted.status == 201, granted.text
            return granted.json()["grant_id"]

        # The first client opens the project, edits it twice and saves it.
        loaded = write(
            client, base, csrf, "POST", PROJECT_PATH + "/load",
            body={"grant_id": grant_of("set.tvh.json")},
        )
        assert loaded.status == 200, loaded.text
        first = loaded.json()
        assert first["revision"] == 1, first
        assert first["state"]["event_name"] == "Baseline Event", first
        assert len(first["matches"]) == 2, first

        edited = write(
            client, base, csrf, "POST", PROJECT_PATH + "/commands",
            body={
                "expected_revision": 1,
                "command": "update_project_meta",
                "event_name": "Packet 24 Reconnect",
                "duration": 610.0,
            },
        )
        assert edited.status == 200, edited.text
        assert edited.json()["revision"] == 2, edited.text

        stale = write(
            client, base, csrf, "POST", PROJECT_PATH + "/commands",
            body={"expected_revision": 1, "command": "update_project_meta", "event_name": "X"},
        )
        assert_json_error(stale, 409, "revision_conflict")
        assert stale.json()["details"]["current_revision"] == 2, stale.text

        saved = write(
            client, base, csrf, "POST", PROJECT_PATH + "/save",
            body={"expected_revision": 2},
        )
        assert saved.status == 200, saved.text
        last = saved.json()
        assert last["has_source_path"] is True, last

        on_disk = json.loads(project_file.read_text(encoding="utf-8"))
        assert on_disk["event_name"] == "Packet 24 Reconnect", on_disk
        assert on_disk["duration"] == 610.0, on_disk

        # Disconnect: a brand-new client, no shared state, only the session cookie.
        # What it reads back is exactly what the saving client last saw.
        cookie = client.cookies["tvh_session"]
        reconnecting = Client(base).with_cookie("tvh_session", cookie)
        envelope = reconnecting.get(PROJECT_PATH, headers={"Origin": base})
        assert envelope.status == 200, envelope.text
        second = envelope.json()
        assert second == last, (second, last)
        assert second["revision"] == 2, second
        assert second["project_id"] == first["project_id"], second

        # Without the cookie the same route is back to the session wall.
        assert_json_error(Client(base).get(PROJECT_PATH), 401, "unauthenticated")


def test_export_job_runs_to_completion_over_http(
    blocker_dir: Path, vault: Path, dist: Path, project_file: Path, tmp_path: Path
) -> None:
    """A real job on the real lane: submitted over HTTP, watched over HTTP, completed."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = free_port()
    with server_module(
        blocker_dir, data_dir, static_dir=dist, allowed_roots=(vault,), port=port
    ) as proc:
        token = proc.wait_for(SERVER_BOOTSTRAP_LINE.match).group("token")
        proc.wait_for(UVICORN_BOUND_LINE.search, stream="stderr")
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base)
        client, csrf = open_session(base, token)

        root_id = client.get(ROOTS_PATH, headers={"Origin": base}).json()[0]["root_id"]

        def grant_of(path: str) -> str:
            granted = write(
                client, base, csrf, "POST", GRANTS_PATH,
                body={"root_id": root_id, "path": path},
            )
            assert granted.status == 201, granted.text
            return granted.json()["grant_id"]

        loaded = write(
            client, base, csrf, "POST", PROJECT_PATH + "/load",
            body={"grant_id": grant_of("set.tvh.json")},
        )
        assert loaded.status == 200, loaded.text
        revision = loaded.json()["revision"]

        # Metadata-only: the lane, the log and the outcome are real; the cut is the one
        # step that would need FFmpeg, and this run never asks for it.
        submitted = write(
            client, base, csrf, "POST", EXPORT_PATH,
            body={
                "expected_revision": revision,
                "metadata_only": True,
                "output_dir_grant_id": grant_of("exports"),
            },
        )
        assert submitted.status == 202, submitted.text
        job = submitted.json()
        assert job["kind"] == "export", job
        assert job["state"] in ("queued", "running"), job
        job_id = job["job_id"]

        deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
        while True:
            record = client.get(f"{JOBS_PATH}/{job_id}", headers={"Origin": base})
            assert record.status == 200, record.text
            state = record.json()["state"]
            if state in ("succeeded", "failed", "cancelled", "interrupted"):
                break
            assert time.monotonic() < deadline, f"the job never finished: {record.text}"
            time.sleep(0.2)

        final = record.json()
        assert state == "succeeded", final
        assert final["error"] is None, final
        assert final["log_count"] >= 1, final

        logs = client.get(
            f"{JOBS_PATH}/{job_id}/log?cursor=0&limit=200", headers={"Origin": base}
        )
        assert logs.status == 200, logs.text
        page = logs.json()
        assert isinstance(page["lines"], list) and page["lines"], page
        assert page["truncated"] is False, page

        result = client.get(f"{EXPORT_PATH}/{job_id}/result", headers={"Origin": base})
        assert result.status == 200, result.text
        outcome = result.json()
        assert outcome["status"] == "complete", outcome
        assert outcome["counts"]["clips_planned"] >= 1, outcome
        assert outcome["counts"]["metadata_written"] >= 1, outcome
        assert outcome["manifest"]["written"] is True, outcome

        listed = client.get(JOBS_PATH, headers={"Origin": base})
        assert listed.status == 200 and job_id in [
            entry["job_id"] for entry in listed.json()["jobs"]
        ], listed.text

        # Cancellation of a job the lane already finished is the lane's clean refusal.
        refused = write(client, base, csrf, "POST", f"{JOBS_PATH}/{job_id}/cancel")
        assert_json_error(refused, 409, "job_finished")


def test_sigterm_stops_the_server_cleanly_and_releases_the_port(
    blocker_dir: Path, vault: Path, dist: Path, tmp_path: Path
) -> None:
    """SIGTERM is the stop an operator's tooling sends: exit 0, port free, no orphans.

    The launcher is the entry point this promise is pinned on. It owns SIGTERM and
    SIGINT for the life of the server and answers a stop request with a clean 0; the
    bare ``server`` module hands the signal to uvicorn, which shuts down gracefully
    and then re-raises it, so its exit status is the signal itself. Both stop cleanly
    and release the port; only the launcher's is an exit code.
    """
    home = tmp_path / "home"
    home.mkdir()
    data_dir = tmp_path / "data"
    port = free_port()
    with launcher(blocker_dir, data_dir, allowed_root=vault, port=port, home=home) as proc:
        proc.wait_for(LAUNCHER_OPEN_LINE.match, what="print the sign-in address")
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base)
        assert Client(base).get(HEALTH_PATH).status == 200

        # A booted server owns no children: the overlay listener binds nothing until
        # a screen asks, and the detection worker only exists for a detection job.
        assert child_pids(proc.proc.pid) == [], "the server must boot without children"

        code = proc.stop()
        if hasattr(signal, "SIGTERM"):
            assert code == 0, f"SIGTERM must be a clean exit, got {code}"
        assert "Traceback" not in proc.text("stderr"), proc.text("stderr")
        assert_port_released(port)

        # Nothing survives. The post-mortem ``pgrep -P`` is a formality — orphans are
        # reparented the moment this process is gone — so the real orphan guard is the
        # sweep for any live process whose command line still names this run's data
        # directory; the children were already pinned as none before the stop.
        assert child_pids(proc.proc.pid) == []
        assert processes_matching(str(data_dir)) == []


def test_server_module_also_stops_and_releases_its_port(
    blocker_dir: Path, vault: Path, dist: Path, tmp_path: Path
) -> None:
    """The bare server module stops on SIGTERM too: graceful, port free, no orphans.

    uvicorn re-raises the signal it shut down on, so this process's exit status is the
    signal rather than a code; what the acceptance contract asks of it is the same as
    of the launcher — gone, port immediately rebindable, nothing left behind.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    port = free_port()
    with server_module(
        blocker_dir, data_dir, static_dir=dist, allowed_roots=(vault,), port=port
    ) as proc:
        proc.wait_for(SERVER_BOOTSTRAP_LINE.match)
        proc.wait_for(UVICORN_BOUND_LINE.search, stream="stderr")
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base)

        code = proc.stop()
        # The exit status is uvicorn's re-raised signal (or 0 if a future uvicorn
        # swallows it), with the graceful-shutdown lines on stderr and no traceback in
        # either stream as the evidence that the stop was the orderly one rather than
        # a crash. A server that fell over with exit 1 fails here, not just on "is gone".
        assert_graceful_server_stop(proc, code)
        assert proc.proc.poll() is not None, "the server never stopped"
        assert_port_released(port)
        # As in the launcher test: the post-mortem child sweep is a formality; the
        # data-directory sweep is the real orphan guard.
        assert child_pids(proc.proc.pid) == []
        assert processes_matching(str(data_dir)) == []


def test_non_loopback_host_is_refused_and_the_credential_stays_out_of_the_log(
    blocker_dir: Path, vault: Path, dist: Path, tmp_path: Path
) -> None:
    """Neither entry point takes a ``--host``, and the access log redacts the credential."""
    home = tmp_path / "home"
    home.mkdir()

    # Both parsers refuse the unknown option before anything is built or bound.
    for entry, extra in (
        ("tekken_vod_helper.server", ("--data-dir", str(tmp_path / "refused-data"))),
        ("tekken_vod_helper.launcher", ("--no-browser", "--data-dir", str(home))),
    ):
        proc = ServerProcess(
            [sys.executable, "-m", entry, *extra, "--host", "0.0.0.0"],
            env=child_env(blocker_dir, home=home),
        )
        code = proc.proc.wait(timeout=READY_TIMEOUT_SECONDS)
        assert code != 0, (entry, proc.text("stdout"), proc.text("stderr"))
        assert "unrecognized arguments" in proc.text("stderr"), proc.text("stderr")
        assert "host" in proc.text("stderr"), proc.text("stderr")
        # Nothing was served: no credential line, no bound address, no sign-in address.
        assert "bootstrap:" not in proc.text("stdout"), proc.text("stdout")
        assert "Uvicorn running" not in proc.text("stderr"), proc.text("stderr")
        assert "open:" not in proc.text("stdout"), proc.text("stdout")

    # The credential is printed once on stdout and never once in the log: the one
    # request line that carries it comes back with the marker in its place.
    data_dir = tmp_path / "log-data"
    data_dir.mkdir()
    port = free_port()
    with server_module(
        blocker_dir, data_dir, static_dir=dist, allowed_roots=(vault,), port=port
    ) as proc:
        token = proc.wait_for(SERVER_BOOTSTRAP_LINE.match).group("token")
        proc.wait_for(UVICORN_BOUND_LINE.search, stream="stderr")
        base = f"http://127.0.0.1:{port}"
        wait_until_ready(base)

        open_session(base, token)
        # The access-log line for the bootstrap request exists and carries the marker.
        # uvicorn's access handler writes to stdout, so that is where the redaction
        # has to be observable — on the stream that carries every request line.
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        while REDACTED_TOKEN_MARK not in proc.text("stdout") and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
        assert REDACTED_TOKEN_MARK in proc.text("stdout"), proc.text("stdout")
        # The request line itself is there, with the credential in its stead.
        assert BOOTSTRAP_QUERY.split("?")[0] + "?" in proc.text("stdout"), proc.text("stdout")

        # The stop is checked for a crash as well: a server that fell over on SIGTERM
        # would not be the redaction contract's server.
        assert_graceful_server_stop(proc, proc.stop())

        stdout = proc.text("stdout")
        stderr = proc.text("stderr")
        # The one place the credential may live is its own start-up line; the access
        # log — every request line uvicorn wrote — never repeats it, on either stream.
        assert stdout.count(token) == 1, stdout
        assert token not in stderr, stderr