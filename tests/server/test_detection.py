"""Packet 22a — the detection job and the proposal review API.

The application under test is a real ``create_app`` driven through Starlette's
``TestClient`` on ``http://127.0.0.1:8734``, with one approved file root holding a fake
video. No model, no FFmpeg and no network are involved: the detector is a callable that
writes ``run.json``, ``review.json``, ``predictions.json`` and ``project.tvh.json`` the way
``boundary_workflow.finalize_run`` does, and records what it was handed. Jobs are run by
calling ``JobService.run_next`` on the test thread, which is the point of the lane being
synchronous - except for the cancellation check, which has to cancel while a child is alive
and so starts one thread deliberately rather than sleeping to fake it.

What this contract pins, in the order the packet's rules matter:

* **The active project does not move until Apply.** Submitting, running, reading the
  proposal twice and rejecting it all leave ``revision``, ``project_id``, ``state`` and
  ``matches`` identical. Only ``POST .../apply`` at the current revision of the current
  project changes anything, and it changes it by replacing the match list once and adding
  one to the revision.
* **Options arrive unchanged.** All ten of ``detect``'s budget and cache options, with
  defaults equal to ``detect``'s own, reach the detector as the client sent them; an
  invalid one is a 422 naming the field, and no job exists afterwards.
* **A proposal is a document, not a side effect.** ``running`` before the job finishes,
  then ``complete``, or ``incomplete`` as a succeeded-with-warning that has review items
  and nothing to apply; provenance, artifact availability and per-row flags come from the
  run's own records.
* **Cancellation stops a real process tree.** Through the default worker path with
  ``detect`` replaced by a sleeping stub, so what has to die is a child process.
* Access and redaction are the existing ones: the four checks in the frozen order, CSRF on
  all three POSTs, ``job_not_found`` for an id that is not a detection job, and not one
  host filesystem path, data directory or token in any body this packet can produce.
"""

import dataclasses
import json
import os
import re
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")

from fastapi import FastAPI
from starlette.testclient import TestClient

from tekken_vod_helper.runtime.jobs import JobCancelled
from tekken_vod_helper.server.app import ServerSettings, create_app
from tekken_vod_helper.services.detection import BoundaryWorker

HOST = "127.0.0.1:8734"
BASE_URL = f"http://{HOST}"
ORIGIN = BASE_URL

BOOTSTRAP_PATH = "/api/v1/session/bootstrap"
SESSION_PATH = "/api/v1/session"
ROOTS_PATH = "/api/v1/files/roots"
GRANTS_PATH = "/api/v1/files/grants"
JOBS_PATH = "/api/v1/jobs"
PROJECT_PATH = "/api/v1/project"
PROJECT_RECOVERY_PATH = PROJECT_PATH + "/recovery"
PROJECT_COMMANDS_PATH = PROJECT_PATH + "/commands"
CAPABILITIES_PATH = "/api/v1/capabilities"

DETECTION_PATH = "/api/v1/detection"

SESSION_COOKIE = "tvh_session"
CSRF_HEADER = "X-TVH-CSRF"
BOOTSTRAP_TOKEN = "packet-22a-bootstrap-2Fq7Lx4Vn9Rc1Ts6"

BAD_HOST = "example.com:8734"
BAD_ORIGIN = "http://evil.example"

VIDEO_NAME = "fake-video.mp4"

#: Anything of these shapes in a body means a location escaped the redaction. A JSON body
#: escapes a newline as ``\n``, so a backslash on its own proves nothing; a drive letter in
#: front of one does, and that is what ``WINDOWS_PATH_IN_JSON`` looks for.
HOST_PATH_MARKERS = ("/home/", "/private/", "/var/", "/tmp/", "/Users/", "/Volumes/")
WINDOWS_PATH_IN_JSON = re.compile(r"[A-Za-z]:\\\\")

#: The ten options this packet passes through, as ``detect`` names them.
OPTION_NAMES = {
    "interval",
    "fine_step",
    "max_frames",
    "batch_size",
    "max_requests",
    "cache_fine",
    "max_cache_frames",
    "temporal",
    "adjudication_requests",
    "duration",
}

PROPOSAL_FIELDS = {
    "job_id",
    "state",
    "status",
    "based_on",
    "matches",
    "review_items",
    "provenance",
    "artifacts",
    "decision",
    "error",
}

PROPOSED_MATCH_FIELDS = {
    "start",
    "end",
    "player1",
    "player2",
    "character1",
    "character2",
    "round_name",
    "notes",
    "has_recovery",
    "has_review",
    "review_flags",
}

#: A non-empty player pair per row, so ``import_matches_json`` has legal rows to accept.
PROPOSED = [
    {
        "start": 12.5,
        "end": 118.75,
        "player1": "Ag",
        "player2": "Buk",
        "character1": "Claudio",
        "character2": "Alisa",
        "round_name": "Grand Final",
        "notes": "",
    },
    {
        "start": 140.0,
        "end": 233.5,
        "player1": "Ag",
        "player2": "Buk",
        "character1": "Claudio",
        "character2": "Alisa",
        "round_name": "Set 2",
        "notes": "keep",
        "flags": ["low-confidence"],
        "recovery": {"reason": "the header stopped being readable", "frames": ["a.png"]},
    },
]

#: Planted inside the run records, where ``finalize_run`` really does write them.
EVIDENCE_MARKER = "SECRETBOUNDARYEVIDENCEDIR"
MODEL_NAME = "qwen3-vl:32b"
POLICY_HASH = "3f9a1c0d7b2e4a65"


def proposal_path(job_id: str) -> str:
    return f"{DETECTION_PATH}/{job_id}/proposal"


def apply_path(job_id: str) -> str:
    return f"{DETECTION_PATH}/{job_id}/apply"


def reject_path(job_id: str) -> str:
    return f"{DETECTION_PATH}/{job_id}/reject"


class FakeDetector:
    """A detector that behaves like ``detect`` and remembers every argument it was given.

    It writes the run's four artifacts the way ``finalize_run`` does - including the
    absolute paths inside them, which is the point: none of those may be repeated in a
    response, and ``run.json`` really does carry an ``output_dir`` and a path per file.
    """

    def __init__(
        self,
        *,
        status="complete",
        matches=None,
        review_items=None,
        events=(),
        logs=(),
        error=None,
        duration=1800.0,
        write_predictions=True,
        stop_at=None,
    ):
        self.status = status
        self.matches = PROPOSED if matches is None else matches
        self.review_items = (
            [{"kind": "ambiguous-round", "note": "the clock was unreadable"}]
            if review_items is None
            else review_items
        )
        self.events = list(events)
        self.logs = list(logs)
        self.error = error
        self.duration = duration
        self.write_predictions = write_predictions
        self.stop_at = stop_at
        self.calls = []
        self.options = None
        self.sources = []
        self.output_dirs = []

    def __call__(self, call):
        self.calls.append(call)
        self.options = call.options.as_detect_kwargs()
        self.sources.append(call.source)
        self.output_dirs.append(call.output_dir)
        for phase, fraction in self.events:
            call.progress(phase, fraction)
            if self.stop_at == phase and call.cancel_requested():
                raise JobCancelled
        for line in self.logs:
            call.log(line)
        if self.error is not None:
            raise self.error
        if call.cancel_requested():
            raise JobCancelled
        self._write(call.output_dir)

    def _write(self, output_dir: Path) -> None:
        complete = self.status == "complete"
        source = str(self.sources[-1])
        frames = output_dir / "frames" / "000001.png"
        if complete and self.write_predictions:
            (output_dir / "predictions.json").write_text(
                json.dumps(self.matches), encoding="utf-8"
            )
            (output_dir / "project.tvh.json").write_text(
                json.dumps({"video_path": source, "matches": self.matches}),
                encoding="utf-8",
            )
        (output_dir / "review.json").write_text(
            json.dumps(
                {
                    "policy_hash": POLICY_HASH,
                    "source_id": source,
                    "model": MODEL_NAME,
                    "range": [0.0, self.duration],
                    "counts": {"sampled": 24, "classified": 24, "refined": 9},
                    "usage": [{"stage": "coarse", "calls": 3}],
                    "items": self.review_items,
                    "cache_enabled": False,
                    "cached_frame_count": 0,
                    "status": self.status,
                    "edge_contract": {"rounds": 3},
                }
            ),
            encoding="utf-8",
        )
        run = {
            "output_dir": str(output_dir),
            "match_count": len(self.matches) if complete else 0,
            "review_count": len(self.review_items),
            "model_calls": 11,
            "vision_model_calls": 9,
            "adjudication_model_calls": 2,
            "status": self.status,
            "policy_hash": POLICY_HASH,
            "refinement_status": "complete" if complete else "degraded",
            "source_id": f"{EVIDENCE_MARKER}/{VIDEO_NAME}",
            "range": [0.0, self.duration],
            "proposal_algorithm": "temporal-qwen-v2",
            "cache_enabled": False,
            "cached_frame_count": 0,
            "paths": {
                "review": str(output_dir / "review.json"),
                "frame": str(frames),
                "project": str(output_dir / "project.tvh.json"),
            },
        }
        if not complete:
            run["error"] = "window 4 did not answer"
        (output_dir / "run.json").write_text(json.dumps(run), encoding="utf-8")


#: What a planted credential looks like once it has escaped, and before.
SECRET_MARKERS = (
    "review-secret",
    "model-secret",
    "hash-secret",
    "count-secret",
    "roster-secret",
    "character-secret",
    "round-secret",
    "refine-secret",
    "nested-secret",
)

#: Row text and provenance labels that each name a location and carry a credential.
LEAKY_NOTE = "frame /private/review/evidence.png token=review-secret"
LEAKY_PLAYER = "Ag /var/lib/tvh/rosters token=roster-secret"
LEAKY_CHARACTER = "/Users/editor/chars.txt token=character-secret"
LEAKY_ROUND = "Set 3 from /tmp/captures token=round-secret"
LEAKY_MODEL = "/private/models/qwen3-vl token=model-secret"
LEAKY_ALGORITHM = "/private/review/algorithm token=review-secret"
LEAKY_POLICY = "/private/policy/hash token=hash-secret"
LEAKY_REFINEMENT = "kept in /var/cache/frames token=refine-secret"

#: Rows whose visible fields all carry a leak, with the evidence block left realistic.
LEAKY_PROPOSED = [
    {
        "start": 12.5,
        "end": 118.75,
        "player1": LEAKY_PLAYER,
        "player2": "Buk",
        "character1": LEAKY_CHARACTER,
        "character2": "Alisa",
        "round_name": LEAKY_ROUND,
        "notes": LEAKY_NOTE,
        "recovery": {
            "reason": LEAKY_NOTE,
            "frames": ["/private/review/evidence.png"],
        },
    },
    {
        "start": 140.0,
        "end": 233.5,
        "player1": "Ag",
        "player2": "Buk",
        "character1": "Claudio",
        "character2": "Alisa",
        "round_name": "Set 2",
        "notes": "keep",
    },
]


class LeakyDetector(FakeDetector):
    """Run records written the way a real local-model run writes them.

    ``finalize_run`` genuinely puts an absolute path in ``source_id``, its own output
    directory in ``paths``, and *the model identifier the operator configured* in
    ``model`` - and for a local model that identifier is routinely a filesystem path. Rows
    come out of the same loop, so a note can quote a frame file and a recovered row carries
    evidence paths. Nothing in the documents below is synthetic in kind, only in name.
    """

    def _write(self, output_dir: Path) -> None:
        super()._write(output_dir)
        run = output_dir / "run.json"
        document = json.loads(run.read_text(encoding="utf-8"))
        document["proposal_algorithm"] = LEAKY_ALGORITHM
        document["policy_hash"] = LEAKY_POLICY
        document["refinement_status"] = LEAKY_REFINEMENT
        document["model"] = LEAKY_MODEL
        run.write_text(json.dumps(document), encoding="utf-8")
        review = output_dir / "review.json"
        record = json.loads(review.read_text(encoding="utf-8"))
        record["model"] = LEAKY_MODEL
        record["policy_hash"] = LEAKY_POLICY
        #: A dict keyed by path is what ``paths`` already is; counts and items are free-form.
        record["counts"] = {"/private/review/count-key": "value", "token": "count-secret"}
        record["items"] = [
            {
                "/var/log/boundary.log": "the header was unreadable",
                "reason": LEAKY_NOTE,
                "nested": {"at": "/home/training/corpus", "token": "nested-secret"},
            }
        ]
        review.write_text(json.dumps(record), encoding="utf-8")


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
    detector: FakeDetector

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
    def detection(self):
        return self.app.state.detection

    @property
    def workspace(self):
        return self.app.state.project_workspace

    def run_next(self):
        return self.jobs.run_next()

    def use(self, detector):
        """Swaps the detector the running application will reach for next."""
        self.app.state.detection.detector = detector
        return detector

    def grant_id(self, name: str = VIDEO_NAME) -> str:
        roots = self.get(ROOTS_PATH).json()
        response = self.post(
            GRANTS_PATH, json={"root_id": roots[0]["root_id"], "path": name}
        )
        assert response.status_code == 201, response.text
        return response.json()["grant_id"]

    def submit(self, *, options=None, grant=None, expect=202):
        body = {"grant_id": self.grant_id() if grant is None else grant}
        if options is not None:
            body["options"] = options
        response = self.post(DETECTION_PATH, json=body)
        assert response.status_code == expect, response.text
        return response.json()["job_id"] if expect == 202 else response

    def project(self) -> dict:
        return self.get(PROJECT_PATH).json()


def open_session(
    tmp_path: Path, *, detector: FakeDetector | None = None, bootstrap: bool = True
) -> Access:
    """A real application over its own data directory and one approved file root."""
    data_dir = tmp_path / "data"
    media_dir = tmp_path / "media"
    data_dir.mkdir(parents=True)
    media_dir.mkdir(parents=True)
    (media_dir / VIDEO_NAME).write_bytes(b"not really a video")
    app = create_app(
        ServerSettings(
            data_dir=data_dir,
            bootstrap_token=BOOTSTRAP_TOKEN,
            allowed_roots=(media_dir,),
        )
    )
    fake = FakeDetector() if detector is None else detector
    app.state.detection.detector = fake
    client = TestClient(app, base_url=BASE_URL, follow_redirects=False)
    csrf = None
    if bootstrap:
        started = client.get(BOOTSTRAP_PATH, params={"token": BOOTSTRAP_TOKEN})
        assert started.status_code == 303, started.text
        assert client.cookies.get(SESSION_COOKIE), "the cookie is the credential"
        session = client.get(SESSION_PATH, headers={"Origin": ORIGIN})
        assert session.status_code == 200, session.text
        csrf = session.json()["csrf_token"]
    return Access(
        app=app,
        client=client,
        csrf=csrf,
        tmp_dir=tmp_path,
        data_dir=data_dir,
        media_dir=media_dir,
        detector=fake,
    )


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


def fields_of(body: dict) -> set[str]:
    return {entry["field"] for entry in body["details"]["fields"]}


def types_for(body: dict, field: str) -> set[str]:
    return {
        entry["type"]
        for entry in body["details"]["fields"]
        if entry["field"] == field
    }


def job_ids(access: Access) -> set[str]:
    return {job["job_id"] for job in access.get(JOBS_PATH).json()["jobs"]}


def assert_no_host_path(label: str, text: str, access: Access) -> None:
    for marker in HOST_PATH_MARKERS:
        assert marker not in text, (label, marker, text[:400])
    assert not WINDOWS_PATH_IN_JSON.search(text), (label, text[:400])
    for location in (access.data_dir, access.media_dir, access.tmp_dir):
        assert str(location) not in text, (label, location)
    assert BOOTSTRAP_TOKEN not in text, label
    assert EVIDENCE_MARKER not in text, (label, text[:400])


def assert_no_secret(label: str, text: str) -> None:
    """No planted credential survives, in any body, however it was echoed.

    A path and a secret leave differently. ``assert_no_host_path`` knows the shapes a
    location takes; this knows the literal strings planted in ``LEAKY_*``, which is the
    only way to notice a redactor that hid the directory and printed the token.
    """
    for marker in SECRET_MARKERS:
        assert marker not in text, (label, marker, text[:400])


def assert_body_clean(label: str, text: str, access: Access) -> None:
    """The two halves of one rule: no location, and no credential."""
    assert_no_host_path(label, text, access)
    assert_no_secret(label, text)


def assert_redacted(label: str, value: str, planted: str) -> None:
    """One string that was shown to a run, minus everything the run knew.

    Checking the placeholders' own characters is the wrong test - ``token=[redacted]``
    contains an ``=`` precisely because it was redacted. What is checkable is that neither
    half of the planted value survives: no location marker, no credential marker, and not
    the literal the run wrote. The value must also still be *there*, since a fix that
    dropped the field would pass a leak test and fail the contract.
    """
    assert isinstance(value, str) and value, (label, value)
    assert value != planted, label
    for marker in HOST_PATH_MARKERS:
        assert marker not in value, (label, marker, value)
    for marker in SECRET_MARKERS:
        assert marker not in value, (label, marker, value)
    assert not WINDOWS_PATH_IN_JSON.search(value), (label, value)


# ---------------------------------------------------------------- submission and options


def test_submit_answers_202_with_the_job_lane_shape(access):
    """A submission is accepted work, answered in exactly the shape packet 10 uses."""
    submitted = access.client.post(
        DETECTION_PATH,
        json={"grant_id": access.grant_id(), "options": {"interval": 3}},
        headers={"Origin": ORIGIN, CSRF_HEADER: access.csrf},
    )
    assert submitted.status_code == 202, submitted.text
    view = submitted.json()
    job_id = view["job_id"]
    assert view == access.get(f"{JOBS_PATH}/{job_id}").json()
    assert view["kind"] == "detection"
    assert view["state"] == "queued"
    assert view["snapshot_revision"] == 1
    assert access.jobs.snapshot(job_id)["options"]["interval"] == 3


def test_the_source_is_a_grant_and_a_path_in_the_body_is_ignored(access):
    """A client may name a video by grant only; a path it invents reaches nothing."""
    response = access.post(
        DETECTION_PATH,
        json={"grant_id": access.grant_id(), "path": "/home/andy/Videos/x.mp4"},
    )
    assert response.status_code == 202, response.text
    access.run_next()
    source = access.detector.sources[-1]
    assert source.name == VIDEO_NAME
    assert source.parent == access.media_dir


def test_every_option_reaches_the_detector_unchanged(access):
    """All ten, with the values the client sent rather than the ones the form started on."""
    sent = {
        "interval": 7,
        "fine_step": 2,
        "max_frames": 321,
        "batch_size": 3,
        "max_requests": 99,
        "cache_fine": True,
        "max_cache_frames": 4321,
        "temporal": True,
        "adjudication_requests": 6,
        "duration": 1234.5,
    }
    access.submit(options=sent)
    access.run_next()
    assert access.detector.options == sent
    assert set(access.detector.options) == OPTION_NAMES


def test_the_defaults_are_detect_s_own_defaults(access):
    """An omitted option must mean what omitting it at the command line means."""
    import inspect

    from tekken_vod_helper import boundary_workflow

    signature = inspect.signature(boundary_workflow.detect)
    access.submit()
    access.run_next()
    given = access.detector.options
    assert set(given) <= set(signature.parameters)
    for name, value in given.items():
        assert value == signature.parameters[name].default, name


def test_invalid_options_answer_422_with_field_details_and_create_no_job(access):
    """The budget rules belong to ``detect``; what this packet adds is answering early."""
    before = job_ids(access)
    response = access.post(
        DETECTION_PATH,
        json={
            "grant_id": access.grant_id(),
            "options": {"max_frames": 0, "batch_size": "8", "model": "gpt"},
        },
    )
    body = assert_json_error(response, 422, "invalid_request")
    assert fields_of(body) == {"max_frames", "batch_size", "model"}
    assert types_for(body, "max_frames") == {"positive"}
    assert types_for(body, "batch_size") == {"integer"}
    assert types_for(body, "model") == {"unknown"}
    assert job_ids(access) == before
    assert access.detector.calls == []


def test_a_non_object_options_value_is_one_error_about_options(access):
    body = assert_json_error(
        access.post(
            DETECTION_PATH, json={"grant_id": access.grant_id(), "options": [1]}
        ),
        422,
        "invalid_request",
    )
    assert fields_of(body) == {"options"}


def test_adjudication_requests_needs_temporal(access):
    body = assert_json_error(
        access.post(
            DETECTION_PATH,
            json={
                "grant_id": access.grant_id(),
                "options": {"adjudication_requests": 3},
            },
        ),
        422,
        "invalid_request",
    )
    assert types_for(body, "adjudication_requests") == {"needs_temporal"}


def test_max_requests_must_leave_room_after_the_allowance(access):
    """``detect`` refuses a budget that spends itself before it can classify anything."""
    body = assert_json_error(
        access.post(
            DETECTION_PATH,
            json={
                "grant_id": access.grant_id(),
                "options": {
                    "temporal": True,
                    "adjudication_requests": 5,
                    "max_requests": 5,
                },
            },
        ),
        422,
        "invalid_request",
    )
    assert types_for(body, "max_requests") == {"leaves_no_room"}
    assert job_ids(access) == set()


def test_a_duration_clamp_is_a_positive_finite_number(access):
    for value in (0, -3, "1:30", True):
        body = assert_json_error(
            access.post(
                DETECTION_PATH,
                json={"grant_id": access.grant_id(), "options": {"duration": value}},
            ),
            422,
            "invalid_request",
        )
        assert types_for(body, "duration") == {"positive_number"}, value


# ------------------------------------------------------------------ progress and logging


def test_reported_phases_arrive_and_an_unmeasured_fraction_stays_unknown(access):
    for events, expected in (
        ([("sampling", 0.25), ("classifying", None)], ("classifying", None)),
        ([("classifying", 0.5), ("finalizing", 1.0)], ("finalizing", 1.0)),
    ):
        access.use(FakeDetector(events=events))
        job_id = access.submit()
        access.run_next()
        assert access.get(f"{JOBS_PATH}/{job_id}").json()["progress"] == {
            "phase": expected[0],
            "fraction": expected[1],
        }


def test_a_phase_nobody_defined_is_logged_rather_than_presented(access):
    access.use(FakeDetector(events=[("quantum-tunnelling", 0.5)]))
    job_id = access.submit()
    access.run_next()
    assert access.get(f"{JOBS_PATH}/{job_id}").json()["progress"]["phase"] == "preparing"
    lines = access.get(f"{JOBS_PATH}/{job_id}/log").json()["lines"]
    assert any("unrecognised phase" in line for line in lines)


def test_worker_log_lines_have_paths_and_credentials_removed(access):
    frame = access.data_dir / "frames" / "000001.png"
    access.use(
        FakeDetector(
            logs=[
                f"decoded {frame}",
                f"obs_password=hunter2 while reading {access.media_dir}",
                "C:\\Users\\andy\\Videos\\vod.mp4 is too long",
                "https://example.invalid/a/b/c",
            ]
        )
    )
    job_id = access.submit()
    access.run_next()
    joined = "\n".join(access.get(f"{JOBS_PATH}/{job_id}/log").json()["lines"])
    assert str(frame) not in joined
    assert "hunter2" not in joined
    assert "Users" not in joined
    assert "example.invalid/a" not in joined
    assert "[path]" in joined
    assert "[redacted]" in joined
    assert "[url]" in joined


# ------------------------------------------------------------------------- the proposal


def test_the_proposal_while_the_job_has_not_finished(access):
    """A queued job has a proposal shape and no rows, so one endpoint is pollable."""
    before = access.project()
    job_id = access.submit()
    document = access.get(proposal_path(job_id)).json()
    assert set(document) == PROPOSAL_FIELDS
    assert document["status"] == "running"
    assert document["state"] == "queued"
    assert document["matches"] == []
    assert document["review_items"] == []
    assert document["decision"] is None
    assert document["error"] is None
    assert set(document["artifacts"]) == {"run", "review", "predictions", "project"}
    assert not any(document["artifacts"].values())
    assert document["based_on"] == {
        "project_id": before["project_id"],
        "project_revision": before["revision"],
    }
    assert access.project() == before


def test_a_complete_proposal_carries_rows_flags_and_provenance(access):
    job_id = access.submit()
    access.run_next()
    document = access.get(proposal_path(job_id)).json()
    assert document["status"] == "complete"
    assert document["state"] == "succeeded"
    rows = document["matches"]
    assert [row["start"] for row in rows] == [12.5, 140.0]
    assert set(rows[0]) == PROPOSED_MATCH_FIELDS
    assert "match_id" not in rows[0]
    assert rows[0]["review_flags"] == []
    assert rows[1]["review_flags"] == ["low-confidence"]
    assert rows[1]["has_recovery"] is True
    assert rows[0]["has_recovery"] is False
    provenance = document["provenance"]
    assert provenance["policy_hash"] == POLICY_HASH
    assert provenance["model"] == MODEL_NAME
    assert provenance["proposal_algorithm"] == "temporal-qwen-v2"
    assert provenance["counts"] == {"sampled": 24, "classified": 24, "refined": 9}
    assert provenance["model_calls"] == 11
    assert provenance["refinement_status"] == "complete"
    assert provenance["source_name"] == VIDEO_NAME
    assert provenance["finished_at"] >= provenance["created_at"]
    assert document["review_items"] == [
        {"kind": "ambiguous-round", "note": "the clock was unreadable"}
    ]
    assert document["error"] is None


def test_artifact_availability_follows_what_the_run_wrote(access):
    job_id = access.submit()
    access.run_next()
    assert access.get(proposal_path(job_id)).json()["artifacts"] == {
        "run": True,
        "review": True,
        "predictions": True,
        "project": True,
    }

    access.use(FakeDetector(status="incomplete", matches=[]))
    second = access.submit()
    access.run_next()
    assert access.get(proposal_path(second)).json()["artifacts"] == {
        "run": True,
        "review": True,
        "predictions": False,
        "project": False,
    }


def test_the_job_records_named_handles_rather_than_locations(access):
    job_id = access.submit()
    access.run_next()
    artifacts = access.get(f"{JOBS_PATH}/{job_id}").json()["artifacts"]
    assert artifacts == ["detection:run.json", "detection:review.json"]
    assert_no_host_path("job artifacts", json.dumps(artifacts), access)


def test_an_incomplete_run_is_a_succeeded_job_with_a_warning(access):
    """The pipeline gave up part-way: the review items are still the reason to look."""
    access.use(FakeDetector(status="incomplete", matches=[]))
    job_id = access.submit()
    result = access.run_next()
    assert result.state == "succeeded"
    assert result.error is None
    document = access.get(proposal_path(job_id)).json()
    assert document["status"] == "incomplete"
    assert document["matches"] == []
    assert document["review_items"]
    lines = access.get(f"{JOBS_PATH}/{job_id}/log").json()["lines"]
    assert any("incomplete" in line for line in lines)


def test_a_failed_detector_keeps_its_code_and_loses_its_paths(access):
    access.use(
        FakeDetector(error=RuntimeError(f"ffprobe exploded on {access.tmp_dir}/x.mpeg4"))
    )
    job_id = access.submit()
    result = access.run_next()
    assert result.state == "failed"
    assert result.error.code == "detection_failed"
    assert str(access.tmp_dir) not in result.error.message
    document = access.get(proposal_path(job_id)).json()
    assert document["status"] == "failed"
    assert document["error"]["code"] == "detection_failed"
    assert document["matches"] == []
    assert access.run_next() is None


def test_a_vanished_source_fails_as_source_unavailable(access):
    grant = access.grant_id()
    job_id = access.submit(grant=grant)
    (access.media_dir / VIDEO_NAME).unlink()
    result = access.run_next()
    assert result.state == "failed"
    assert result.error.code == "source_unavailable"
    assert access.get(proposal_path(job_id)).json()["status"] == "failed"


def test_a_directory_grant_is_refused_and_creates_no_job(access):
    before = job_ids(access)
    directory = access.post(GRANTS_PATH, json={"root_id": access.get(ROOTS_PATH).json()[0]["root_id"], "path": ""})
    assert directory.status_code == 422, directory.text
    assert job_ids(access) == before


# ------------------------------------------------------------- the core rule: apply later


def test_the_active_project_does_not_move_until_apply(access):
    """The core rule: nothing short of Apply changes a match, a revision or a project."""
    before = access.project()
    job_id = access.submit()
    snapshots = [("after submit", access.project())]
    access.run_next()
    snapshots.append(("after the run", access.project()))
    access.get(proposal_path(job_id))
    access.get(proposal_path(job_id))
    access.post(apply_path(job_id), json={"expected_revision": 99})
    snapshots.append(("after a refused apply", access.project()))
    access.post(reject_path(job_id))
    snapshots.append(("after reject", access.project()))
    for label, envelope in snapshots:
        for field in ("revision", "project_id", "state", "matches", "recovery"):
            assert envelope[field] == before[field], (label, field)
    assert access.workspace.session.state.matches == []


def test_apply_replaces_the_matches_and_raises_the_revision_by_one(access):
    job_id = access.submit()
    access.run_next()
    before = access.project()
    assert before["matches"] == []
    response = access.post(
        apply_path(job_id), json={"expected_revision": before["revision"]}
    )
    assert response.status_code == 200, response.text
    after = response.json()
    assert set(after) == set(before)
    assert after["revision"] == before["revision"] + 1
    assert after["project_id"] == before["project_id"]
    rows = after["matches"]
    assert [row["start"] for row in rows] == [12.5, 140.0]
    assert [row["match_id"] for row in rows] == ["m_0001", "m_0002"]
    assert rows[0]["player1"] == "Ag" and rows[0]["round_name"] == "Grand Final"
    assert rows[1]["has_recovery"] is True
    assert after["state"]["players"] == ["Ag", "Buk"]
    live = access.project()
    assert live["revision"] == before["revision"] + 1
    assert live["matches"] == rows
    assert access.get(proposal_path(job_id)).json()["decision"]["decision"] == "applied"


def test_apply_writes_the_evidence_the_view_only_flags(access):
    """The proposal flattens ``recovery`` to a boolean; Apply must keep the block."""
    job_id = access.submit()
    access.run_next()
    access.post(apply_path(job_id), json={"expected_revision": access.project()["revision"]})
    matches = access.workspace.session.state.matches
    assert matches[1].recovery == {
        "reason": "the header stopped being readable",
        "frames": ["a.png"],
    }
    assert matches[0].recovery == {}
    assert access.project()["matches"][1]["has_recovery"] is True


def test_a_stale_revision_is_refused_with_the_current_one(access):
    job_id = access.submit()
    access.run_next()
    before = access.project()
    marked = access.post(
        PROJECT_COMMANDS_PATH,
        json={
            "expected_revision": before["revision"],
            "command": "mark_start",
            "start": 30,
        },
    )
    assert marked.status_code == 200, marked.text
    current = marked.json()["revision"]
    body = assert_json_error(
        access.post(apply_path(job_id), json={"expected_revision": current - 1}),
        409,
        "revision_conflict",
    )
    assert body["details"] == {"current_revision": current}
    untouched = access.project()
    assert untouched["revision"] == current
    assert [row["start"] for row in untouched["matches"]] == [30.0]


def test_an_edit_during_the_run_does_not_brick_the_proposal(access):
    """A stale view is refused; the *current* view is honoured, edit or no edit.

    The check is packet 09's and it is the whole guard: a caller that read this proposal
    at revision 1 has to re-read after an edit before it can write anything. Once it has,
    its ``expected_revision`` is the current one and Apply does what the contract's last
    bullet says. A second, hidden comparison against the submit-time revision would
    answer ``revision_conflict`` with a ``current_revision`` equal to the number the
    caller just sent, which is an instruction to retry that can never succeed.
    """
    job_id = access.submit()
    access.run_next()
    before = access.project()
    marked = access.post(
        PROJECT_COMMANDS_PATH,
        json={
            "expected_revision": before["revision"],
            "command": "mark_start",
            "start": 30,
        },
    )
    assert marked.status_code == 200, marked.text
    moved = marked.json()["revision"]
    assert access.get(proposal_path(job_id)).json()["based_on"]["project_revision"] != moved

    applied = access.post(apply_path(job_id), json={"expected_revision": moved})
    assert applied.status_code == 200, applied.text
    after = applied.json()
    assert after["revision"] == moved + 1
    assert [row["start"] for row in after["matches"]] == [12.5, 140.0]


def test_a_proposal_made_for_another_project_is_refused_as_stale(access):
    """Accepting a recovery copy is a new project at revision 1, and every id is stale."""
    job_id = access.submit()
    access.run_next()
    before = access.project()
    assert access.post(PROJECT_RECOVERY_PATH, json={"action": "write"}).status_code == 200
    accepted = access.post(PROJECT_RECOVERY_PATH, json={"action": "accept"})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["project_id"] != before["project_id"]
    assert accepted.json()["revision"] == 1
    assert_json_error(
        access.post(apply_path(job_id), json={"expected_revision": 1}),
        409,
        "proposal_stale",
    )
    assert access.project()["matches"] == []


def test_apply_refuses_a_proposal_that_is_not_ready(access):
    running = access.submit()
    assert_json_error(
        access.post(apply_path(running), json={"expected_revision": 1}),
        409,
        "proposal_not_ready",
    )
    access.call("POST", f"{JOBS_PATH}/{running}/cancel")
    access.run_next()
    access.use(FakeDetector(status="incomplete", matches=[]))
    half = access.submit()
    access.run_next()
    assert access.get(proposal_path(half)).json()["status"] == "incomplete"
    assert_json_error(
        access.post(apply_path(half), json={"expected_revision": 1}),
        409,
        "proposal_not_ready",
    )


def test_a_failed_job_has_nothing_to_apply(access):
    """A run that raised has no proposal, and Apply says so rather than importing []."""
    access.use(FakeDetector(error=RuntimeError("the model stopped answering")))
    job_id = access.submit()
    assert access.run_next().state == "failed"
    document = access.get(proposal_path(job_id)).json()
    assert document["status"] == "failed" and document["matches"] == []
    assert_json_error(
        access.post(apply_path(job_id), json={"expected_revision": 1}),
        409,
        "proposal_not_ready",
    )
    assert access.project()["matches"] == []


def test_a_rejected_proposal_can_never_be_applied(access):
    job_id = access.submit()
    access.run_next()
    before = access.project()
    rejected = access.post(reject_path(job_id))
    assert rejected.status_code == 200, rejected.text
    document = rejected.json()
    assert document["decision"]["decision"] == "rejected"
    assert document["status"] == "complete"
    assert document["matches"]
    body = assert_json_error(
        access.post(
            apply_path(job_id), json={"expected_revision": before["revision"]}
        ),
        409,
        "proposal_rejected",
    )
    assert body["details"] == {}
    assert access.project() == before


def test_a_cancelled_job_has_a_proposal_and_nothing_to_apply(access):
    """Cancellation mid-run: the flag is set while the detector is inside its loop.

    A queued job that is cancelled never runs, so this is the shape that exercises the
    executor's own stop: the detector waits until the lane says stop, then raises. The
    events make it deterministic - no sleep is standing in for a race.
    """
    started = threading.Event()

    def detector(call):
        started.set()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not call.cancel_requested():
            time.sleep(0.02)
        if not call.cancel_requested():
            raise AssertionError("the cancellation never reached the detector")
        raise JobCancelled

    access.use(detector)
    job_id = access.submit()
    lane = threading.Thread(target=access.run_next)
    lane.start()
    assert started.wait(30), "the detector never started"
    assert access.call("POST", f"{JOBS_PATH}/{job_id}/cancel").status_code == 200
    lane.join(30)
    assert not lane.is_alive(), "the lane did not return after the stop"

    document = access.get(proposal_path(job_id)).json()
    assert document["state"] == "cancelled"
    assert document["status"] == "cancelled"
    assert document["matches"] == []
    assert access.project()["matches"] == []
    assert_json_error(
        access.post(apply_path(job_id), json={"expected_revision": 1}),
        409,
        "proposal_not_ready",
    )


def test_only_one_detection_may_be_active_and_the_lane_says_so(access):
    first = access.submit()
    body = assert_json_error(
        access.post(DETECTION_PATH, json={"grant_id": access.grant_id()}),
        409,
        "job_conflict",
    )
    assert body["details"] == {"active_job_id": first}
    access.run_next()
    assert (
        access.post(DETECTION_PATH, json={"grant_id": access.grant_id()}).status_code
        == 202
    )


# ---------------------------------------------------------------------- access surface


def test_a_malformed_unknown_or_other_kind_id_is_job_not_found(access):
    for candidate in ("0" * 31, "Z" * 32, "nope", "0" * 32):
        assert_json_error(
            access.get(proposal_path(candidate)), 404, "job_not_found"
        )
    job_id = access.submit()
    access.run_next()
    access.jobs.register_executor("probe", lambda context: None)
    other = access.jobs.submit("probe", {"a": 1})
    access.run_next()
    assert other.kind == "probe"
    assert job_ids(access) >= {job_id, other.job_id}
    for path in (proposal_path(other.job_id), apply_path(other.job_id), reject_path(other.job_id)):
        method = "GET" if path.endswith("/proposal") else "POST"
        assert_json_error(
            access.call(method, path, json={"expected_revision": 1}),
            404,
            "job_not_found",
        )


def test_a_malformed_body_is_422_and_never_html(access):
    assert_json_error(
        access.post(
            DETECTION_PATH, content=b"{", headers={"Content-Type": "application/json"}
        ),
        422,
        "invalid_request",
    )
    assert_json_error(
        access.post(DETECTION_PATH, json={"options": {}}), 422, "invalid_request"
    )
    assert_json_error(access.post(DETECTION_PATH, json=[1, 2]), 422, "invalid_request")
    assert_json_error(
        access.post(DETECTION_PATH, json={"grant_id": ""}), 422, "invalid_request"
    )
    job_id = access.submit()
    assert_json_error(
        access.post(apply_path(job_id), json={}), 422, "invalid_request"
    )
    assert_json_error(
        access.post(apply_path(job_id), json={"expected_revision": "one"}),
        422,
        "invalid_request",
    )


@pytest.mark.parametrize(
    "path,body",
    [
        (DETECTION_PATH, {"grant_id": "x"}),
        (apply_path("0" * 32), {"expected_revision": 1}),
        (reject_path("0" * 32), {}),
    ],
    ids=["submit", "apply", "reject"],
)
def test_a_mutation_without_the_csrf_header_is_refused(access, path, body):
    """An Origin but no CSRF header is the shape of a cross-site form: 403, not 401."""
    assert_json_error(
        request_as(
            access.client, "POST", path, json=body, origin=ORIGIN, csrf=None
        ),
        403,
        "csrf_failed",
    )


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", DETECTION_PATH),
        ("GET", proposal_path("0" * 32)),
        ("POST", apply_path("0" * 32)),
        ("POST", reject_path("0" * 32)),
    ],
    ids=["submit", "proposal", "apply", "reject"],
)
def test_an_unauthenticated_request_is_refused_before_anything_is_read(tmp_path, method, path):
    anonymous = open_session(tmp_path / method, bootstrap=False)
    response = anonymous.client.request(method, path, headers={"Origin": ORIGIN})
    assert_json_error(response, 401, "unauthenticated")


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", DETECTION_PATH),
        ("GET", proposal_path("0" * 32)),
        ("POST", apply_path("0" * 32)),
        ("POST", reject_path("0" * 32)),
    ],
    ids=["submit", "proposal", "apply", "reject"],
)
def test_a_foreign_host_or_origin_is_refused_before_the_job_is_read(access, method, path):
    assert_json_error(access.call(method, path, host=BAD_HOST), 403, "forbidden_host")
    assert_json_error(access.call(method, path, origin=BAD_ORIGIN), 403, "forbidden_origin")


def test_a_read_may_have_no_origin_and_a_write_may_not(access):
    job_id = access.submit()
    assert access.call("GET", proposal_path(job_id), origin=None).status_code == 200
    assert_json_error(
        access.call("POST", reject_path(job_id), json={}, origin=None),
        403,
        "forbidden_origin",
    )


def test_capabilities_gains_no_new_flag_in_this_packet(access):
    features = access.get(CAPABILITIES_PATH).json()["features"]
    assert set(features) == {"project", "editing", "jobs", "file_grants"}


def test_no_response_this_packet_makes_names_a_host_path_or_a_secret(access):
    """Every body, from every route, for a run that wrote real paths into its records."""
    access.use(LeakyDetector(matches=LEAKY_PROPOSED))
    job_id = access.submit()
    access.run_next()
    checked = [
        ("proposal", access.get(proposal_path(job_id))),
        ("job", access.get(f"{JOBS_PATH}/{job_id}")),
        ("log", access.get(f"{JOBS_PATH}/{job_id}/log")),
        ("project", access.get(PROJECT_PATH)),
        ("jobs", access.get(JOBS_PATH)),
        ("bad-options", access.post(DETECTION_PATH, json={"grant_id": access.grant_id(), "options": {"max_frames": -1}})),
        ("bad-grant", access.post(DETECTION_PATH, json={"grant_id": "nope"})),
        ("bad-id", access.get(proposal_path("0" * 32))),
        ("reject", access.post(reject_path(job_id))),
        ("apply-after-reject", access.post(apply_path(job_id), json={"expected_revision": 1})),
    ]
    for label, response in checked:
        assert_body_clean(label, response.text, access)
    applied = access.post(apply_path(job_id), json={"expected_revision": 1})
    assert applied.status_code == 409
    assert_body_clean("project-after-everything", access.get(PROJECT_PATH).text, access)


def test_a_successful_apply_cannot_carry_a_path_or_a_secret_into_the_project(access):
    """The write path, not just the view: Apply is where a run's text becomes a project's.

    The proposal has always been redacted on the way out. This is the other half - a row
    whose ``notes`` and names quote an evidence file and a credential, applied
    successfully, and then read back from the two places the envelope puts them: the match
    row itself and the player and character rosters. The raw run record is read first so
    the check cannot pass vacuously, and the row's ``recovery`` block is asserted to have
    survived whole, because the fix is a redaction and not a deletion.
    """
    detector = LeakyDetector(matches=LEAKY_PROPOSED)
    access.use(detector)
    job_id = access.submit()
    access.run_next()

    job_dir = Path(access.jobs.snapshot(job_id)["job_dir"])
    raw = json.loads((job_dir / "run" / "predictions.json").read_text(encoding="utf-8"))
    assert LEAKY_NOTE in raw[0]["notes"], "the fixture stopped carrying the leak"

    shown = access.get(proposal_path(job_id)).json()["matches"][0]
    assert_body_clean("proposal", access.get(proposal_path(job_id)).text, access)

    applied = access.post(apply_path(job_id), json={"expected_revision": 1})
    assert applied.status_code == 200, applied.text
    assert_body_clean("apply", applied.text, access)

    live = access.get(PROJECT_PATH)
    assert_body_clean("project", live.text, access)
    row = live.json()["matches"][0]
    #: What the operator was shown is what got written - not what the run recorded.
    for field in ("player1", "player2", "character1", "character2", "round_name", "notes"):
        assert row[field] == shown[field], field

    state = live.json()["state"]
    assert_body_clean("rosters", json.dumps(state["players"] + state["characters"]), access)
    #: The rosters are the redacted names, not the run's - and not emptied either.
    assert state["players"], state["players"]
    assert_redacted("roster player1", state["players"][0], LEAKY_PLAYER)
    assert row["notes"] != LEAKY_NOTE and "[path]" in row["notes"]

    stored = access.workspace.session.state.matches[0]
    assert stored.recovery["frames"] == ["/private/review/evidence.png"], (
        "redaction must not destroy the server-side evidence the view only flags"
    )
    assert live.json()["matches"][0]["has_recovery"] is True


def test_provenance_labels_and_nested_keys_are_redacted_in_every_proposal_answer(access):
    """A model identifier is a path, and a counts key is a string like any other.

    Both shapes come straight off ``finalize_run``: ``model`` is the operator's configured
    identifier, which for a local model is a directory, and the run's own ``paths`` block
    is a dict keyed by location. The same document answers three routes - the proposal
    read, the reject echo and the project read after a refusal - so all three are checked.
    """
    access.use(LeakyDetector(matches=LEAKY_PROPOSED))
    job_id = access.submit()
    access.run_next()

    document = access.get(proposal_path(job_id)).json()
    provenance = document["provenance"]
    planted = {
        "policy_hash": LEAKY_POLICY,
        "model": LEAKY_MODEL,
        "proposal_algorithm": LEAKY_ALGORITHM,
        "refinement_status": LEAKY_REFINEMENT,
    }
    for field, literal in planted.items():
        assert_redacted(field, provenance[field], literal)
    #: A path used as a dict key is the same leak as a path used as a value.
    assert list(provenance["counts"]) == ["[path]", "token"], provenance["counts"]
    assert provenance["counts"]["token"] == "[redacted]"
    assert document["review_items"][0]["nested"] == {"at": "[path]", "token": "[redacted]"}
    assert list(document["review_items"][0])[0] == "[path]"

    rejected = access.post(reject_path(job_id))
    assert rejected.status_code == 200, rejected.text
    assert_body_clean("reject-echo", rejected.text, access)
    assert_body_clean(
        "proposal-after-reject", access.get(proposal_path(job_id)).text, access
    )


# --------------------------------------------------------------------- a real child dies


def test_cancelling_stops_a_real_child_process_inside_the_grace_period(tmp_path):
    """The default worker path, with ``detect`` replaced by a sleeping stub.

    Nothing here waits on a clock to pass: the assertions are that the lane comes back,
    that the child is gone (``ESRCH`` on its pid), and that both happened well inside the
    stub's own 600 seconds. A stub rather than the pipeline keeps this a test of process
    ownership - ``detect`` is frozen, and a process asleep in ``time.sleep`` is exactly as
    hard to stop as one inside a model loop.
    """
    stub = tmp_path / "sleepy_boundary_detect.py"
    stub.write_text(
        "import os\n"
        "import time\n"
        "from pathlib import Path\n"
        "\n"
        "\n"
        "def detect(source, output_dir, **kwargs):\n"
        "    Path(output_dir).mkdir(parents=True, exist_ok=True)\n"
        "    (Path(output_dir) / 'child.pid').write_text(str(os.getpid()))\n"
        "    time.sleep(600)\n"
        "    raise AssertionError('the worker outlived its cancellation')\n",
        encoding="utf-8",
    )
    access = open_session(tmp_path)
    access.use(
        BoundaryWorker(
            detect_target="sleepy_boundary_detect.detect",
            python_path=[str(tmp_path)],
            grace_seconds=1.0,
            poll_seconds=0.02,
        )
    )
    job_id = access.submit()
    results = []
    lane = threading.Thread(target=lambda: results.append(access.run_next()))
    lane.start()

    pid = None
    pattern = access.detection.data_dir / "detection"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and pid is None:
        found = list(pattern.glob("*/run/child.pid"))
        if found:
            pid = int(found[0].read_text())
        else:
            time.sleep(0.02)
    assert pid is not None and pid != os.getpid(), "the worker child never started"

    started = time.monotonic()
    cancelled = access.call("POST", f"{JOBS_PATH}/{job_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    lane.join(60)
    elapsed = time.monotonic() - started

    assert not lane.is_alive(), "the lane did not come back after cancelling"
    assert len(results) == 1 and results[0].state == "cancelled", results
    assert elapsed < 15, elapsed
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert access.get(proposal_path(job_id)).json()["status"] == "cancelled"
    assert access.project()["matches"] == []
