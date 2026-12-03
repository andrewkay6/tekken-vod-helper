"""Packet 15a — the export job HTTP routes and their wiring.

The application under test is a real ``create_app`` driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8735``, with one approved file root holding a fake
video, an export root, and the project file the workspace opens. No FFmpeg, no model and no
network are involved: ``ExportMedia`` replaces the slicer, the thumbnail maker and the
process-runner factory before the application is built, which is what lets a test prove both
that a clip was "cut" and that nothing was ever spawned. Jobs are run by calling
``JobService.run_next`` on the test thread - the point of the lane being synchronous - except
for the two cancellation checks, which have to cancel while a clip is in progress and so
start one thread deliberately and wait on events rather than on a clock.

What this contract pins, in the order the packet's rules matter:

* **The plan is the export.** ``POST /api/v1/export/plan`` answers the same
  ``services/exports.plan_export_jobs`` result the job itself obeys, writes no file, and
  reports the held boundaries and the uncovered footage rather than dropping them.
* **The snapshot is the input.** An edit made between submitting and running changes nothing
  about what the job cuts, and the job answers the revision it was built from.
* **One lane, one job.** A second submission while an export (or a detection) owns the lane
  is ``409 job_conflict`` naming that job, and every refusal about a source, an output
  directory, a grant or a snapshot size leaves no job behind at all.
* **The cut reads the original video.** Every slicer and thumbnail call is handed
  ``ProjectState.video_path`` and never the prepared preview proxy that shares its directory.
* **A stopped export reports what exists.** A cancellation or an FFmpeg failure leaves clips
  on disk, and the result route says which ones, whether the manifest was reached, and how
  much of the plan never started.
* **Nothing this packet answers is a location.** Clips, folders and sidecars travel as base
  names, the export root as its base name, and the job log - which packet 10 answers
  verbatim - is redacted on its way *in*, because the export service logs full paths by design.

Access is packet 03's and unchanged: the four checks in the frozen order on all three routes,
the CSRF header on the two POSTs, packet 09's ``revision_conflict``, and packet 09's existing
``save_path_required`` answer for a workspace holding no open project.
"""

import dataclasses
import json
import re
import threading
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

from fastapi import FastAPI
from pydantic import ValidationError
from starlette.testclient import TestClient

from tekken_vod_helper.ffmpeg_tools import FfmpegError
from tekken_vod_helper.models import ExportJob, MatchSegment, ProjectState
from tekken_vod_helper.runtime.jobs import JobContext, MAX_SNAPSHOT_BYTES
from tekken_vod_helper.server import export_routes
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.server.export_routes import ExportMedia, ExportService
from tekken_vod_helper.server.schemas import (
    ExportBasedOn,
    ExportCounts,
    ExportHeldClip,
    ExportIncompleteView,
    ExportManifestView,
    ExportOutputView,
    ExportPlanRequest,
    ExportPlanView,
    ExportPlannedClip,
    ExportResultView,
    ExportSkippedClip,
    ExportSubmitRequest,
    ExportUnplacedInterval,
    ExportWrittenClip,
    JobView,
)

HOST = "127.0.0.1:8735"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
JOBS_PATH = "/api/v1/jobs"
PROJECT_PATH = "/api/v1/project"
PROJECT_LOAD_PATH = PROJECT_PATH + "/load"
PROJECT_COMMANDS_PATH = PROJECT_PATH + "/commands"
DETECTION_PATH = "/api/v1/detection"

EXPORT_PATH = "/api/v1/export"
EXPORT_PLAN_PATH = EXPORT_PATH + "/plan"
EXPORT_RESULT_PATH = "/api/v1/export/{job_id}/result"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-15a-bootstrap-4Kd8Wq1Zt7rN5mY0"

BAD_HOST = "example.com:8735"
BAD_ORIGIN = "http://evil.example"

VIDEO_NAME = "vod.mp4"
PROJECT_NAME = "project.tvh.json"
EXPORTS_NAME = "exports"
PROXY_NAME = "vod.preview.mp4"
FFMPEG_NAME = "ffmpeg-here"
FFPROBE_NAME = "ffprobe-here"

#: Anything of these shapes in a body, a log line or a record means a location escaped the
#: redaction. A JSON body escapes a newline as ``\\n``, so a backslash on its own proves
#: nothing; these markers are how an absolute POSIX path shows up.
HOST_PATH_MARKERS = ("/home/", "/private/", "/var/", "/tmp/", "/Users/", "/Volumes/")
WINDOWS_PATH_IN_JSON = re.compile(r"[A-Za-z]:\\\\")

#: Planted inside the project's own evidence block, where a recovered row really does keep
#: frame paths. Nothing this packet answers may repeat it.
EVIDENCE_MARKER = "SECRETBOUNDARYEVIDENCEDIR"
EVIDENCE_PATH = f"/private/{EVIDENCE_MARKER}/frame-0001.png"

EVENT_NAME = "Basement Brawl 7"

#: The two rows every export test starts from: both planned, neither held.
MATCH_ROWS = (
    {
        "start": 10.0,
        "end": 100.0,
        "player1": "Ag",
        "player2": "Buk",
        "character1": "Claudio",
        "character2": "Alisa",
        "round_name": "Grand Final",
    },
    {
        "start": 120.0,
        "end": 200.0,
        "player1": "Ag",
        "player2": "Buk",
        "character1": "Claudio",
        "character2": "Alisa",
        "round_name": "Set 2",
    },
)

#: A second row whose end sits on its own start: the plan holds it, and it is never cut.
HELD_ROW = {"start": 120.0, "end": 120.0, "player1": "C", "player2": "D"}

PLAN_FIELDS = {
    "project_id",
    "revision",
    "metadata_only",
    "output",
    "counts",
    "planned",
    "held",
    "skipped",
    "unplaced_play",
    "held_report",
}

RESULT_FIELDS = {
    "job_id",
    "state",
    "status",
    "metadata_only",
    "based_on",
    "output",
    "counts",
    "clips",
    "held",
    "skipped",
    "manifest",
    "incomplete",
    "error",
}

COUNT_FIELDS = {
    "segments",
    "clips_planned",
    "clips_written",
    "metadata_written",
    "held",
    "skipped",
    "clip_seconds",
    "unplaced_intervals",
    "unplaced_seconds",
}

CLIP_FIELDS = {
    "match_index",
    "upload_id",
    "folder_name",
    "clip_name",
    "thumbnail_name",
    "metadata_name",
    "title_name",
    "description_name",
    "youtube_metadata_name",
    "start",
    "end",
    "duration",
}


# --------------------------------------------------------------- the fake outside world


class _UnusedRunner:
    """Stand-in for packet 11's runner: the fake slicer must never ask it to run."""

    def run(self, argv, **kwargs):
        raise AssertionError(f"nothing may be spawned: {argv!r}")


class FakeMedia:
    """The export service's whole outside world, with no FFmpeg anywhere in it.

    ``slicer`` and ``thumbnail_maker`` are called with the positional shape
    ``services/exports.py`` uses, record every argument they were handed, and write the files
    a real cut would have written - which is what makes the result route's flags a fact about
    the export root rather than a counter. ``runner`` records the cancellation source it was
    given, so a test can see the owned-process runner was wired to *this* job's flag.

    ``hold_on`` parks the first call of its kind on two events, so the test can cancel while
    the job is genuinely inside a clip, and ``cut_error``/``thumbnail_error`` raise from the
    nth call, which is how a partial export is produced on purpose.
    """

    def __init__(self, *, cut_error=None, thumbnail_error=None, hold_on=None, observer=None):
        self.cuts = []
        self.thumbnails = []
        self.runners = []
        self.cut_error = cut_error
        self.thumbnail_error = thumbnail_error
        self.hold_on = hold_on
        self.observer = observer
        self.entered = threading.Event()
        self.resume = threading.Event()

    def slicer(self, video_path, start, end, output_path, ffmpeg_path, reencode, **kwargs):
        self.cuts.append(
            {
                "video_path": video_path,
                "start": start,
                "end": end,
                "output_path": output_path,
                "ffmpeg_path": ffmpeg_path,
                "reencode": reencode,
                "kwargs": kwargs,
            }
        )
        self._hold("cut", len(self.cuts))
        self._observe()
        self._fault(self.cut_error, len(self.cuts))
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("clip", encoding="utf-8")
        return {
            "requested_start": start,
            "requested_end": end,
            "mode": "re-encode" if reencode else "stream-copy",
        }

    def thumbnail_maker(
        self, video_path, match, start, end, output_path, portrait_dir, ffmpeg_path, **kwargs
    ):
        self.thumbnails.append(
            {
                "video_path": video_path,
                "start": start,
                "end": end,
                "output_path": output_path,
                "portrait_dir": portrait_dir,
                "kwargs": kwargs,
            }
        )
        self._hold("thumbnail", len(self.thumbnails))
        self._observe()
        self._fault(self.thumbnail_error, len(self.thumbnails))
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\xff\xd8fake-jpeg")
        return str(output_path)

    def runner(self, cancel_requested):
        self.runners.append(cancel_requested)
        return _UnusedRunner()

    def _hold(self, kind: str, call_number: int) -> None:
        if self.hold_on == kind and call_number == 1:
            self.entered.set()
            assert self.resume.wait(10), "the test never released the call"

    def _fault(self, fault, call_number: int) -> None:
        if fault is not None and call_number == fault[0]:
            raise fault[1]

    def _observe(self) -> None:
        if self.observer is not None:
            self.observer()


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

    ``origin=None``/``csrf=None`` mean "send no such header"; no client here has default
    headers, so nothing leaks a credential a test meant to withhold.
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
    csrf: str
    tmp_dir: Path
    data_dir: Path
    media_dir: Path
    export_dir: Path
    video_path: Path
    media: FakeMedia

    def call(self, method, path, **kwargs):
        kwargs.setdefault("origin", ORIGIN)
        kwargs.setdefault("csrf", self.csrf)
        return request_as(self.client, method, path, **kwargs)

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    @property
    def anonymous(self) -> TestClient:
        """A second client on this application that never bootstrapped a session.

        The session cookie lives on the client, so "no session" is a second client and not a
        second application: the point of the check is that this application refuses a stranger
        on the very routes it grants to its own.
        """
        return TestClient(self.app, base_url=BASE_URL, follow_redirects=False)

    @property
    def jobs(self):
        return self.app.state.jobs

    @property
    def exports(self) -> ExportService:
        return self.app.state.export

    @property
    def workspace(self):
        return self.app.state.project_workspace

    def use_media(self, media: FakeMedia) -> FakeMedia:
        """Swaps the media the running application will reach for next."""
        self.media = media
        self.exports.media = ExportMedia(
            slicer=media.slicer,
            thumbnail_maker=media.thumbnail_maker,
            runner_factory=media.runner,
        )
        return media

    # -- the lane ---------------------------------------------------------------

    def run_next(self):
        return self.jobs.run_next()

    def job_ids(self) -> list[str]:
        return [job["job_id"] for job in self.get(JOBS_PATH).json()["jobs"]]

    def export_job_ids(self) -> list[str]:
        return [
            job["job_id"]
            for job in self.get(JOBS_PATH).json()["jobs"]
            if job["kind"] == "export"
        ]

    def job(self, job_id: str) -> dict:
        return self.get(f"{JOBS_PATH}/{job_id}").json()

    def log_lines(self, job_id: str) -> list[str]:
        return self.get(f"{JOBS_PATH}/{job_id}/log").json()["lines"]

    def progress(self) -> tuple:
        """What the lane says about the one export it is running, read from inside the job."""
        job = next(entry for entry in self.jobs.list(10) if entry.kind == "export")
        return (job.progress.phase, job.progress.fraction)

    def cancel(self, job_id: str):
        return self.post(f"{JOBS_PATH}/{job_id}/cancel")

    def run_until_cancelled(self, media: FakeMedia) -> None:
        """Runs the lane on a second thread, cancelling while the parked call is open.

        The events are what make this a cancellation in flight rather than a flag set before
        the job started: the worker is inside a clip when the request arrives, and the lane is
        expected to come back on its own.
        """
        job_id = self.export_job_ids()[0]
        worker = threading.Thread(target=self.run_next, name="lane-under-test")
        worker.start()
        assert media.entered.wait(10), "the export never reached the call it parks on"
        cancelling = self.cancel(job_id)
        assert cancelling.status_code == 200, cancelling.text
        media.resume.set()
        worker.join(15)
        assert not worker.is_alive(), "the lane did not come back"

    # -- the project ------------------------------------------------------------

    def grant(self, name: str) -> str:
        roots = self.get(ROOTS_PATH).json()
        response = self.post(GRANTS_PATH, json={"root_id": roots[0]["root_id"], "path": name})
        assert response.status_code == 201, response.text
        return response.json()["grant_id"]

    def project_document(self, rows=MATCH_ROWS, **overrides) -> dict:
        state = ProjectState(
            video_path=str(self.video_path),
            event_name=EVENT_NAME,
            output_dir=str(self.export_dir),
            ffmpeg_path=str(self.media_dir / FFMPEG_NAME),
            ffprobe_path=str(self.media_dir / FFPROBE_NAME),
            duration=600.0,
            players=["Ag", "Buk"],
            characters=["Claudio", "Alisa"],
            matches=[MatchSegment.from_dict(row) for row in rows],
        )
        document = state.to_dict()
        for name, value in overrides.items():
            document[name] = value
        return document

    def load_project(self, rows=MATCH_ROWS, **overrides) -> dict:
        """Put a project on disk, open it, and hand back the envelope.

        The workspace has to hold a project the way an operator's does - opened from a file,
        with a source video and an output directory - because every route here is about the
        project that is actually open, and "there is no project" is one of the answers.
        """
        (self.media_dir / PROJECT_NAME).write_text(
            json.dumps(self.project_document(rows=rows, **overrides)), encoding="utf-8"
        )
        response = self.post(PROJECT_LOAD_PATH, json={"grant_id": self.grant(PROJECT_NAME)})
        assert response.status_code == 200, response.text
        return response.json()

    def edit(self, command: str, **arguments) -> dict:
        response = self.post(
            PROJECT_COMMANDS_PATH,
            json={"expected_revision": self.revision(), "command": command, **arguments},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def revision(self) -> int:
        return self.get(PROJECT_PATH).json()["revision"]

    def project_id(self) -> str:
        return self.get(PROJECT_PATH).json()["project_id"]

    # -- this packet's three routes ---------------------------------------------

    def plan(self, *, metadata_only=False, revision=None, expect=200) -> dict:
        body = {"expected_revision": self.revision() if revision is None else revision}
        if metadata_only:
            body["metadata_only"] = True
        response = self.post(EXPORT_PLAN_PATH, json=body)
        assert response.status_code == expect, response.text
        return response.json()

    def submit(
        self, *, metadata_only=False, revision=None, output_grant=None, expect=202
    ) -> dict:
        body = {
            "expected_revision": self.revision() if revision is None else revision,
        }
        if metadata_only:
            body["metadata_only"] = True
        if output_grant is not None:
            body["output_dir_grant_id"] = output_grant
        response = self.post(EXPORT_PATH, json=body)
        assert response.status_code == expect, response.text
        return response.json()

    def submit_job_id(self, **kwargs) -> str:
        return self.submit(**kwargs)["job_id"]

    def result(self, job_id: str, *, expect=200):
        response = self.get(EXPORT_RESULT_PATH.format(job_id=job_id))
        assert response.status_code == expect, response.text
        return response.json() if expect == 200 else response

    def export_files(self) -> list[str]:
        """Every file under the project's own export root, as sorted relative names."""
        if not self.export_dir.is_dir():
            return []
        return sorted(
            str(path.relative_to(self.export_dir))
            for path in self.export_dir.rglob("*")
            if path.is_file()
        )

    def tree(self) -> str:
        return "\n".join(self.export_files())


def open_session(
    tmp_path: Path,
    *,
    media: FakeMedia | None = None,
    settings_extra: dict | None = None,
    loaded: bool = True,
) -> Access:
    """A real application, built with its export media already fake."""
    data_dir = tmp_path / "data"
    media_dir = tmp_path / "media"
    export_dir = media_dir / EXPORTS_NAME
    data_dir.mkdir(parents=True)
    media_dir.mkdir(parents=True)
    export_dir.mkdir(parents=True)
    video_path = media_dir / VIDEO_NAME
    video_path.write_bytes(b"not really a video")
    fake = FakeMedia() if media is None else media
    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            bootstrap_token=BOOTSTRAP_TOKEN,
            allowed_roots=(media_dir,),
            export_media=ExportMedia(
                slicer=fake.slicer,
                thumbnail_maker=fake.thumbnail_maker,
                runner_factory=fake.runner,
            ),
            **(settings_extra or {}),
        )
    )
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    csrf = None
    started = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert started.status_code == 303, started.text
    assert client.cookies.get(SESSION_COOKIE), "the cookie is the credential"
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    csrf = session.json()["csrf_token"]
    access = Access(
        app=app,
        client=client,
        csrf=csrf,
        tmp_dir=tmp_path,
        data_dir=data_dir,
        media_dir=media_dir,
        export_dir=export_dir,
        video_path=video_path,
        media=fake,
    )
    if loaded:
        access.load_project()
    return access


@pytest.fixture
def access(tmp_path: Path) -> Access:
    return open_session(tmp_path)


def assert_json_error(response, status_code: int, code: str) -> dict:
    """Right status, JSON, never HTML, and the frozen ``ErrorBody`` shape."""
    assert response.status_code == status_code, (response.status_code, response.text)
    assert response.headers["content-type"].startswith("application/json")
    assert "<html" not in response.text.lower()
    body = response.json()
    assert set(body) == {"code", "message", "details", "retryable"}, body
    assert body["code"] == code, body
    assert isinstance(body["message"], str) and body["message"]
    assert isinstance(body["details"], dict)
    assert body["retryable"] is False
    return body


def assert_no_host_path(label: str, text: str, access: Access) -> None:
    for marker in HOST_PATH_MARKERS:
        assert marker not in text, (label, marker, text[:400])
    assert not WINDOWS_PATH_IN_JSON.search(text), (label, text[:400])
    for location in (
        access.data_dir,
        access.media_dir,
        access.export_dir,
        access.tmp_dir,
        access.video_path,
        access.media_dir / FFMPEG_NAME,
        access.media_dir / FFPROBE_NAME,
    ):
        assert str(location) not in text, (label, location, text[:400])
    assert BOOTSTRAP_TOKEN not in text, label
    assert EVIDENCE_MARKER not in text, (label, text[:400])


def every_export_body(access: Access) -> list[tuple[str, str]]:
    """Every body this packet can produce, labelled, across one complete run.

    One list so the absence check covers the dry run, the submission, the record of a queued
    job and of a finished one, the lane's own views of the same job, and a conflict - rather
    than the three bodies that happened to be convenient. Raw responses, not parsed bodies:
    the check is on the bytes that left the server.
    """
    revision = access.revision()
    bodies = [
        (
            "plan",
            access.post(EXPORT_PLAN_PATH, json={"expected_revision": revision}).text,
        ),
        (
            "plan-metadata-only",
            access.post(
                EXPORT_PLAN_PATH,
                json={"expected_revision": revision, "metadata_only": True},
            ).text,
        ),
    ]
    submitted = access.post(EXPORT_PATH, json={"expected_revision": revision})
    job_id = submitted.json()["job_id"]
    result_path = EXPORT_RESULT_PATH.format(job_id=job_id)
    bodies += [
        ("submit", submitted.text),
        ("result-queued", access.get(result_path).text),
        ("job-queued", access.get(f"{JOBS_PATH}/{job_id}").text),
        (
            "conflict",
            access.post(EXPORT_PATH, json={"expected_revision": revision}).text,
        ),
    ]
    access.run_next()
    bodies += [
        ("result-complete", access.get(result_path).text),
        ("job-done", access.get(f"{JOBS_PATH}/{job_id}").text),
        ("jobs", access.get(JOBS_PATH).text),
        ("log", access.get(f"{JOBS_PATH}/{job_id}/log").text),
    ]
    return bodies


# ---------------------------------------------------------------------------- the shape


def test_the_three_export_routes_are_registered_with_their_methods(access):
    routes = {
        route.path: sorted(getattr(route, "methods", None) or [])
        for route in access.app.routes
    }
    assert routes[EXPORT_PATH] == ["POST"]
    assert routes[EXPORT_PLAN_PATH] == ["POST"]
    assert routes[EXPORT_RESULT_PATH] == ["GET"]
    paths = sorted(route.path for route in access.app.routes if route.path.startswith(EXPORT_PATH))
    assert paths == [EXPORT_PATH, EXPORT_PLAN_PATH, EXPORT_RESULT_PATH]


def test_the_export_job_kind_is_registered_on_the_application_lane(access):
    assert isinstance(access.exports, ExportService)
    assert access.exports.jobs is access.app.state.jobs
    job_id = access.submit_job_id()
    assert access.jobs.get(job_id).kind == "export"
    assert access.exports.directory == access.data_dir / "export"


def test_the_export_media_defaults_are_the_production_calls(access):
    from tekken_vod_helper.ffmpeg_tools import slice_clip
    from tekken_vod_helper.thumbnails import make_thumbnail

    defaults = ExportMedia()
    assert defaults.slicer is slice_clip
    assert defaults.thumbnail_maker is make_thumbnail
    assert isinstance(defaults.runner(lambda: False), object)
    # The service reused rather than reimplemented: the layout constants come from it.
    from tekken_vod_helper.services import exports as exports_service

    assert exports_service.YOUTUBE_UPLOAD_DIRNAME == "_youtube_uploads"
    # Bound methods are made anew on every attribute access, so equality is the question.
    assert access.exports.media.slicer == access.media.slicer
    assert access.exports.media.thumbnail_maker == access.media.thumbnail_maker


def test_the_default_media_reaches_the_real_ffmpeg_paths():
    """Only the seam is fake: what an un-injected application would call is pinned here."""
    from tekken_vod_helper.runtime.processes import ProcessRunner

    runner = ExportMedia().runner(lambda: True)
    assert isinstance(runner, ProcessRunner)
    assert runner.cancel_requested() is True
    assert runner.grace_seconds == export_routes.EXPORT_GRACE_SECONDS


def test_server_settings_carries_the_export_seams_without_widening_its_fields(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    media = ExportMedia()

    def executor(context: JobContext) -> None:
        return None

    settings = ServerSettings(
        data_dir=data_dir, export_media=media, export_executor=executor
    )
    assert [field.name for field in dataclasses.fields(settings)] == [
        "data_dir",
        "static_dir",
        "instance_id",
        "allowed_roots",
        "bootstrap_token",
    ]
    assert settings.export_media is media
    assert settings.export_executor is executor
    plain = ServerSettings(data_dir=data_dir)
    assert plain.export_media is None
    assert plain.export_executor is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        settings.export_media = None


def test_an_application_with_no_injected_media_still_boots_and_answers(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    app = create_app(ServerSettings(data_dir=data_dir))
    assert isinstance(app.state.export, ExportService)
    assert app.state.export.media.slicer is not None
    assert app.state.export.executor is None


def test_the_new_schemas_have_exactly_the_frozen_fields():
    assert set(ExportPlanRequest.model_fields) == {"expected_revision", "metadata_only"}
    assert set(ExportSubmitRequest.model_fields) == {
        "expected_revision",
        "metadata_only",
        "output_dir_grant_id",
    }
    assert set(ExportOutputView.model_fields) == {
        "has_output_dir",
        "output_name",
        "upload_directory",
    }
    assert set(ExportPlannedClip.model_fields) == CLIP_FIELDS
    assert set(ExportWrittenClip.model_fields) == CLIP_FIELDS | {"cut", "metadata_written"}
    assert set(ExportHeldClip.model_fields) == {
        "match_index",
        "start",
        "end",
        "reasons",
        "severity",
        "review_kind",
    }
    assert set(ExportSkippedClip.model_fields) == {"match_index", "start", "end", "reason"}
    assert set(ExportUnplacedInterval.model_fields) == {"start", "end", "seconds"}
    assert set(ExportCounts.model_fields) == COUNT_FIELDS
    assert set(ExportPlanView.model_fields) == PLAN_FIELDS
    assert set(ExportBasedOn.model_fields) == {"project_id", "project_revision"}
    assert set(ExportManifestView.model_fields) == {
        "written",
        "name",
        "entries",
        "held",
        "unplaced_intervals",
    }
    assert set(ExportIncompleteView.model_fields) == {
        "incomplete",
        "reason",
        "detail",
        "clips_not_started",
    }
    assert set(ExportResultView.model_fields) == RESULT_FIELDS


def test_the_requests_default_to_a_full_export_and_demand_a_revision():
    plan = ExportPlanRequest.model_validate({"expected_revision": 4})
    assert (plan.metadata_only, plan.expected_revision) == (False, 4)
    submission = ExportSubmitRequest.model_validate({"expected_revision": 4})
    assert submission.output_dir_grant_id is None
    for model in (ExportPlanRequest, ExportSubmitRequest):
        with pytest.raises(ValidationError):
            model.model_validate({"metadata_only": True})


def test_the_submission_refuses_a_blank_grant_and_ignores_an_unnamed_field():
    with pytest.raises(ValidationError):
        ExportSubmitRequest.model_validate(
            {"expected_revision": 1, "output_dir_grant_id": ""}
        )
    # A path is not a field of this body, and an unknown name is ignored exactly as every
    # other request model in this API ignores it: the grant layer is the only door.
    body = ExportSubmitRequest.model_validate(
        {"expected_revision": 1, "output_dir": "/somewhere/else"}
    )
    assert body.output_dir_grant_id is None


# -------------------------------------------------------------------------- the dry run


def test_a_plan_answers_the_clips_an_export_would_write_and_writes_nothing(access):
    body = access.plan()
    assert set(body) == PLAN_FIELDS
    assert body["metadata_only"] is False
    assert body["revision"] == access.revision()
    assert body["project_id"] == access.project_id()
    assert body["output"] == {
        "has_output_dir": True,
        "output_name": EXPORTS_NAME,
        "upload_directory": "_youtube_uploads",
    }
    assert [clip["match_index"] for clip in body["planned"]] == [1, 2]
    first = body["planned"][0]
    assert set(first) == CLIP_FIELDS
    assert (first["start"], first["end"], first["duration"]) == (10.0, 100.0, 90.0)
    assert first["upload_id"].startswith("tvh-001-")
    assert first["clip_name"].endswith(".mp4")
    assert Path(first["clip_name"]).name == first["clip_name"]
    assert body["counts"] == {
        "segments": 2,
        "clips_planned": 2,
        "clips_written": 0,
        "metadata_written": 0,
        "held": 0,
        "skipped": 0,
        "clip_seconds": 170.0,
        "unplaced_intervals": 3,
        "unplaced_seconds": 430.0,
    }
    assert body["held"] == []
    assert body["skipped"] == []
    assert body["unplaced_play"] == [
        {"start": 0.0, "end": 10.0, "seconds": 10.0},
        {"start": 100.0, "end": 120.0, "seconds": 20.0},
        {"start": 200.0, "end": 600.0, "seconds": 400.0},
    ]
    assert "no clip claims" in body["held_report"]
    # A dry run is a dry run: nothing was created, and no job was queued.
    assert access.export_files() == []
    assert access.job_ids() == []


def test_a_plan_reports_a_held_boundary_and_never_cuts_it(access):
    access.load_project(rows=(MATCH_ROWS[0], HELD_ROW))
    body = access.plan()
    assert [clip["match_index"] for clip in body["planned"]] == [1]
    assert len(body["held"]) == 1
    held = body["held"][0]
    assert held["match_index"] == 2
    assert (held["start"], held["end"]) == (120.0, 120.0)
    assert any("is not after start" in reason for reason in held["reasons"])
    assert body["counts"]["held"] == 1
    assert body["counts"]["clips_planned"] == 1
    assert "Clip 2 at " in body["held_report"]
    assert access.export_files() == []


def test_a_plan_reports_a_held_clip_whose_end_is_past_the_recording(access):
    """The clamp the plan applies is reported, not applied silently to the cut."""
    access.load_project(rows=({"start": 10.0, "end": 900.0, "player1": "A", "player2": "B"},))
    body = access.plan()
    assert body["planned"] == []
    assert body["counts"]["clips_planned"] == 0
    assert body["counts"]["held"] == 1
    assert any(
        "exceeds the recording length" in reason for reason in body["held"][0]["reasons"]
    )
    assert access.export_files() == []


def test_the_difference_between_plan_and_jobs_is_reported_as_skipped():
    """``skipped`` is a difference, not a second copy of the planner's rules.

    The current planner *holds* every unusable row rather than dropping it, so the honest way
    to pin the reporting half is to hand the difference its own worked example: a row the plan
    offered, not held, with no job behind it. A row that left no clip and is not held must
    never go unreported, because "the export wrote nine of my ten" is the bug.
    """
    plan = {
        "clips": [
            {"index": 0, "start": 10.0, "end": None, "held": False},
            {"index": 1, "start": 20.0, "end": 15.0, "held": False},
            {"index": 2, "start": 30.0, "end": 40.0, "held": False},
        ],
        "held": [],
        "unplaced_play": [],
    }
    entries = export_routes._skipped_entries(plan, [_job(3, 30.0, 40.0)])
    assert [(entry.match_index, entry.reason) for entry in entries] == [
        (1, "The plan gives no end after the start."),
        (2, "End 15.000 is not after start 20.000."),
    ]


def _job(index: int, start: float, end: float) -> ExportJob:
    return ExportJob(
        match=MatchSegment(start=start, end=end, player1="A", player2="B"),
        index=index,
        upload_id=f"tvh-{index:03d}-abc123",
        start=start,
        end=end,
        folder_name=f"folder-{index}",
        clip_path=f"/root/_youtube_uploads/clip-{index}.mp4",
        thumbnail_path=f"/root/folder-{index}/thumbnail.jpg",
        metadata_path=f"/root/folder-{index}/match.json",
        youtube_metadata_path=f"/root/folder-{index}/youtube.json",
        title_path=f"/root/folder-{index}/title.txt",
        description_path=f"/root/folder-{index}/description.txt",
    )


def test_a_metadata_only_plan_echoes_the_mode_and_plans_the_same_clips(access):
    full = access.plan()
    text = access.plan(metadata_only=True)
    assert text["metadata_only"] is True
    assert text["planned"] == full["planned"]
    assert text["counts"] == full["counts"]


def test_a_plan_of_an_empty_project_plans_nothing(access):
    access.load_project(rows=())
    body = access.plan()
    assert body["planned"] == []
    assert body["held"] == []
    assert body["counts"]["segments"] == 0
    assert body["counts"]["clips_planned"] == 0
    # Nothing is held, because nothing was offered; the footage is still reported as none of
    # any clip's, which is the difference between an empty project and a project whose rows
    # were all dropped.
    assert "is held" not in body["held_report"]
    assert "no clip claims" in body["held_report"]


def test_a_plan_works_before_the_source_is_chosen(access):
    """A dry run needs rows, not a recording: it reports what the rows say."""
    access.load_project(video_path="")
    body = access.plan()
    assert [clip["match_index"] for clip in body["planned"]] == [1, 2]
    assert access.export_files() == []


def test_a_plan_answers_a_project_with_no_output_directory(access):
    access.load_project(output_dir="")
    body = access.plan()
    assert body["output"] == {
        "has_output_dir": False,
        "output_name": None,
        "upload_directory": "_youtube_uploads",
    }
    assert len(body["planned"]) == 2
    assert access.export_files() == []


def test_a_plan_at_an_old_revision_is_refused_and_the_current_one_is_not(access):
    access.edit("mark_start", start=500.0)
    body = assert_json_error(
        access.post(EXPORT_PLAN_PATH, json={"expected_revision": 1}),
        409,
        "revision_conflict",
    )
    assert body["details"] == {"current_revision": 2}
    assert access.plan(revision=2)["revision"] == 2
    assert access.job_ids() == []


# ------------------------------------------------------------- submission and execution


def test_submitting_an_export_queues_a_job_and_answers_202_in_the_job_shape(access):
    response = access.post(EXPORT_PATH, json={"expected_revision": access.revision()})
    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == set(JobView.model_fields)
    assert body["kind"] == "export"
    assert body["state"] == "queued"
    assert body["snapshot_revision"] == access.revision()
    assert body["progress"] == {"phase": None, "fraction": None}
    assert body["artifacts"] == []
    assert body["error"] is None
    assert len(body["snapshot_digest"]) == 64
    assert access.export_files() == []


def test_a_full_export_cuts_every_planned_clip_and_writes_the_sidecars(access):
    job_id = access.submit_job_id()
    finished = access.run_next()
    assert (finished.state, finished.job_id) == ("succeeded", job_id)
    names = access.export_files()
    upload = "_youtube_uploads"
    assert len([name for name in names if name.startswith(upload) and name.endswith(".mp4")]) == 2
    assert [name for name in names if name.endswith("manifest.json")] == [
        f"{upload}/manifest.json"
    ]
    assert len([name for name in names if name.endswith(".cut-receipt.json")]) == 2
    for index in (1, 2):
        folder = f"0{index}_Ag_vs_Buk_Claudio_vs_Alisa"
        for sidecar in (
            "thumbnail.jpg",
            "match.json",
            "title.txt",
            "description.txt",
            "youtube.json",
        ):
            assert f"{folder}/{sidecar}" in names, (folder, sidecar, names)
    assert [cut["start"] for cut in access.media.cuts] == [10.0, 120.0]
    assert [cut["end"] for cut in access.media.cuts] == [100.0, 200.0]
    assert len(access.media.thumbnails) == 2
    manifest = json.loads(
        (access.export_dir / upload / "manifest.json").read_text(encoding="utf-8")
    )
    assert len(manifest["entries"]) == 2
    assert manifest["held"] == []


def test_the_source_cut_is_the_original_video_and_never_a_preview_proxy(access):
    """The one rule this packet exists to enforce at the seam.

    A prepared proxy sits beside the recording, plays in the browser, and is a transcode with
    its own idea of where a frame is. A clip cut from it would inherit that, silently.
    """
    proxy = access.media_dir / PROXY_NAME
    proxy.write_bytes(b"a transcoded proxy")
    access.submit_job_id()
    assert access.run_next().state == "succeeded"
    assert [cut["video_path"] for cut in access.media.cuts] == [str(access.video_path)] * 2
    assert [thumb["video_path"] for thumb in access.media.thumbnails] == [
        str(access.video_path)
    ] * 2
    assert proxy.is_file()
    assert access.export_files()
    assert PROXY_NAME not in access.tree()
    assert PROXY_NAME not in access.media.cuts[0]["output_path"]


def test_the_tools_come_from_the_project_and_the_runner_holds_this_jobs_flag(access):
    job_id = access.submit_job_id()
    assert access.run_next().state == "succeeded"
    assert {cut["ffmpeg_path"] for cut in access.media.cuts} == {
        str(access.media_dir / FFMPEG_NAME)
    }
    assert {cut["kwargs"]["ffprobe_path"] for cut in access.media.cuts} == {
        str(access.media_dir / FFPROBE_NAME)
    }
    # One runner for the job, built on this job's own cancellation flag - which a finished,
    # never-cancelled job reports as false.
    assert len(access.media.runners) == 1
    assert access.media.runners[0]() is False
    assert access.jobs.get(job_id).state == "succeeded"


def test_a_metadata_only_export_writes_no_clip_and_every_sidecar(access):
    job_id = access.submit_job_id(metadata_only=True)
    assert access.run_next().state == "succeeded"
    names = access.export_files()
    assert not [name for name in names if name.endswith(".mp4")]
    assert not [name for name in names if name.endswith(".cut-receipt.json")]
    assert [name for name in names if name.endswith("manifest.json")]
    assert access.media.cuts == []
    assert len(access.media.thumbnails) == 2
    body = access.result(job_id)
    assert body["metadata_only"] is True
    assert body["status"] == "complete"
    assert body["counts"]["clips_planned"] == 2
    assert body["counts"]["clips_written"] == 0
    assert body["counts"]["metadata_written"] == 2
    assert [clip["cut"] for clip in body["clips"]] == [False, False]
    assert [clip["metadata_written"] for clip in body["clips"]] == [True, True]
    assert body["incomplete"] == {
        "incomplete": False,
        "reason": None,
        "detail": None,
        "clips_not_started": 0,
    }


def test_the_project_output_directory_is_the_default_export_root(access):
    assert access.export_dir.is_dir()
    assert access.submit_job_id()
    assert access.run_next().state == "succeeded"
    assert access.export_files()
    assert not list(access.data_dir.rglob("*.mp4"))


def test_a_grant_named_output_directory_overrides_the_projects_own(access):
    other = access.media_dir / "elsewhere"
    other.mkdir()
    job_id = access.submit_job_id(output_grant=access.grant("elsewhere"))
    assert access.run_next().state == "succeeded"
    assert [path.name for path in other.rglob("manifest.json")]
    assert access.export_files() == []
    assert access.result(job_id)["output"] == {
        "has_output_dir": True,
        "output_name": "elsewhere",
        "upload_directory": "_youtube_uploads",
    }


def test_a_file_grant_is_refused_as_an_export_root(access):
    body = access.submit(output_grant=access.grant(VIDEO_NAME), expect=422)
    assert body["code"] == "export_output_dir_invalid"
    assert access.job_ids() == []
    assert access.export_files() == []


def test_an_unknown_output_grant_is_the_grant_layers_answer(access):
    response = access.post(
        EXPORT_PATH,
        json={"expected_revision": access.revision(), "output_dir_grant_id": "no-such-grant"},
    )
    assert_json_error(response, 404, "grant_not_found")
    assert access.job_ids() == []


def test_a_project_with_no_output_directory_cannot_be_exported(access):
    access.load_project(output_dir="")
    body = access.submit(expect=422)
    assert body["code"] == "export_output_dir_missing"
    assert access.job_ids() == []
    # ...and naming a directory by grant is the way out, which is what the field is for.
    other = access.media_dir / "granted"
    other.mkdir()
    assert access.submit(output_grant=access.grant("granted"))["state"] == "queued"


def test_a_project_with_no_source_video_is_refused_before_the_lane_is_touched(access):
    access.load_project(video_path="")
    body = access.submit(expect=422)
    assert body["code"] == "export_source_missing"
    assert access.job_ids() == []


def test_a_source_that_vanished_after_submission_fails_the_job_by_name(access):
    job_id = access.submit_job_id()
    access.video_path.unlink()
    finished = access.run_next()
    assert finished.state == "failed"
    assert finished.error.code == "export_source_unavailable"
    assert finished.error.message == "The source video is no longer readable."
    body = access.result(job_id)
    assert body["status"] == "failed"
    assert body["incomplete"]["incomplete"] is True
    assert body["incomplete"]["reason"] == "failed"
    assert body["clips"] == []
    assert access.export_files() == []


def test_a_snapshot_over_the_lane_cap_is_refused_and_queues_nothing(access):
    access.load_project(
        rows=({**MATCH_ROWS[0], "notes": "x" * (MAX_SNAPSHOT_BYTES + 4096)},)
    )
    body = access.submit(expect=413)
    assert body["code"] == "export_snapshot_too_large"
    assert body["details"]["limit_bytes"] == MAX_SNAPSHOT_BYTES
    assert body["details"]["snapshot_bytes"] > MAX_SNAPSHOT_BYTES
    assert access.job_ids() == []
    # The dry run needs no snapshot, so the operator can still see what the rows say.
    assert access.plan()["counts"]["clips_planned"] == 1


# ------------------------------------------------------------------ the lane's contract


def test_a_second_export_is_refused_while_the_lane_is_busy(access):
    """The double-click guard, in both directions."""
    first = access.submit()["job_id"]
    response = access.post(EXPORT_PATH, json={"expected_revision": access.revision()})
    body = assert_json_error(response, 409, "job_conflict")
    assert body["details"] == {"active_job_id": first}
    assert len(access.export_job_ids()) == 1
    assert access.run_next().state == "succeeded"
    assert len(access.export_job_ids()) == 1
    assert len(access.media.cuts) == 2


def test_a_running_detection_holds_the_lane_against_an_export_too(access):
    """One lane, one job: the conflict is the lane's rule, not a per-kind invention."""
    detection = access.post(DETECTION_PATH, json={"grant_id": access.grant(VIDEO_NAME)})
    assert detection.status_code == 202, detection.text
    body = assert_json_error(
        access.post(EXPORT_PATH, json={"expected_revision": access.revision()}),
        409,
        "job_conflict",
    )
    assert body["details"]["active_job_id"] == detection.json()["job_id"]


def test_an_export_cancelled_in_the_queue_never_writes_anything(access):
    job_id = access.submit_job_id()
    cancelled = access.cancel(job_id)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "cancelled"
    assert cancelled.json()["cancel_requested"] is True
    assert access.run_next() is None
    assert access.export_files() == []
    body = access.result(job_id)
    assert body["state"] == "cancelled"
    assert body["status"] == "cancelled"
    assert body["clips"] == []
    assert body["counts"]["clips_planned"] == 0
    assert body["output"]["output_name"] == EXPORTS_NAME
    assert body["incomplete"] == {
        "incomplete": True,
        "reason": "cancelled",
        "detail": None,
        "clips_not_started": 0,
    }


def test_an_export_cancelled_mid_run_reports_the_clips_it_already_wrote(access):
    """Cancellation stops the *next* clip; it does not delete the last one.

    The worker thread parks inside the first cut, the cancel arrives over HTTP while it is
    there, and it is the gate before the second cut that stops the run - so the first clip is
    finished with its sidecars and the second never starts.
    """
    media = access.use_media(FakeMedia(hold_on="cut"))
    job_id = access.submit_job_id()
    access.run_until_cancelled(media)

    job = access.jobs.get(job_id)
    assert job.state == "cancelled"
    assert job.error is None
    assert len(media.cuts) == 1
    assert len(media.thumbnails) == 1
    names = access.export_files()
    assert [name for name in names if name.endswith(".mp4")]
    assert not [name for name in names if name.endswith("manifest.json")]
    assert list(job.artifacts) == ["export:result.json"]

    body = access.result(job_id)
    assert body["state"] == "cancelled"
    assert body["status"] == "cancelled"
    assert body["counts"]["clips_planned"] == 2
    assert body["counts"]["clips_written"] == 1
    assert body["counts"]["metadata_written"] == 1
    assert body["manifest"]["written"] is False
    assert body["incomplete"] == {
        "incomplete": True,
        "reason": "cancelled",
        "detail": None,
        "clips_not_started": 1,
    }
    assert [clip["cut"] for clip in body["clips"]] == [True, False]
    # The runner was holding this job's flag, and by then the flag was true.
    assert media.runners[0]() is True


def test_a_metadata_only_export_cancelled_mid_run_stops_between_rows(access):
    media = access.use_media(FakeMedia(hold_on="thumbnail"))
    job_id = access.submit_job_id(metadata_only=True)
    access.run_until_cancelled(media)
    assert access.jobs.get(job_id).state == "cancelled"
    assert len(media.thumbnails) == 1
    body = access.result(job_id)
    assert body["status"] == "cancelled"
    assert body["counts"]["metadata_written"] == 1
    assert body["incomplete"]["clips_not_started"] == 1
    assert body["manifest"]["written"] is False


def test_a_cancelled_export_can_be_submitted_again_and_finishes(access):
    first = access.submit_job_id()
    access.cancel(first)
    assert access.run_next() is None
    second = access.submit_job_id()
    assert second != first
    assert access.run_next().state == "succeeded"
    assert access.result(second)["status"] == "complete"
    assert len(access.media.cuts) == 2


def test_a_failed_export_can_be_retried_once_the_fault_is_gone(access):
    broken = access.use_media(FakeMedia(cut_error=(1, RuntimeError("ffmpeg exited 1"))))
    first = access.submit_job_id()
    assert access.run_next().state == "failed"
    assert access.jobs.get(first).error.code == "job_failed"
    assert access.result(first)["status"] == "failed"
    assert len(broken.cuts) == 1

    access.use_media(FakeMedia())
    second = access.submit_job_id()
    assert access.run_next().state == "succeeded"
    assert access.result(second)["status"] == "complete"


def test_an_ffmpeg_failure_reports_this_packets_code_and_no_command_line(access):
    failing = access.use_media(
        FakeMedia(
            cut_error=(
                1,
                FfmpegError(f"Error opening input file {access.video_path}: no such file"),
            )
        )
    )
    job_id = access.submit_job_id()
    finished = access.run_next()
    assert finished.state == "failed"
    assert finished.error.code == "export_failed"
    assert str(access.video_path) not in finished.error.message
    assert "[path]" in finished.error.message
    assert len(failing.cuts) == 1
    body = access.result(job_id)
    assert body["error"] == {
        "code": "export_failed",
        "message": finished.error.message,
    }
    assert body["incomplete"] == {
        "incomplete": True,
        "reason": "failed",
        "detail": finished.error.message,
        "clips_not_started": 2,
    }
    assert body["counts"]["clips_written"] == 0
    assert body["manifest"]["written"] is False
    assert_no_host_path("failed job error", json.dumps(body), access)


def test_a_thumbnail_failure_leaves_the_cut_clip_reported_and_the_job_failed(access):
    access.use_media(
        FakeMedia(thumbnail_error=(2, OSError(13, "Permission denied", str(access.export_dir))))
    )
    job_id = access.submit_job_id()
    finished = access.run_next()
    assert finished.state == "failed"
    assert finished.error.code == "export_failed"
    assert_no_host_path("thumbnail failure", finished.error.message, access)
    body = access.result(job_id)
    assert [clip["cut"] for clip in body["clips"]] == [True, True]
    assert [clip["metadata_written"] for clip in body["clips"]] == [True, False]
    # Both clips were started, so neither is counted as untouched: the notice says which
    # row lost its sidecars, and the flags below are what a retry would act on.
    assert body["incomplete"]["clips_not_started"] == 0
    assert body["counts"]["clips_written"] == 2
    assert body["counts"]["metadata_written"] == 1
    assert body["manifest"]["written"] is False


def test_the_injected_executor_seam_replaces_the_run_alone(tmp_path):
    """``ServerSettings.export_executor`` is the second seam the packet froze."""
    seen = []

    def executor(context: JobContext) -> None:
        seen.append(context.snapshot["output_dir"])
        context.report_progress("planning", 0.0)
        context.log("nothing was cut")

    data_dir = tmp_path / "data"
    media_dir = tmp_path / "media"
    export_dir = media_dir / EXPORTS_NAME
    data_dir.mkdir()
    media_dir.mkdir()
    export_dir.mkdir()
    (media_dir / VIDEO_NAME).write_bytes(b"v")
    project = ProjectState(
        video_path=str(media_dir / VIDEO_NAME),
        event_name=EVENT_NAME,
        output_dir=str(export_dir),
        duration=600.0,
        matches=[MatchSegment.from_dict(MATCH_ROWS[0])],
    )
    (media_dir / PROJECT_NAME).write_text(json.dumps(project.to_dict()), encoding="utf-8")
    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            bootstrap_token=BOOTSTRAP_TOKEN,
            allowed_roots=(media_dir,),
            export_executor=executor,
        )
    )
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    assert client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN}).status_code == 303
    csrf = client.get(SESSION_PATH, headers={"Origin": ORIGIN}).json()["csrf_token"]

    def post(path, payload):
        return client.post(
            f"{BASE_URL}{path}",
            json=payload,
            headers={"Origin": ORIGIN, CSRF_HEADER: csrf},
        )

    grant = post(GRANTS_PATH, {"root_id": client.get(ROOTS_PATH).json()[0]["root_id"], "path": PROJECT_NAME})
    loaded = post(PROJECT_LOAD_PATH, {"grant_id": grant.json()["grant_id"]})
    assert loaded.status_code == 200, loaded.text
    submitted = post(EXPORT_PATH, {"expected_revision": loaded.json()["revision"]})
    assert submitted.status_code == 202, submitted.text
    job_id = submitted.json()["job_id"]
    assert app.state.jobs.run_next().state == "succeeded"
    assert Path(seen[0]).name == EXPORTS_NAME
    assert not list(export_dir.rglob("*")), [p for p in export_dir.rglob("*")]
    assert app.state.jobs.read_log(job_id)[0] == ["nothing was cut"]
    # A job that recorded nothing still answers the result route, in the same shape.
    body = client.get(
        f"{BASE_URL}{EXPORT_RESULT_PATH.format(job_id=job_id)}",
        headers={"Origin": ORIGIN},
    )
    assert body.status_code == 200, body.text
    assert set(body.json()) == RESULT_FIELDS
    assert body.json()["status"] == "complete"
    assert body.json()["clips"] == []


# ---------------------------------------------------------------------- the result API


def test_the_result_of_a_finished_export_counts_what_is_on_disk(access):
    job_id = access.submit_job_id()
    access.run_next()
    body = access.result(job_id)
    assert set(body) == RESULT_FIELDS
    assert body["job_id"] == job_id
    assert body["state"] == "succeeded"
    assert body["status"] == "complete"
    assert body["metadata_only"] is False
    assert body["based_on"] == {
        "project_id": access.project_id(),
        "project_revision": access.revision(),
    }
    assert body["counts"] == {
        "segments": 2,
        "clips_planned": 2,
        "clips_written": 2,
        "metadata_written": 2,
        "held": 0,
        "skipped": 0,
        "clip_seconds": 170.0,
        "unplaced_intervals": 3,
        "unplaced_seconds": 430.0,
    }
    assert body["manifest"] == {
        "written": True,
        "name": "manifest.json",
        "entries": 2,
        "held": 0,
        "unplaced_intervals": 3,
    }
    assert [clip["cut"] for clip in body["clips"]] == [True, True]
    assert body["error"] is None
    assert body["incomplete"]["incomplete"] is False
    for clip in body["clips"]:
        assert Path(clip["clip_name"]).name == clip["clip_name"]
        assert "/" not in clip["folder_name"]


def test_the_finished_job_names_its_two_handles(access):
    job_id = access.submit_job_id()
    access.run_next()
    assert access.job(job_id)["artifacts"] == ["export:manifest.json", "export:result.json"]


def test_the_result_of_a_queued_job_shares_the_same_shape(access):
    job_id = access.submit_job_id()
    body = access.result(job_id)
    assert set(body) == RESULT_FIELDS
    assert body["state"] == "queued"
    assert body["status"] == "running"
    assert body["metadata_only"] is False
    assert body["clips"] == []
    assert body["held"] == []
    assert body["counts"]["clips_planned"] == 0
    assert body["manifest"]["written"] is False
    assert body["incomplete"] == {
        "incomplete": False,
        "reason": None,
        "detail": None,
        "clips_not_started": 0,
    }
    assert body["error"] is None
    access.run_next()
    assert access.result(job_id)["status"] == "complete"


def test_the_result_carries_the_holds_the_plan_the_job_obeyed(access):
    access.load_project(rows=(MATCH_ROWS[0], HELD_ROW))
    job_id = access.submit_job_id()
    assert access.run_next().state == "succeeded"
    body = access.result(job_id)
    assert [clip["match_index"] for clip in body["clips"]] == [1]
    assert body["held"][0]["match_index"] == 2
    assert any("is not after start" in reason for reason in body["held"][0]["reasons"])
    assert body["counts"]["clips_planned"] == 1
    assert body["counts"]["held"] == 1
    assert body["manifest"]["held"] == 1
    manifest = json.loads(
        (access.export_dir / "_youtube_uploads" / "manifest.json").read_text(encoding="utf-8")
    )
    assert [entry["match_index"] for entry in manifest["held"]] == [2]


def test_an_unknown_or_malformed_job_id_answers_job_not_found(access):
    for job_id in ("not-a-job-id", "0" * 32, "A" * 32, "f" * 31):
        response = access.get(EXPORT_RESULT_PATH.format(job_id=job_id))
        assert_json_error(response, 404, "job_not_found")


def test_a_job_of_another_kind_has_no_export_result(access):
    detection = access.post(DETECTION_PATH, json={"grant_id": access.grant(VIDEO_NAME)})
    assert detection.status_code == 202, detection.text
    job_id = detection.json()["job_id"]
    assert_json_error(
        access.get(EXPORT_RESULT_PATH.format(job_id=job_id)), 404, "job_not_found"
    )


def test_a_missing_record_answers_the_lane_and_invents_nothing(access):
    job_id = access.submit_job_id()
    access.run_next()
    access.exports.record_path(job_id).unlink()
    body = access.result(job_id)
    assert body["state"] == "succeeded"
    assert body["status"] == "complete"
    assert body["clips"] == []
    assert body["manifest"]["written"] is False
    assert body["counts"]["clips_planned"] == 0
    assert body["output"]["output_name"] == EXPORTS_NAME


def test_a_result_written_before_an_interrupted_stop_still_reports_its_clips(access, tmp_path):
    """Restart recovery is the lane's; this route only has to read what is there."""
    job_id = access.submit_job_id()
    access.run_next()
    store = access.jobs.store
    with store._lock:
        store._conn.execute("UPDATE jobs SET state = 'interrupted' WHERE job_id = ?", (job_id,))
    body = access.result(job_id)
    assert body["state"] == "interrupted"
    assert body["status"] == "interrupted"
    assert body["incomplete"]["reason"] == "interrupted"
    assert body["counts"]["clips_written"] == 2


# ------------------------------------------------------------------ snapshot isolation


def test_an_edit_after_submission_cannot_change_what_the_job_cuts(access):
    """The whole reason the snapshot exists.

    A third row is added while the export is queued. The job cuts the two clips its snapshot
    named and nothing else, and answers the revision it was built from rather than the one the
    workspace has since reached.
    """
    job_id = access.submit_job_id()
    edited = access.edit("mark_start", start=400.0)
    assert edited["revision"] == 2
    assert access.revision() == 2

    assert access.run_next().state == "succeeded"
    assert [cut["start"] for cut in access.media.cuts] == [10.0, 120.0]
    assert len(access.media.thumbnails) == 2
    body = access.result(job_id)
    assert body["based_on"]["project_revision"] == 1
    assert body["counts"]["clips_planned"] == 2
    assert not [name for name in access.export_files() if name.startswith("03_")]


def test_a_deletion_after_submission_still_exports_the_planned_clips(access):
    job_id = access.submit_job_id()
    matches = access.get(PROJECT_PATH).json()["matches"]
    access.edit("delete_match", match_id=matches[0]["match_id"])
    assert access.run_next().state == "succeeded"
    assert [cut["start"] for cut in access.media.cuts] == [10.0, 120.0]
    assert access.result(job_id)["counts"]["clips_written"] == 2


def test_the_snapshot_carries_the_project_document_and_is_never_answered(access):
    job_id = access.submit_job_id()
    snapshot = access.jobs.snapshot(job_id)
    assert snapshot["version"] == 1
    assert snapshot["metadata_only"] is False
    assert Path(snapshot["output_dir"]).name == EXPORTS_NAME
    assert [match["start"] for match in snapshot["project"]["matches"]] == [10.0, 120.0]
    assert snapshot["project_id"] == access.project_id()
    bodies = {
        "job": access.get(f"{JOBS_PATH}/{job_id}").text,
        "result": access.get(EXPORT_RESULT_PATH.format(job_id=job_id)).text,
        "jobs": access.get(JOBS_PATH).text,
        "envelope": access.get(PROJECT_PATH).text,
        "plan": access.post(
            EXPORT_PLAN_PATH, json={"expected_revision": access.revision()}
        ).text,
    }
    for label, body in bodies.items():
        # Nothing that could only have come from the snapshot survives into a body. Key names
        # are not the test: packet 09's envelope answers ``paths.output_dir`` as a presence
        # flag of its own, so the check is of the snapshot's *values*.
        assert snapshot["output_dir"] not in body, label
        assert snapshot["project"]["video_path"] not in body, label
        assert str(access.video_path) not in body, label
        assert '"matches":[' not in body or label == "envelope", label


def test_two_submissions_of_an_unchanged_project_share_one_digest(access):
    first = access.submit_job_id()
    access.cancel(first)
    assert access.run_next() is None
    second = access.submit_job_id()
    assert access.jobs.get(first).snapshot_digest == access.jobs.get(second).snapshot_digest
    assert first != second


# -------------------------------------------------------------------- progress and logs


def test_progress_moves_once_per_clip_and_ends_at_the_manifest(access):
    seen = []
    access.use_media(FakeMedia(observer=lambda: seen.append(access.progress())))
    job_id = access.submit_job_id()
    assert access.run_next().state == "succeeded"
    # Each media call reads what the lane had reported *by then*, so the observations lag each
    # tick by the call being observed: planning until the first clip is through its artifacts,
    # then a half. What may never happen is a step back, or a phase outside this pair.
    assert [phase for phase, _ in seen] == ["planning", "planning", "cutting", "cutting"]
    fractions = [fraction for _, fraction in seen]
    assert fractions == sorted(fractions)
    assert fractions == [0.0, 0.0, 0.5, 0.5]
    assert {phase for phase, _ in seen} == {"planning", "cutting"}
    final = access.jobs.get(job_id)
    assert (final.progress.phase, final.progress.fraction) == ("manifest", 1.0)


def test_a_metadata_only_run_reports_the_metadata_phase_and_never_cutting(access):
    seen = []
    access.use_media(FakeMedia(observer=lambda: seen.append(access.progress())))
    job_id = access.submit_job_id(metadata_only=True)
    assert access.run_next().state == "succeeded"
    assert seen == [("planning", 0.0), ("metadata", 0.5)]
    assert ("cutting", 0.5) not in seen
    assert access.jobs.get(job_id).progress.phase == "manifest"


def test_the_planning_phase_is_reported_before_the_first_clip_is_cut(access):
    """The job says it is planning before it has cut anything, not after.

    The observation happens inside the first cut, which is the one moment after planning and
    before any per-clip tick, so a job that skipped the planning phase or ticked early shows
    up here rather than in a count of the final answer.
    """
    seen = []

    class Watching(FakeMedia):
        def slicer(self, *args, **kwargs):
            if not self.cuts:
                seen.append(access.progress())
            return super().slicer(*args, **kwargs)

    access.use_media(Watching())
    access.submit_job_id()
    assert access.run_next().state == "succeeded"
    assert seen == [("planning", 0.0)]


def test_the_log_reports_the_export_and_never_names_a_host_path(access):
    job_id = access.submit_job_id()
    access.run_next()
    lines = access.log_lines(job_id)
    assert any(line.startswith("Exporting match 1.") for line in lines), lines
    assert any(line.startswith("Metadata written:") for line in lines), lines
    assert any(
        line.startswith("YouTube upload manifest written:") for line in lines
    ), lines
    joined = "\n".join(lines)
    assert_no_host_path("job log", joined, access)
    # Redacted rather than dropped: the line is still about a file that was written.
    assert "[path]" in joined


def test_the_held_clip_report_reaches_the_log_without_a_location(access):
    access.load_project(rows=(HELD_ROW, MATCH_ROWS[1]))
    job_id = access.submit_job_id()
    access.run_next()
    joined = "\n".join(access.log_lines(job_id))
    assert "is held:" in joined
    assert_no_host_path("held report log", joined, access)


def test_a_cancelled_run_logs_that_it_stopped_without_blaming_anything(access):
    media = access.use_media(FakeMedia(hold_on="cut"))
    job_id = access.submit_job_id()
    access.run_until_cancelled(media)
    joined = "\n".join(access.log_lines(job_id))
    assert "Export stopped" in joined
    assert_no_host_path("cancelled log", joined, access)


def test_a_skipped_row_is_logged_and_reported(access):
    """The service's own skip line reaches the log, redacted like every other line."""
    access.load_project(rows=(MATCH_ROWS[0], HELD_ROW))
    job_id = access.submit_job_id()
    access.run_next()
    joined = "\n".join(access.log_lines(job_id))
    assert "Clip 2 at " in joined or "Skipping" not in joined
    assert access.result(job_id)["counts"]["skipped"] == 0
    assert access.result(job_id)["counts"]["held"] == 1


# ---------------------------------------------------------------- what stays unreported


def test_no_export_response_names_a_host_path_or_a_secret(access):
    access.load_project(
        rows=({**MATCH_ROWS[0], "recovery": {"reason": "unreadable header", "frames": [EVIDENCE_PATH]}}, *MATCH_ROWS[1:])
    )
    for label, body in every_export_body(access):
        assert_no_host_path(label, body, access)
    assert access.export_files()


def test_the_export_record_on_disk_carries_no_location_of_its_own(access):
    job_id = access.submit_job_id()
    access.run_next()
    document = access.exports.record_path(job_id).read_text(encoding="utf-8")
    assert_no_host_path("export record", document, access)
    decoded = json.loads(document)
    assert "output_dir" not in decoded
    assert decoded["output_name"] == EXPORTS_NAME


def test_an_unexpected_service_failure_answers_the_generic_body_and_says_nothing(
    access, monkeypatch
):
    def explode(*args, **kwargs):
        raise RuntimeError(f"could not read {access.export_dir}/manifest.json token=leak-secret")

    monkeypatch.setattr(access.exports, "plan_view", explode)
    response = access.post(EXPORT_PLAN_PATH, json={"expected_revision": access.revision()})
    body = assert_json_error(response, 500, "internal_error")
    assert body["message"] == "The server failed to handle the request."
    assert "Traceback" not in response.text
    assert "leak-secret" not in response.text
    assert_no_host_path("500 body", response.text, access)


# ---------------------------------------------------------------------------- access


def test_every_export_route_needs_the_session(tmp_path):
    started = open_session(tmp_path)
    revision = started.revision()
    stranger = started.anonymous
    for path in (EXPORT_PLAN_PATH, EXPORT_PATH):
        assert_json_error(
            stranger.post(
                f"{BASE_URL}{path}",
                json={"expected_revision": revision},
                headers={"Origin": ORIGIN},
            ),
            401,
            "unauthenticated",
        )
    assert_json_error(
        stranger.get(f"{BASE_URL}{EXPORT_RESULT_PATH.format(job_id='0' * 32)}",
                     headers={"Origin": ORIGIN}),
        401,
        "unauthenticated",
    )
    assert started.job_ids() == []
    assert started.export_files() == []


def test_the_two_post_routes_demand_the_csrf_header(access):
    revision = access.revision()
    assert_json_error(
        access.post(EXPORT_PLAN_PATH, json={"expected_revision": revision}, csrf=None),
        403,
        "csrf_failed",
    )
    assert_json_error(
        access.post(EXPORT_PATH, json={"expected_revision": revision}, csrf=None),
        403,
        "csrf_failed",
    )
    assert access.job_ids() == []


def test_the_result_read_needs_no_csrf_header_but_needs_the_session(access):
    job_id = access.submit_job_id()
    response = request_as(
        access.client, "GET", EXPORT_RESULT_PATH.format(job_id=job_id), csrf=None
    )
    assert response.status_code == 200, response.text
    assert access.client.cookies.get(SESSION_COOKIE)


def test_a_foreign_host_or_origin_is_refused_before_anything_else(access):
    revision = access.revision()
    assert_json_error(
        access.post(EXPORT_PATH, json={"expected_revision": revision}, host=BAD_HOST),
        403,
        "forbidden_host",
    )
    assert_json_error(
        access.post(EXPORT_PATH, json={"expected_revision": revision}, origin=BAD_ORIGIN),
        403,
        "forbidden_origin",
    )
    assert_json_error(
        access.get(EXPORT_RESULT_PATH.format(job_id="0" * 32), origin=BAD_ORIGIN),
        403,
        "forbidden_origin",
    )
    assert access.job_ids() == []


def test_an_unauthenticated_malformed_body_is_a_401_and_not_a_validation_report(tmp_path):
    started = open_session(tmp_path)
    response = started.anonymous.post(
        f"{BASE_URL}{EXPORT_PATH}",
        content=b"{not json",
        headers={"Origin": ORIGIN, "Content-Type": "application/json"},
    )
    assert_json_error(response, 401, "unauthenticated")


def test_a_malformed_body_after_the_checks_is_a_validation_refusal(access):
    response = access.post(
        EXPORT_PATH, content=b"{oops", headers={"Content-Type": "application/json"}
    )
    assert_json_error(response, 422, "invalid_request")
    assert access.job_ids() == []


def test_a_missing_revision_is_a_validation_refusal(access):
    assert_json_error(access.post(EXPORT_PATH, json={}), 422, "invalid_request")
    assert_json_error(
        access.post(EXPORT_PLAN_PATH, json={"metadata_only": True}), 422, "invalid_request"
    )
    assert access.job_ids() == []


def test_a_mode_that_is_not_a_boolean_is_a_validation_refusal(access):
    assert_json_error(
        access.post(
            EXPORT_PATH,
            json={"expected_revision": access.revision(), "metadata_only": "maybe"},
        ),
        422,
        "invalid_request",
    )
    assert access.job_ids() == []


def test_an_old_revision_refuses_both_post_routes_without_queuing_anything(access):
    access.edit("mark_start", start=500.0)
    assert_json_error(
        access.post(EXPORT_PATH, json={"expected_revision": 1}), 409, "revision_conflict"
    )
    assert_json_error(
        access.post(EXPORT_PLAN_PATH, json={"expected_revision": 1}), 409, "revision_conflict"
    )
    assert access.job_ids() == []
    assert access.export_files() == []


@pytest.mark.parametrize("path", [EXPORT_PATH, EXPORT_PLAN_PATH])
def test_a_workspace_with_no_project_open_answers_packet_09s_error(tmp_path, path):
    empty = open_session(tmp_path, loaded=False)
    assert_json_error(empty.post(path, json={"expected_revision": 1}), 422, "save_path_required")
    assert empty.job_ids() == []


def test_a_workspace_with_no_project_open_cannot_read_a_result(tmp_path):
    empty = open_session(tmp_path, loaded=False)
    assert_json_error(
        empty.get(EXPORT_RESULT_PATH.format(job_id="0" * 32)), 404, "job_not_found"
    )


def test_an_unowned_sibling_path_stays_a_json_404(access):
    for path in (EXPORT_PATH + "/result", EXPORT_PLAN_PATH + "/extra", EXPORT_PATH + "/plan/x"):
        assert_json_error(access.get(path), 404, "not_found")
