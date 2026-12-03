"""Packet 21a — the upload review and YouTube submission HTTP routes and their wiring.

The application under test is a real ``create_app`` driven through Starlette's ``TestClient`` on
``http://127.0.0.1:8736``, with one approved file root holding a fake export folder: a
``_youtube_uploads/manifest.json``, three match folders with their ``youtube.json``, ``title.txt``,
``description.txt`` and ``thumbnail.jpg`` sidecars, and relocated origin paths that point at a
machine this test is not running on. No network, no FFmpeg and no display are involved.
:class:`FakeRead` and :class:`FakeWrite` replace the two provider seams on ``ServerSettings``
before the application is built, and they are deliberately two objects with two call lists: the
load-bearing promise of this packet is that the review half of these routes makes **zero** YouTube
writes, and that is only evidence if the writes are counted somewhere a local operation cannot
reach.

What this contract pins, in the order the packet's rules matter:

* **Local is local.** Load, refresh, match, edit, save, revert and preview leave
  ``FakeWrite.calls`` empty; only a submitted job puts anything in it.
* **A manifest arrives by grant.** An unknown grant, a granted file and a granted folder with no
  manifest are each refused with an existing code, and no answer is ever a host path.
* **Matching is packet 19's, not a second opinion.** Titles carrying an export ID match, two
  videos carrying one export ID come back ambiguous, and a manual pairing another row already
  holds is refused.
* **A confirmation binds a payload and a revision.** ``preview_id`` is single use, expires, and is
  refused with 409 when the revision moved or the payload did -- including the case where the
  revision did *not* change but a thumbnail stopped being readable.
* **Partial failure is reported per row.** One refused row leaves its neighbours applied, one
  unconfirmed write is ``uncertain`` rather than ``failed``, and a playlist entry the channel
  already had is ``deduplicated`` rather than an error.

Access is packet 03's and unchanged: the four checks in the frozen order on all ten routes, the
CSRF header on the eight unsafe methods, and packet 09's ``revision_conflict`` shape with
``current_revision`` beside it.
"""

import dataclasses
import json
import re
import time
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

from fastapi import FastAPI
from starlette.testclient import TestClient

from tekken_vod_helper.runtime.jobs import MAX_SNAPSHOT_BYTES
from tekken_vod_helper.server import upload_routes
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.server.schemas import (
    JobView,
    UploadCountsView,
    UploadDefaultsView,
    UploadManifestView,
    UploadMetadataView,
    UploadMutationView,
    UploadPreviewRow,
    UploadPreviewView,
    UploadRevertView,
    UploadReviewView,
    UploadRowView,
    UploadSaveRowResult,
    UploadSubmissionBasedOn,
    UploadSubmissionCountsView,
    UploadSubmissionResultView,
    UploadSubmissionRowView,
    UploadSubmissionStepView,
    UploadVideoSnapshot,
    UploadYouTubeStatusView,
    UploadYouTubeView,
)
from tekken_vod_helper.server.upload_routes import (
    DEFAULTS_ADDRESS,
    JOB_KIND,
    PREVIEW_TTL_SECONDS,
    UPLOAD_PATHS,
    UploadApiError,
    UploadService,
    UploadWriteError,
    YouTubeReadClient,
    YouTubeWriteClient,
)
from tekken_vod_helper.services.credentials import MemoryCredentialProvider
from tekken_vod_helper.windows_credentials import (
    TARGET_YOUTUBE_CLIENT_ID,
    TARGET_YOUTUBE_CLIENT_SECRET,
    TARGET_YOUTUBE_REFRESH_TOKEN,
)

HOST = "127.0.0.1:8736"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
JOBS_PATH = "/api/v1/jobs"

UPLOADS_PATH = "/api/v1/uploads"
LOAD_PATH = UPLOADS_PATH + "/load"
VIDEOS_PATH = UPLOADS_PATH + "/videos"
MATCH_PATH = UPLOADS_PATH + "/rows/{upload_id}/match"
ROW_PATH = UPLOADS_PATH + "/rows/{upload_id}"
SAVE_PATH = UPLOADS_PATH + "/save"
REVERT_PATH = UPLOADS_PATH + "/revert"
PREVIEW_PATH = UPLOADS_PATH + "/preview"
SUBMIT_PATH = UPLOADS_PATH + "/submit"
RESULT_PATH = UPLOADS_PATH + "/jobs/{job_id}/result"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-21a-bootstrap-9Zt4Kd7Wm2qL5nR8"

BAD_HOST = "example.com:8736"
BAD_ORIGIN = "http://evil.example"

#: The three stored secret values. None of them may appear in a body, a log line or a record.
CLIENT_ID = "client-1a2b3c.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-supersecret-value"
REFRESH_TOKEN = "1//supersecret-refreshtoken"

EXPORTS_NAME = "exports"
OTHER_EXPORTS_NAME = "other-exports"
THUMB_NAME = "thumbnail.jpg"
GRANT_NAME = "brand-new-thumbnail.png"

#: A path spelling the redaction has to survive: a manifest records absolute paths from the
#: machine that wrote it, and a review response that repeated one would name the export share.
WINDOWS_MARKER = "C:/exports/hostonly"

ID_ONE = "tvh-001-7a33c8"
ID_TWO = "tvh-002-c8c9b8"
ID_THREE = "tvh-003-11aa22"
VIDEO_ONE = "vidAAAtitle"
VIDEO_TWO = "vidBBBtitle"
VIDEO_THREE = "vidCCCextra"
VIDEO_DUP = "vidDDDdupes"

ROW_FOLDERS = {
    ID_ONE: "01_Ag_vs_Buk_Claudio_vs_Alisa",
    ID_TWO: "02_Mat_vs_Toe_Reina_vs_Nina",
    ID_THREE: "03_Spit_vs_Mat_Azucena_vs_Reina",
}

#: The channel list the fake provider serves: two titles carrying export IDs, one video that
#: belongs to no row in this export, and one unrelated upload.
CHANNEL_VIDEOS = (
    {
        "video_id": VIDEO_ONE,
        "title": f"{ID_ONE} - Ag vs Buk Claudio vs Alisa - Winners Round 1",
        "description": "live description one",
        "tags": "tekken, bracket",
        "privacy_status": "public",
        "upload_status": "processed",
        "processing_status": "SUCCEEDED",
        "published_at": "2026-11-01T10:00:00Z",
        "channel_title": "Ag On Tekken",
        "thumbnail_url": "https://i.ytimg.com/vi/one/hqdefault.jpg",
    },
    {
        "video_id": VIDEO_TWO,
        "title": f"{ID_TWO.upper().replace('-', '_')} - Mat vs Toe Reina vs Nina",
        "description": "live description two",
        "privacy_status": "private",
        "upload_status": "processed",
        "processing_status": "SUCCEEDED",
        "published_at": "2026-11-01T11:00:00Z",
        "channel_title": "Ag On Tekken",
        "thumbnail_url": "https://i.ytimg.com/vi/two/hqdefault.jpg",
    },
    {
        "video_id": VIDEO_THREE,
        "title": "Random scrims from Saturday",
        "description": "unrelated",
        "privacy_status": "unlisted",
        "upload_status": "processed",
        "processing_status": "SUCCEEDED",
        "published_at": "2026-11-02T09:00:00Z",
        "channel_title": "Ag On Tekken",
        "thumbnail_url": "",
    },
)

PLAYLISTS = (
    {"id": "plBasement7", "title": "Basement Brawl 7"},
    {"id": "plScrims", "title": "Scrims"},
)

#: The channel list with a second video carrying row one's export ID: ambiguity, reported.
DUPLICATED_CHANNEL = CHANNEL_VIDEOS + (
    {
        "video_id": VIDEO_DUP,
        "title": f"{ID_ONE} duplicate upload of the same set",
        "description": "the same clip twice",
        "privacy_status": "private",
        "upload_status": "processed",
        "processing_status": "SUCCEEDED",
        "published_at": "2026-11-01T12:00:00Z",
        "channel_title": "Ag On Tekken",
        "thumbnail_url": "",
    },
)

# --------------------------------------------------------------------- the exact surface

REVIEW_FIELDS = {"revision", "loaded", "manifest", "youtube", "defaults", "counts", "rows"}
MANIFEST_FIELDS = {
    "grant_id",
    "name",
    "export_name",
    "upload_directory",
    "entries",
    "videos_provided",
}
YOUTUBE_FIELDS = {
    "client_configured",
    "authorized",
    "provider_kind",
    "videos_loaded",
    "video_count",
    "playlists",
}
DEFAULTS_FIELDS = {"visibility", "playlist_id", "playlist_name"}
COUNTS_FIELDS = {"rows", "matched", "ambiguous", "unmatched", "dirty", "submittable"}
ROW_FIELDS = {
    "upload_id",
    "addressable",
    "clip_name",
    "folder_name",
    "match_status",
    "matched_video_id",
    "saved_video_id",
    "match_method",
    "ambiguous",
    "ambiguity_reason",
    "ambiguity_detail",
    "candidates",
    "dirty",
    "saved_locally",
    "reverted",
    "pending",
    "saved",
    "live",
    "effective",
    "video",
    "submittable",
    "blockers",
}
METADATA_FIELDS = {
    "title",
    "description",
    "tags",
    "visibility",
    "thumbnail_name",
    "has_thumbnail",
    "playlist_id",
    "playlist_name",
}
VIDEO_STATUS_FIELDS = {
    "upload_status",
    "processing_status",
    "privacy_status",
    "published_at",
    "channel_title",
    "thumbnail_url",
}
PREVIEW_FIELDS = {
    "preview_id",
    "revision",
    "expires_at",
    "payload_sha256",
    "row_count",
    "warnings",
    "rows",
}
PREVIEW_ROW_FIELDS = {
    "upload_id",
    "video_id",
    "clip_name",
    "title",
    "description",
    "tags",
    "visibility",
    "thumbnail_name",
    "has_thumbnail",
    "playlist_id",
    "playlist_name",
}
MUTATION_FIELDS = {"revision", "counts", "rows", "results"}
REVERT_FIELDS = {"revision", "reverted", "counts", "rows"}
SAVE_RESULT_FIELDS = {"upload_id", "saved", "code", "message"}
SUBMISSION_FIELDS = {
    "job_id",
    "state",
    "status",
    "based_on",
    "counts",
    "rows",
    "error",
}
SUBMISSION_ROW_FIELDS = {
    "upload_id",
    "video_id",
    "title",
    "status",
    "retryable",
    "code",
    "detail",
    "steps",
    "thumbnail_name",
    "playlist_id",
}
SUBMISSION_STEP_FIELDS = {"kind", "status", "retryable", "code", "detail"}
SUBMISSION_COUNTS_FIELDS = {
    "rows",
    "succeeded",
    "failed",
    "uncertain",
    "not_started",
    "retryable",
}
BASED_ON_FIELDS = {"revision", "payload_sha256", "manifest_name"}

#: Anything of these shapes in a body means a location escaped the redaction.
HOST_PATH_MARKERS = ("/home/", "/private/", "/var/", "/tmp/", "/Users/", "/Volumes/")
WINDOWS_PATH_IN_JSON = re.compile(r"[A-Za-z]:\\\\")


# --------------------------------------------------------------- the fake outside world


class FakeRead(YouTubeReadClient):
    """The channel's two reads, with a call list nothing else can write to.

    ``videos`` and ``playlists`` are the queue a test wants this time, and ``read_error`` raises
    from the next read so a refresh can be made to fail on purpose.
    """

    def __init__(self, *, videos=None, playlists=None, read_error=None):
        self.videos = list(CHANNEL_VIDEOS if videos is None else videos)
        self.playlists = list(PLAYLISTS if playlists is None else playlists)
        self.read_error = read_error
        self.calls = []

    def list_videos(self, max_results: int = 50):
        self.calls.append(("videos", max_results))
        if self.read_error is not None:
            raise self.read_error
        return [dict(video) for video in self.videos]

    def list_playlists(self):
        self.calls.append(("playlists",))
        if self.read_error is not None:
            raise self.read_error
        return [dict(playlist) for playlist in self.playlists]


class FakeWrite(YouTubeWriteClient):
    """The channel's three writes, recorded and independently sabotaged per video.

    ``failures`` maps ``(video_id, step)`` or ``("*", step)`` to the exception that step raises;
    ``answers`` makes the provider answer a playlist add with its "already there" shape.
    ``on_call`` runs after every recorded call, which is how a cancellation is made to arrive
    while the job is genuinely between two rows. Every call is recorded whatever happened, so a
    test can tell "the write was refused" from "the write was never attempted".
    """

    def __init__(self, failures=None, answers=None, on_call=None):
        self.calls = []
        self.failures = dict(failures or {})
        self.answers = dict(answers or {})
        self.on_call = on_call

    def update_metadata(self, *, video_id, title, description, tags, privacy_status):
        self._record(
            {
                "step": "metadata",
                "video_id": video_id,
                "title": title,
                "description": description,
                "tags": list(tags),
                "privacy_status": privacy_status,
            }
        )
        self._fault(video_id, "metadata")
        return {"id": video_id}

    def set_thumbnail(self, *, video_id, path):
        self._record({"step": "thumbnail", "video_id": video_id, "path": path})
        self._fault(video_id, "thumbnail")
        return {"id": video_id}

    def add_to_playlist(self, *, video_id, playlist_id):
        self._record({"step": "playlist", "video_id": video_id, "playlist_id": playlist_id})
        self._fault(video_id, "playlist")
        if self.answers.get(video_id) == "already_present":
            return {"already_present": True}
        return {"id": "pli-1"}

    def steps(self, step):
        return [call for call in self.calls if call["step"] == step]

    def _record(self, call):
        self.calls.append(call)
        if self.on_call is not None:
            self.on_call(call)

    def _fault(self, video_id, step):
        for key in ((video_id, step), ("*", step), (video_id, "*"), ("*", "*")):
            if key in self.failures:
                raise self.failures[key]


# ---------------------------------------------------------------- the export on disk


def write_export(
    root: Path,
    upload_ids=(ID_ONE, ID_TWO, ID_THREE),
    *,
    extra_idless_row=False,
    thumbnails=True,
) -> Path:
    """Lays out one export folder the way packet 14's export leaves it.

    The sidecars hold the *relocated* shape the review service exists for: the manifest records
    ``C:/exports/hostonly/...`` paths from the machine that wrote them, and every read resolves
    them against this host's folder instead.
    """
    root.mkdir(parents=True, exist_ok=True)
    uploads = root / "_youtube_uploads"
    uploads.mkdir(exist_ok=True)
    entries = []
    for index, upload_id in enumerate(upload_ids, start=1):
        folder = ROW_FOLDERS[upload_id]
        match = root / folder
        match.mkdir(exist_ok=True)
        clip = uploads / f"{upload_id}__{folder}.mp4"
        clip.write_text("clip", encoding="utf-8")
        metadata = {
            "upload_id": upload_id,
            "title": f"Title {index} - {folder}",
            "description": f"Description {index}\nBasement Brawl 7",
            "tags": ["tekken", upload_id],
            "thumbnail_path": f"{WINDOWS_MARKER}/{folder}/thumbnail.jpg",
            "privacy_status": "private",
            "match_index": index,
            "event_name": "Basement Brawl 7",
        }
        (match / "youtube.json").write_text(
            json.dumps(metadata, indent=2), encoding="utf-8"
        )
        (match / "title.txt").write_text(metadata["title"] + "\n", encoding="utf-8")
        (match / "description.txt").write_text(
            metadata["description"] + "\n", encoding="utf-8"
        )
        if thumbnails:
            (match / THUMB_NAME).write_bytes(b"\xff\xd8fake-jpeg")
        entries.append(
            {
                "upload_id": upload_id,
                "video_file": clip.name,
                "video_path": f"{WINDOWS_MARKER}/_youtube_uploads/{clip.name}",
                "metadata_path": f"{WINDOWS_MARKER}/{folder}/youtube.json",
                "thumbnail_path": f"{WINDOWS_MARKER}/{folder}/thumbnail.jpg",
                "title_path": f"{WINDOWS_MARKER}/{folder}/title.txt",
                "description_path": f"{WINDOWS_MARKER}/{folder}/description.txt",
                "match_folder": folder,
            }
        )
    if extra_idless_row:
        folder = "04_no_upload_id"
        (root / folder).mkdir(exist_ok=True)
        (root / folder / "youtube.json").write_text(
            json.dumps(
                {
                    "title": "Orphan",
                    "description": "",
                    "tags": [],
                    "privacy_status": "private",
                }
            ),
            encoding="utf-8",
        )
        entries.append(
            {
                "upload_id": "",
                "video_file": "orphan.mp4",
                "video_path": f"{WINDOWS_MARKER}/_youtube_uploads/orphan.mp4",
                "metadata_path": f"{WINDOWS_MARKER}/{folder}/youtube.json",
                "thumbnail_path": "",
                "title_path": "",
                "description_path": "",
                "match_folder": folder,
            }
        )
    (uploads / "manifest.json").write_text(
        json.dumps({"version": 1, "entries": entries}, indent=2) + "\n", encoding="utf-8"
    )
    return root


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

    ``origin=None``/``csrf=None`` mean "send no such header"; no client here has default headers,
    so nothing leaks a credential a test meant to withhold.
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
    other_export_dir: Path
    grant_target: Path
    reader: FakeRead
    writer: FakeWrite
    export_grant_id: str | None = None

    def call(self, method, path, *, expect=None, **kwargs):
        kwargs.setdefault("origin", ORIGIN)
        kwargs.setdefault("csrf", self.csrf)
        response = request_as(self.client, method, path, **kwargs)
        if expect is not None:
            assert response.status_code == expect, (expect, response.text)
        return response

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.call("POST", path, **kwargs)

    def put(self, path, **kwargs):
        return self.call("PUT", path, **kwargs)

    @property
    def anonymous(self) -> TestClient:
        """A second client on this application that never bootstrapped a session.

        The session cookie lives on the client, so "no session" is a second client and not a
        second application: the point of the check is that this application refuses a stranger on
        the very routes it grants to its own.
        """
        return TestClient(self.app, base_url=BASE_URL, follow_redirects=False)

    @property
    def uploads(self) -> UploadService:
        return self.app.state.upload

    @property
    def jobs(self):
        return self.app.state.jobs

    # -- the lane ---------------------------------------------------------------

    def run_next(self):
        return self.jobs.run_next()

    def job_ids(self) -> list[str]:
        return [job["job_id"] for job in self.get(JOBS_PATH).json()["jobs"]]

    def submission_ids(self) -> list[str]:
        return [
            job["job_id"]
            for job in self.get(JOBS_PATH).json()["jobs"]
            if job["kind"] == JOB_KIND
        ]

    def use_reader(self, reader: FakeRead) -> FakeRead:
        """Swaps the read client the running application will reach for next."""
        self.reader = reader
        self.uploads.read_client_factory = lambda store: reader
        return reader

    def use_writer(self, writer: FakeWrite) -> FakeWrite:
        self.writer = writer
        self.uploads.submissions.write_client_factory = lambda store: writer
        return writer

    def write_calls(self) -> list[dict]:
        return self.writer.calls

    def disconnect_youtube(self) -> None:
        """Drops every stored YouTube value, as forgetting an authorization does."""
        store = self.app.state.credentials
        store.delete_youtube_refresh_token()
        store.delete_youtube_client()

    # -- grants and loading ------------------------------------------------------

    def grant(self, name: str | None = None, *, target: Path | None = None) -> str:
        """Grants one path under the approved root and answers its id."""
        roots = self.get(ROOTS_PATH).json()
        relative = name if target is None else str(target.relative_to(self.media_dir))
        response = self.post(GRANTS_PATH, json={"root_id": roots[0]["root_id"], "path": relative})
        assert response.status_code == 201, response.text
        return response.json()["grant_id"]

    def export_grant(self) -> str:
        if self.export_grant_id is None:
            self.export_grant_id = self.grant(EXPORTS_NAME)
        return self.export_grant_id

    def load(self, *, grant_id=None, videos=None, fetch=False, expect=200) -> dict:
        body: dict = {"grant_id": self.export_grant() if grant_id is None else grant_id}
        if videos is not None:
            body["videos"] = videos
        if fetch:
            body["fetch_videos"] = True
        response = self.post(LOAD_PATH, json=body)
        assert response.status_code == expect, response.text
        return response.json() if expect < 400 else response

    def load_other(self, **kwargs) -> dict:
        return self.load(grant_id=self.grant(OTHER_EXPORTS_NAME), **kwargs)

    def state(self, *, expect=200) -> dict:
        return self._read(UPLOADS_PATH, expect)

    def _read(self, path: str, expect: int) -> dict:
        response = self.get(path)
        assert response.status_code == expect, response.text
        return response.json() if expect == 200 else response

    def revision(self) -> int:
        return self.state()["revision"]

    def rows(self) -> list[dict]:
        return self.state()["rows"]

    def row(self, upload_id: str) -> dict:
        return next(entry for entry in self.rows() if entry["upload_id"] == upload_id)

    def refresh_videos(self, body=None, *, expect=200) -> dict:
        response = self.post(VIDEOS_PATH, json={} if body is None else body)
        assert response.status_code == expect, response.text
        return response.json() if expect < 400 else response

    def match(self, upload_id: str, video_id, *, revision=None, expect=200) -> dict:
        body: dict = {
            "expected_revision": self.revision() if revision is None else revision,
        }
        if video_id is not None:
            body["video_id"] = video_id
        response = self.call("POST", MATCH_PATH.format(upload_id=upload_id), json=body)
        assert response.status_code == expect, response.text
        return response.json() if expect < 400 else response

    def edit(self, upload_id: str, *, revision=None, expect=200, **fields) -> dict:
        body = {
            "expected_revision": self.revision() if revision is None else revision,
            **fields,
        }
        response = self.put(ROW_PATH.format(upload_id=upload_id), json=body)
        assert response.status_code == expect, response.text
        return response.json() if expect < 400 else response

    def save(self, upload_ids=None, *, revision=None, expect=200) -> dict:
        return self._write_route(SAVE_PATH, upload_ids, revision, expect)

    def revert(self, upload_ids=None, *, revision=None, expect=200) -> dict:
        return self._write_route(REVERT_PATH, upload_ids, revision, expect)

    def preview(self, upload_ids=None, *, revision=None, expect=200) -> dict:
        return self._write_route(PREVIEW_PATH, upload_ids, revision, expect)

    def _write_route(self, path: str, upload_ids, revision, expect: int) -> dict:
        body: dict = {
            "expected_revision": self.revision() if revision is None else revision,
        }
        if upload_ids is not None:
            body["upload_ids"] = upload_ids
        response = self.post(path, json=body)
        assert response.status_code == expect, response.text
        return response.json() if expect < 400 else response

    def submit(self, preview_id: str, *, revision=None, expect=202) -> dict:
        body = {
            "preview_id": preview_id,
            "expected_revision": self.revision() if revision is None else revision,
        }
        response = self.post(SUBMIT_PATH, json=body)
        assert response.status_code == expect, response.text
        return response.json() if expect < 400 else response

    def result(self, job_id: str, *, expect=200) -> dict:
        response = self.get(RESULT_PATH.format(job_id=job_id))
        assert response.status_code == expect, response.text
        return response.json() if expect == 200 else response

    def log_lines(self, job_id: str) -> list[str]:
        return self.get(f"{JOBS_PATH}/{job_id}/log").json()["lines"]

    # -- the files ---------------------------------------------------------------

    def metadata(self, upload_id: str) -> dict:
        """A row's ``youtube.json`` as it stands on disk right now."""
        path = self.export_dir / ROW_FOLDERS[upload_id] / "youtube.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def sidecar(self, upload_id: str, name: str) -> str:
        return (self.export_dir / ROW_FOLDERS[upload_id] / name).read_text(encoding="utf-8")


def open_session(
    tmp_path: Path,
    *,
    reader: FakeRead | None = None,
    writer: FakeWrite | None = None,
    loaded: bool = False,
    matched: bool = False,
    authorized: bool = True,
    extra_idless_row: bool = False,
    thumbnails: bool = True,
) -> Access:
    """A real application, built with both provider seams already fake.

    The credentials live in a :class:`MemoryCredentialProvider`, so an application started here
    never opens the operator's credential file -- and ``authorized=False`` starts an application
    that has a review to do and no way to publish one, which is half the packet.
    """
    data_dir = tmp_path / "data"
    media_dir = tmp_path / "media"
    data_dir.mkdir(parents=True)
    media_dir.mkdir(parents=True)
    export_dir = write_export(
        media_dir / EXPORTS_NAME, extra_idless_row=extra_idless_row, thumbnails=thumbnails
    )
    other_export_dir = write_export(media_dir / OTHER_EXPORTS_NAME, (ID_ONE,))
    grant_target = media_dir / GRANT_NAME
    grant_target.write_bytes(b"\x89PNG\r\n\x1a\nfake-png")

    values = {}
    if authorized:
        values = {
            TARGET_YOUTUBE_CLIENT_ID: CLIENT_ID,
            TARGET_YOUTUBE_CLIENT_SECRET: CLIENT_SECRET,
            TARGET_YOUTUBE_REFRESH_TOKEN: REFRESH_TOKEN,
        }
    fake_reader = reader if reader is not None else FakeRead()
    fake_writer = writer if writer is not None else FakeWrite()
    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            bootstrap_token=BOOTSTRAP_TOKEN,
            allowed_roots=(media_dir,),
            credential_provider=MemoryCredentialProvider(values),
            youtube_client_factory=lambda store: fake_reader,
            youtube_uploader_factory=lambda store: fake_writer,
        )
    )
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    started = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
    assert started.status_code == 303, started.text
    assert client.cookies.get(SESSION_COOKIE), "the cookie is the credential"
    session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
    assert session.status_code == 200, session.text
    access = Access(
        app=app,
        client=client,
        csrf=session.json()["csrf_token"],
        tmp_dir=tmp_path,
        data_dir=data_dir,
        media_dir=media_dir,
        export_dir=export_dir,
        other_export_dir=other_export_dir,
        grant_target=grant_target,
        reader=fake_reader,
        writer=fake_writer,
    )
    if loaded or matched:
        access.load(
            videos=[dict(video) for video in CHANNEL_VIDEOS] if matched else None
        )
    return access


@pytest.fixture
def bare(tmp_path: Path) -> Access:
    """A booted application with one manifest loaded and no video list at all."""
    return open_session(tmp_path, loaded=True)


@pytest.fixture
def matched(tmp_path: Path) -> Access:
    """A booted application with one manifest loaded and the channel already matched."""
    return open_session(tmp_path, matched=True)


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
    return body


def assert_no_host_path(label: str, text: str, access: Access) -> None:
    """No location, credential or configured secret may appear anywhere in an answer.

    ``WINDOWS_MARKER`` is the one this packet cares most about: it is the recorded origin path a
    manifest carries from the machine that wrote it, and the review service resolves it against
    this host -- a response that repeated it would name a share nothing here has agreed to show.
    """
    for marker in HOST_PATH_MARKERS:
        assert marker not in text, (label, marker, text[:400])
    assert not WINDOWS_PATH_IN_JSON.search(text), (label, text[:400])
    assert WINDOWS_MARKER not in text, (label, text[:400])
    for location in (
        access.data_dir,
        access.media_dir,
        access.export_dir,
        access.other_export_dir,
        access.tmp_dir,
        access.grant_target,
    ):
        assert str(location) not in text, (label, location, text[:400])
    assert str(access.export_dir / "_youtube_uploads" / "manifest.json") not in text
    assert BOOTSTRAP_TOKEN not in text, label
    for secret in (CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN):
        assert secret not in text, (label, secret[:6])


def every_upload_body(access: Access) -> list[tuple[str, str]]:
    """Every body this packet can produce, labelled, across two complete runs.

    One list so the absence check covers the empty state, a load, a refresh, every mutation
    answer, a preview, a submission and its result, and the refusals -- rather than the three
    bodies that happened to be convenient. Raw responses, not parsed bodies: the check is on the
    bytes that left the server.
    """
    bodies: list[tuple[str, str]] = []

    def add(label: str, response) -> None:
        bodies.append((label, response.text))

    sibling = access.tmp_dir.parent
    empty = open_session(sibling / f"empties-{time.time_ns()}")
    add("empty-state", empty.get(UPLOADS_PATH))

    fresh = open_session(sibling / f"fresh-{time.time_ns()}")
    add(
        "load",
        fresh.post(
            LOAD_PATH,
            json={
                "grant_id": fresh.grant(EXPORTS_NAME),
                "videos": [dict(video) for video in CHANNEL_VIDEOS],
            },
        ),
    )
    add("refresh", fresh.post(VIDEOS_PATH, json={}))
    add(
        "match",
        fresh.post(
            MATCH_PATH.format(upload_id=ID_THREE),
            json={"expected_revision": fresh.revision(), "video_id": VIDEO_THREE},
        ),
    )
    add(
        "edit",
        fresh.put(
            ROW_PATH.format(upload_id=ID_ONE),
            json={"expected_revision": fresh.revision(), "title": "Renamed"},
        ),
    )
    add(
        "edit-thumbnail",
        fresh.put(
            ROW_PATH.format(upload_id=ID_TWO),
            json={
                "expected_revision": fresh.revision(),
                "thumbnail_grant_id": fresh.grant(GRANT_NAME),
            },
        ),
    )
    add(
        "defaults",
        fresh.put(
            ROW_PATH.format(upload_id=DEFAULTS_ADDRESS),
            json={
                "expected_revision": fresh.revision(),
                "defaults": {"visibility": "unlisted", "playlist_id": "plBasement7"},
            },
        ),
    )
    add("save", fresh.post(SAVE_PATH, json={"expected_revision": fresh.revision()}))
    add("revert", fresh.post(REVERT_PATH, json={"expected_revision": fresh.revision()}))
    add("state", fresh.get(UPLOADS_PATH))
    document = fresh.preview()
    add("preview", fresh.post(PREVIEW_PATH, json={"expected_revision": document["revision"]}))
    preview = fresh.preview()
    add(
        "submit",
        fresh.post(
            SUBMIT_PATH,
            json={"preview_id": preview["preview_id"], "expected_revision": preview["revision"]},
        ),
    )
    add("job-list", fresh.get(JOBS_PATH))
    if fresh.submission_ids():
        job_id = fresh.submission_ids()[-1]
        add("result-queued", fresh.get(RESULT_PATH.format(job_id=job_id)))
        fresh.run_next()
        add("result", fresh.get(RESULT_PATH.format(job_id=job_id)))
        add("job-log", fresh.get(f"{JOBS_PATH}/{job_id}/log"))
        add("job-view", fresh.get(f"{JOBS_PATH}/{job_id}"))
    add("unknown-grant", fresh.post(LOAD_PATH, json={"grant_id": "no-such-grant"}))
    add(
        "unknown-preview",
        fresh.post(
            SUBMIT_PATH,
            json={"preview_id": "never-minted", "expected_revision": fresh.revision()},
        ),
    )
    add("not-loaded", open_session(sibling / f"noload-{time.time_ns()}").post(VIDEOS_PATH, json={}))
    add("bad-revision", fresh.post(SAVE_PATH, json={"expected_revision": 1}))
    return bodies


# ------------------------------------------------------------------------- registration


def test_the_upload_routes_are_registered_with_their_frozen_methods():
    methods = {
        UPLOADS_PATH: ["GET"],
        LOAD_PATH: ["POST"],
        VIDEOS_PATH: ["POST"],
        MATCH_PATH: ["POST"],
        ROW_PATH: ["PUT"],
        SAVE_PATH: ["POST"],
        REVERT_PATH: ["POST"],
        PREVIEW_PATH: ["POST"],
        SUBMIT_PATH: ["POST"],
        RESULT_PATH: ["GET"],
    }
    assert sorted(methods) == sorted(UPLOAD_PATHS)
    assert len(UPLOAD_PATHS) == 10


def test_every_route_carries_the_session_dependency(tmp_path):
    access = open_session(tmp_path)
    registered = {
        route.path: route
        for route in access.app.routes
        if str(route.path).startswith(UPLOADS_PATH)
    }
    assert sorted(registered) == sorted(UPLOAD_PATHS)
    for path, route in registered.items():
        assert route.dependencies, path
        assert any(
            getattr(getattr(dependency, "dependency", None), "__name__", "") == "require_session"
            for dependency in route.dependencies
        ), path


def test_the_route_inventory_and_the_router_agree(tmp_path):
    """The two frozen inventories list paths; this is the same list from the same source."""
    access = open_session(tmp_path)
    assert sorted(route.path for route in access.app.routes if route.path.startswith(UPLOADS_PATH)) == sorted(UPLOAD_PATHS)


def test_the_executor_is_registered_without_any_route_being_called(matched):
    """A route must not be the only way a job can ever run.

    The payload is handed to the service and the lane is driven on the test thread directly: if
    the kind had been bound by a route handler rather than by ``create_app``, this is where a
    submission would die with ``UnknownJobKind`` instead of applying anything.
    """
    payload = [
        {
            "upload_id": ID_ONE,
            "video_id": VIDEO_ONE,
            "title": "Straight To The Lane",
            "description": "",
            "tags": [],
            "privacy_status": "private",
            "thumbnail_path": "",
            "playlist_id": "",
        }
    ]
    job = matched.uploads.submissions.submit(
        payload, revision=matched.revision(), payload_sha256="digest", manifest_name="manifest.json"
    )
    assert job.state == "queued"
    matched.run_next()
    assert [call["title"] for call in matched.writer.steps("metadata")] == ["Straight To The Lane"]
    assert matched.result(job.job_id)["status"] == "complete"


# ------------------------------------------------------------------------------ access


def test_anonymous_readers_are_refused_and_writes_cannot_pass_for_reads(bare):
    """The cookie is the credential, and every one of the ten routes asks for it.

    Origin is supplied so the request reaches the session check rather than stopping at packet
    03's origin rule -- which its own test below pins in the frozen order.
    """
    stranger = bare.anonymous
    headers = {"Origin": ORIGIN}
    assert_json_error(stranger.get(UPLOADS_PATH), 401, "unauthenticated")
    assert_json_error(stranger.post(LOAD_PATH, json={"grant_id": "x"}, headers=headers), 401, "unauthenticated")
    assert_json_error(
        stranger.post(PREVIEW_PATH, json={"expected_revision": 1}, headers=headers),
        401,
        "unauthenticated",
    )
    assert_json_error(
        stranger.post(
            SUBMIT_PATH, json={"preview_id": "x", "expected_revision": 1}, headers=headers
        ),
        401,
        "unauthenticated",
    )
    assert_json_error(
        stranger.get(RESULT_PATH.format(job_id="0" * 32)), 401, "unauthenticated"
    )


def test_the_anonymous_answer_is_unauthenticated_before_anything_else(bare):
    """A stranger never learns a grant id was valid or a preview id belongs to this server.

    The frozen order is host, origin, session, CSRF -- so an anonymous request with a hostile Host
    is a host refusal and one with a hostile Origin is an origin refusal, both before a body is
    read; an anonymous request that passes both is a 401 rather than a 404 naming an id it could
    not have known.
    """
    stranger = bare.anonymous
    assert_json_error(stranger.get(UPLOADS_PATH, headers={"host": BAD_HOST}), 403, "forbidden_host")
    assert_json_error(stranger.post(LOAD_PATH, json={"grant_id": "x"}), 403, "forbidden_origin")
    assert_json_error(
        stranger.post(
            LOAD_PATH, json={"grant_id": "not-a-grant"}, headers={"Origin": ORIGIN}
        ),
        401,
        "unauthenticated",
    )
    assert_json_error(
        stranger.post(
            SUBMIT_PATH,
            json={"preview_id": "x" * 40, "expected_revision": 1},
            headers={"Origin": ORIGIN},
        ),
        401,
        "unauthenticated",
    )
    assert bare.reader.calls == []
    assert bare.write_calls() == []


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", LOAD_PATH, {"grant_id": "anything"}),
        ("POST", VIDEOS_PATH, {}),
        ("POST", SAVE_PATH, {"expected_revision": 1}),
        ("POST", REVERT_PATH, {"expected_revision": 1}),
        ("POST", PREVIEW_PATH, {"expected_revision": 1}),
        ("POST", SUBMIT_PATH, {"preview_id": "x", "expected_revision": 1}),
        ("POST", MATCH_PATH.format(upload_id=ID_ONE), {"expected_revision": 1}),
        ("PUT", ROW_PATH.format(upload_id=ID_ONE), {"expected_revision": 1}),
    ],
)
def test_every_mutation_demands_the_csrf_header(bare, method, path, body):
    without = request_as(bare.client, method, path, origin=ORIGIN, csrf=None, json=body)
    assert_json_error(without, 403, "csrf_failed")
    wrong = request_as(bare.client, method, path, origin=ORIGIN, csrf="not-the-token", json=body)
    assert_json_error(wrong, 403, "csrf_failed")


def test_a_mutation_from_another_origin_is_refused_before_the_body_is_read(bare):
    response = request_as(
        bare.client, "POST", SAVE_PATH, origin=BAD_ORIGIN, csrf=bare.csrf, json={"expected_revision": 1}
    )
    assert_json_error(response, 403, "forbidden_origin")


def test_a_read_with_no_origin_is_still_a_read(bare):
    """The frozen order lets a session cookie carry a GET; only an unsafe method needs more."""
    response = request_as(bare.client, "GET", UPLOADS_PATH)
    assert response.status_code == 200, response.text


def test_a_body_a_route_cannot_read_is_a_validation_answer_not_a_crash(bare):
    malformed = bare.post(LOAD_PATH, content=b"{not json", headers={"Content-Type": "application/json"})
    assert_json_error(malformed, 422, "invalid_request")
    assert_json_error(bare.post(LOAD_PATH, json={}), 422, "invalid_request")
    assert_json_error(bare.post(LOAD_PATH, json={"grant_id": 5}), 422, "invalid_request")
    assert bare.write_calls() == []


def test_a_path_that_is_registered_for_one_method_refuses_the_others(bare):
    """A path that answers a second method is a second way to change the same state."""
    assert_json_error(bare.post(UPLOADS_PATH, json={}, expect=405), 405, "method_not_allowed")
    assert_json_error(bare.get(LOAD_PATH, expect=405), 405, "method_not_allowed")
    assert_json_error(bare.get(SUBMIT_PATH, expect=405), 405, "method_not_allowed")
    assert_json_error(
        bare.post(RESULT_PATH.format(job_id="0" * 32), json={}, expect=405), 405, "method_not_allowed"
    )
    assert_json_error(bare.put(SAVE_PATH, json={"expected_revision": 1}, expect=405), 405, "method_not_allowed")


# ------------------------------------------------------------------------- the empty state


def test_a_fresh_application_answers_an_empty_review(bare):
    body = bare.state()
    assert body["loaded"] is True
    assert body["manifest"] is not None


def test_an_unloaded_application_answers_an_empty_review(tmp_path):
    access = open_session(tmp_path)
    body = access.state()
    assert set(body) == REVIEW_FIELDS
    assert body["loaded"] is False
    assert body["revision"] == 0
    assert body["manifest"] is None
    assert body["rows"] == []
    assert set(body["counts"]) == COUNTS_FIELDS
    assert body["counts"] == dict.fromkeys(COUNTS_FIELDS, 0)
    assert set(body["youtube"]) == YOUTUBE_FIELDS
    assert body["youtube"]["videos_loaded"] is False
    assert body["youtube"]["video_count"] == 0
    assert body["youtube"]["playlists"] == []
    assert set(body["defaults"]) == DEFAULTS_FIELDS
    assert body["defaults"] == {"visibility": None, "playlist_id": None, "playlist_name": None}
    assert access.write_calls() == []
    assert access.reader.calls == []


def test_the_state_reports_only_that_youtube_can_be_reached(tmp_path):
    access = open_session(tmp_path)
    assert access.state()["youtube"]["client_configured"] is True
    assert access.state()["youtube"]["authorized"] is True
    assert access.state()["youtube"]["provider_kind"] == "injected"
    access.disconnect_youtube()
    gone = access.state()["youtube"]
    assert gone["client_configured"] is False
    assert gone["authorized"] is False
    assert gone["provider_kind"] == "injected"
    assert set(gone) == YOUTUBE_FIELDS


def test_the_review_view_is_the_frozen_model_exactly():
    assert set(UploadReviewView.model_fields) == REVIEW_FIELDS
    assert set(UploadCountsView.model_fields) == COUNTS_FIELDS
    assert set(UploadManifestView.model_fields) == MANIFEST_FIELDS
    assert set(UploadRowView.model_fields) == ROW_FIELDS
    assert set(UploadMetadataView.model_fields) == METADATA_FIELDS
    assert set(UploadYouTubeView.model_fields) == YOUTUBE_FIELDS
    assert set(UploadYouTubeStatusView.model_fields) == VIDEO_STATUS_FIELDS
    assert set(UploadDefaultsView.model_fields) == DEFAULTS_FIELDS
    assert set(UploadMutationView.model_fields) == MUTATION_FIELDS
    assert set(UploadRevertView.model_fields) == REVERT_FIELDS
    assert set(UploadSaveRowResult.model_fields) == SAVE_RESULT_FIELDS
    assert set(UploadPreviewView.model_fields) == PREVIEW_FIELDS
    assert set(UploadPreviewRow.model_fields) == PREVIEW_ROW_FIELDS
    assert set(UploadSubmissionResultView.model_fields) == SUBMISSION_FIELDS
    assert set(UploadSubmissionRowView.model_fields) == SUBMISSION_ROW_FIELDS
    assert set(UploadSubmissionStepView.model_fields) == SUBMISSION_STEP_FIELDS
    assert set(UploadSubmissionCountsView.model_fields) == SUBMISSION_COUNTS_FIELDS
    assert set(UploadSubmissionBasedOn.model_fields) == BASED_ON_FIELDS


def test_a_video_snapshot_strips_a_path_from_a_dragged_filename():
    """A name is evidence about a clip; its directories are not this server's business."""
    assert UploadVideoSnapshot(video_id="v", video_file=f"C:\\Users\\andy\\{ID_ONE}.mp4").video_file == f"{ID_ONE}.mp4"
    assert UploadVideoSnapshot(video_id="v", video_file="/tmp/x/y.mp4").video_file == "y.mp4"
    assert UploadVideoSnapshot(video_id="v", video_file="").video_file == ""


# ------------------------------------------------------------------------------- loading


def test_loading_a_granted_export_answers_the_queue_and_writes_nothing(bare):
    body = bare.state()
    manifest = body["manifest"]
    assert set(manifest) == MANIFEST_FIELDS
    assert manifest["name"] == "manifest.json"
    assert manifest["upload_directory"] == "_youtube_uploads"
    assert manifest["export_name"] == EXPORTS_NAME
    assert manifest["entries"] == 3
    assert manifest["videos_provided"] == 0
    assert body["revision"] == 1
    assert [row["upload_id"] for row in body["rows"]] == [ID_ONE, ID_TWO, ID_THREE]
    assert body["counts"]["matched"] == 0
    assert body["counts"]["unmatched"] == 3
    assert bare.write_calls() == []
    assert bare.reader.calls == []


def test_a_row_reports_its_names_and_never_a_location(bare):
    row = bare.row(ID_ONE)
    assert set(row) == ROW_FIELDS
    assert row["clip_name"] == f"{ID_ONE}__{ROW_FOLDERS[ID_ONE]}.mp4"
    assert row["folder_name"] == ROW_FOLDERS[ID_ONE]
    assert row["saved"]["title"] == f"Title 1 - {ROW_FOLDERS[ID_ONE]}"
    assert row["saved"]["thumbnail_name"] == THUMB_NAME
    assert row["saved"]["has_thumbnail"] is True
    assert row["saved"]["tags"] == ["tekken", ID_ONE]
    assert row["saved"]["visibility"] == "private"
    assert row["live"] is None
    assert row["video"] is None
    assert row["blockers"] == ["no_matched_video"]
    assert row["submittable"] is False
    assert row["addressable"] is True
    assert_no_host_path("row", json.dumps(row), bare)


def test_a_manifest_row_without_an_export_id_is_reported_not_invented(tmp_path):
    access = open_session(tmp_path, loaded=True, extra_idless_row=True)
    unassigned = next(row for row in access.rows() if row["upload_id"] == "")
    assert unassigned["match_status"] == "unassigned"
    assert unassigned["addressable"] is False
    assert unassigned["blockers"] == ["no_upload_id", "no_matched_video"]
    assert unassigned["submittable"] is False
    assert access.state()["counts"]["rows"] == 4


def test_loading_the_inner_upload_folder_works_too(tmp_path):
    access = open_session(tmp_path)
    inner = access.grant(target=access.export_dir / "_youtube_uploads")
    body = access.load(grant_id=inner, videos=[])
    assert body["manifest"]["entries"] == 3
    assert body["manifest"]["export_name"] == "_youtube_uploads"


def test_an_unknown_grant_id_is_packet_03s_own_answer(bare):
    assert_json_error(bare.post(LOAD_PATH, json={"grant_id": "no-such-grant"}), 404, "grant_not_found")


def test_a_granted_file_is_refused_because_a_manifest_lives_in_a_folder(bare):
    grant = bare.grant(GRANT_NAME)
    assert_json_error(bare.post(LOAD_PATH, json={"grant_id": grant}), 422, "upload_grant_not_directory")


def test_a_granted_folder_with_no_manifest_is_the_review_services_answer(bare):
    empty = bare.media_dir / "no-manifest-here"
    empty.mkdir()
    grant = bare.grant(target=empty)
    assert_json_error(bare.post(LOAD_PATH, json={"grant_id": grant}), 404, "manifest_not_found")


def test_a_manifest_that_is_not_json_is_refused_without_a_traceback(bare):
    (bare.export_dir / "_youtube_uploads" / "manifest.json").write_text("{nope", encoding="utf-8")
    response = bare.post(LOAD_PATH, json={"grant_id": bare.export_grant()})
    assert_json_error(response, 422, "manifest_invalid")
    assert_no_host_path("manifest refusal", response.text, bare)


def test_a_manifest_that_is_a_list_is_refused(bare):
    (bare.export_dir / "_youtube_uploads" / "manifest.json").write_text("[1, 2]", encoding="utf-8")
    assert_json_error(
        bare.post(LOAD_PATH, json={"grant_id": bare.export_grant()}), 422, "manifest_invalid"
    )


def test_a_reload_replaces_the_session_and_the_revision(tmp_path):
    access = open_session(tmp_path)
    access.load(videos=[dict(video) for video in CHANNEL_VIDEOS])
    assert access.state()["counts"]["matched"] == 2
    access.load_other()
    body = access.state()
    assert body["revision"] == 1
    assert body["manifest"]["entries"] == 1
    assert [row["upload_id"] for row in body["rows"]] == [ID_ONE]
    # A reload without a video list is a reload of the rows only: the channel the previous
    # session had been matched against is a fact about that other export.
    assert body["counts"]["matched"] == 0
    assert body["youtube"] == {
        **body["youtube"],
        "videos_loaded": False,
        "video_count": 0,
        "playlists": [],
    }


def test_a_reload_drops_the_edits_staged_for_the_other_export(tmp_path):
    access = open_session(tmp_path)
    access.load(videos=[dict(video) for video in CHANNEL_VIDEOS])
    access.edit(ID_ONE, title="Belongs To The First Export")
    assert access.row(ID_ONE)["dirty"] is True
    access.load_other()
    row = access.rows()[0]
    assert row["dirty"] is False
    assert row["pending"] == {}
    assert row["saved"]["title"] == f"Title 1 - {ROW_FOLDERS[ID_ONE]}"
    assert access.write_calls() == []


def test_load_can_be_given_the_video_list_the_window_already_holds(tmp_path):
    access = open_session(tmp_path)
    body = access.load(videos=[dict(video) for video in CHANNEL_VIDEOS])
    assert body["manifest"]["videos_provided"] == 3
    assert body["youtube"]["videos_loaded"] is True
    assert body["youtube"]["video_count"] == 3
    assert body["counts"]["matched"] == 2
    assert access.reader.calls == []


def test_load_may_fetch_the_channel_itself(tmp_path):
    access = open_session(tmp_path)
    body = access.load(fetch=True)
    assert body["manifest"]["videos_provided"] == 3
    assert body["counts"]["matched"] == 2
    assert access.reader.calls == [("videos", 50)]
    assert access.write_calls() == []


def test_load_refuses_a_video_list_and_a_fetch_at_once(tmp_path):
    access = open_session(tmp_path)
    response = access.post(
        LOAD_PATH,
        json={"grant_id": access.grant(EXPORTS_NAME), "videos": [], "fetch_videos": True},
    )
    assert_json_error(response, 422, "upload_video_source_conflict")
    assert access.reader.calls == []


def test_a_failed_fetch_leaves_the_application_unloaded(tmp_path):
    access = open_session(tmp_path, reader=FakeRead(read_error=TimeoutError("timed out")))
    response = access.post(
        LOAD_PATH, json={"grant_id": access.grant(EXPORTS_NAME), "fetch_videos": True}
    )
    assert_json_error(response, 502, "youtube_unreachable")
    assert access.state()["loaded"] is False


# ------------------------------------------------------------------------ video refresh


def test_refreshing_the_videos_matches_without_touching_anything(matched):
    before = matched.revision()
    body = matched.refresh_videos()
    assert body["revision"] == before + 1
    assert body["counts"] == matched.state()["counts"]
    assert matched.reader.calls == [("videos", 50), ("playlists",)]
    assert matched.write_calls() == []
    assert [playlist["playlist_id"] for playlist in body["youtube"]["playlists"]] == [
        "plBasement7",
        "plScrims",
    ]


def test_refreshing_honours_a_smaller_window_and_skips_the_playlist_read(matched):
    before = len(matched.reader.calls)
    matched.refresh_videos({"max_results": 5, "include_playlists": False})
    assert matched.reader.calls[before:] == [("videos", 5)]


def test_a_refresh_re_runs_the_matching_and_keeps_what_was_typed(matched):
    matched.edit(ID_ONE, title="Typed Before The Refresh")
    revision = matched.revision()
    body = matched.refresh_videos()
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["dirty"] is True
    assert row["pending"]["title"] == "Typed Before The Refresh"
    assert row["effective"]["title"] == "Typed Before The Refresh"
    assert body["revision"] == revision + 1


def test_a_refresh_sees_a_video_that_arrived_after_the_load(matched):
    assert matched.row(ID_THREE)["match_status"] == "unmatched"
    matched.use_reader(
        FakeRead(
            videos=list(CHANNEL_VIDEOS)
            + [
                {
                    "video_id": "vidLateArrival",
                    "title": f"{ID_THREE} - Spit vs Mat",
                    "privacy_status": "private",
                }
            ]
        )
    )
    body = matched.refresh_videos()
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_THREE)
    assert row["match_status"] == "matched"
    assert row["matched_video_id"] == "vidLateArrival"
    assert row["match_method"] == "upload ID in title"
    assert row["submittable"] is True


def test_a_video_that_no_longer_exists_unmatches_its_row(matched):
    matched.use_reader(FakeRead(videos=[dict(video) for video in CHANNEL_VIDEOS[1:]]))
    body = matched.refresh_videos()
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["match_status"] == "unmatched"
    assert row["matched_video_id"] == ""
    assert row["submittable"] is False


def test_two_videos_carrying_one_export_id_come_back_ambiguous(matched):
    matched.use_reader(FakeRead(videos=list(DUPLICATED_CHANNEL)))
    body = matched.refresh_videos()
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["match_status"] == "ambiguous"
    assert row["ambiguous"] is True
    assert row["ambiguity_reason"] == "multiple_videos"
    assert sorted(row["candidates"]) == sorted([VIDEO_ONE, VIDEO_DUP])
    assert row["submittable"] is False
    assert row["blockers"] == ["ambiguous_match"]
    assert matched.state()["counts"]["ambiguous"] == 1
    assert matched.write_calls() == []


def test_two_manifest_rows_sharing_one_export_id_are_both_ambiguous(tmp_path):
    """A duplicated ID inside the export is a different fault, and the service names it."""
    access = open_session(tmp_path)
    manifest = access.export_dir / "_youtube_uploads" / "manifest.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["entries"].append(dict(document["entries"][0]))
    manifest.write_text(json.dumps(document), encoding="utf-8")
    access.load(videos=[dict(video) for video in CHANNEL_VIDEOS])
    rows = [row for row in access.rows() if row["upload_id"] == ID_ONE]
    assert len(rows) == 2
    assert all(row["ambiguity_reason"] == "duplicate_upload_id" for row in rows)
    assert all(row["submittable"] is False for row in rows)


def test_a_refresh_without_a_loaded_session_is_refused(tmp_path):
    access = open_session(tmp_path)
    assert_json_error(access.post(VIDEOS_PATH, json={}), 409, "upload_not_loaded")
    assert access.reader.calls == []


def test_a_failed_read_leaves_the_workspace_alone(matched):
    before = matched.revision()
    matched.use_reader(FakeRead(read_error=RuntimeError("google said no")))
    response = matched.post(VIDEOS_PATH, json={})
    body = assert_json_error(response, 502, "youtube_request_failed")
    assert body["retryable"] is True
    assert matched.revision() == before
    assert matched.state()["counts"]["matched"] == 2
    assert "google said no" not in response.text


def test_a_refresh_without_youtube_credentials_is_refused_before_any_call(tmp_path):
    access = open_session(tmp_path, authorized=False)
    access.load()
    reader = access.use_reader(FakeRead())
    assert_json_error(access.post(VIDEOS_PATH, json={}), 409, "youtube_not_connected")
    assert reader.calls == []


# --------------------------------------------------------------------- manual matching


def test_a_manual_pairing_overrides_the_heuristics(matched):
    body = matched.match(ID_THREE, VIDEO_THREE)
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_THREE)
    assert row["match_status"] == "matched"
    assert row["match_method"] == "saved video ID"
    assert row["matched_video_id"] == VIDEO_THREE
    assert row["saved_video_id"] == VIDEO_THREE
    assert row["submittable"] is True
    assert row["blockers"] == []
    assert matched.write_calls() == []


def test_a_pairing_survives_a_refresh_and_a_clear_returns_to_matching(matched):
    matched.match(ID_THREE, VIDEO_THREE)
    assert matched.row(ID_THREE)["match_method"] == "saved video ID"
    matched.refresh_videos()
    assert matched.row(ID_THREE)["match_method"] == "saved video ID"
    matched.match(ID_THREE, None)
    row = matched.row(ID_THREE)
    assert row["match_method"] != "saved video ID"
    assert row["matched_video_id"] == ""
    assert row["saved_video_id"] == ""


def test_clearing_a_pairing_keeps_another_rows_edit(matched):
    matched.match(ID_THREE, VIDEO_THREE)
    matched.edit(ID_ONE, title="Kept Through A Clear")
    matched.edit(ID_THREE, title="Dropped With The Pairing")
    assert matched.row(ID_THREE)["dirty"] is True
    matched.match(ID_THREE, None)
    assert matched.row(ID_ONE)["pending"]["title"] == "Kept Through A Clear"
    assert matched.row(ID_THREE)["dirty"] is False
    assert matched.row(ID_THREE)["pending"] == {}


def test_reassigning_a_row_discards_the_edits_it_staged(matched):
    matched.edit(ID_ONE, title="Written Against The First Video")
    matched.match(ID_ONE, VIDEO_THREE)
    row = matched.row(ID_ONE)
    assert row["dirty"] is False
    assert row["pending"] == {}
    assert row["matched_video_id"] == VIDEO_THREE


def test_a_pairing_to_a_video_the_channel_does_not_have_is_refused(matched):
    assert_json_error(matched.match(ID_ONE, "vidNoSuchVideo", expect=422), 422, "invalid_metadata")


def test_a_pairing_another_row_already_holds_is_refused(matched):
    matched.match(ID_THREE, VIDEO_ONE)
    assert matched.row(ID_THREE)["matched_video_id"] == VIDEO_ONE
    assert_json_error(matched.match(ID_TWO, VIDEO_ONE, expect=409), 409, "ambiguous_match")
    assert matched.row(ID_TWO)["matched_video_id"] != VIDEO_ONE
    assert matched.write_calls() == []


def test_an_unknown_export_id_is_the_review_services_answer(matched):
    assert_json_error(matched.match("tvh-999-000000", VIDEO_ONE, expect=404), 404, "row_not_found")
    assert_json_error(matched.edit("tvh-999-000000", title="x", expect=404), 404, "row_not_found")


def test_an_export_id_spelled_with_underscores_still_addresses_its_row(matched):
    """The legacy tree spelled IDs with underscores; both spellings are the same row."""
    body = matched.match(ID_ONE.replace("-", "_").upper(), VIDEO_ONE)
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["matched_video_id"] == VIDEO_ONE


def test_a_stale_revision_refuses_a_pairing_without_changing_anything(matched):
    before = matched.revision()
    response = matched.match(ID_THREE, VIDEO_THREE, revision=before - 1, expect=409)
    body = assert_json_error(response, 409, "revision_conflict")
    assert body["details"] == {"current_revision": before}
    assert matched.row(ID_THREE)["matched_video_id"] == ""
    assert matched.write_calls() == []


# ------------------------------------------------------------------------------ editing


def test_an_edit_stages_a_value_without_writing_anything(matched):
    body = matched.edit(ID_ONE, title="Ag vs Buk - Basement Brawl 7")
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["dirty"] is True
    assert row["pending"] == {"title": "Ag vs Buk - Basement Brawl 7"}
    assert row["effective"]["title"] == "Ag vs Buk - Basement Brawl 7"
    assert row["saved"]["title"] == f"Title 1 - {ROW_FOLDERS[ID_ONE]}"
    assert matched.metadata(ID_ONE)["title"] == f"Title 1 - {ROW_FOLDERS[ID_ONE]}"
    assert matched.write_calls() == []
    assert matched.reader.calls == []


def test_an_edit_can_stage_every_field_at_once(matched):
    matched.edit(
        ID_ONE,
        title="All Fields",
        description="A new description",
        tags=["a", "b"],
        visibility="unlisted",
    )
    row = matched.row(ID_ONE)
    assert sorted(row["pending"]) == ["description", "privacy_status", "tags", "title"]
    assert row["effective"]["title"] == "All Fields"
    assert row["effective"]["description"] == "A new description"
    assert row["effective"]["tags"] == ["a", "b"]
    assert row["effective"]["visibility"] == "unlisted"
    assert matched.metadata(ID_ONE)["privacy_status"] == "private"


def test_tags_may_arrive_as_the_text_an_editor_widget_shows(matched):
    matched.edit(ID_ONE, tags="tekken, bracket, 7")
    assert matched.row(ID_ONE)["effective"]["tags"] == ["tekken", "bracket", "7"]


def test_a_visibility_the_row_already_shows_is_not_an_edit(matched):
    """A matched row with export metadata displays public; asking for public changes nothing."""
    assert matched.row(ID_ONE)["effective"]["visibility"] == "public"
    body = matched.edit(ID_ONE, visibility="public")
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["dirty"] is False
    assert row["pending"] == {}
    assert body["revision"] == matched.revision()


def test_the_default_visibility_beats_the_row_default_but_not_an_explicit_choice(matched):
    matched.edit(DEFAULTS_ADDRESS, defaults={"visibility": "private"})
    assert matched.row(ID_ONE)["effective"]["visibility"] == "private"
    matched.edit(ID_ONE, visibility="unlisted")
    assert matched.row(ID_ONE)["effective"]["visibility"] == "unlisted"
    assert matched.row(ID_TWO)["effective"]["visibility"] == "private"
    assert matched.state()["defaults"]["visibility"] == "private"


def test_the_playlist_default_names_the_channel_playlist_it_selected(matched):
    matched.refresh_videos()
    body = matched.edit(DEFAULTS_ADDRESS, defaults={"playlist_id": "plBasement7"})
    assert body["revision"] == matched.revision()
    defaults = matched.state()["defaults"]
    assert defaults["playlist_id"] == "plBasement7"
    assert defaults["playlist_name"] == "Basement Brawl 7"
    assert matched.row(ID_ONE)["effective"]["playlist_id"] == "plBasement7"
    assert matched.row(ID_ONE)["effective"]["playlist_name"] == "Basement Brawl 7"
    assert matched.write_calls() == []


def test_a_playlist_choice_is_unresolved_until_the_channel_is_read(matched):
    """Playlists come from the channel, so a choice made before a read has no title to show.

    The id is still honoured -- the operator asked for it and the payload will carry it -- but the
    answer refuses to invent a name for something it has never seen.
    """
    matched.edit(DEFAULTS_ADDRESS, defaults={"playlist_id": "plBasement7"})
    defaults = matched.state()["defaults"]
    assert defaults["playlist_id"] == "plBasement7"
    assert defaults["playlist_name"] is None
    matched.refresh_videos()
    assert matched.state()["defaults"]["playlist_name"] == "Basement Brawl 7"


def test_a_row_playlist_overrides_the_default(matched):
    matched.refresh_videos()
    matched.edit(DEFAULTS_ADDRESS, defaults={"playlist_id": "plBasement7"})
    matched.edit(ID_ONE, playlist_id="plScrims")
    assert matched.row(ID_ONE)["effective"]["playlist_id"] == "plScrims"
    assert matched.row(ID_ONE)["effective"]["playlist_name"] == "Scrims"
    assert matched.row(ID_TWO)["effective"]["playlist_id"] == "plBasement7"


def test_an_empty_playlist_choice_clears_a_row_override(matched):
    matched.edit(ID_ONE, playlist_id="plScrims")
    assert matched.row(ID_ONE)["effective"]["playlist_id"] == "plScrims"
    matched.edit(ID_ONE, playlist_id="")
    assert matched.row(ID_ONE)["effective"]["playlist_id"] is None


def test_the_export_thumbnail_may_be_staged_or_cleared_as_a_choice(matched):
    """``export`` restates what the row already carries, so clearing and restoring is the pair.

    The row arrives showing its own exported image, so asking for it again is not an edit and
    spends no revision; clearing it is, and asking for it a second time cancels the clear.
    """
    assert matched.row(ID_ONE)["effective"]["thumbnail_name"] == THUMB_NAME
    restored = matched.edit(ID_ONE, thumbnail_choice="export")
    assert restored["revision"] == matched.revision()

    cleared = matched.edit(ID_ONE, thumbnail_choice="clear")
    row = next(entry for entry in cleared["rows"] if entry["upload_id"] == ID_ONE)
    assert row["pending"]["thumbnail_name"] is None
    assert "thumbnail_path" not in row["pending"]
    assert row["effective"]["has_thumbnail"] is False
    assert row["effective"]["thumbnail_name"] is None

    back = matched.edit(ID_ONE, thumbnail_choice="export")
    row = next(entry for entry in back["rows"] if entry["upload_id"] == ID_ONE)
    assert row["effective"]["has_thumbnail"] is True
    assert row["effective"]["thumbnail_name"] == THUMB_NAME
    assert matched.write_calls() == []
    assert_no_host_path("thumbnail choice", json.dumps(back), matched)


def test_a_thumbnail_may_be_chosen_from_a_grant(matched):
    body = matched.edit(ID_ONE, thumbnail_grant_id=matched.grant(GRANT_NAME))
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["pending"]["thumbnail_name"] == GRANT_NAME
    assert row["effective"]["thumbnail_name"] == GRANT_NAME
    assert str(matched.grant_target) not in json.dumps(body)
    assert matched.write_calls() == []


def test_a_thumbnail_that_is_not_a_file_is_refused(matched):
    response = matched.edit(ID_ONE, thumbnail_grant_id=matched.grant(EXPORTS_NAME), expect=422)
    assert_json_error(response, 422, "upload_thumbnail_not_file")


def test_an_unknown_thumbnail_grant_is_refused(matched):
    assert_json_error(matched.edit(ID_ONE, thumbnail_grant_id="nope", expect=404), 404, "grant_not_found")


def test_the_two_thumbnail_shapes_cannot_both_be_sent(matched):
    response = matched.edit(
        ID_ONE,
        thumbnail_choice="clear",
        thumbnail_grant_id=matched.grant(GRANT_NAME),
        expect=422,
    )
    assert_json_error(response, 422, "upload_thumbnail_conflict")


def test_an_edit_can_carry_the_defaults_and_the_row_in_one_revision(matched):
    before = matched.revision()
    body = matched.edit(
        ID_ONE,
        title="Row And Defaults",
        defaults={"visibility": "unlisted", "playlist_id": "plBasement7"},
    )
    assert body["revision"] == before + 1
    rows = {row["upload_id"]: row for row in body["rows"]}
    assert rows[ID_ONE]["effective"]["title"] == "Row And Defaults"
    assert rows[ID_TWO]["effective"]["visibility"] == "unlisted"
    assert rows[ID_TWO]["effective"]["playlist_id"] == "plBasement7"


def test_an_empty_edit_is_refused_rather_than_bumping_the_revision(matched):
    before = matched.revision()
    assert_json_error(matched.edit(ID_ONE, expect=422), 422, "upload_edit_empty")
    assert matched.revision() == before


def test_an_edit_that_matches_the_row_leaves_the_revision_alone(matched):
    before = matched.revision()
    body = matched.edit(ID_ONE, title=matched.row(ID_ONE)["saved"]["title"])
    assert body["revision"] == before
    assert body["rows"][0]["dirty"] is False


def test_the_defaults_address_takes_no_row_field(matched):
    response = matched.edit(
        DEFAULTS_ADDRESS, title="no", defaults={"visibility": "private"}, expect=422
    )
    assert_json_error(response, 422, "upload_defaults_address")
    assert matched.state()["defaults"]["visibility"] is None


def test_the_defaults_address_needs_a_default(matched):
    assert_json_error(matched.edit(DEFAULTS_ADDRESS, expect=422), 422, "upload_edit_empty")


def test_the_defaults_address_needs_a_loaded_session(tmp_path):
    access = open_session(tmp_path)
    response = access.edit(DEFAULTS_ADDRESS, defaults={"visibility": "private"}, expect=409)
    assert_json_error(response, 409, "upload_not_loaded")


def test_an_invalid_visibility_is_refused_by_the_schema_before_anything_else(matched):
    before = matched.revision()
    assert_json_error(matched.edit(ID_ONE, visibility="published", expect=422), 422, "invalid_request")
    assert matched.revision() == before
    assert matched.row(ID_ONE)["dirty"] is False


def test_a_stale_edit_is_refused_with_the_current_revision(matched):
    response = matched.edit(ID_ONE, revision=matched.revision() - 1, expect=409)
    body = assert_json_error(response, 409, "revision_conflict")
    assert body["details"] == {"current_revision": matched.revision()}


# --------------------------------------------------------------------------- local saves


def test_a_save_writes_the_rows_own_files_and_no_provider_call(matched):
    matched.edit(ID_ONE, title="Saved Title", description="Saved description")
    body = matched.save()
    assert body["results"] == [{"upload_id": ID_ONE, "saved": True, "code": "saved", "message": ""}]
    on_disk = matched.metadata(ID_ONE)
    assert on_disk["title"] == "Saved Title"
    assert on_disk["description"] == "Saved description"
    assert on_disk["privacy_status"] == "public"
    assert matched.sidecar(ID_ONE, "title.txt") == "Saved Title\n"
    assert matched.sidecar(ID_ONE, "description.txt") == "Saved description\n"
    assert matched.write_calls() == []
    assert matched.reader.calls == []
    row = matched.row(ID_ONE)
    assert row["dirty"] is False
    assert row["pending"] == {}
    assert row["saved_locally"] is True


def test_a_save_keeps_the_export_fields_the_review_does_not_own(matched):
    before = matched.metadata(ID_ONE)
    matched.edit(ID_ONE, title="Only The Title")
    matched.save()
    after = matched.metadata(ID_ONE)
    assert after["match_index"] == before["match_index"]
    assert after["event_name"] == before["event_name"]
    assert after["upload_id"] == before["upload_id"]
    assert after["tags"] == before["tags"]


def test_a_save_can_be_narrowed_to_named_rows(matched):
    matched.edit(ID_ONE, title="One")
    matched.edit(ID_TWO, title="Two")
    body = matched.save(upload_ids=[ID_ONE])
    assert [entry["upload_id"] for entry in body["results"]] == [ID_ONE]
    assert matched.metadata(ID_ONE)["title"] == "One"
    assert matched.metadata(ID_TWO)["title"] == f"Title 2 - {ROW_FOLDERS[ID_TWO]}"
    assert matched.row(ID_TWO)["dirty"] is True


def test_a_save_of_a_clean_queue_writes_nothing_and_bumps_no_revision(matched):
    before = matched.revision()
    body = matched.save()
    assert body["results"] == []
    assert body["revision"] == before


def test_a_save_naming_an_unknown_row_reports_it_without_failing_the_call(matched):
    matched.edit(ID_ONE, title="Still Saved")
    body = matched.save(upload_ids=["tvh-999-000000", ID_ONE])
    assert [entry["code"] for entry in body["results"]] == ["row_not_found", "saved"]
    assert body["results"][0]["saved"] is False
    assert matched.metadata(ID_ONE)["title"] == "Still Saved"
    assert matched.write_calls() == []


def test_a_row_whose_folder_vanished_is_reported_and_the_rest_are_saved(matched):
    matched.edit(ID_ONE, title="One")
    matched.edit(ID_TWO, title="Two")
    (matched.export_dir / ROW_FOLDERS[ID_TWO]).rename(matched.export_dir / "gone")
    body = matched.save()
    codes = {entry["upload_id"]: entry["code"] for entry in body["results"]}
    assert codes[ID_ONE] == "saved"
    assert codes[ID_TWO] == "save_failed"
    assert matched.metadata(ID_ONE)["title"] == "One"
    failed = next(entry for entry in body["results"] if entry["upload_id"] == ID_TWO)
    assert failed["saved"] is False
    assert_no_host_path("save failure", json.dumps(body), matched)
    assert matched.write_calls() == []


def test_a_save_without_a_loaded_session_is_refused(tmp_path):
    access = open_session(tmp_path)
    assert_json_error(access.post(SAVE_PATH, json={"expected_revision": 0}), 409, "upload_not_loaded")


def test_a_save_built_on_a_stale_revision_is_refused(matched):
    matched.edit(ID_ONE, title="Refused")
    response = matched.post(SAVE_PATH, json={"expected_revision": 1})
    body = assert_json_error(response, 409, "revision_conflict")
    assert matched.metadata(ID_ONE)["title"] == f"Title 1 - {ROW_FOLDERS[ID_ONE]}"
    assert body["details"]["current_revision"] == matched.revision()


# ------------------------------------------------------------------------------- reverting


def test_a_revert_stops_showing_the_edit_and_touches_no_file(matched):
    original = matched.metadata(ID_ONE)
    matched.edit(ID_ONE, title="Typed And Discarded")
    body = matched.revert(upload_ids=[ID_ONE])
    assert body["reverted"] == [ID_ONE]
    row = next(entry for entry in body["rows"] if entry["upload_id"] == ID_ONE)
    assert row["dirty"] is False
    assert row["pending"] == {}
    assert row["reverted"] is True
    assert matched.metadata(ID_ONE) == original
    assert matched.write_calls() == []
    assert matched.reader.calls == []


def test_a_revert_of_a_matched_row_falls_back_on_the_live_video(matched):
    matched.edit(ID_ONE, title="Gone")
    matched.revert(upload_ids=[ID_ONE])
    row = matched.row(ID_ONE)
    live = next(video["title"] for video in CHANNEL_VIDEOS if video["video_id"] == VIDEO_ONE)
    assert row["live"]["title"] == live
    assert row["effective"]["title"] == live


def test_reverting_everything_empties_the_queue_summary(matched):
    matched.edit(ID_ONE, title="One")
    matched.edit(ID_TWO, title="Two")
    assert matched.state()["counts"]["dirty"] == 2
    body = matched.revert()
    assert sorted(body["reverted"]) == sorted([ID_ONE, ID_TWO])
    assert matched.state()["counts"]["dirty"] == 0
    assert set(body) == REVERT_FIELDS
    assert matched.write_calls() == []


def test_reverting_a_clean_queue_bumps_no_revision(matched):
    before = matched.revision()
    body = matched.revert()
    assert body["reverted"] == []
    assert body["revision"] == before


def test_reverting_an_unknown_row_is_refused(matched):
    before = matched.revision()
    assert_json_error(matched.revert(upload_ids=["tvh-999-000000"], expect=404), 404, "row_not_found")
    assert matched.revision() == before


def test_a_reverted_row_can_be_edited_and_saved_again(matched):
    matched.edit(ID_ONE, title="First")
    matched.revert(upload_ids=[ID_ONE])
    matched.edit(ID_ONE, title="Second")
    assert matched.row(ID_ONE)["effective"]["title"] == "Second"
    matched.save()
    assert matched.metadata(ID_ONE)["title"] == "Second"


# ----------------------------------------------------------------------------- previewing


def test_a_preview_is_the_payload_that_would_go_out(matched):
    matched.edit(ID_ONE, title="Previewed Title")
    body = matched.preview()
    assert set(body) == PREVIEW_FIELDS
    assert body["revision"] == matched.revision()
    assert body["row_count"] == 2
    assert re.fullmatch(r"[0-9a-f]{64}", body["payload_sha256"])
    assert body["preview_id"]
    assert body["expires_at"] > time.time()
    assert body["warnings"] == []
    first = body["rows"][0]
    assert set(first) == PREVIEW_ROW_FIELDS
    assert first == {
        "upload_id": ID_ONE,
        "video_id": VIDEO_ONE,
        "clip_name": f"{ID_ONE}__{ROW_FOLDERS[ID_ONE]}.mp4",
        "title": "Previewed Title",
        "description": "Description 1\nBasement Brawl 7",
        "tags": ["tekken", ID_ONE],
        "visibility": "public",
        "thumbnail_name": THUMB_NAME,
        "has_thumbnail": True,
        "playlist_id": None,
        "playlist_name": None,
    }
    assert matched.write_calls() == []
    assert matched.reader.calls == []


def test_a_preview_carries_the_playlist_and_thumbnail_choices(matched):
    matched.refresh_videos()
    matched.edit(ID_ONE, playlist_id="plBasement7")
    matched.edit(ID_TWO, thumbnail_choice="clear")
    body = matched.preview()
    rows = {row["upload_id"]: row for row in body["rows"]}
    assert rows[ID_ONE]["playlist_id"] == "plBasement7"
    assert rows[ID_ONE]["playlist_name"] == "Basement Brawl 7"
    assert rows[ID_TWO]["has_thumbnail"] is False
    assert rows[ID_TWO]["thumbnail_name"] is None
    assert matched.write_calls() == []


def test_a_preview_may_be_narrowed_to_named_rows(matched):
    body = matched.preview(upload_ids=[ID_TWO])
    assert body["row_count"] == 1
    assert body["rows"][0]["upload_id"] == ID_TWO


def test_a_preview_of_a_row_that_cannot_go_out_is_refused(matched):
    response = matched.preview(upload_ids=[ID_THREE], expect=422)
    body = assert_json_error(response, 422, "upload_row_not_submittable")
    assert body["details"]["upload_id"] == ID_THREE
    assert body["details"]["blockers"] == ["no_matched_video"]


def test_a_preview_naming_an_unknown_row_is_refused(matched):
    assert_json_error(matched.preview(upload_ids=["tvh-999-000000"], expect=404), 404, "row_not_found")


def test_a_preview_with_nothing_to_send_is_refused(matched):
    matched.use_reader(FakeRead(videos=[]))
    matched.refresh_videos()
    assert_json_error(matched.preview(expect=422), 422, "upload_preview_empty")


def test_a_preview_of_a_vanished_thumbnail_warns_instead_of_lying(matched):
    (matched.export_dir / ROW_FOLDERS[ID_ONE] / THUMB_NAME).unlink()
    body = matched.preview()
    assert len(body["warnings"]) == 1
    assert ID_ONE in body["warnings"][0]
    assert THUMB_NAME in body["warnings"][0]
    assert "will not be sent" in body["warnings"][0]
    assert_no_host_path("preview warning", json.dumps(body), matched)
    rows = {row["upload_id"]: row for row in body["rows"]}
    assert rows[ID_ONE]["has_thumbnail"] is False
    assert matched.write_calls() == []


def test_a_preview_becomes_unspendable_when_it_expires(matched):
    body = matched.preview()
    store = matched.uploads.previews
    store.clock = lambda: time.time() + PREVIEW_TTL_SECONDS + 1
    response = matched.post(
        SUBMIT_PATH,
        json={"preview_id": body["preview_id"], "expected_revision": body["revision"]},
    )
    assert_json_error(response, 422, "preview_expired")
    assert matched.submission_ids() == []


def test_a_preview_of_a_moved_revision_is_refused_at_submit(matched):
    body = matched.preview()
    matched.edit(ID_ONE, title="Moved The Revision")
    response = matched.post(
        SUBMIT_PATH,
        json={"preview_id": body["preview_id"], "expected_revision": body["revision"]},
    )
    assert_json_error(response, 409, "revision_conflict")
    assert matched.submission_ids() == []


def test_a_stale_expected_revision_refuses_a_preview(matched):
    assert_json_error(matched.preview(revision=matched.revision() - 1, expect=409), 409, "revision_conflict")


def test_a_refused_preview_mints_nothing(matched):
    before = len(matched.uploads.previews)
    matched.post(PREVIEW_PATH, json={"expected_revision": 99}, expect=409)
    assert len(matched.uploads.previews) == before


def test_two_previews_of_one_state_agree_on_their_digest(matched):
    first = matched.preview()
    second = matched.preview()
    assert first["payload_sha256"] == second["payload_sha256"]
    assert first["preview_id"] != second["preview_id"]


def test_the_preview_store_is_bounded(tmp_path):
    access = open_session(tmp_path, matched=True)
    store = access.uploads.previews
    for _ in range(upload_routes.MAX_PREVIEWS + 12):
        store.mint(revision=1, payload_sha256="x", rows=[{"upload_id": ID_ONE}], manifest_name=None)
    assert len(store) == upload_routes.MAX_PREVIEWS


# ----------------------------------------------------------------------------- submitting


def test_submitting_a_confirmed_payload_queues_one_job(matched):
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    assert set(job) == set(JobView.model_fields)
    assert job["kind"] == JOB_KIND
    assert job["state"] == "queued"
    assert job["snapshot_revision"] == preview["revision"]
    assert len(job["snapshot_digest"]) == 64
    assert matched.write_calls() == []
    assert matched.submission_ids() == [job["job_id"]]


def test_the_queued_snapshot_is_never_answered(matched):
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    body = matched.get(f"{JOBS_PATH}/{job['job_id']}").text
    assert ID_ONE not in body
    assert VIDEO_ONE not in body
    assert preview["payload_sha256"] not in body
    assert_no_host_path("job view", body, matched)


def test_submitting_an_unknown_preview_id_is_a_404(matched):
    response = matched.post(
        SUBMIT_PATH, json={"preview_id": "never-minted", "expected_revision": matched.revision()}
    )
    assert_json_error(response, 404, "preview_not_found")


def test_a_preview_cannot_be_spent_twice(matched):
    preview = matched.preview()
    matched.submit(preview["preview_id"], revision=preview["revision"])
    response = matched.post(
        SUBMIT_PATH,
        json={"preview_id": preview["preview_id"], "expected_revision": preview["revision"]},
    )
    assert_json_error(response, 422, "preview_consumed")
    assert len(matched.submission_ids()) == 1


def test_a_replayed_submit_does_not_requeue_the_work(matched):
    preview = matched.preview()
    matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    matched.post(
        SUBMIT_PATH,
        json={"preview_id": preview["preview_id"], "expected_revision": preview["revision"]},
        expect=422,
    )
    matched.run_next()
    assert len(matched.submission_ids()) == 1
    assert len(matched.writer.steps("metadata")) == 2


def test_a_submit_after_the_payload_changed_is_refused_at_the_same_revision(matched):
    """The revision can be untouched and the payload still be different.

    A row whose export thumbnail stops being readable would send metadata only -- without any
    mutation touching the revision. That is exactly the drift a confirmation exists to catch.
    """
    preview = matched.preview()
    (matched.export_dir / ROW_FOLDERS[ID_ONE] / THUMB_NAME).unlink()
    assert matched.revision() == preview["revision"]
    response = matched.post(
        SUBMIT_PATH,
        json={"preview_id": preview["preview_id"], "expected_revision": preview["revision"]},
    )
    assert_json_error(response, 409, "preview_stale")
    assert matched.submission_ids() == []


def test_a_confirmation_digest_moves_when_only_the_thumbnail_moves(matched):
    first = matched.preview()
    matched.edit(ID_ONE, thumbnail_choice="clear")
    second = matched.preview()
    assert matched.revision() != first["revision"]
    assert second["payload_sha256"] != first["payload_sha256"]
    rows = {row["upload_id"]: row for row in second["rows"]}
    assert rows[ID_ONE]["has_thumbnail"] is False
    assert rows[ID_TWO]["has_thumbnail"] is True


def test_submitting_without_youtube_credentials_queues_nothing(matched):
    preview = matched.preview()
    matched.disconnect_youtube()
    response = matched.post(
        SUBMIT_PATH,
        json={"preview_id": preview["preview_id"], "expected_revision": preview["revision"]},
    )
    assert_json_error(response, 409, "youtube_not_connected")
    assert matched.submission_ids() == []
    assert matched.write_calls() == []


def test_a_submit_while_the_lane_is_busy_hands_the_preview_back(matched):
    first = matched.preview()
    queued = matched.submit(first["preview_id"], revision=first["revision"])
    second = matched.preview()
    response = matched.post(
        SUBMIT_PATH,
        json={"preview_id": second["preview_id"], "expected_revision": second["revision"]},
    )
    body = assert_json_error(response, 409, "job_conflict")
    assert body["details"]["active_job_id"] == queued["job_id"]
    assert matched.submission_ids() == [queued["job_id"]]
    matched.run_next()
    assert matched.submit(second["preview_id"], revision=second["revision"])["state"] == "queued"


def test_a_submit_body_carrying_rows_cannot_sneak_one_in(matched):
    """Rows on a submit body are ignored rather than read: the confirmation is the payload."""
    preview = matched.preview()
    response = matched.post(
        SUBMIT_PATH,
        json={
            "preview_id": preview["preview_id"],
            "expected_revision": preview["revision"],
            "rows": [{"upload_id": ID_THREE, "video_id": VIDEO_THREE, "title": "Sneaked In"}],
        },
    )
    assert response.status_code == 202, response.text
    matched.run_next()
    titles = [call["title"] for call in matched.writer.steps("metadata")]
    assert "Sneaked In" not in titles
    assert len(titles) == 2


def test_an_oversized_confirmation_is_refused_before_the_lane_is_asked(matched):
    fat = [
        {
            "upload_id": ID_ONE,
            "video_id": VIDEO_ONE,
            "title": "x" * MAX_SNAPSHOT_BYTES,
            "description": "",
            "tags": [],
            "privacy_status": "private",
            "thumbnail_path": "",
            "playlist_id": "",
        }
    ]
    before = len(matched.job_ids())
    with pytest.raises(UploadApiError) as refused:
        matched.uploads.submissions.submit(fat, revision=1, payload_sha256="x", manifest_name=None)
    assert refused.value.status_code == 413
    assert refused.value.code == "upload_snapshot_too_large"
    assert refused.value.details["limit_bytes"] == MAX_SNAPSHOT_BYTES
    assert len(matched.job_ids()) == before


# ------------------------------------------------------------------------- running a job


def test_a_submission_applies_metadata_thumbnail_and_playlist_per_row(matched):
    matched.edit(ID_ONE, title="Applied One")
    matched.edit(ID_ONE, playlist_id="plBasement7")
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    result = matched.result(job["job_id"])
    assert set(result) == SUBMISSION_FIELDS
    assert result["state"] == "succeeded"
    assert result["status"] == "complete"
    assert result["based_on"] == {
        "revision": preview["revision"],
        "payload_sha256": preview["payload_sha256"],
        "manifest_name": "manifest.json",
    }
    assert result["counts"] == {
        "rows": 2,
        "succeeded": 2,
        "failed": 0,
        "uncertain": 0,
        "not_started": 0,
        "retryable": 0,
    }
    rows = {row["upload_id"]: row for row in result["rows"]}
    assert [step["kind"] for step in rows[ID_ONE]["steps"]] == ["metadata", "thumbnail", "playlist"]
    assert [step["status"] for step in rows[ID_ONE]["steps"]] == ["succeeded"] * 3
    assert [step["status"] for step in rows[ID_TWO]["steps"]] == [
        "succeeded",
        "succeeded",
        "skipped",
    ]
    applied = next(call for call in matched.writer.steps("metadata") if call["video_id"] == VIDEO_ONE)
    assert applied["title"] == "Applied One"
    assert applied["privacy_status"] == "public"
    assert applied["tags"] == ["tekken", ID_ONE]
    assert matched.result(job["job_id"]) == result


def test_a_submission_never_uploads_a_video():
    """The workflow updates metadata for clips uploaded through YouTube Studio. Nothing in the
    write seam could upload, so no route can be tricked into inventing that feature."""
    surface = sorted(name for name in dir(YouTubeWriteClient) if not name.startswith("_"))
    assert surface == ["add_to_playlist", "list", "set_thumbnail", "update_metadata"] or set(surface) <= {
        "add_to_playlist",
        "set_thumbnail",
        "update_metadata",
    }
    assert not any("upload" in name for name in surface)


def test_a_playlist_entry_the_channel_already_had_is_deduplicated_not_failed(matched):
    matched.edit(ID_ONE, playlist_id="plBasement7")
    matched.edit(ID_TWO, playlist_id="plBasement7")
    matched.use_writer(FakeWrite(answers={VIDEO_TWO: "already_present"}))
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    rows = {row["upload_id"]: row for row in matched.result(job["job_id"])["rows"]}
    assert rows[ID_TWO]["status"] == "succeeded"
    assert rows[ID_TWO]["retryable"] is False
    playlist = next(step for step in rows[ID_TWO]["steps"] if step["kind"] == "playlist")
    assert playlist["status"] == "deduplicated"
    assert playlist["code"] == "already_present"
    assert len(matched.writer.steps("playlist")) == 2


def test_one_video_entering_one_playlist_is_added_once_per_run(matched):
    """The in-run dedup is exercised directly: two payload rows naming one pairing is one call.

    A review session cannot produce that payload over HTTP -- packet 19 refuses to let two rows
    hold one video -- but the run must not be the thing that trusts it either.
    """
    writer = matched.use_writer(FakeWrite())
    service = matched.uploads.submissions
    client = service.write_client_factory(matched.app.state.credentials)
    row = {
        "upload_id": ID_ONE,
        "video_id": VIDEO_ONE,
        "title": "T",
        "description": "D",
        "tags": [],
        "privacy_status": "private",
        "thumbnail_path": "",
        "playlist_id": "plBasement7",
    }
    added: set = set()
    first = service._submit_row(client, row, added)
    second = service._submit_row(client, row, added)
    assert first["status"] == "succeeded" and second["status"] == "succeeded"
    assert len(writer.steps("playlist")) == 1
    deduped = next(step for step in second["steps"] if step["kind"] == "playlist")
    assert deduped["status"] == "deduplicated"
    assert deduped["code"] == "deduplicated"


def test_a_refused_row_does_not_abort_its_neighbours(matched):
    matched.use_writer(
        FakeWrite(
            failures={
                (VIDEO_ONE, "metadata"): UploadWriteError(
                    "youtube_request_refused", retryable=False
                )
            }
        )
    )
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    result = matched.result(job["job_id"])
    assert result["state"] == "succeeded"
    assert result["error"] is None
    assert result["status"] == "partial"
    assert result["counts"] == {
        "rows": 2,
        "succeeded": 1,
        "failed": 1,
        "uncertain": 0,
        "not_started": 0,
        "retryable": 0,
    }
    rows = {row["upload_id"]: row for row in result["rows"]}
    assert rows[ID_ONE]["status"] == "failed"
    assert rows[ID_ONE]["retryable"] is False
    assert rows[ID_ONE]["code"] == "youtube_request_refused"
    assert [step["status"] for step in rows[ID_ONE]["steps"]] == ["failed", "skipped", "skipped"]
    assert rows[ID_TWO]["status"] == "succeeded"
    assert len(matched.writer.steps("metadata")) == 2


def test_a_thumbnail_that_was_refused_leaves_the_metadata_applied(matched):
    matched.use_writer(
        FakeWrite(
            failures={
                (VIDEO_ONE, "thumbnail"): UploadWriteError(
                    "youtube_request_refused", retryable=False
                )
            }
        )
    )
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    rows = {row["upload_id"]: row for row in matched.result(job["job_id"])["rows"]}
    assert rows[ID_ONE]["status"] == "failed"
    assert [step["status"] for step in rows[ID_ONE]["steps"]] == ["succeeded", "failed", "skipped"]
    assert len(matched.writer.steps("metadata")) == 2
    assert matched.result(job["job_id"])["status"] == "partial"


def test_an_unconfirmed_write_is_uncertain_and_retryable(matched):
    matched.use_writer(FakeWrite(failures={(VIDEO_TWO, "metadata"): TimeoutError("connection reset")}))
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    result = matched.result(job["job_id"])
    assert result["status"] == "partial"
    rows = {row["upload_id"]: row for row in result["rows"]}
    assert rows[ID_TWO]["status"] == "uncertain"
    assert rows[ID_TWO]["retryable"] is True
    assert rows[ID_TWO]["code"] == "youtube_write_unconfirmed"
    assert [step["status"] for step in rows[ID_TWO]["steps"]] == ["uncertain", "skipped", "skipped"]
    assert "connection reset" not in json.dumps(result)
    assert result["counts"]["uncertain"] == 1


def test_a_playlist_that_could_have_landed_is_uncertain_too(matched):
    matched.edit(ID_ONE, playlist_id="plBasement7")
    matched.use_writer(FakeWrite(failures={(VIDEO_ONE, "playlist"): OSError("session expired")}))
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    rows = {row["upload_id"]: row for row in matched.result(job["job_id"])["rows"]}
    assert rows[ID_ONE]["status"] == "uncertain"
    assert [step["status"] for step in rows[ID_ONE]["steps"]] == [
        "succeeded",
        "succeeded",
        "uncertain",
    ]
    assert rows[ID_ONE]["retryable"] is True


def test_a_refused_thumbnail_file_is_reported_without_leaking_a_path(matched):
    """An unreadable image is a filesystem failure whose own text names the file."""
    matched.use_writer(FakeWrite(failures={(VIDEO_ONE, "thumbnail"): OSError(f"no such file {WINDOWS_MARKER}")}))
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    body = json.dumps(matched.result(job["job_id"]))
    assert WINDOWS_MARKER not in body
    row = next(row for row in matched.result(job["job_id"])["rows"] if row["upload_id"] == ID_ONE)
    assert row["detail"]
    assert WINDOWS_MARKER not in row["detail"]


def test_an_account_refusal_stops_the_run_and_fails_the_job(matched):
    matched.use_writer(
        FakeWrite(failures={("*", "metadata"): UploadWriteError("youtube_not_connected", retryable=False)})
    )
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    result = matched.result(job["job_id"])
    assert result["state"] == "failed"
    assert result["status"] == "failed"
    assert result["error"]["code"] == "youtube_not_connected"
    rows = {row["upload_id"]: row for row in result["rows"]}
    assert rows[ID_ONE]["status"] == "failed"
    assert rows[ID_TWO]["status"] == "not_started"
    assert result["counts"]["not_started"] == 1
    assert len(matched.writer.steps("metadata")) == 1
    for line in matched.log_lines(job["job_id"]):
        assert_no_host_path("submission log", line, matched)


def test_a_cancelled_queue_reports_the_rows_it_never_reached(matched):
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    assert matched.post(f"{JOBS_PATH}/{job['job_id']}/cancel", json={}).status_code == 200
    matched.run_next()
    result = matched.result(job["job_id"])
    assert result["state"] == "cancelled"
    assert result["status"] == "cancelled"
    assert result["counts"]["rows"] == 2
    assert result["counts"]["not_started"] == 2
    assert all(row["retryable"] for row in result["rows"])
    assert result["based_on"]["payload_sha256"] == preview["payload_sha256"]
    assert matched.write_calls() == []


def test_a_cancellation_between_rows_leaves_the_applied_ones_applied(matched):
    """The lane is asked to stop while it is inside a row, not before it started."""
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    service = matched.jobs

    def cancel_after_the_first_row(call):
        if len(matched.writer.calls) == 1:
            running = next(row for row in service.list(10) if row.kind == JOB_KIND and row.state == "running")
            service.cancel(running.job_id)

    matched.use_writer(FakeWrite(on_call=cancel_after_the_first_row))
    matched.run_next()
    result = matched.result(job["job_id"])
    assert result["state"] == "cancelled"
    rows = {row["upload_id"]: row for row in result["rows"]}
    assert rows[ID_ONE]["status"] == "succeeded"
    assert rows[ID_TWO]["status"] == "not_started"
    assert len(matched.writer.steps("metadata")) == 1


def test_the_result_route_answers_a_queued_job_in_the_same_shape(matched):
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    result = matched.result(job["job_id"])
    assert set(result) == SUBMISSION_FIELDS
    assert result["status"] == "running"
    assert result["state"] == "queued"
    assert result["counts"]["rows"] == 2
    assert [row["status"] for row in result["rows"]] == ["not_started", "not_started"]
    assert result["error"] is None
    assert result["based_on"]["payload_sha256"] == preview["payload_sha256"]


def test_the_record_written_by_a_run_carries_no_location(matched):
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    path = matched.uploads.submissions.record_path(job["job_id"])
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert_no_host_path("result record", text, matched)
    rows = json.loads(text)["rows"]
    assert rows[0]["thumbnail_name"] == THUMB_NAME
    assert "thumbnail_path" not in rows[0]


def test_the_result_route_refuses_ids_that_are_not_its_own(matched):
    assert_json_error(matched.get(RESULT_PATH.format(job_id="not-a-job-id"), expect=404), 404, "job_not_found")
    assert_json_error(matched.get(RESULT_PATH.format(job_id="0" * 32), expect=404), 404, "job_not_found")
    assert_json_error(matched.get(RESULT_PATH.format(job_id="f" * 32), expect=404), 404, "job_not_found")


def test_a_result_of_another_kinds_job_is_this_familys_not_found(matched):
    """The lane has the job; this family has no business describing an export as a submission."""
    stored = matched.jobs.store.new_job("export", {"project": {}}, 1, created_at=time.time())
    assert_json_error(matched.get(RESULT_PATH.format(job_id=stored.job_id), expect=404), 404, "job_not_found")


def test_the_result_route_needs_the_session_like_everything_else(matched):
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    assert_json_error(
        matched.anonymous.get(RESULT_PATH.format(job_id=job["job_id"])), 401, "unauthenticated"
    )


def test_a_submission_never_writes_the_local_files_again(matched):
    matched.edit(ID_ONE, title="Submitted Only")
    matched.save()
    before = matched.metadata(ID_ONE)
    preview = matched.preview()
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    assert matched.metadata(ID_ONE) == before
    assert matched.result(job["job_id"])["status"] == "complete"


def test_a_local_only_run_proves_the_zero_write_rule_end_to_end(matched):
    """Everything but the submission, in order, and the write seam is still empty."""
    matched.match(ID_THREE, VIDEO_THREE)
    matched.edit(ID_ONE, title="One")
    matched.edit(ID_TWO, description="Two")
    matched.save()
    matched.edit(ID_THREE, title="Three")
    matched.revert(upload_ids=[ID_THREE])
    matched.preview()
    matched.refresh_videos()
    assert matched.write_calls() == []
    assert all(call[0] in ("videos", "playlists") for call in matched.reader.calls)


def test_a_second_submission_of_a_changed_payload_is_its_own_job(matched):
    first = matched.preview()
    job_one = matched.submit(first["preview_id"], revision=first["revision"])
    matched.run_next()
    matched.edit(ID_ONE, title="Second Round")
    matched.save()
    second = matched.preview()
    assert second["payload_sha256"] != first["payload_sha256"]
    job_two = matched.submit(second["preview_id"], revision=second["revision"])
    assert job_two["job_id"] != job_one["job_id"]
    matched.run_next()
    assert len(matched.submission_ids()) == 2
    titles = [call["title"] for call in matched.writer.steps("metadata")]
    assert titles.count("Second Round") == 1
    assert matched.state()["counts"]["dirty"] == 0


# ---------------------------------------------------------------------------- redaction


def test_no_body_log_or_record_names_a_host_path_a_token_or_a_secret(matched):
    """Every body this packet can produce, checked as raw bytes.

    The manifest records ``C:/exports/hostonly/...`` paths, the credential store holds a client
    id, a client secret and a refresh token, and the bootstrap credential is a configured secret:
    none of them may appear in an answer, in a job log line or in the record on disk.
    """
    for label, text in every_upload_body(matched):
        assert_no_host_path(label, text, matched)


def test_the_saved_sidecar_keeps_a_path_and_no_answer_repeats_it(matched):
    """The files on disk keep a path; the API keeps a name.

    A save rewrites the row's own ``youtube.json``, and the thumbnail field it carries is the
    resolved local path the review service found. That path is real, is on this machine, and is
    never this response's to repeat.
    """
    matched.edit(ID_ONE, title="Redaction Check")
    saved = matched.save()
    assert_no_host_path("save answer", json.dumps(saved), matched)
    on_disk = matched.metadata(ID_ONE)
    assert on_disk["thumbnail_path"] == str(matched.export_dir / ROW_FOLDERS[ID_ONE] / THUMB_NAME)
    assert on_disk["title"] == "Redaction Check"
    assert_no_host_path("state", json.dumps(matched.state()), matched)


def test_a_staged_thumbnail_edit_is_answered_as_a_name(matched):
    body = matched.edit(ID_ONE, thumbnail_grant_id=matched.grant(GRANT_NAME))
    text = json.dumps(body)
    assert GRANT_NAME in text
    assert str(matched.grant_target) not in text
    assert_no_host_path("staged thumbnail", text, matched)


def test_the_preview_and_its_result_answer_names_never_paths(matched):
    preview = matched.preview()
    assert_no_host_path("preview", json.dumps(preview), matched)
    job = matched.submit(preview["preview_id"], revision=preview["revision"])
    matched.run_next()
    assert_no_host_path("result", json.dumps(matched.result(job["job_id"])), matched)


def test_a_refusal_detail_carries_a_revision_and_never_a_path(matched):
    assert_no_host_path(
        "grant refusal", matched.post(LOAD_PATH, json={"grant_id": "x" * 22}).text, matched
    )
    current = matched.revision()
    matched.edit(ID_ONE, title="Moved The Revision")
    stale = matched.edit(ID_ONE, revision=current, expect=409)
    assert stale.json()["details"] == {"current_revision": matched.revision()}
    assert_no_host_path("revision refusal", stale.text, matched)


def test_the_grant_id_of_a_manifest_is_the_only_thing_a_reload_needs(matched):
    """A reload of the export the operator is looking at needs a grant id, not a path.

    The state answer repeats only the id it was given and the folder's base name.
    """
    body = matched.state()
    assert body["manifest"]["grant_id"] == matched.export_grant()
    assert body["manifest"]["export_name"] == EXPORTS_NAME
    assert_no_host_path("reload state", json.dumps(body), matched)


def test_an_unwired_application_still_registers_the_routes(tmp_path):
    """No injection at all: the seams default to the provider, and boot still works.

    A server started without fakes must not reach YouTube just by being asked for its own upload
    state, so the empty review answers with two booleans and a provider kind -- and no network.
    """
    data = tmp_path / "plain-data"
    data.mkdir()
    app = create_app(ServerSettings(data_dir=data, bootstrap_token=BOOTSTRAP_TOKEN))
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    assert client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN}).status_code == 303
    response = client.get(UPLOADS_PATH, headers={"Origin": ORIGIN})
    assert response.status_code == 200, response.text
    assert response.json()["rows"] == []
    assert isinstance(app.state.upload.read_client(), YouTubeReadClient)
    service = app.state.upload.submissions
    assert callable(service.write_client_factory)
    assert service.write_client_factory.__name__ == "ProviderYouTubeWriteClient"
