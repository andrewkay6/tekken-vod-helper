"""Packet 14 — export planning and the artifact service.

Everything here drives :mod:`tekken_vod_helper.services.exports` and
:mod:`tekken_vod_helper.services.upload_text` directly: no widgets, no controller, no Tk.
The legacy controller's own parity is a separate witness — ``tests/test_app_export_jobs.py``,
``tests/test_cut_receipt.py`` and the subprocess driver behind
``tests/test_migration_fixtures.py`` all still run against ``app.py``, which now delegates here.

The contract these checks hold to:

* The golden export tree at ``tests/fixtures/migration/golden_export`` is matched byte-for-byte
  for every artifact the service can reproduce: the upload IDs, ``title.txt``,
  ``description.txt``, ``youtube.json``, ``match.json`` and ``_youtube_uploads/manifest.json``.
  The spec literals come from ``tests/test_migration_fixtures.py`` (packet 00), the module that
  independently specifies them, so this file cannot drift by re-deriving an expectation from the
  implementation under test.
* Ends come from ``boundary_review.export_plan`` and nowhere else: a duration cap, a fallback to
  the next start, a fallback to the end of the tape, and a hold all arrive as the plan makes them.
* ``held`` means not cut. A held clip is absent from the jobs and the manifest's ``entries`` and
  present in its ``held`` with its reasons.
* ``metadata_only`` writes every file an export writes except the clip, and never calls the
  slicer; a real cut writes ``<clip>.cut-receipt.json`` next to the clip it describes.
* The media and imaging work is injected (``slicer``, ``thumbnail_maker``, ``runner``) so no
  ordinary test touches FFmpeg.
* Both modules import with Tk, VLC, customtkinter, ``PIL.ImageTk`` and the HTTP stack blocked,
  never reach ``app`` or ``server``, and hold no module-level mutable state.
"""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "tests") not in sys.path:
    # The packet 00 spec module is imported by name, exactly as
    # tests/_legacy_controller_subprocess.py imports it.
    sys.path.insert(0, str(REPO_ROOT / "tests"))

import test_migration_fixtures as spec  # noqa: E402  (the independently specified literals)
from tekken_vod_helper import boundary_review_flow
from tekken_vod_helper.models import (
    DEFAULT_DESCRIPTION_BOILERPLATE,
    ExportJob,
    MatchSegment,
    ProjectState,
)
from tekken_vod_helper.services import exports as exports_module
from tekken_vod_helper.services import upload_text as upload_text_module
from tekken_vod_helper.services.exports import (
    YOUTUBE_MANIFEST_FILENAME,
    YOUTUBE_UPLOAD_DIRNAME,
    build_export_plan,
    cut_receipt_path,
    execute_export,
    format_held_clip_report,
    plan_export_jobs,
    write_cut_receipt,
    write_export_artifacts,
    write_match_metadata,
    write_upload_sidecars,
    write_youtube_manifest,
    write_youtube_metadata,
)
from tekken_vod_helper.services.upload_text import (
    upload_description,
    upload_title,
    youtube_metadata_payload,
    youtube_upload_id,
)

LEGACY_PROJECT = REPO_ROOT / "tests" / "fixtures" / "migration" / "legacy_project.tvh.json"

#: The GUI dependencies a headless service import must never need (the same list as
#: tests/services/test_projects.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: a service has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")


def _legacy_state() -> ProjectState:
    """A fresh copy of the representative legacy project.

    Fresh per call on purpose: building the plan through the review panel projects its reading
    onto the segments, and a test must not inherit another test's projection.
    """
    return ProjectState.from_dict(json.loads(LEGACY_PROJECT.read_text(encoding="utf-8")))


def _golden_plan(state: ProjectState) -> dict:
    """The plan the legacy controller builds: the reviewer's own project view.

    The panel is what projects ``review`` onto every row, and a planned export writes that
    reading into each ``match.json``, so byte-parity with the golden tree needs the same input
    the controller passes — not the raw rows.
    """
    return build_export_plan(state, review_project=boundary_review_flow.ReviewFlow(state).project())


def _translated(path: Path, root: Path) -> bytes:
    """A generated file's bytes with the temporary export root renamed to the fixture root.

    The golden tree records the machine it was produced on (``C:/exports/basement-brawl-7``);
    only that prefix is translated, so every other byte, including key order and the trailing
    newline, has to match on its own.
    """
    return path.read_bytes().replace(str(root).encode("utf-8"), spec.VIRTUAL_ROOT.encode("utf-8"))


def _open_for_write(job: ExportJob) -> ExportJob:
    """Create the match folder a writer expects, the way the legacy worker does.

    The sidecar writers deliberately do not make directories: in both the controller and
    :func:`execute_export` the folders are created first, so a writer that failed on a missing
    one is reporting a caller bug rather than a filesystem one.
    """
    Path(job.metadata_path).parent.mkdir(parents=True, exist_ok=True)
    return job


class FakeSlicer:
    """A stand-in for ``slice_clip`` that records calls and never runs a tool."""

    def __init__(self, receipt=None):
        self.calls = []
        self.receipt = {"requested_bounds_seconds": {"start": 10.0, "end": 90.0, "duration": 80.0},
                        "requested_cut_mode": "stream-copy",
                        "effective_cut_mode": "stream-copy",
                        "delivered_source_range_verified": False} if receipt is None else receipt

    def __call__(self, video_path, start, end, output_path, ffmpeg_path, reencode, **kwargs):
        self.calls.append({"video_path": video_path, "start": start, "end": end,
                           "output_path": output_path, "ffmpeg_path": ffmpeg_path,
                           "reencode": reencode, **kwargs})
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"not a real clip")
        return self.receipt


def fake_thumbnail(payload: str = "thumbnail"):
    """A ``make_thumbnail`` stand-in that writes a placeholder and records its call shape."""
    calls = []

    def make(*args, **kwargs):
        calls.append((args, kwargs))
        Path(args[4]).parent.mkdir(parents=True, exist_ok=True)
        Path(args[4]).write_text(payload, encoding="utf-8")

    make.calls = calls
    return make


class RaisingSlicer:
    """Proves a metadata-only export never reaches the media layer."""

    def __call__(self, *args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("metadata-only export must not cut a clip")


# --------------------------------------------------------------------- golden byte parity


def test_golden_upload_ids_and_clip_names_match_the_service():
    state = _legacy_state()
    jobs = plan_export_jobs(state, spec.VIRTUAL_ROOT, plan=_golden_plan(state)).jobs

    assert [job.upload_id for job in jobs] == [row["upload_id"] for row in spec.EXPECTED_JOBS]
    assert [Path(job.clip_path).name for job in jobs] == [row["clip_name"] for row in spec.EXPECTED_JOBS]
    assert [job.folder_name for job in jobs] == [row["folder_name"] for row in spec.EXPECTED_JOBS]
    assert [(job.start, job.end) for job in jobs] == [(row["start"], row["end"]) for row in spec.EXPECTED_JOBS]
    # The digest is the legacy SHA-1 over the whole planned row, not a value this file invents.
    for job, expected, basis in zip(jobs, spec.EXPECTED_JOBS, spec.EXPECTED_UPLOAD_ID_BASIS):
        import hashlib

        digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:6]
        assert job.upload_id == "tvh-{:03d}-{}".format(expected["index"], digest)
        assert youtube_upload_id(state.event_name, job.match, expected["index"], job.end) == job.upload_id


def test_golden_titles_and_descriptions_match_byte_for_byte(tmp_path):
    state = _legacy_state()
    jobs = plan_export_jobs(state, tmp_path, plan=_golden_plan(state)).jobs
    assert len(jobs) == len(spec.EXPECTED_JOBS)

    for job, expected in zip(jobs, spec.EXPECTED_JOBS):
        golden = spec.GOLDEN_EXPORT / expected["folder_name"]
        _open_for_write(job)
        write_upload_sidecars(state.event_name, job, boilerplate=state.description_boilerplate)

        assert Path(job.title_path).read_bytes() == (golden / "title.txt").read_bytes(), expected["index"]
        assert Path(job.description_path).read_bytes() == (golden / "description.txt").read_bytes()
        assert Path(job.title_path).read_text(encoding="utf-8") == expected["title"] + "\n"
    # The description is the built-in community text: the fixture leaves the boilerplate blank.
    assert (jobs[0] and Path(jobs[0].description_path).read_text(encoding="utf-8")
            == DEFAULT_DESCRIPTION_BOILERPLATE + "\n")


def test_golden_shortened_title_is_the_one_over_the_limit():
    state = _legacy_state()
    long_row = state.sorted_matches()[2]

    title = upload_title(state.event_name, long_row)

    assert len(title) <= 100
    assert title.endswith(" - Basement Brawl #7")
    assert "CAF\u00c9" not in title
    assert title + "\n" == (spec.GOLDEN_EXPORT / spec.EXPECTED_JOBS[2]["folder_name"]
                            / "title.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("event_name,players,round_name", [
    ("Basement Brawl #7 (CAF\u00c9 EDITION)", ("Ag", "CrispyBacon"), "Winners Round 1"),
    ("Basement Brawl #7 (CAF\u00c9 EDITION)", ("PWDDA | Ariz", "derpingtoast"), "Winners Quarter-Final"),
    ("Basement Brawl #7", ("Alice", "Bob"), ""),
    ("A Very Long Community Tournament Name Indeed - Spring Split", ("Player With An Enormous Handle",
                                                                     "Another Enormous Handle Here"),
     "Losers Round 2"),
    ("", ("Alice", "Bob"), "Grand Final"),
    ("Basement Brawl #7 (CAF\u00c9 EDITION)", ("", ""), ""),
])
def test_title_shortening_still_matches_the_youtube_client(event_name, players, round_name):
    """The service restates the shortening rule, so it may not drift from the client's copy."""
    from tekken_vod_helper import youtube_client

    match = MatchSegment(start=1.0, end=2.0, player1=players[0], player2=players[1],
                         character1="Jin", character2="Nina", round_name=round_name)
    parts = ["{} ({}) vs {} ({})".format(players[0] or "Player 1", "Jin", players[1] or "Player 2", "Nina")]
    if round_name:
        parts.append(round_name)
    if event_name:
        parts.append(event_name)

    assert upload_title(event_name, match) == youtube_client.fit_video_title(" - ".join(parts), event_name)


def test_golden_youtube_payload_matches_byte_for_byte():
    state = _legacy_state()
    jobs = plan_export_jobs(state, spec.VIRTUAL_ROOT, plan=_golden_plan(state)).jobs

    for job, expected in zip(jobs, spec.EXPECTED_JOBS):
        title = upload_title(state.event_name, job.match)
        description = upload_description(state.event_name, job, boilerplate=state.description_boilerplate)
        serialised = (json.dumps(youtube_metadata_payload(state.event_name, job, title, description),
                                 indent=2) + "\n").encode("utf-8")

        assert serialised == (spec.GOLDEN_EXPORT / expected["folder_name"]
                              / "youtube.json").read_bytes(), expected["index"]


def test_golden_match_json_matches_byte_for_byte(tmp_path):
    state = _legacy_state()
    root = tmp_path / "export"
    jobs = plan_export_jobs(state, root, plan=_golden_plan(state)).jobs

    for job, expected in zip(jobs, spec.EXPECTED_JOBS):
        _open_for_write(job)
        written = write_match_metadata(state.event_name, job)

        assert written == Path(job.metadata_path)
        assert _translated(written, root) == (spec.GOLDEN_EXPORT / expected["folder_name"]
                                              / "match.json").read_bytes(), expected["index"]
        payload = json.loads(written.read_text(encoding="utf-8"))
        # Planning an export projects the review reading onto the row, and the row is what
        # match.json carries; a bare plan would write the row without it.
        assert payload["review"] == {"orientation": "observed", "decisions": []}


def test_golden_manifest_matches_byte_for_byte(tmp_path):
    state = _legacy_state()
    root = tmp_path / "export"
    plan = _golden_plan(state)
    jobs = plan_export_jobs(state, root, plan=plan).jobs

    manifest_path = write_youtube_manifest(jobs, root, plan=plan)

    assert manifest_path == root / YOUTUBE_UPLOAD_DIRNAME / YOUTUBE_MANIFEST_FILENAME
    assert _translated(manifest_path, root) == (spec.GOLDEN_EXPORT / YOUTUBE_UPLOAD_DIRNAME
                                                / YOUTUBE_MANIFEST_FILENAME).read_bytes()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    spec._assert_manifest_plan_summary(manifest)


def test_manifest_without_a_plan_keeps_only_the_three_original_fields(tmp_path):
    state = _legacy_state()
    jobs = plan_export_jobs(state, tmp_path).jobs

    manifest_path = write_youtube_manifest(jobs, tmp_path)

    assert set(json.loads(manifest_path.read_text(encoding="utf-8"))) == {
        "version", "upload_directory", "entries"}


# ---------------------------------------------------------------------- planning rules


def test_unmarked_ends_fall_back_to_the_next_start_then_the_duration():
    state = ProjectState(video_path="tournament.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, player1="Alice", player2="Bob"),
        MatchSegment(start=120.0, player1="Carol", player2="Dave"),
    ])

    jobs = plan_export_jobs(state, "out").jobs

    assert [(job.start, job.end) for job in jobs] == [(10.0, 120.0), (120.0, 600.0)]
    assert [job.index for job in jobs] == [1, 2]


def test_an_end_past_the_recording_is_capped_by_the_plan_and_held():
    """The cap is the plan's, and a capped clip is a clip a person has to look at first."""
    state = ProjectState(video_path="tournament.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, end=700.0, player1="Alice", player2="Bob"),
    ])

    plan = build_export_plan(state)
    result = plan_export_jobs(state, "out", plan=plan)

    assert plan["clips"][0]["end"] == 600.0
    assert plan["clips"][0]["held"] is True
    assert result.jobs == ()
    assert "Clip 1 at 00:00:10.000 is held:" in result.held_report


def test_a_recovered_row_with_no_end_is_held_rather_than_closed_at_the_tape_end():
    state = ProjectState(video_path="tournament.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, player1="Alice", player2="Bob"),
        MatchSegment(start=100.0, player1="C", player2="D", recovery={"clip_end_at": None}),
    ])

    result = plan_export_jobs(state, "out")

    assert [job.index for job in result.jobs] == [1]
    assert result.plan["held"][0]["index"] == 1
    assert [row["index"] for row in result.plan["held"]] == [1]


def test_an_out_of_range_clip_is_skipped_and_logged():
    """The skip branch stays reachable: a plan caller hands over is obeyed, not re-checked.

    ``export_plan`` holds an end that is not after its start, so the only way this branch runs
    is a caller passing a plan it built itself -- which is exactly when a word in the log is
    worth more than a missing folder.
    """
    state = ProjectState(video_path="tournament.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, player1="Alice", player2="Bob"),
        MatchSegment(start=120.0, player1="Carol", player2="Dave"),
        MatchSegment(start=200.0, player1="Eve", player2="Frank"),
    ])
    plan = {"clips": [
        {"index": 0, "start": 10.0, "end": None, "held": False, "reasons": [], "review_kind": None},
        {"index": 1, "start": 120.0, "end": 120.0, "held": False, "reasons": [], "review_kind": None},
        {"index": 2, "start": 200.0, "end": 300.0, "held": False, "reasons": [], "review_kind": None},
    ], "held": [], "unplaced_play": [], "counts": {}}
    lines = []

    result = plan_export_jobs(state, "out", plan=plan, logger=lines.append)

    assert [job.index for job in result.jobs] == [3]
    assert lines == ["Skipping match 1: the plan gives no end after the start.",
                     "Skipping match 2: the plan gives no end after the start."]
    assert result.held_report == ""


def test_held_clip_report_names_holds_and_unclaimed_footage_in_the_app_words():
    plan = {"held": [{"index": 1, "start": 100.0, "end": None,
                      "reasons": ["no conclusion evidence", "nothing to close it"]}],
            "unplaced_play": [{"from": 0.0, "to": 10.5, "seconds": 10.5}]}

    report = format_held_clip_report(plan)

    assert report == ("Clip 2 at 00:01:40.000 is held: no conclusion evidence; nothing to close it\n"
                      "Uncovered footage 0.000-10.500 (10.5 s) that no clip claims")
    assert format_held_clip_report({"held": [], "unplaced_play": []}) == ""
    # A hold with no reasons at all still says why it is a hold.
    assert format_held_clip_report({"held": [{"index": 0, "start": None, "reasons": []}],
                                    "unplaced_play": []}) == "Clip 1 at 00:00:00.000 is held: unresolved boundary"


def test_folder_and_clip_names_survive_a_blank_row():
    """A row with no names still gets the numbered folder and an ID-shaped clip name."""
    state = ProjectState(video_path="vod.mkv", duration=300.0, matches=[MatchSegment(start=5.0)])

    job = plan_export_jobs(state, "out").jobs[0]

    assert job.folder_name == "01_Player1_vs_Player2"
    assert job.upload_id.startswith("tvh-001-")
    assert Path(job.clip_path).parent == Path("out") / YOUTUBE_UPLOAD_DIRNAME
    assert Path(job.clip_path).name.startswith(job.upload_id + "__")
    assert Path(job.thumbnail_path).name == "thumbnail.jpg"
    assert Path(job.metadata_path).name == "match.json"
    assert Path(job.youtube_metadata_path).name == "youtube.json"
    assert Path(job.title_path).name == "title.txt"
    assert Path(job.description_path).name == "description.txt"


def test_planning_never_touches_the_filesystem(tmp_path):
    """Paths are data until a writer is called: planning an export must not create anything."""
    state = _legacy_state()
    root = tmp_path / "not-created-yet"

    result = plan_export_jobs(state, root)

    assert not root.exists()
    assert len(result.jobs) == 5


# --------------------------------------------------------------------- writing an export


def test_metadata_only_export_writes_every_artifact_and_never_cuts(tmp_path):
    state = ProjectState(video_path="vod.mkv", duration=600.0, event_name="Basement Brawl #7",
                         matches=[
                             MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob",
                                          character1="Jin", character2="Nina"),
                             MatchSegment(start=100.0, player1="C", player2="D",
                                          recovery={"clip_end_at": None}),
                         ])
    root = tmp_path / "out"
    plan = build_export_plan(state)
    jobs = plan_export_jobs(state, root, plan=plan).jobs
    thumbnailer = fake_thumbnail()

    manifest_path = execute_export(state, jobs, root, metadata_only=True,
                                   plan=plan, slicer=RaisingSlicer(), thumbnail_maker=thumbnailer)

    assert manifest_path == root / YOUTUBE_UPLOAD_DIRNAME / YOUTUBE_MANIFEST_FILENAME
    folder = root / jobs[0].folder_name
    assert folder.is_dir()
    assert (folder / "thumbnail.jpg").read_text(encoding="utf-8") == "thumbnail"
    for name in ("match.json", "title.txt", "description.txt", "youtube.json"):
        assert (folder / name).is_file(), name
    assert not list(root.rglob("*.mp4")), "a metadata-only export cut a clip"
    assert len(thumbnailer.calls) == 1

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(manifest) == {"version", "upload_directory", "entries", "held", "unplaced_play",
                             "review_counts"}
    assert [entry["upload_id"] for entry in manifest["entries"]] == [job.upload_id for job in jobs]
    assert [row["match_index"] for row in manifest["held"]] == [2]
    assert "no conclusion evidence" in manifest["held"][0]["reasons"][0]
    assert manifest["review_counts"] == plan["counts"]
    assert manifest["unplaced_play"] == plan["unplaced_play"]
    # The held clip still has no folder of its own: nothing was written for it.
    assert not (root / "02_C_vs_D").exists()


def test_metadata_only_export_logs_what_it_is_doing(tmp_path):
    state = ProjectState(video_path="vod.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob")])
    root = tmp_path / "out"
    jobs = plan_export_jobs(state, root).jobs
    lines = []

    execute_export(state, jobs, root, metadata_only=True, logger=lines.append,
                   slicer=RaisingSlicer(), thumbnail_maker=fake_thumbnail())

    assert lines[0] == "Generating metadata for match 1."
    assert any("Metadata written:" in line for line in lines)
    assert any("Upload text written:" in line for line in lines)
    assert lines[-1].startswith("YouTube upload manifest written:")


def test_full_export_cuts_through_the_injected_slicer_and_records_the_receipt(tmp_path):
    state = ProjectState(video_path="master.mkv", duration=600.0, ffmpeg_path="/tools/ffmpeg",
                         ffprobe_path="/tools/ffprobe", reencode=True, matches=[
                             MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob")])
    root = tmp_path / "out"
    jobs = plan_export_jobs(state, root).jobs
    slicer = FakeSlicer()
    thumbnailer = fake_thumbnail()

    manifest_path = execute_export(state, jobs, root, portrait_dir=str(tmp_path / "portraits"),
                                   slicer=slicer, thumbnail_maker=thumbnailer)

    assert len(slicer.calls) == 1
    call = slicer.calls[0]
    assert (call["video_path"], call["start"], call["end"]) == ("master.mkv", 10.0, 90.0)
    assert call["output_path"] == jobs[0].clip_path
    assert (call["ffmpeg_path"], call["reencode"]) == ("/tools/ffmpeg", True)
    assert call["ffprobe_path"] == "/tools/ffprobe"
    assert "runner" not in call, "a caller with no runner must not inject one"
    assert "Thumbnail written" not in str(call)

    receipt_path = cut_receipt_path(jobs[0])
    clip = Path(jobs[0].clip_path)
    assert receipt_path == clip.with_name(clip.stem + ".cut-receipt.json")
    assert receipt_path.parent == root / YOUTUBE_UPLOAD_DIRNAME
    assert receipt_path.is_file()
    assert json.loads(receipt_path.read_text(encoding="utf-8")) == slicer.receipt
    assert clip.is_file()
    assert (root / jobs[0].folder_name / "match.json").is_file()
    assert manifest_path.is_file()
    assert thumbnailer.calls[0][1]["background_path"] == state.thumbnail_background_path


def test_full_export_forwards_an_owned_process_runner(tmp_path):
    """Packet 11's runner reaches the slicer, and only when the caller has one."""
    class Runner:
        pass

    state = ProjectState(video_path="master.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob")])
    root = tmp_path / "out"
    jobs = plan_export_jobs(state, root).jobs
    slicer = FakeSlicer()
    runner = Runner()

    execute_export(state, jobs, root, slicer=slicer, thumbnail_maker=fake_thumbnail(), runner=runner)

    assert slicer.calls[0]["runner"] is runner


def test_write_export_artifacts_passes_the_legacy_thumbnail_call_shape(tmp_path):
    state = ProjectState(video_path="vod.mkv", event_name="Event", ffmpeg_path="/usr/bin/ffmpeg",
                         thumbnail_background_path=str(tmp_path / "bg.jpg"))
    match = MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob", character1="Jin")
    job = _job_for(tmp_path, match)
    thumbnailer = fake_thumbnail()

    write_export_artifacts(state, job, portrait_dir=str(tmp_path / "portraits"),
                           thumbnail_maker=thumbnailer)

    args, kwargs = thumbnailer.calls[0]
    assert args == ("vod.mkv", match, 10.0, 90.0, job.thumbnail_path, str(tmp_path / "portraits"),
                    "/usr/bin/ffmpeg")
    assert kwargs == {"event_name": "Event", "background_path": str(tmp_path / "bg.jpg"),
                      "logger": None}
    assert Path(job.metadata_path).is_file()
    assert Path(job.title_path).is_file()


def test_an_unwritable_cut_receipt_is_logged_and_loses_nothing(tmp_path):
    state = ProjectState(video_path="vod.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob")])
    root = tmp_path / "out"
    job = plan_export_jobs(state, root).jobs[0]
    cut_receipt_path(job).parent.mkdir(parents=True, exist_ok=True)
    cut_receipt_path(job).mkdir()  # the receipt path exists as a directory
    lines = []

    assert write_cut_receipt(job, {"requested_cut_mode": "stream-copy"}, logger=lines.append) is None

    assert any("Could not write cut receipt for" in line for line in lines), lines


def test_a_receipt_from_an_older_slicer_writes_no_file(tmp_path):
    job = _job_for(tmp_path, MatchSegment(start=10.0, end=90.0))

    assert write_cut_receipt(job, None) is None
    assert not cut_receipt_path(job).exists()


def test_write_upload_sidecars_returns_the_three_paths(tmp_path):
    state = ProjectState(event_name="Friday Night Tekken", description_boilerplate="Follow us: https://example.test")
    match = MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob",
                         character1="Jin", character2="King", round_name="Winners Finals")
    job = _open_for_write(_job_for(tmp_path, match))
    lines = []

    title_path, description_path, youtube_path = write_upload_sidecars(
        state.event_name, job, boilerplate=state.description_boilerplate, logger=lines.append)

    assert title_path.read_text(encoding="utf-8") == (
        "Alice (Jin) vs Bob (King) - Winners Finals - Friday Night Tekken\n")
    assert description_path.read_text(encoding="utf-8") == "Follow us: https://example.test\n"
    assert json.loads(youtube_path.read_text(encoding="utf-8"))["title"] == (
        "Alice (Jin) vs Bob (King) - Winners Finals - Friday Night Tekken")
    assert lines == ["Upload text written: {}, {}".format(job.title_path, job.description_path)]
    # A blank boilerplate falls back to the built-in community text, as the controller's does.
    blank = _open_for_write(_job_for(tmp_path / "blank", match))
    write_upload_sidecars(state.event_name, blank, boilerplate="   ")
    assert Path(blank.description_path).read_text(encoding="utf-8") == DEFAULT_DESCRIPTION_BOILERPLATE + "\n"
    assert Path(blank.title_path).read_bytes().endswith(b"\n")
    assert not Path(blank.title_path).read_bytes().endswith(b"\r\n")


def test_write_youtube_metadata_is_the_payload_serialised_with_one_trailing_newline(tmp_path):
    job = _open_for_write(_job_for(tmp_path, MatchSegment(start=10.0, end=90.0, player1="A", player2="B")))

    written = write_youtube_metadata("Event", job, "Title", "Description")

    raw = written.read_bytes()
    assert raw.endswith(b"\n") and not raw.endswith(b"\n\n")
    assert json.loads(raw)["description"] == "Description"
    assert json.loads(raw)["event_name"] == "Event"


def test_execute_export_creates_the_root_and_lists_clips_flat_in_the_upload_folder(tmp_path):
    state = ProjectState(video_path="vod.mkv", duration=600.0, matches=[
        MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob"),
        MatchSegment(start=120.0, end=200.0, player1="Carol", player2="Dave"),
    ])
    root = tmp_path / "deep" / "export"
    jobs = plan_export_jobs(state, root).jobs

    execute_export(state, jobs, root, slicer=FakeSlicer(), thumbnail_maker=fake_thumbnail())

    upload_root = root / YOUTUBE_UPLOAD_DIRNAME
    assert sorted(path.name for path in upload_root.iterdir()) == sorted(
        [Path(job.clip_path).name for job in jobs]
        + [str(cut_receipt_path(job).name) for job in jobs]
        + [YOUTUBE_MANIFEST_FILENAME])
    for job in jobs:
        assert (root / job.folder_name / "thumbnail.jpg").is_file()
        assert not list((root / job.folder_name).glob("*.mp4"))


# ------------------------------------------------------------------ portrait fallback


def test_thumbnail_falls_back_cleanly_when_there_are_no_portraits(tmp_path):
    """``make_thumbnail`` with an unset or missing portrait directory draws, and does not raise."""
    image = pytest.importorskip("PIL.Image")
    state = ProjectState(video_path="vod.mkv", event_name="Basement Brawl #7", duration=600.0, matches=[
        MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob",
                     character1="Jin", character2="Nina")])
    job = plan_export_jobs(state, tmp_path / "out").jobs[0]

    execute_export(state, [job], tmp_path / "out", metadata_only=True, portrait_dir="")
    Path(job.thumbnail_path).read_bytes()  # first render: portrait_dir defaults to ""
    second = plan_export_jobs(state, tmp_path / "out2").jobs[0]
    execute_export(state, [second], tmp_path / "out2", metadata_only=True,
                   portrait_dir=str(tmp_path / "no-such-portrait-dir"))

    for path in (job.thumbnail_path, second.thumbnail_path):
        with image.open(path) as rendered:
            assert rendered.format == "JPEG"
            assert rendered.size == (1280, 720)
            assert Path(path).stat().st_size > 0
        assert Path(job.metadata_path).is_file()


def test_thumbnail_renders_over_a_background_file(tmp_path):
    image = pytest.importorskip("PIL.Image")
    background = tmp_path / "bg.jpg"
    image.new("RGB", (1280, 720), (24, 36, 52)).save(background)
    state = ProjectState(video_path="vod.mkv", event_name="Event", duration=600.0,
                         thumbnail_background_path=str(background), matches=[
                             MatchSegment(start=10.0, end=90.0, player1="Alice", player2="Bob")])
    job = plan_export_jobs(state, tmp_path / "out").jobs[0]

    execute_export(state, [job], tmp_path / "out", metadata_only=True)

    with image.open(job.thumbnail_path) as rendered:
        assert rendered.format == "JPEG"
    assert json.loads(Path(job.metadata_path).read_text(encoding="utf-8"))["upload_id"] == job.upload_id


# --------------------------------------------------------------------- import boundary


def _run_blocked(body: str, blocked: tuple) -> subprocess.CompletedProcess:
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/services/test_exports.py: " + name)
        return None


sys.meta_path.insert(0, _DependencyBlocker(%r))
""" % (list(blocked),)
    return subprocess.run(
        [sys.executable, "-c", source + "\n" + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _assert_ok(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


_USE_THE_SERVICES = """
import importlib, json, sys, tempfile
from pathlib import Path

exports = importlib.import_module('tekken_vod_helper.services.exports')
upload_text = importlib.import_module('tekken_vod_helper.services.upload_text')
from tekken_vod_helper.models import MatchSegment, ProjectState

state = ProjectState(video_path='vod.mkv', event_name='Basement Brawl #7', duration=600.0, matches=[
    MatchSegment(start=10.0, end=90.0, player1='Alice', player2='Bob'),
    MatchSegment(start=100.0, player1='C', player2='D', recovery={'clip_end_at': None}),
])

class NoSlicer:
    def __call__(self, *args, **kwargs):
        raise AssertionError('the media layer must not run here')

def fake_thumbnail(*args, **kwargs):
    Path(args[4]).parent.mkdir(parents=True, exist_ok=True)
    Path(args[4]).write_text('thumbnail', encoding='utf-8')

with tempfile.TemporaryDirectory() as raw:
    root = Path(raw) / 'out'
    plan = exports.build_export_plan(state)
    result = exports.plan_export_jobs(state, root, plan=plan)
    assert [job.index for job in result.jobs] == [1], result.jobs
    assert 'Clip 2 at' in result.held_report
    manifest = exports.execute_export(state, list(result.jobs), root, metadata_only=True,
                                      plan=plan, slicer=NoSlicer(), thumbnail_maker=fake_thumbnail)
    payload = json.loads(manifest.read_text(encoding='utf-8'))
    assert set(payload) == {'version', 'upload_directory', 'entries', 'held', 'unplaced_play',
                            'review_counts'}, sorted(payload)
    assert payload['held'][0]['match_index'] == 2
    assert (root / result.jobs[0].folder_name / 'match.json').is_file()
    written = exports.write_cut_receipt(result.jobs[0], {'requested_cut_mode': 'stream-copy'})
    assert written.name.endswith('.cut-receipt.json') and written.is_file()
    assert upload_text.upload_title(state.event_name, state.matches[0])
    assert upload_text.youtube_upload_id(state.event_name, state.matches[0], 1, 90.0).startswith('tvh-001-')

for forbidden in ('tkinter', 'customtkinter', 'vlc', 'PIL.ImageTk'):
    assert forbidden not in sys.modules, forbidden
assert 'tekken_vod_helper.app' not in sys.modules, sorted(
    name for name in sys.modules if name.startswith('tekken_vod_helper'))
assert 'tekken_vod_helper.server' not in sys.modules, sorted(
    name for name in sys.modules if name.startswith('tekken_vod_helper'))
print('OK')
"""


def test_the_services_import_with_gui_dependencies_blocked():
    _assert_ok(_run_blocked(_USE_THE_SERVICES, BLOCKED_GUI))


def test_the_services_need_no_http_layer_or_legacy_controller():
    _assert_ok(_run_blocked(_USE_THE_SERVICES, BLOCKED_WEB + BLOCKED_GUI))


def _source_of(module) -> str:
    """A module's text, with the byte-order mark ``app.py`` carries removed."""
    return Path(module.__file__).read_text(encoding="utf-8-sig")


def _imported_names(path_or_module) -> tuple:
    """``(modules, names)`` for a module: what it imported, and what it took from each.

    ``from tekken_vod_helper import app`` and ``import tekken_vod_helper.app`` have to be
    distinguishable from the harmless ``import tekken_vod_helper``, so the two halves of an
    import statement are returned apart and checked apart.
    """
    source = path_or_module if isinstance(path_or_module, str) else _source_of(path_or_module)
    tree = ast.parse(source)
    modules = set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a service uses an absolute import, not a relative one"
            if node.module:
                modules.add(node.module)
                for alias in node.names:
                    names.add("{}.{}".format(node.module, alias.name))
    return modules, names


def _reached_controller_or_http_layer(source: str) -> bool:
    """Whether a module body names the legacy controller or the HTTP layer as an import."""
    _modules, names = _imported_names(source)
    return any(len(parts := name.split(".")) > 1 and parts[0] == "tekken_vod_helper"
               and parts[1] in ("app", "server")
               for name in names)


def test_upload_text_imports_only_the_standard_library_models_and_util():
    imported, _names = _imported_names(_source_of(upload_text_module))

    allowed = {
        "__future__",
        "hashlib",
        "re",
        "pathlib",
        "typing",
        "tekken_vod_helper",
        "tekken_vod_helper.models",
        "tekken_vod_helper.util",
    }
    assert sorted(imported - allowed) == []
    assert "tekken_vod_helper.models" in imported
    assert "tekken_vod_helper.util" in imported


def test_exports_imports_only_headless_helpers_and_never_the_controller():
    imported, names = _imported_names(_source_of(exports_module))

    allowed = {
        "__future__",
        "dataclasses",
        "json",
        "pathlib",
        "typing",
        "tekken_vod_helper",
        "tekken_vod_helper.boundary_review",
        "tekken_vod_helper.ffmpeg_tools",
        "tekken_vod_helper.models",
        "tekken_vod_helper.services",
        "tekken_vod_helper.services.upload_text",
        "tekken_vod_helper.thumbnails",
        "tekken_vod_helper.util",
    }
    assert sorted(imported - allowed) == []
    for module in (exports_module, upload_text_module):
        source = _source_of(module)
        assert not _reached_controller_or_http_layer(source), module.__name__
        _modules, taken = _imported_names(source)
        assert not any(name.split(".")[0] in ("tkinter", "vlc", "customtkinter", "PIL")
                       for name in taken), names


def test_the_services_keep_no_module_level_state():
    import dataclasses
    import threading

    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for module in (exports_module, upload_text_module):
        for name, value in vars(module).items():
            if name.startswith("__"):
                continue
            assert not isinstance(value, (Path, dataclasses.Field) + locks), (
                "{}.{} is module-level state".format(module.__name__, name))
            assert not isinstance(value, (dict, list, set, bytearray)), (
                "{}.{} is a mutable module-level container".format(module.__name__, name))
        assert callable(module.build_export_plan if module is exports_module else module.upload_title)


def test_the_constants_travel_with_the_service_not_the_controller():
    from tekken_vod_helper import app as app_module

    assert YOUTUBE_UPLOAD_DIRNAME == "_youtube_uploads"
    assert YOUTUBE_MANIFEST_FILENAME == "manifest.json"
    assert app_module.YOUTUBE_UPLOAD_DIRNAME is YOUTUBE_UPLOAD_DIRNAME
    assert app_module.YOUTUBE_MANIFEST_FILENAME is YOUTUBE_MANIFEST_FILENAME


# --------------------------------------------------------------------- legacy delegation


def test_the_controller_delegates_to_these_services():
    """The shell keeps its methods, and every one of them now calls out.

    ``tests/test_app_export_jobs.py`` and the packet 00 driver hold the behaviour; this check
    only holds the wiring, so a future edit cannot quietly re-inline a writer into the app.
    """
    from tekken_vod_helper import app as app_module

    source = _source_of(app_module)
    tree = ast.parse(source)
    methods = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "TekkenVodHelperApp":
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    methods[item.name] = ast.dump(item)

    for name in ("_youtube_upload_id", "_upload_title", "_upload_description", "_held_clip_report",
                 "_build_export_jobs", "_write_cut_receipt", "_write_match_metadata",
                 "_write_upload_sidecars", "_write_youtube_metadata", "_youtube_metadata_payload",
                 "_write_youtube_manifest", "_write_export_artifacts"):
        assert name in methods, name
        assert "export_service" in methods[name] or "upload_text_service" in methods[name], name

    # The controller still builds its own plan seam, and its receipt helper is the service's.
    wiring = [node for node in tree.body
              if isinstance(node, ast.FunctionDef) and node.name == "receipt_path_for"]
    assert len(wiring) == 1 and "cut_receipt_path" in ast.dump(wiring[0])
    assert "import tekken_vod_helper.services.exports" not in source.replace(
        "from .services import exports as export_service", "")
    assert "from .services import exports as export_service" in source
    assert "from .services import upload_text as upload_text_service" in source


# ------------------------------------------------------------------------- helpers


def _job_for(root: Path, match: MatchSegment, index: int = 1) -> ExportJob:
    folder = root / "match_{:02d}".format(index)
    upload_id = "tvh-{:03d}-999999".format(index)
    clip = root / YOUTUBE_UPLOAD_DIRNAME / "{}__vod__clip.mp4".format(upload_id)
    return ExportJob(
        match=match,
        index=index,
        upload_id=upload_id,
        start=match.start,
        end=match.end,
        folder_name=folder.name,
        clip_path=str(clip),
        thumbnail_path=str(folder / "thumbnail.jpg"),
        metadata_path=str(folder / "match.json"),
        youtube_metadata_path=str(folder / "youtube.json"),
        title_path=str(folder / "title.txt"),
        description_path=str(folder / "description.txt"),
    )
