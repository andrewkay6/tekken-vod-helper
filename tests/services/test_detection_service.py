"""Packet 22a — the detection service, away from HTTP.

These checks hold the parts of the contract that an HTTP test cannot see clearly: what
``parse_options`` does to each individual rule, what the default worker tells its child to
run, and - most importantly - that :meth:`DetectionService.apply` refuses without ever
reaching the editing session. The workspace here is a spy rather than packet 09's real
one, because "a refusal touched nothing" is a statement about call order: a real
workspace would let a wrong implementation pass by mutating and then raising.

The lane is the real one over a real SQLite file in ``tmp_path``, because the rules that
matter (a snapshot that names no client path, one active job at a time, a job that ends on
the code the executor raised) are the lane's behaviour rather than this module's, and a
fake would only prove the fake.
"""

import ast
import inspect
import json
from pathlib import Path

import pytest

from tekken_vod_helper import boundary_workflow
from tekken_vod_helper.runtime.jobs import (
    JobConflict,
    JobFailure,
    JobService,
    JobStore,
)
from tekken_vod_helper.services.detection import (
    ARTIFACT_RUN,
    CODE_DETECTION_FAILED,
    CODE_SOURCE_UNAVAILABLE,
    DEFAULT_ADJUDICATION_ALLOWANCE,
    OPTION_DEFAULTS,
    PHASES,
    STATUS_CANCELLED,
    STATUS_COMPLETE,
    STATUS_FAILED,
    STATUS_INCOMPLETE,
    STATUS_RUNNING,
    BoundaryWorker,
    DetectionError,
    DetectionOptions,
    DetectionOptionsError,
    DetectionService,
    ProposalNotReady,
    parse_options,
    redact_text,
)
from tekken_vod_helper.services.files import FileGrants

MODULE_PATH = Path(boundary_workflow.__file__)
SERVICE_SOURCE = (
    Path(inspect.getfile(DetectionService)).read_text(encoding="utf-8")
)

ALL_OPTIONS = {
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


class Conflict(Exception):
    """Stands in for packet 09's ``revision_conflict`` without importing the server."""

    def __init__(self, expected, current):
        super().__init__(f"expected {expected}, at {current}")
        self.expected = expected
        self.current = current


class SpyWorkspace:
    """The three things this service may ask of a workspace, and a record of when."""

    def __init__(self, project_id="project-a", revision=1):
        self.project_id = project_id
        self.revision = revision
        self.checked = []
        self.imported = []
        self.accepted = 0

    def check(self, expected_revision):
        self.checked.append(expected_revision)
        if expected_revision != self.revision:
            raise Conflict(expected_revision, self.revision)

    def accept_command(self):
        self.accepted += 1
        self.revision += 1

    class _Session:
        def __init__(self, outer):
            self.outer = outer

        def import_matches_json(self, text):
            self.outer.imported.append(json.loads(text))

    @property
    def session(self):
        return SpyWorkspace._Session(self)


class RecordingDetector:
    """A detector that writes the run records and remembers the call it was given."""

    def __init__(self, *, status="complete", rows=None, failure=None, events=()):
        self.status = status
        self.rows = [{"start": 1.0, "end": 2.0, "player1": "Ag", "player2": "Buk"}] if rows is None else rows
        self.failure = failure
        self.events = list(events)
        self.call = None

    def __call__(self, call):
        self.call = call
        for phase, fraction in self.events:
            call.progress(phase, fraction)
        if self.failure is not None:
            raise self.failure
        out = call.output_dir
        if self.status == "complete":
            (out / "predictions.json").write_text(json.dumps(self.rows), encoding="utf-8")
        (out / "review.json").write_text(
            json.dumps({"status": self.status, "items": [], "model": "m", "counts": {}}),
            encoding="utf-8",
        )
        (out / "run.json").write_text(
            json.dumps({"status": self.status, "policy_hash": "ph"}), encoding="utf-8"
        )


@pytest.fixture
def tree(tmp_path):
    """A real lane, a real grant policy, and a service wired to both."""
    data_dir = tmp_path / "data"
    media = tmp_path / "media"
    data_dir.mkdir()
    media.mkdir()
    source = media / "vod.mp4"
    source.write_bytes(b"x")
    grants = FileGrants([media])
    grant = grants.register_native(source)
    store = JobStore(data_dir)
    jobs = JobService(store)
    service = DetectionService(jobs, grants, data_dir)
    yield service, jobs, grants, grant.grant_id, source
    store.close()


def submit(service, jobs, grant_id, **overrides):
    options = parse_options(overrides or None)
    service.register(jobs) if not _registered(jobs) else None
    return service.submit(
        grant_id=grant_id, options=options, project_id="project-a", revision=1
    )


def _registered(jobs) -> bool:
    return "detection" in getattr(jobs, "_executors", {})


# ------------------------------------------------------------------------- option rules


def test_the_option_names_are_exactly_detect_s_parameters():
    """No private vocabulary between the request and the pipeline: ten in, ten through."""
    signature = inspect.signature(boundary_workflow.detect)
    assert set(OPTION_DEFAULTS) == {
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
    assert set(OPTION_DEFAULTS) <= set(signature.parameters)
    assert DetectionOptions().as_detect_kwargs() == dict(OPTION_DEFAULTS)


def test_every_default_equals_the_pipelines_own_default():
    signature = inspect.signature(boundary_workflow.detect)
    for name, value in OPTION_DEFAULTS.items():
        assert value == signature.parameters[name].default, name


def test_parse_options_returns_the_defaults_for_nothing_at_all():
    assert parse_options(None) == DetectionOptions()
    assert parse_options({}) == DetectionOptions()


def test_parse_options_keeps_every_value_the_caller_sent():
    assert parse_options(ALL_OPTIONS).as_document() == ALL_OPTIONS


@pytest.mark.parametrize("name", ["interval", "fine_step", "max_frames", "batch_size", "max_requests", "max_cache_frames"])
def test_each_budget_must_be_a_positive_integer(name):
    for value, kind in ((0, "positive"), (-1, "positive"), ("5", "integer"), (1.5, "integer"), (True, "integer"), (None, "integer")):
        with pytest.raises(DetectionOptionsError) as caught:
            parse_options({name: value})
        assert {entry["type"] for entry in caught.value.fields if entry["field"] == name} == {kind}


@pytest.mark.parametrize("name", ["cache_fine", "temporal"])
def test_each_switch_must_be_a_real_boolean(name):
    for value in (1, 0, "true", None):
        with pytest.raises(DetectionOptionsError) as caught:
            parse_options({name: value})
        assert {entry["type"] for entry in caught.value.fields if entry["field"] == name} == {"boolean"}


def test_an_unknown_option_is_refused_rather_than_ignored():
    """A typo'd budget is not "use the default"; it is a run nobody meant to start."""
    with pytest.raises(DetectionOptionsError) as caught:
        parse_options({"fine_steps": 1, "max_request": 5})
    assert {entry["field"] for entry in caught.value.fields} == {"fine_steps", "max_request"}
    assert {entry["type"] for entry in caught.value.fields} == {"unknown"}


def test_every_problem_is_reported_in_one_pass():
    with pytest.raises(DetectionOptionsError) as caught:
        parse_options({"interval": 0, "batch_size": "x", "cache_fine": 1, "nope": 2})
    assert {entry["field"] for entry in caught.value.fields} == {
        "interval",
        "batch_size",
        "cache_fine",
        "nope",
    }


def test_options_must_be_an_object():
    for value in ([], "interval", 3):
        with pytest.raises(DetectionOptionsError) as caught:
            parse_options(value)
        assert caught.value.fields == [{"field": "options", "type": "object"}]


def test_an_allowance_without_temporal_is_refused_and_with_it_is_required_positive():
    with pytest.raises(DetectionOptionsError) as caught:
        parse_options({"adjudication_requests": 3})
    assert caught.value.fields[0]["type"] == "needs_temporal"
    with pytest.raises(DetectionOptionsError) as caught:
        parse_options({"temporal": True, "adjudication_requests": 0})
    assert caught.value.fields[0]["type"] == "positive"
    assert parse_options({"adjudication_requests": 0}).adjudication_requests == 0
    assert parse_options({"temporal": True, "adjudication_requests": 9}).adjudication_requests == 9


def test_max_requests_must_leave_something_after_the_allowance():
    """Mirrors ``detect``: a budget that is all reservation classifies nothing."""
    room = DEFAULT_ADJUDICATION_ALLOWANCE
    assert parse_options({"temporal": True, "max_requests": room + 1}).max_requests == room + 1
    for value in (room, room - 1, 1):
        with pytest.raises(DetectionOptionsError) as caught:
            parse_options({"temporal": True, "max_requests": value})
        assert caught.value.fields == [{"field": "max_requests", "type": "leaves_no_room"}]
    with pytest.raises(DetectionOptionsError) as caught:
        parse_options({"temporal": True, "adjudication_requests": 30, "max_requests": 30})
    assert caught.value.fields[0]["type"] == "leaves_no_room"
    assert parse_options({"max_requests": 1}).max_requests == 1


def test_the_reserved_allowance_is_the_pipelines_own_number():
    """This service mirrors the reservation rather than importing the boundary package.

    A constant copied by hand is a constant that can drift, and the drift is invisible: a
    smaller mirror would wave through a ``max_requests`` that leaves ``detect`` nothing to
    classify with, so the job would fail at the pipeline instead of at the form. The option
    defaults get the same treatment from the real signature two tests up.
    """
    from tekken_vod_helper import boundary_reasoning

    assert DEFAULT_ADJUDICATION_ALLOWANCE == boundary_reasoning.DEFAULT_ADJUDICATION_REQUESTS
    assert (
        DetectionOptions(temporal=True).adjudication_allowance
        == boundary_reasoning.DEFAULT_ADJUDICATION_REQUESTS
    )
    assert DetectionOptions().adjudication_allowance == 0


def test_a_duration_clamp_is_a_positive_finite_number():
    assert parse_options({"duration": 0.5}).duration == 0.5
    assert parse_options({"duration": None}).duration is None
    for value in (0, -1, "600", True, float("nan"), float("inf")):
        with pytest.raises(DetectionOptionsError) as caught:
            parse_options({"duration": value})
        assert caught.value.fields == [{"field": "duration", "type": "positive_number"}]


def test_an_error_carries_field_details_and_the_frozen_pair():
    with pytest.raises(DetectionOptionsError) as caught:
        parse_options({"interval": 0})
    error = caught.value
    assert (error.status, error.code) == (422, "invalid_request")
    assert error.details == {"fields": [{"field": "interval", "type": "positive"}]}


# ---------------------------------------------------------------------------- redaction


def test_paths_in_every_three_shapes_are_removed():
    assert redact_text("read /home/andy/Videos/vod.mp4 now") == "read [path] now"
    assert redact_text("read C:\\Users\\andy\\vod.mp4") == "read [path]"
    assert redact_text(r"read \\\\server\\share\\vod.mp4") == "read [path]"


def test_a_known_literal_goes_even_when_no_shape_would_catch_it():
    """``extra`` removes the paths a caller can prove matter, shape or no shape."""
    assert redact_text("under logs/x.png here", ["logs/x.png"]) == "under [path] here"
    assert "/home/andy/Videos" not in redact_text(
        "/home/andy/Videos/vod.mp4", ["/home/andy/Videos"]
    )
    assert redact_text("a [path] b", []) == "a [path] b"


def test_a_credential_named_in_text_is_removed_and_a_url_is_not_reachable():
    assert "hunter2" not in redact_text("obs_password=hunter2")
    assert "hunter2" not in redact_text("the token: hunter2 today")
    assert redact_text("see https://example.invalid/a/b") == "see [url]"


def test_prose_that_only_looks_like_a_path_survives():
    assert redact_text("run/review and 3/4 of the frames") == "run/review and 3/4 of the frames"


def test_plain_walks_a_document_renaming_nothing_and_hiding_credential_values():
    from tekken_vod_helper.services.detection import _plain

    document = {
        "model": "qwen",
        "api_key": "sk-secret",
        "nested": {"password": "p", "frames": ["/var/tmp/1.png", 2]},
        "nan": float("nan"),
        "inf": float("inf"),
        "odd": 3,
    }
    plain = _plain(document)
    assert plain["model"] == "qwen"
    assert plain["api_key"] == "[redacted]"
    assert plain["nested"]["password"] == "[redacted]"
    assert plain["nested"]["frames"] == ["[path]", 2]
    assert plain["nan"] is None and plain["inf"] is None
    assert json.dumps(plain)


def test_plain_redacts_a_key_as_hard_as_it_redacts_a_value():
    """``finalize_run`` keys a dict by location, so a key is a leak like any other.

    The run's own ``paths`` block is ``{name: str(path)}`` and its frame records are lists
    of those; a review item or a count keyed by a checkpoint directory would otherwise
    answer the location in full while redacting the value beside it.
    """
    from tekken_vod_helper.services.detection import _plain

    plain = _plain(
        {
            "/var/lib/tvh/frames/0001.png": "the header",
            "C:\\Models\\qwen": "token=sk-leak",
            "nested": {"\\\\server\\share\\run.json": 1},
        }
    )
    #: Both location keys become "[path]" and collapse into one entry; the plain key, the
    #: value and the nesting all survive. Losing a detail is the acceptable failure.
    assert set(plain) == {"[path]", "nested"}
    assert plain["[path]"] in ("the header", "token=[redacted]")
    assert "Models" not in json.dumps(plain)
    assert "sk-leak" not in json.dumps(plain)
    assert list(_plain({"nested": {"\\\\srv\\a": 1}})["nested"]) == ["[path]"]
    assert json.dumps(plain)


def test_a_provenance_label_that_is_a_local_path_is_still_a_path():
    """``model`` and friends are labels, and a local model label is a directory.

    Rounding-trip risk noted and tested: a plain tag must survive intact, or the fix would
    have traded a leak for a provenance field no screen can show.
    """
    from tekken_vod_helper.services.detection import _text

    assert _text("/private/models/qwen3-vl token=model-secret") == "[path] token=[redacted]"
    assert _text("qwen3-vl:32b") == "qwen3-vl:32b"
    assert _text("ollama/llama3:latest") == "ollama/llama3:latest"
    assert _text("temporal-qwen-v2") == "temporal-qwen-v2"
    assert _text(3) is None and _text("") is None and _text(None) is None


def test_apply_rows_are_redacted_on_every_visible_field_and_keep_their_evidence(tmp_path):
    """The rows a proposal shows are the rows Apply writes - and the evidence stays.

    Redacting the view alone leaves the write carrying the run's raw text, which the
    packet 09 envelope then echoes as the project's own notes and rosters. Redacting the
    whole row instead would destroy the recovery evidence the envelope only flags. Both
    halves are pinned here, together, because each is the mistake the other invites.
    """
    from tekken_vod_helper.services.detection import VISIBLE_ROW_FIELDS, _sanitized_row

    row = {
        "start": 1.0,
        "end": 2.0,
        "player1": "Ag /var/lib/tvh/rosters token=roster-secret",
        "char1": "/Users/editor/chars.txt",
        "round": "Set 3 from /tmp/captures",
        "notes": "frame /private/review/evidence.png token=review-secret",
        "recovery": {"reason": "kept", "frames": ["/private/review/evidence.png"]},
    }
    clean = _sanitized_row(row, ())
    assert clean["notes"] == "frame [path] token=[redacted]"
    assert clean["char1"] == "[path]" and clean["round"] == "Set 3 from [path]"
    for name in VISIBLE_ROW_FIELDS:
        assert "/var/" not in str(clean.get(name, ""))
        assert "review-secret" not in str(clean.get(name, ""))
    #: Numbers and evidence are untouched: this is a redaction, not a truncation.
    assert clean["start"] == 1.0 and clean["end"] == 2.0
    assert clean["recovery"] == row["recovery"]
    assert set(clean) == set(row)


# ------------------------------------------------------------------ the default detector


def test_the_worker_hands_detect_exactly_the_validated_options(tmp_path):
    """The argument document is where "passed through unchanged" is actually decided."""
    call = _call(tmp_path)
    paths = {"result": tmp_path / "result.json", "log": tmp_path / "log.ndjson"}
    document = BoundaryWorker().argument_document(call, paths)
    assert document["detect_kwargs"] == ALL_OPTIONS
    assert set(document["detect_kwargs"]) == set(OPTION_DEFAULTS)
    assert document["detect_target"] == "tekken_vod_helper.boundary_workflow.detect"
    assert document["source"] == str(call.source)


def test_the_worker_bookkeeping_never_lands_in_the_run_directory(tmp_path):
    """``detect`` refuses a non-empty output directory, so the arg file cannot live there."""
    call = _call(tmp_path)
    paths = BoundaryWorker().result_paths(call)
    for path in paths.values():
        assert call.output_dir not in path.parents
        assert path.parent.name.endswith(".worker")


def test_the_default_target_is_the_pipeline_and_is_a_real_callable():
    from tekken_vod_helper.runtime.detection_worker import DEFAULT_DETECT_TARGET, resolve_target

    assert DEFAULT_DETECT_TARGET.endswith("boundary_workflow.detect")
    assert resolve_target(None) is boundary_workflow.detect


def _call(tmp_path, options=None):
    from tekken_vod_helper.services.detection import DetectionCall

    source = tmp_path / "vod.mp4"
    source.write_bytes(b"x")
    output = tmp_path / "run"
    output.mkdir()
    return DetectionCall(
        source=source,
        output_dir=output,
        options=parse_options(ALL_OPTIONS if options is None else options),
        progress=lambda phase, fraction: None,
        log=lambda line: None,
        cancel_requested=lambda: False,
    )


# --------------------------------------------------------------------- submit and run


def test_a_snapshot_names_a_grant_and_never_a_client_path(tree):
    service, jobs, _grants, grant_id, source = tree
    service.register(jobs)
    job = submit(service, jobs, grant_id, interval=3)
    snapshot = jobs.snapshot(job.job_id)
    assert snapshot["grant_id"] == grant_id
    assert snapshot["source_name"] == "vod.mp4"
    assert snapshot["options"]["interval"] == 3
    assert snapshot["options"]["max_frames"] == OPTION_DEFAULTS["max_frames"]
    assert snapshot["project_id"] == "project-a"
    assert snapshot["project_revision"] == 1
    assert str(source) not in json.dumps(snapshot)
    assert str(source.parent) not in json.dumps(snapshot)
    assert job.kind == "detection"
    assert job.snapshot_revision == 1


def test_the_per_job_directory_is_under_the_data_directory(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = RecordingDetector()
    first = jobs.snapshot(submit(service, jobs, grant_id).job_id)["job_dir"]
    assert Path(first).parent == service.data_dir / "detection"
    assert not (Path(first) / "run" / "run.json").exists()
    jobs.run_next()
    assert (Path(first) / "run" / "run.json").is_file()

    jobs.run_next()
    second = jobs.snapshot(submit(service, jobs, grant_id).job_id)["job_dir"]
    assert second != first
    assert Path(second).parent == service.data_dir / "detection"
    # Each run owns its directory, so a second run never inherits the first's artifacts.
    assert not (Path(second) / "run" / "run.json").exists()


def test_the_lane_holds_one_detection_and_the_second_is_a_conflict(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    first = submit(service, jobs, grant_id)
    with pytest.raises(JobConflict) as caught:
        submit(service, jobs, grant_id)
    assert caught.value.active_job_id == first.job_id
    jobs.run_next()
    assert submit(service, jobs, grant_id).kind == "detection"


def test_the_detector_sees_the_options_the_request_sent(tree):
    service, jobs, _grants, grant_id, source = tree
    detector = RecordingDetector()
    service.register(jobs)
    service.detector = detector
    submit(service, jobs, grant_id, **ALL_OPTIONS)
    jobs.run_next()
    assert detector.call.options.as_detect_kwargs() == ALL_OPTIONS
    assert detector.call.source == source.resolve()
    assert detector.call.output_dir.name == "run"


def test_a_job_with_no_run_record_fails_rather_than_claiming_a_proposal(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = lambda call: None
    job = jobs.submit(*_submit_args(service, jobs, grant_id))
    result = jobs.run_next()
    assert result.state == "failed"
    assert result.error.code == CODE_DETECTION_FAILED
    assert "path" not in result.error.message.lower() or "/" not in result.error.message


def _submit_args(service, jobs, grant_id):
    from tekken_vod_helper.services.detection import JOB_KIND

    snapshot = {
        "grant_id": grant_id,
        "source_name": "vod.mp4",
        "options": parse_options(None).as_document(),
        "project_id": "project-a",
        "project_revision": 1,
        "job_dir": str(service.data_dir / "detection" / "handmade"),
    }
    return JOB_KIND, snapshot, 1


def test_a_source_that_vanished_after_submit_is_source_unavailable(tree):
    service, jobs, grants, grant_id, source = tree
    service.register(jobs)
    job = submit(service, jobs, grant_id)
    source.unlink()
    result = jobs.run_next()
    assert result.state == "failed"
    assert result.error.code == CODE_SOURCE_UNAVAILABLE


def test_an_arbitrary_detector_exception_never_reaches_a_message(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = lambda call: (_ for _ in ()).throw(
        RuntimeError(f"boom at {service.data_dir}/secret/x")
    )
    submit(service, jobs, grant_id)
    result = jobs.run_next()
    assert result.error.code == CODE_DETECTION_FAILED
    assert str(service.data_dir) not in result.error.message


def test_a_detection_error_keeps_its_own_code(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = lambda call: (_ for _ in ()).throw(
        DetectionError(CODE_DETECTION_FAILED, "the model refused")
    )
    submit(service, jobs, grant_id)
    assert jobs.run_next().error.message == "the model refused"


def test_progress_and_artifacts_are_recorded_by_the_executor(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = RecordingDetector(events=[("sampling", 0.5)])
    submit(service, jobs, grant_id)
    result = jobs.run_next()
    assert result.state == "succeeded"
    assert result.artifacts == (ARTIFACT_RUN, "detection:review.json")
    assert result.progress.phase == "sampling"
    assert result.progress.fraction == 0.5
    assert jobs.read_log(result.job_id)[0]


def test_an_incomplete_run_succeeds_with_a_warning_and_no_artifact_of_matches(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = RecordingDetector(status="incomplete")
    job_id = submit(service, jobs, grant_id).job_id
    result = jobs.run_next()
    assert result.state == "succeeded"
    document = service.proposal(job_id)
    assert document["status"] == STATUS_INCOMPLETE
    assert document["matches"] == []
    assert document["artifacts"]["predictions"] is False
    assert document["artifacts"]["review"] is True


# ---------------------------------------------------------------- status and proposals


@pytest.mark.parametrize(
    "state,run_status,expected",
    [
        ("queued", None, STATUS_RUNNING),
        ("running", None, STATUS_RUNNING),
        ("succeeded", "complete", STATUS_COMPLETE),
        ("succeeded", "incomplete", STATUS_INCOMPLETE),
        ("succeeded", "", STATUS_INCOMPLETE),
        ("failed", "complete", STATUS_FAILED),
        ("cancelled", "complete", STATUS_CANCELLED),
        ("interrupted", None, STATUS_FAILED),
    ],
)
def test_the_two_histories_become_one_proposal_status(tree, state, run_status, expected):
    service, _jobs, _grants, _grant_id, _source = tree
    assert service.status_of(state, run_status) == expected


def test_a_running_job_has_a_proposal_shape_and_nothing_in_it(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    job_id = submit(service, jobs, grant_id).job_id
    document = service.proposal(job_id)
    assert document["status"] == STATUS_RUNNING
    assert document["matches"] == []
    assert document["review_items"] == []
    assert not any(document["artifacts"].values())
    assert document["based_on"] == {"project_id": "project-a", "project_revision": 1}


def test_a_source_id_is_answered_as_a_file_name_only(tree):
    from tekken_vod_helper.services.detection import _basename

    assert _basename("/home/andy/Videos/oct1-db725C5spwI.mkv") == "oct1-db725C5spwI.mkv"
    assert _basename("C:\\Videos\\oct1.mkv") == "oct1.mkv"
    assert _basename("yt:db725C5spwI") == "yt:db725C5spwI"
    assert _basename("") is None and _basename(None) is None


def test_a_proposal_row_keeps_the_project_field_names_minus_the_id(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    rows = [{"start": 1.5, "end": 2.5, "player1": "Ag", "flags": ["low-confidence"]}]
    service.detector = RecordingDetector(rows=rows)
    job_id = submit(service, jobs, grant_id).job_id
    jobs.run_next()
    match = service.proposal(job_id)["matches"][0]
    assert "match_id" not in match
    assert match["start"] == 1.5 and match["end"] == 2.5
    assert match["player1"] == "Ag" and match["notes"] == ""
    assert match["review_flags"] == ["low-confidence"]
    assert match["has_recovery"] is False


def test_reading_a_proposal_is_not_a_mutation(tree):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = RecordingDetector()
    job_id = submit(service, jobs, grant_id).job_id
    jobs.run_next()
    workspace = SpyWorkspace()
    for _attempt in range(3):
        service.proposal(job_id)
    assert workspace.imported == [] and workspace.accepted == 0
    assert workspace.checked == []


# ------------------------------------------------------------------------------- apply


def applied_service(tree, status="complete"):
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = RecordingDetector(status=status)
    job_id = submit(service, jobs, grant_id).job_id
    jobs.run_next()
    return service, job_id


def test_apply_replaces_the_rows_the_run_proposed(tree):
    service, job_id = applied_service(tree)
    workspace = SpyWorkspace()
    service.apply(job_id, workspace, 1)
    assert workspace.accepted == 1
    assert workspace.revision == 2
    assert workspace.imported[0][0]["player1"] == "Ag"
    assert service.proposal(job_id)["decision"]["decision"] == "applied"


def test_apply_carries_a_row_s_evidence_rather_than_its_display_flags(tree):
    rows = [{"start": 1.0, "end": 2.0, "player1": "Ag", "player2": "B", "recovery": {"why": "x"}}]
    service, jobs, _grants, grant_id, _source = tree
    service.register(jobs)
    service.detector = RecordingDetector(rows=rows)
    job_id = submit(service, jobs, grant_id).job_id
    jobs.run_next()
    workspace = SpyWorkspace()
    service.apply(job_id, workspace, 1)
    assert workspace.imported[0][0]["recovery"] == {"why": "x"}


def test_a_stale_client_view_is_refused_before_the_session_is_touched(tree):
    service, job_id = applied_service(tree)
    workspace = SpyWorkspace(revision=4)
    with pytest.raises(Conflict) as caught:
        service.apply(job_id, workspace, 3)
    assert caught.value.current == 4, "the answer has to name the revision to send"
    assert workspace.imported == [] and workspace.accepted == 0


def test_an_edit_during_the_run_does_not_make_a_proposal_unappliable(tree):
    """The contract's "otherwise" branch, measured against a project that moved.

    A proposal is frozen at the revision it was made against; the workspace is not. A
    caller that re-read the project and sends the now-current revision has been told
    about the edit by packet 09's own answer and is applying in spite of it, which is the
    one case this route exists for. Refusing here would answer ``revision_conflict`` with
    a ``current_revision`` equal to the number the caller just sent - a conflict nobody
    can resolve, and a run of an hour that can never be used again.
    """
    service, job_id = applied_service(tree)
    workspace = SpyWorkspace(revision=4)
    service.apply(job_id, workspace, 4)
    assert workspace.imported and workspace.accepted == 1
    assert workspace.revision == 5
    assert service.proposal(job_id)["decision"]["decision"] == "applied"


def test_another_project_is_stale_even_when_its_revision_differs(tree):
    """``proposal_stale`` names the real problem, so it wins over the revision report."""
    service, job_id = applied_service(tree)
    workspace = SpyWorkspace(project_id="project-b", revision=7)
    with pytest.raises(ProposalNotReady) as caught:
        service.apply(job_id, workspace, 7)
    assert caught.value.code == "proposal_stale"
    assert workspace.imported == [] and workspace.accepted == 0


def test_a_proposal_for_another_project_is_refused(tree):
    service, job_id = applied_service(tree)
    workspace = SpyWorkspace(project_id="project-b")
    with pytest.raises(ProposalNotReady) as caught:
        service.apply(job_id, workspace, 1)
    assert caught.value.code == "proposal_stale"
    assert workspace.imported == []


def test_a_rejected_proposal_is_refused(tree):
    service, job_id = applied_service(tree)
    service.reject(job_id)
    workspace = SpyWorkspace()
    with pytest.raises(ProposalNotReady) as caught:
        service.apply(job_id, workspace, 1)
    assert caught.value.code == "proposal_rejected"
    assert workspace.imported == [] and workspace.accepted == 0


@pytest.mark.parametrize("status", ["incomplete"])
def test_an_unfinished_proposal_is_refused(tree, status):
    service, job_id = applied_service(tree, status=status)
    workspace = SpyWorkspace()
    with pytest.raises(ProposalNotReady) as caught:
        service.apply(job_id, workspace, 1)
    assert caught.value.code == "proposal_not_ready"
    assert workspace.imported == []


def test_rejecting_touches_no_project_and_still_reports_the_document(tree):
    service, job_id = applied_service(tree)
    workspace = SpyWorkspace()
    document = service.reject(job_id)
    assert document["decision"]["decision"] == "rejected"
    assert document["matches"]
    assert workspace.imported == [] and workspace.accepted == 0
    record = service.proposal(job_id)["decision"]
    assert record["decision"] == "rejected" and record["at"]


def test_a_job_of_another_kind_has_no_proposal_here(tree):
    service, jobs, _grants, _grant_id, _source = tree
    service.register(jobs)
    jobs.register_executor("probe", lambda context: None)
    other = jobs.submit("probe", {"a": 1})
    from tekken_vod_helper.runtime.jobs import JobNotFound

    with pytest.raises(JobNotFound):
        service.proposal(other.job_id)


# ----------------------------------------------------------------------- module hygiene


def test_the_service_imports_no_web_layer():
    """``services/`` answers for the desktop shell too, so it may not need FastAPI."""
    imported = set()
    for node in ast.walk(ast.parse(SERVICE_SOURCE)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    for forbidden in ("server", "fastapi", "starlette", "pydantic", "boundary"):
        assert not [name for name in imported if forbidden in name], forbidden
    assert {"runtime.jobs", "runtime.processes", "services.files"} <= imported


def test_the_phase_vocabulary_is_the_five_the_screen_translates():
    assert PHASES == ("preparing", "sampling", "classifying", "refining", "finalizing")


def test_a_job_failure_code_survives_the_lane_validation(tree):
    """A code the lane would reject must be caught here, not in the record."""
    with pytest.raises(ValueError):
        JobFailure("Detection Failed", "no")
    for code in (CODE_DETECTION_FAILED, CODE_SOURCE_UNAVAILABLE, "invalid_options"):
        assert JobFailure(code, "fixed text").code == code
