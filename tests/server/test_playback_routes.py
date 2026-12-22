"""Packet 12b — playback preparation HTTP routes and cached byte-range delivery.

The application under test is a real ``create_app`` driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8737``, with one approved file root holding the
recordings every scenario needs. No FFmpeg, no ffprobe and no network are involved:
the probe and the media tool are replaced through the ``playback_probe`` and
``playback_runner`` settings seams before the application is built, which is what lets
a test prove both that a preparation ran and that nothing was ever spawned. Jobs are
run by calling ``JobService.run_next`` on the test thread - the point of the lane being
synchronous - except for the cancellation-in-flight check, which starts one thread
deliberately and waits on events rather than on a clock.

What this contract pins, in the order the packet's rules matter:

* **Direct playback copies nothing.** An H.264/AAC MP4 answers ``ready`` with
  ``/api/v1/media/{grant_id}``, an identity source-time mapping, no cache directory
  ever created and no build command ever run.
* **The rest is a job.** An MKV is stream-copied into a cached MP4 and an
  unsupported-codec source is transcoded into a preview proxy, each as one cancellable
  job on packet 10's lane: 202 on submission, the job's state and log readable through
  the job routes, and the grant's state ending ``ready`` with an artifact URL and a
  non-zero source-time mapping measured from the built file.
* **The cache is the cache.** A repeat prepare is a hit: no second build, the same URL,
  and the hit visible in the job's own log. An active hold blocks LRU eviction until
  the stream ends, and the streaming answer holds the artifact for its whole duration
  so a player can never have the file pulled out from under it.
* **Cancellation is the lane's.** A queued preparation cancelled before it runs never
  reaches the executor; one cancelled mid-build stops the build, publishes nothing and
  answers ``cancelled`` on both the job and the state routes.
* **Delivery is packet 06's.** The artifact route serves whole, HEAD, 206, suffix,
  clamped and 416 answers with the same headers and refusals as the media route, and
  refuses unknown, unfinalized and malformed keys with one frozen 404 that never names
  a path and never serves a ``.tmp`` build.
* **Nothing this packet answers is a location.** The grant id is the only address; the
  artifact the cache key; and every body, error and job log line - across a complete
  run, a failed run and every refusal - carries no filesystem location.

Access is packet 03's and unchanged: the four checks in the frozen order on all three
routes, the CSRF header on the submission, and the frozen ``ErrorBody`` for every
refusal. ``ServerSettings`` keeps its five frozen dataclass fields with the playback
seams as ``InitVar`` pseudo-fields beside the rest.
"""

import asyncio
import dataclasses
import re
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.requests import ClientDisconnect, Request
from starlette.testclient import TestClient

from tekken_vod_helper.runtime.playback import MediaProbe, SourceIdentity
from tekken_vod_helper.runtime.processes import ProcessCancelled, ProcessResult
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.server.playback_routes import _artifact_chunks, _read_artifact
from tekken_vod_helper.server.schemas import (
    PlaybackPrepareRequest,
    PlaybackSourceTimeMapping,
    PlaybackStateView,
)

HOST = "127.0.0.1:8737"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
JOBS_PATH = "/api/v1/jobs"
MEDIA_PATH = "/api/v1/media"

PREPARE_PATH = "/api/v1/playback/prepare"
ARTIFACT_PATH = "/api/v1/playback/artifacts/{cache_key}"
STATE_PATH = "/api/v1/playback/{grant_id}"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-12b-bootstrap-3Kd8Wq7Zt1Rm5xY0"

BAD_HOST = "example.com:8737"
BAD_ORIGIN = "http://evil.example"

#: The payload every fake build "cuts" into its temp file, and so the size of every
#: cached artifact these tests ever publish.
ARTIFACT_PAYLOAD = b"prepared-media"

#: The timestamp origins the fake probes answer with: the game recording starts at
#: 2.0s, the built artifacts at 12.5s, so the remux mapping is non-zero on both sides.
SOURCE_START = 2.0
ARTIFACT_ORIGIN = 12.5
DIRECT_ORIGIN = 3.0

#: The recordings the vault holds, by name. Each one drives a different strategy.
FILES = {
    "direct.mp4": b"direct-source-bytes",
    "game.mkv": b"mkv-source-bytes",
    "legacy.avi": b"avi-source-bytes",
    "remux-b.mkv": b"second-mkv-source",
}

#: Anything of these shapes in a body or a log line means a location escaped the
#: redaction. A JSON body escapes a newline as ``\\n``, so a backslash on its own proves
#: nothing; these markers are how an absolute POSIX path shows up.
HOST_PATH_MARKERS = ("/home/", "/private/", "/var/", "/tmp/", "/Users/", "/Volumes/")
WINDOWS_PATH_IN_JSON = re.compile(r"[A-Za-z]:\\\\")

#: The frozen state-view shape, field for field.
STATE_FIELDS = {
    "grant_id",
    "status",
    "strategy",
    "explanation",
    "playback_url",
    "source_time_mapping",
    "job_id",
    "error",
}


# --------------------------------------------------------------- the fake outside world


def _result(command, *, returncode=0, stdout=""):
    return ProcessResult(
        argv=tuple(command),
        returncode=returncode,
        stdout=stdout,
        stderr="",
        stdout_truncated=False,
        stderr_truncated=False,
        seconds=0.25,
    )


def probe_for(path: Path) -> MediaProbe:
    """The injected probe: every vault file is what its name says, and so is every build.

    The built artifact is recognised by the runtime's temp-file prefix, which is how a
    remux or proxy gets a *measured* origin of its own instead of inheriting the
    source's - the fact the source-time mapping is built from.
    """
    name = Path(path).name
    if name.startswith("playback-"):
        return MediaProbe(
            container="mp4",
            video_codec="h264",
            audio_codec="aac",
            duration=3500.0,
            start_time=ARTIFACT_ORIGIN,
        )
    if name == "direct.mp4":
        return MediaProbe(
            container="mp4",
            video_codec="h264",
            audio_codec="aac",
            duration=60.0,
            start_time=DIRECT_ORIGIN,
        )
    if name in ("game.mkv", "remux-b.mkv"):
        return MediaProbe(
            container="matroska,webm",
            video_codec="h264",
            audio_codec="aac",
            duration=3600.0 if name == "game.mkv" else 1800.0,
            start_time=SOURCE_START if name == "game.mkv" else 0.0,
        )
    if name == "legacy.avi":
        return MediaProbe(
            container="avi",
            video_codec="mpeg4",
            audio_codec="mp3",
            duration=120.0,
            start_time=0.0,
        )
    raise AssertionError(f"unexpected probe target: {name!r}")


class FakePlaybackTool:
    """A ``ProcessRunner``-shaped fake for the media tool, never a real child.

    Every call is recorded, and a build writes ``ARTIFACT_PAYLOAD`` to its temp path
    exactly as a real encoder would write its output - which is what makes the cached
    artifact on disk a fact about the run rather than a counter. ``exit_code`` is how a
    test fails a build on purpose.
    """

    def __init__(self, *, exit_code: int = 0):
        self.exit_code = exit_code
        self.commands: list[list[str]] = []

    @property
    def builds(self) -> list[list[str]]:
        """The recorded commands that were builds rather than probes."""
        return [c for c in self.commands if not Path(c[0]).name.startswith("ffprobe")]

    def run(self, argv, *, timeout=None, cwd=None, env=None, on_stderr_line=None,
            cancel_check=None):
        command = [str(part) for part in argv]
        self.commands.append(command)
        if Path(command[0]).name.startswith("ffprobe"):
            return _result(command, returncode=self.exit_code, stdout="{}")
        Path(command[-1]).write_bytes(ARTIFACT_PAYLOAD)
        return _result(command, returncode=self.exit_code)


class BlockingPlaybackTool:
    """Parks the first build on two events so a test can cancel inside a running job.

    The poll loop is what makes the cancellation a cancellation in flight: the flag set
    through the job routes is observed by the child's stand-in while it is "running",
    and answering it the way ``ProcessRunner`` does - raising ``ProcessCancelled`` only
    after it really stopped - is what the runtime translates into the job's end.
    """

    def __init__(self):
        self.entered = threading.Event()
        self.resume = threading.Event()
        self.commands: list[list[str]] = []

    @property
    def builds(self) -> list[list[str]]:
        return [c for c in self.commands if not Path(c[0]).name.startswith("ffprobe")]

    def run(self, argv, *, timeout=None, cwd=None, env=None, on_stderr_line=None,
            cancel_check=None):
        command = [str(part) for part in argv]
        self.commands.append(command)
        if Path(command[0]).name.startswith("ffprobe"):
            return _result(command)
        self.entered.set()
        deadline = time.monotonic() + 30
        while True:
            if cancel_check is not None and cancel_check():
                raise ProcessCancelled("The media tool was stopped.", "", 0.0)
            if self.resume.wait(0.01):
                break
            if time.monotonic() > deadline:
                raise AssertionError("the test never released or cancelled the build")
        Path(command[-1]).write_bytes(ARTIFACT_PAYLOAD)
        return _result(command)


# ------------------------------------------------------------------------ the harness


def request_as(
    client: TestClient,
    method: str,
    path: str,
    *,
    host: str | None = None,
    origin: str | None | object = ...,
    csrf: str | None | object = ...,
    headers: dict | None = None,
    **kwargs,
):
    """One request carrying exactly the credentials the test asked for.

    ``origin=None``/``csrf=None`` mean "send no such header"; no client here has
    default headers, so nothing leaks a credential a test meant to withhold.
    """
    sent = dict(headers or {})
    if host is not None:
        sent["host"] = host
    if origin is not ... and origin is not None:
        sent["Origin"] = str(origin)
    if csrf is not ... and csrf is not None:
        sent[CSRF_HEADER] = str(csrf)
    return client.request(method, path, headers=sent or None, **kwargs)


@dataclasses.dataclass
class Access:
    """A bootstrapped client, the application it drives, and the tree it runs in."""

    app: FastAPI
    client: TestClient
    cookie: str
    csrf: str
    tmp_dir: Path
    data_dir: Path
    vault: Path
    tool: object

    def call(self, method, path, **kwargs):
        kwargs.setdefault("origin", ORIGIN)
        kwargs.setdefault("csrf", self.csrf)
        return request_as(self.client, method, path, **kwargs)

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    @property
    def jobs(self):
        return self.app.state.jobs

    @property
    def playback(self):
        return self.app.state.playback

    @property
    def cache(self):
        return self.app.state.playback.cache

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "playback_cache"

    # -- the lane ---------------------------------------------------------------

    def run_next(self):
        return self.jobs.run_next()

    def playback_job_ids(self) -> list[str]:
        return [
            job["job_id"]
            for job in self.get(JOBS_PATH).json()["jobs"]
            if job["kind"] == "playback"
        ]

    def job(self, job_id: str) -> dict:
        return self.get(f"{JOBS_PATH}/{job_id}").json()

    def log_lines(self, job_id: str) -> list[str]:
        return self.get(f"{JOBS_PATH}/{job_id}/log").json()["lines"]

    def cancel(self, job_id: str):
        return self.post(f"{JOBS_PATH}/{job_id}/cancel")

    # -- this packet's three routes ---------------------------------------------

    def grant(self, name: str) -> str:
        roots = self.get(ROOTS_PATH).json()
        response = self.post(GRANTS_PATH, json={"root_id": roots[0]["root_id"], "path": name})
        assert response.status_code == 201, response.text
        return response.json()["grant_id"]

    def prepare(self, grant_id: str, *, expect: int = 202) -> dict:
        response = self.call("POST", PREPARE_PATH, json={"grant_id": grant_id})
        assert response.status_code == expect, response.text
        return response.json()

    def state(self, grant_id: str, *, expect: int = 200) -> dict:
        response = self.call("GET", STATE_PATH.format(grant_id=grant_id))
        assert response.status_code == expect, response.text
        return response.json()

    def get_artifact(self, key: str, **kwargs):
        return self.call("GET", ARTIFACT_PATH.format(cache_key=key), **kwargs)

    def head_artifact(self, key: str, **kwargs):
        return self.call("HEAD", ARTIFACT_PATH.format(cache_key=key), **kwargs)

    def artifact_key(self, grant_id: str) -> str:
        """The cache key a ready state's artifact URL names."""
        url = self.state(grant_id)["playback_url"]
        assert url and url.startswith("/api/v1/playback/artifacts/"), url
        return url.rsplit("/", 1)[-1]


def open_session(
    tmp_path: Path,
    *,
    tool: object | None = None,
    cache_bytes: int | None = None,
) -> Access:
    """A real application, built with its probe and media tool already fake."""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    vault = tmp_path / "vault"
    vault.mkdir(parents=True)
    for name, payload in FILES.items():
        (vault / name).write_bytes(payload)
    fake = FakePlaybackTool() if tool is None else tool
    extra = {} if cache_bytes is None else {"playback_cache_bytes": cache_bytes}
    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            allowed_roots=(vault,),
            bootstrap_token=BOOTSTRAP_TOKEN,
            playback_probe=probe_for,
            playback_runner=fake,
            **extra,
        )
    )
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    started = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert started.status_code == 303, started.text
    cookie = client.cookies.get(SESSION_COOKIE)
    assert cookie, "the cookie is the credential"
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    return Access(
        app=app,
        client=client,
        cookie=cookie,
        csrf=session.json()["csrf_token"],
        tmp_dir=tmp_path,
        data_dir=data_dir,
        vault=vault,
        tool=fake,
    )


@pytest.fixture
def access(tmp_path: Path) -> Access:
    return open_session(tmp_path)


def assert_json_error(response, status_code: int, code: str) -> dict:
    """Right status, JSON, never HTML, and the frozen ``ErrorBody`` shape."""
    assert response.status_code == status_code, (
        f"{response.request.method} {response.request.url}",
        response.status_code,
        response.text,
    )
    assert response.headers["content-type"].startswith("application/json"), (
        response.headers["content-type"]
    )
    assert "<html" not in response.text.lower(), response.text
    if response.request.method == "HEAD":
        # A HEAD answer carries no body by definition, so the declared JSON type
        # above is the whole contract for it.
        return {}
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"], body
    assert isinstance(body["details"], dict), body
    assert isinstance(body["retryable"], bool), body
    return body


def assert_seekable_headers(response, media_type: str, length: int) -> None:
    """The four headers every 200 and every 206 carries, whatever method asked."""
    assert response.headers["accept-ranges"] == "bytes", response.headers
    assert response.headers["cache-control"] == "no-store", response.headers
    assert response.headers["content-type"] == media_type, response.headers
    assert response.headers["content-length"] == str(length), response.headers


# ------------------------------------------------------------------ settings and shapes


def test_server_settings_keeps_its_five_frozen_fields_and_the_playback_seams(tmp_path):
    """The playback seams are wiring, not identity: the five fields never grow."""
    settings = ServerSettings(data_dir=tmp_path)
    assert [field.name for field in dataclasses.fields(settings)] == [
        "data_dir",
        "static_dir",
        "instance_id",
        "allowed_roots",
        "bootstrap_token",
    ]
    assert settings.playback_probe is None
    assert settings.playback_runner is None
    assert settings.playback_cache_bytes is None

    probe = probe_for
    wired = ServerSettings(
        data_dir=tmp_path,
        playback_probe=probe,
        playback_runner=FakePlaybackTool(),
        playback_cache_bytes=4096,
    )
    assert wired.playback_probe is probe
    assert wired.playback_cache_bytes == 4096
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.data_dir = tmp_path / "other"


def test_the_playback_schemas_carry_exactly_the_frozen_fields():
    assert set(PlaybackPrepareRequest.model_fields) == {"grant_id"}
    assert set(PlaybackSourceTimeMapping.model_fields) == {
        "source_start_time",
        "artifact_origin",
        "is_vfr",
    }
    assert set(PlaybackStateView.model_fields) == STATE_FIELDS


# ------------------------------------------------------------------------ direct play


def test_direct_mp4_preparation_serves_the_original_without_touching_the_cache(access):
    """The plan's "no full-source copy for direct mode", held end to end."""
    grant = access.grant("direct.mp4")
    submitted = access.prepare(grant)
    assert submitted["status"] == "queued"
    assert submitted["strategy"] is None
    assert submitted["playback_url"] is None
    assert submitted["source_time_mapping"] is None
    assert submitted["job_id"]
    assert access.job(submitted["job_id"])["state"] == "queued"

    finished = access.run_next()
    assert finished is not None and finished.state == "succeeded"

    state = access.state(grant)
    assert state["status"] == "ready"
    assert state["strategy"] == "direct"
    assert state["playback_url"] == f"{MEDIA_PATH}/{grant}"
    # Direct playback maps to itself: the artifact is the source file.
    assert state["source_time_mapping"] == {
        "source_start_time": DIRECT_ORIGIN,
        "artifact_origin": DIRECT_ORIGIN,
        "is_vfr": False,
    }
    assert state["error"] is None
    assert state["explanation"]

    # Zero cache copy: no build ran, and the cache directory was never created.
    assert access.tool.builds == []
    assert not access.cache_dir.exists()

    # The original is served through packet 06's route, whole and by range.
    served = access.get(f"{MEDIA_PATH}/{grant}")
    assert served.status_code == 200, served.text
    assert served.content == FILES["direct.mp4"]
    partial = access.get(f"{MEDIA_PATH}/{grant}", headers={"Range": "bytes=0-3"})
    assert partial.status_code == 206
    assert partial.content == FILES["direct.mp4"][:4]

    job = access.job(submitted["job_id"])
    assert job["artifacts"] == ["playback:direct"]


# ----------------------------------------------------------------------- the job life


def test_mkv_remux_runs_as_a_job_and_ends_ready_with_a_cached_artifact(access):
    """202 -> the job's state and log -> a ready state with a real artifact behind it."""
    grant = access.grant("game.mkv")
    submitted = access.prepare(grant)
    assert submitted["status"] == "queued"
    assert set(submitted) == STATE_FIELDS
    job_id = submitted["job_id"]
    assert access.job(job_id)["state"] == "queued"
    assert access.state(grant)["status"] == "queued"
    assert access.state(grant)["playback_url"] is None

    finished = access.run_next()
    assert finished is not None and finished.state == "succeeded"

    job = access.job(job_id)
    assert job["state"] == "succeeded"
    lines = access.log_lines(job_id)
    assert any("probing" in line for line in lines), lines
    assert any("preparing" in line for line in lines), lines
    assert any("publishing" in line for line in lines), lines
    assert any("ready" in line for line in lines), lines

    state = access.state(grant)
    assert state["status"] == "ready"
    assert state["strategy"] == "remux"
    key = state["playback_url"].rsplit("/", 1)[-1]
    assert re.fullmatch(r"[0-9a-f]{64}", key), key
    assert state["playback_url"] == f"/api/v1/playback/artifacts/{key}"
    # The mapping is non-zero on both sides: the source starts at 2.0s and the built
    # artifact's presentation was measured at 12.5s before publication.
    assert state["source_time_mapping"] == {
        "source_start_time": SOURCE_START,
        "artifact_origin": ARTIFACT_ORIGIN,
        "is_vfr": False,
    }
    assert state["error"] is None

    # The artifact is a finalized cache entry: the MP4 plus its sidecar, and one build.
    assert (access.cache_dir / f"{key}.mp4").read_bytes() == ARTIFACT_PAYLOAD
    assert (access.cache_dir / f"{key}.meta.json").is_file()
    assert len(access.tool.builds) == 1
    assert job["artifacts"] == [f"playback:artifact:{key}"]


def test_a_repeat_prepare_hits_the_cache_without_a_second_build(access):
    """The warm path: a fresh job, a cache hit, and no second build command."""
    grant = access.grant("game.mkv")
    access.prepare(grant)
    access.run_next()
    first = access.state(grant)
    builds_after_first = len(access.tool.builds)
    assert builds_after_first == 1

    again = access.prepare(grant)
    assert again["status"] == "queued"
    assert again["job_id"] != first["job_id"]
    finished = access.run_next()
    assert finished is not None and finished.state == "succeeded"

    second = access.state(grant)
    assert second["status"] == "ready"
    assert second["playback_url"] == first["playback_url"]
    assert len(access.tool.builds) == builds_after_first, "the cache was not hit"
    assert any(
        "cache-hit" in line for line in access.log_lines(again["job_id"])
    ), access.log_lines(again["job_id"])


def test_an_unsupported_codec_is_transcoded_into_a_preview_proxy(access):
    """AVI with mpeg4/mp3 is not browser-playable, so a proxy is built and served."""
    grant = access.grant("legacy.avi")
    access.prepare(grant)
    access.run_next()
    state = access.state(grant)
    assert state["status"] == "ready"
    assert state["strategy"] == "proxy"
    assert state["playback_url"].startswith("/api/v1/playback/artifacts/")
    assert state["source_time_mapping"] == {
        "source_start_time": 0.0,
        "artifact_origin": ARTIFACT_ORIGIN,
        "is_vfr": False,
    }
    assert len(access.tool.builds) == 1
    served = access.get_artifact(state["playback_url"].rsplit("/", 1)[-1])
    assert served.status_code == 200, served.text
    assert served.content == ARTIFACT_PAYLOAD


def test_a_second_prepare_while_one_is_active_reuses_the_job(access):
    """A double-clicked button reuses the queued job instead of queueing a duplicate."""
    grant = access.grant("game.mkv")
    first = access.prepare(grant)
    second = access.prepare(grant)
    assert second["status"] == "queued"
    assert second["job_id"] == first["job_id"]
    assert len(access.playback_job_ids()) == 1

    access.run_next()
    assert access.state(grant)["status"] == "ready"
    assert len(access.tool.builds) == 1


# ----------------------------------------------------------------------- cancellation


def test_cancelling_a_queued_preparation_stops_it_before_it_runs(access):
    """The lane cancels a queued job outright; the state route reconciles with it."""
    grant = access.grant("game.mkv")
    submitted = access.prepare(grant)
    job_id = submitted["job_id"]

    cancelled = access.cancel(job_id)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled"

    state = access.state(grant)
    assert state["status"] == "cancelled"
    assert state["job_id"] == job_id
    assert state["playback_url"] is None

    # Nothing ran: the lane never called the executor, and the answer stays cancelled.
    assert access.run_next() is None
    assert access.tool.commands == []
    assert access.state(grant)["status"] == "cancelled"
    assert not access.cache_dir.exists() or not list(access.cache_dir.glob("*.mp4"))


def test_cancelling_a_running_preparation_stops_the_build(tmp_path):
    """The cancel flag reaches the child's stand-in mid-build, and nothing is published."""
    tool = BlockingPlaybackTool()
    access = open_session(tmp_path, tool=tool)
    grant = access.grant("game.mkv")
    submitted = access.prepare(grant)
    job_id = submitted["job_id"]

    worker = threading.Thread(target=access.run_next, name="lane-under-test")
    worker.start()
    try:
        assert tool.entered.wait(10), "the preparation never reached its build"
        cancelling = access.cancel(job_id)
        assert cancelling.status_code == 200, cancelling.text
        assert cancelling.json()["cancel_requested"] is True
        # The flag is set before the join, and the parked build polls it every tick, so
        # the worker comes back on its own; resume only releases it if that fails.
        worker.join(15)
    finally:
        tool.resume.set()
    assert not worker.is_alive(), "the lane did not come back"

    assert access.job(job_id)["state"] == "cancelled"
    state = access.state(grant)
    assert state["status"] == "cancelled"
    assert state["playback_url"] is None
    # The half-built temp file was discarded; no artifact was published.
    assert not list(access.cache_dir.glob("*.mp4"))
    assert not list(access.cache_dir.glob("*.tmp"))


# ---------------------------------------------------------------- artifact delivery


def test_artifact_delivery_matches_the_media_route_range_contract(access):
    """Whole, HEAD, 206, suffix, clamped and 416 - packet 06's contract, artifact-wide."""
    grant = access.grant("game.mkv")
    access.prepare(grant)
    access.run_next()
    key = access.artifact_key(grant)
    total = len(ARTIFACT_PAYLOAD)

    whole = access.get_artifact(key)
    assert whole.status_code == 200, whole.text
    assert whole.content == ARTIFACT_PAYLOAD
    assert_seekable_headers(whole, "video/mp4", total)
    assert "content-range" not in whole.headers, whole.headers

    head = access.head_artifact(key)
    assert head.status_code == 200, head.text
    assert head.content == b""
    for name in ("accept-ranges", "content-type", "content-length", "cache-control"):
        assert head.headers[name] == whole.headers[name], name

    partial = access.get_artifact(key, headers={"Range": "bytes=0-3"})
    assert partial.status_code == 206, partial.text
    assert partial.content == ARTIFACT_PAYLOAD[:4]
    assert partial.headers["content-range"] == f"bytes 0-3/{total}"
    assert_seekable_headers(partial, "video/mp4", 4)

    suffix = access.get_artifact(key, headers={"Range": "bytes=-4"})
    assert suffix.status_code == 206, suffix.text
    assert suffix.content == ARTIFACT_PAYLOAD[-4:]
    assert suffix.headers["content-range"] == f"bytes {total - 4}-{total - 1}/{total}"

    open_ended = access.get_artifact(key, headers={"Range": f"bytes={total - 4}-"})
    assert open_ended.status_code == 206, open_ended.text
    assert open_ended.content == ARTIFACT_PAYLOAD[-4:]

    clamped = access.get_artifact(key, headers={"Range": f"bytes=0-{total + 100}"})
    assert clamped.status_code == 206, clamped.text
    assert clamped.content == ARTIFACT_PAYLOAD
    assert clamped.headers["content-range"] == f"bytes 0-{total - 1}/{total}"

    head_range = access.head_artifact(key, headers={"Range": "bytes=0-3"})
    assert head_range.status_code == 206, head_range.text
    assert head_range.content == b""
    assert head_range.headers["content-range"] == f"bytes 0-3/{total}"

    for spec in (f"bytes={total + 10}-", "bytes=abc", "bytes=5-2", "bytes=0-1, 4-5",
                 "chars=0-3", f"bytes=-{total + 100}"[:-1] + "x"):
        refusal = access.get_artifact(key, headers={"Range": spec})
        assert refusal.status_code == 416, (spec, refusal.status_code, refusal.text)
        assert refusal.headers["content-range"] == f"bytes */{total}", refusal.headers
        body = assert_json_error(refusal, 416, "range_not_satisfiable")
        assert body["retryable"] is False


def test_the_artifact_route_refuses_unknown_and_unfinalized_keys(access):
    """One frozen 404 for every key that has no finalized artifact - and no path in it."""
    assert_json_error(access.get_artifact("a" * 64), 404, "artifact_not_found")
    # Malformed shapes never reach the cache: the route's own key gate answers first.
    # (A traversal key cannot even arrive: the client normalizes it into another path,
    # and the router's own 404 answers it before any playback code runs.)
    for bad in ("not-a-key", "A" * 64, "b" * 63, "d" * 65, "c" * 64 + ".mp4", "e" * 63 + "g"):
        response = access.get_artifact(bad)
        assert_json_error(response, 404, "artifact_not_found")
        assert_json_error(access.head_artifact(bad), 404, "artifact_not_found")

    # A key whose build is still in flight has only a .tmp: never served, never named.
    source = access.vault / "game.mkv"
    key = SourceIdentity.for_source(source, "remux").cache_key()
    access.cache_dir.mkdir(parents=True, exist_ok=True)
    (access.cache_dir / f"{key}.tmp").write_bytes(b"half a build")
    response = access.get_artifact(key)
    assert_json_error(response, 404, "artifact_not_found")
    assert "half a build" not in response.text
    assert str(source) not in response.text


def test_the_streaming_answer_holds_the_artifact_for_the_whole_stream(access):
    """The hold is active mid-stream and released when the stream ends, early or late."""
    grant = access.grant("game.mkv")
    access.prepare(grant)
    access.run_next()
    key = access.artifact_key(grant)
    path = access.cache.artifact_path(key)
    total = path.stat().st_size
    assert access.cache.active_count(key) == 0

    # What the handler does before answering, and what the stream does around it.
    hold = access.playback.artifact_hold(key)
    hold.acquire()
    chunks = _artifact_chunks(hold, path, 0, total)
    first = next(chunks)
    assert first
    assert access.cache.active_count(key) == 1, "the artifact is held mid-stream"
    chunks.close()  # a client that goes away mid-stream
    assert access.cache.active_count(key) == 0, "the hold cannot leak"

    # A stream that runs to its end releases exactly once as well.
    hold = access.playback.artifact_hold(key)
    hold.acquire()
    rest = _artifact_chunks(hold, path, len(first), total - len(first))
    assert b"".join(rest) == ARTIFACT_PAYLOAD[len(first):]
    assert access.cache.active_count(key) == 0

    # Releasing twice - the generator's finally and the response wrapper's - is a no-op,
    # so the count can never go negative or release someone else's hold.
    hold.release()
    assert access.cache.active_count(key) == 0


def test_an_active_hold_blocks_lru_eviction_until_the_stream_ends(tmp_path):
    """With a player holding the artifact, a new build is disk_full, not an eviction."""
    access = open_session(tmp_path, cache_bytes=len(ARTIFACT_PAYLOAD) + 6)
    first_grant = access.grant("game.mkv")
    access.prepare(first_grant)
    access.run_next()
    first_key = access.artifact_key(first_grant)
    first_artifact = access.cache_dir / f"{first_key}.mp4"
    assert first_artifact.is_file()

    # A player is streaming the first artifact: the route's hold is active.
    access.cache.acquire(first_key)
    try:
        second_grant = access.grant("remux-b.mkv")
        first_submission = access.prepare(second_grant)
        finished = access.run_next()
        assert finished is not None
        assert finished.state == "failed"
        state = access.state(second_grant)
        assert state["status"] == "failed"
        assert state["error"]["code"] == "disk_full"
        # The held artifact survived: eviction refused rather than evicting it.
        assert first_artifact.is_file()
        assert access.cache.active_count(first_key) == 1
    finally:
        access.cache.release(first_key)
    assert access.cache.active_count(first_key) == 0

    # With the stream over, the same budget fits by evicting the inactive entry.
    again = access.prepare(second_grant)
    assert again["status"] == "queued"
    assert again["job_id"] != first_submission["job_id"]
    finished = access.run_next()
    assert finished is not None and finished.state == "succeeded"
    state = access.state(second_grant)
    assert state["status"] == "ready"
    assert not first_artifact.is_file(), "the inactive entry was not reclaimed"
    second_key = state["playback_url"].rsplit("/", 1)[-1]
    assert (access.cache_dir / f"{second_key}.mp4").is_file()


def test_a_full_stream_release_the_hold(access):
    """A real TestClient GET streams the artifact and returns the hold to zero."""
    grant = access.grant("game.mkv")
    access.prepare(grant)
    access.run_next()
    key = access.artifact_key(grant)
    assert access.cache.active_count(key) == 0
    response = access.get_artifact(key)
    assert response.status_code == 200, response.text
    assert response.content == ARTIFACT_PAYLOAD
    assert access.cache.active_count(key) == 0, "the route's hold was not released"


def test_the_hold_is_released_when_the_response_start_send_fails(access):
    """The BLOCKER regression: a client gone before the body starts must not leak the hold.

    Starlette sends ``http.response.start`` before it iterates the body, so a send that
    fails there - a client that disconnected while the response was being set up - leaves
    the streaming generator never started, and a generator that never starts never runs
    its ``finally``. The response wrapper's ``finally`` is what releases the hold in that
    case; without it the key would be unevictable for the life of the process, and enough
    leaked holds would starve the LRU budget into ``disk_full``.
    """
    grant = access.grant("game.mkv")
    access.prepare(grant)
    access.run_next()
    key = access.artifact_key(grant)
    assert access.cache.active_count(key) == 0

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/api/v1/playback/artifacts/{key}",
        "raw_path": f"/api/v1/playback/artifacts/{key}".encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"127.0.0.1:8737")],
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8737),
        "app": access.app,
    }

    async def no_body():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send_gone(message):
        # The client is gone before the response even starts: the very first send fails.
        if message["type"] == "http.response.start":
            raise OSError("client disconnected before the response started")
        raise AssertionError(f"unexpected ASGI message: {message['type']}")

    async def build_then_disconnect():
        # The route acquires the hold and builds the streaming response.
        request = Request(scope, no_body)
        response = await _read_artifact(key, request)
        assert access.cache.active_count(key) == 1, "the route did not acquire the hold"
        # Driving the response with the failing send must raise and must release the hold.
        with pytest.raises(ClientDisconnect):
            await response(scope, no_body, send_gone)

    asyncio.run(build_then_disconnect())
    assert access.cache.active_count(key) == 0, "the hold leaked on a pre-body disconnect"


# ---------------------------------------------------------------------- refusals


def test_an_unknown_grant_is_refused_and_queues_no_job(access):
    unknown = "not-a-real-grant-id"
    response = request_as(
        access.client, "POST", PREPARE_PATH,
        origin=ORIGIN, csrf=access.csrf, json={"grant_id": unknown},
    )
    assert_json_error(response, 404, "grant_not_found")
    state = request_as(access.client, "GET", STATE_PATH.format(grant_id=unknown))
    assert_json_error(state, 404, "grant_not_found")
    assert access.playback_job_ids() == []
    assert access.tool.commands == []


def test_every_playback_route_is_behind_the_session_and_csrf_checks(access):
    """The four checks run before a grant or a cache key is resolved on all three routes."""
    grant = access.grant("game.mkv")
    access.prepare(grant)
    access.run_next()
    key = access.artifact_key(grant)

    anonymous = TestClient(access.app, base_url=BASE_URL, follow_redirects=False)
    assert_json_error(
        request_as(anonymous, "POST", PREPARE_PATH, origin=ORIGIN,
                   json={"grant_id": grant}),
        401, "unauthenticated",
    )
    assert_json_error(
        request_as(anonymous, "GET", STATE_PATH.format(grant_id=grant)),
        401, "unauthenticated",
    )
    assert_json_error(
        request_as(anonymous, "GET", ARTIFACT_PATH.format(cache_key=key)),
        401, "unauthenticated",
    )
    assert_json_error(
        request_as(anonymous, "HEAD", ARTIFACT_PATH.format(cache_key=key)),
        401, "unauthenticated",
    )

    # A session of this application, but not its CSRF token, cannot submit.
    assert_json_error(
        request_as(access.client, "POST", PREPARE_PATH, origin=ORIGIN, csrf=None,
                   json={"grant_id": grant}),
        403, "csrf_failed",
    )
    assert_json_error(
        request_as(access.client, "POST", PREPARE_PATH, origin=ORIGIN, csrf="wrong",
                   json={"grant_id": grant}),
        403, "csrf_failed",
    )
    assert_json_error(
        request_as(access.client, "POST", PREPARE_PATH, origin=BAD_ORIGIN,
                   csrf=access.csrf, json={"grant_id": grant}),
        403, "forbidden_origin",
    )
    assert_json_error(
        request_as(access.client, "POST", PREPARE_PATH, host=BAD_HOST, origin=ORIGIN,
                   csrf=access.csrf, json={"grant_id": grant}),
        403, "forbidden_host",
    )
    # The refused requests queued nothing: the lane holds only the job this
    # application submitted at the start of the test.
    assert len(access.playback_job_ids()) == 1


def test_prepare_refuses_malformed_bodies_without_queueing_anything(access):
    for payload in (
        {},
        {"grant_id": ""},
        {"grant_id": 5},
        {"grant_id": None},
        {"other": "x"},
        ["not", "an", "object"],
    ):
        response = request_as(
            access.client, "POST", PREPARE_PATH,
            origin=ORIGIN, csrf=access.csrf, json=payload,
        )
        assert_json_error(response, 422, "invalid_request")
    for raw in (b"not json at all", b"null", b""):
        response = access.client.request(
            "POST", PREPARE_PATH,
            headers={"Origin": ORIGIN, CSRF_HEADER: access.csrf},
            content=raw,
        )
        assert_json_error(response, 422, "invalid_request")
    assert access.playback_job_ids() == []
    assert access.tool.commands == []


def test_a_failing_build_fails_the_job_with_a_clean_sanitized_code(tmp_path):
    access = open_session(tmp_path, tool=FakePlaybackTool(exit_code=1))
    grant = access.grant("game.mkv")
    submitted = access.prepare(grant)
    finished = access.run_next()
    assert finished is not None and finished.state == "failed"

    job = access.job(submitted["job_id"])
    assert job["state"] == "failed"
    assert job["error"] == {
        "code": "preparation_failed",
        "message": "Playback preparation failed.",
    }
    state = access.state(grant)
    assert state["status"] == "failed"
    assert state["error"]["code"] == "preparation_failed"
    assert state["playback_url"] is None
    assert state["source_time_mapping"] is None
    # The half-built temp file never survives as an artifact or as debris.
    assert not list(access.cache_dir.glob("*.mp4"))
    assert not list(access.cache_dir.glob("*.tmp"))


# ------------------------------------------------------------------------- redaction


def test_no_playback_answer_names_a_filesystem_location(tmp_path):
    """Every body, error and log line of a full and a failed run, against every location."""
    access = open_session(tmp_path)
    grant = access.grant("game.mkv")
    submitted = access.call("POST", PREPARE_PATH, json={"grant_id": grant})
    assert submitted.status_code == 202, submitted.text
    job_id = submitted.json()["job_id"]
    access.run_next()
    state = access.call("GET", STATE_PATH.format(grant_id=grant))
    key = state.json()["playback_url"].rsplit("/", 1)[-1]
    artifact = access.get_artifact(key)
    partial = access.get_artifact(key, headers={"Range": "bytes=0-2"})
    bad = access.get_artifact("a" * 64)
    unknown_state = request_as(access.client, "GET", STATE_PATH.format(grant_id="nope"))
    unknown_grant = request_as(
        access.client, "POST", PREPARE_PATH,
        origin=ORIGIN, csrf=access.csrf, json={"grant_id": "nope"},
    )
    job = access.call("GET", f"{JOBS_PATH}/{job_id}")
    lines = access.log_lines(job_id)

    failing = open_session(tmp_path / "failing", tool=FakePlaybackTool(exit_code=1))
    f_grant = failing.grant("game.mkv")
    f_submitted = failing.call("POST", PREPARE_PATH, json={"grant_id": f_grant})
    failing.run_next()
    f_state = failing.call("GET", STATE_PATH.format(grant_id=f_grant))
    assert f_state.json()["status"] == "failed"
    assert f_state.json()["error"]["code"] == "preparation_failed"
    f_job = failing.call("GET", f"{JOBS_PATH}/{f_submitted.json()['job_id']}")

    bodies = [
        submitted.text,
        state.text,
        artifact.text,
        partial.text,
        bad.text,
        unknown_state.text,
        unknown_grant.text,
        job.text,
        f_state.text,
        f_job.text,
    ]
    bodies.extend(lines)
    bodies.extend(failing.log_lines(f_submitted.json()["job_id"]))
    haystack = "\n".join(bodies)

    for location in (
        access.vault,
        access.data_dir,
        access.cache_dir,
        access.tmp_dir,
        failing.vault,
        failing.data_dir,
    ):
        assert str(location) not in haystack, (location, haystack[:400])
    for marker in HOST_PATH_MARKERS:
        assert marker not in haystack, (marker, haystack[:400])
    assert not WINDOWS_PATH_IN_JSON.search(haystack), haystack[:400]
    for secret in (BOOTSTRAP_TOKEN, access.csrf, access.cookie):
        assert secret not in haystack, secret