"""Packet 00 — migration behavior fixtures and baseline.

These tests pin the legacy application's UI-independent behavior as
independently specified literals, so later packets (the ``services/`` and
``server/`` extractions) can be verified against the same values without
regenerating expectations from the implementation under test.

Fixtures
--------
``fixtures/migration/legacy_project.tvh.json``
    Hand-authored representative legacy project (real Basement Brawl #7
    data): unicode event name, optional match ends, relocated absolute
    Windows paths, and an in-project OBS password.

``fixtures/migration/golden_export/``
    Metadata-only export tree produced once, from the legacy controller
    (``_build_export_jobs`` / ``_write_match_metadata`` /
    ``_write_upload_sidecars`` / ``_write_youtube_manifest``), for the
    legacy project against the canonical origin root
    ``C:/exports/basement-brawl-7``. Every embedded path is one of those
    virtual origin paths: the tree is the "relocated export" state —
    sidecars physically sit next to the manifest while the JSON files
    reference the original machine — which is exactly the state
    ``_read_upload_queue_entries`` must resolve. The placeholder
    ``thumbnail.jpg`` files stand in for the FFmpeg/Pillow artifact, and
    clip ``.mp4`` files are intentionally absent (metadata-only export;
    clips belong in ``_youtube_uploads/``, never in match folders).

Controller behavior
-------------------
The checks that exercise the legacy controller (export planning,
sidecar and manifest writers, write-target containment, relocation
resolution, recovery dismissal) run in
``tests/_legacy_controller_subprocess.py``, launched by
``test_legacy_controller_checks_leave_no_import_leakage``. The leading
underscore keeps ordinary pytest from collecting the driver, and the
parent process never imports the controller or the GUI stubs.

Do not regenerate or edit the golden tree without a reviewed decision
recorded in docs/full-stack-progress.md.
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tekken_vod_helper.models import DEFAULT_DESCRIPTION_BOILERPLATE, ProjectState

FIXTURES = Path(__file__).parent / "fixtures" / "migration"
LEGACY_PROJECT = FIXTURES / "legacy_project.tvh.json"
GOLDEN_EXPORT = FIXTURES / "golden_export"
VIRTUAL_ROOT = "C:/exports/basement-brawl-7"

EVENT_NAME = "Basement Brawl #7 (CAFÉ EDITION)"

# Independently specified export plan: one row per fixture match. Ends are
# the *resolved* export ends (explicit end, next start, or video duration).
EXPECTED_JOBS = [
    {
        "index": 1,
        "upload_id": "tvh-001-7a33c8",
        "folder_name": "01_Ag_vs_CrispyBacon_Claudio_vs_Alisa",
        "start": 219.669,
        "end": 962.377,
        "clip_name": "tvh-001-7a33c8__Ag_Claudio_vs_CrispyBacon_Alisa_-_Winners_Round_1_-_Basement_Brawl_7_CAFÉ_EDITION.mp4",
        "title": "Ag (Claudio) vs CrispyBacon (Alisa) - Winners Round 1 - Basement Brawl #7 (CAFÉ EDITION)",
    },
    {
        "index": 2,
        "upload_id": "tvh-002-c8c9b8",
        "folder_name": "02_Mattiniero_vs_Buk_Reina_vs_Nina",
        "start": 1129.528,
        "end": 2506.716,
        "clip_name": "tvh-002-c8c9b8__Mattiniero_Reina_vs_Buk_Nina_-_Winners_Quarter-Final_-_Basement_Brawl_7_CAFÉ_EDITION.mp4",
        "title": "Mattiniero (Reina) vs Buk (Nina) - Winners Quarter-Final - Basement Brawl #7 (CAFÉ EDITION)",
    },
    {
        "index": 3,
        "upload_id": "tvh-003-7cd20f",
        "folder_name": "03_PWDDA_Ariz_vs_derpingtoast_Reina_vs_Nina",
        "start": 2506.716,
        "end": 2942.378,
        "clip_name": "tvh-003-7cd20f__PWDDA_Ariz_Reina_vs_derpingtoast_Nina_-_Winners_Quarter-Final_-_Basement_Brawl_7.mp4",
        "title": "PWDDA | Ariz (Reina) vs derpingtoast (Nina) - Winners Quarter-Final - Basement Brawl #7",
    },
    {
        "index": 4,
        "upload_id": "tvh-004-134d68",
        "folder_name": "04_Mattiniero_vs_derpingtoast_Reina_vs_Nina",
        "start": 5829.826,
        "end": 6648.895,
        "clip_name": "tvh-004-134d68__Mattiniero_Reina_vs_derpingtoast_Nina_-_Losers_Final_-_Basement_Brawl_7_CAFÉ_EDITION.mp4",
        "title": "Mattiniero (Reina) vs derpingtoast (Nina) - Losers Final - Basement Brawl #7 (CAFÉ EDITION)",
    },
    {
        "index": 5,
        "upload_id": "tvh-005-48fd22",
        "folder_name": "05_Spitfire2929_vs_Mattiniero_Azucena_vs_Reina",
        "start": 6764.938,
        "end": 8672.581,
        "clip_name": "tvh-005-48fd22__Spitfire2929_Azucena_vs_Mattiniero_Reina_-_Grand_Final_-_Basement_Brawl_7_CAFÉ_EDITION.mp4",
        "title": "Spitfire2929 (Azucena) vs Mattiniero (Reina) - Grand Final - Basement Brawl #7 (CAFÉ EDITION)",
    },
]

# Upload ID basis strings, independently specified from the legacy format
# "event|index|start|end|player1|player2|character1|character2|round" with
# ends in "{:.3f}" form and the *resolved* end.
EXPECTED_UPLOAD_ID_BASIS = [
    "Basement Brawl #7 (CAFÉ EDITION)|1|219.669|962.377|Ag|CrispyBacon|Claudio|Alisa|Winners Round 1",
    "Basement Brawl #7 (CAFÉ EDITION)|2|1129.528|2506.716|Mattiniero|Buk|Reina|Nina|Winners Quarter-Final",
    "Basement Brawl #7 (CAFÉ EDITION)|3|2506.716|2942.378|PWDDA | Ariz|derpingtoast|Reina|Nina|Winners Quarter-Final",
    "Basement Brawl #7 (CAFÉ EDITION)|4|5829.826|6648.895|Mattiniero|derpingtoast|Reina|Nina|Losers Final",
    "Basement Brawl #7 (CAFÉ EDITION)|5|6764.938|8672.581|Spitfire2929|Mattiniero|Azucena|Reina|Grand Final",
]

MATCH_SIDECAR_FILES = {"match.json", "youtube.json", "title.txt", "description.txt", "thumbnail.jpg"}

# The export plan's summary, independently stated from the fixture's own resolved
# bounds in EXPECTED_JOBS rather than from a run.
#
# unplaced_play is whatever the five clips do not claim, walking the recording from
# 0.0 to its end (8672.581 s, the final clip's own end):
#   0.000-219.669 leading, 962.377-1129.528, 2942.378-5829.826, 6648.895-6764.938
# Clip 2 ends exactly where clip 3 starts, so that seam contributes no gap, and the
# last clip ends exactly at the duration, so there is no trailing gap. Four gaps,
# summing to 219.669 + 167.151 + 2887.448 + 116.043 = 3390.311 s.
# The claimed footage is therefore 8672.581 - 3390.311 = 5282.270 s.
#
# Every row carries no recovery evidence and the project has an empty decision
# journal, so all five starts are hand-marked and unknown to the machine, and each
# machine/operator counter is zero.
EXPECTED_UNPLACED_PLAY = [
    {"from": 0.0, "to": 219.669, "seconds": 219.669, "edge": "leading",
     "gameplay_seen_in_saved_evidence": False},
    {"from": 962.377, "to": 1129.528, "seconds": 167.151, "edge": "between",
     "gameplay_seen_in_saved_evidence": False},
    {"from": 2942.378, "to": 5829.826, "seconds": 2887.448, "edge": "between",
     "gameplay_seen_in_saved_evidence": False},
    {"from": 6648.895, "to": 6764.938, "seconds": 116.043, "edge": "between",
     "gameplay_seen_in_saved_evidence": False},
]

# The three wording fields of an unplaced row are the coverage reporter's prose, not
# fixture data; they are pinned byte-for-byte by the golden manifest against the
# writer in the subprocess driver, and only listed as required keys here.
UNPLACED_PROSE_FIELDS = {"why", "what_it_is", "how_it_would_be_known"}

EXPECTED_REVIEW_COUNTS = {
    "segments": 5,
    "exportable": 5,
    "held": 0,
    "unplaced_intervals": 4,
    "unplaced_seconds": 3390.311,
    "openings_needing_review": 0,
    "operator_accepted": 0,
    "machine_proposals_pending": 0,
    "operator_approved_partials": 0,
    "machine_supported_starts": 0,
    "unknown_starts": 5,
    "machine_applied_starts": 0,
    "machine_applied_starts_fallback": 0,
    "independently_validated": 0,
    "covered_seconds_by_candidates": 5282.27,
    "covered_seconds_by_jobs": 5282.27,
    "uncovered_seconds_by_jobs": 3390.311,
}

MANIFEST_TOP_LEVEL_FIELDS = {"version", "upload_directory", "entries",
                             "held", "unplaced_play", "review_counts"}


def _assert_manifest_plan_summary(manifest: dict) -> None:
    """Assert the plan summary a written manifest carries, against the stated literals.

    Shared by the fixture test here and by the subprocess driver's writer
    characterization, so the golden and the live writer are held to one
    independently specified contract.
    """
    assert set(manifest) == MANIFEST_TOP_LEVEL_FIELDS, sorted(manifest)
    # Nothing is held: every fixture row has an end after its own start.
    assert manifest["held"] == [], manifest["held"]

    unplaced = manifest["unplaced_play"]
    assert len(unplaced) == len(EXPECTED_UNPLACED_PLAY)
    for row, expected in zip(unplaced, EXPECTED_UNPLACED_PLAY):
        assert set(row) == set(expected) | UNPLACED_PROSE_FIELDS, sorted(row)
        for field, value in expected.items():
            assert row[field] == value, (field, row[field], value)
        # The prose quotes the same gap, at one decimal, so it cannot disagree
        # with the interval it describes.
        assert "%.1f s" % expected["seconds"] in row["why"], row["why"]

    assert manifest["review_counts"] == EXPECTED_REVIEW_COUNTS


def _legacy_project_raw() -> dict:
    return json.loads(LEGACY_PROJECT.read_text(encoding="utf-8"))


def _legacy_project_state() -> ProjectState:
    return ProjectState.from_dict(_legacy_project_raw())


# The legacy controller behavior checks run in the isolated subprocess
# driver (tests/_legacy_controller_subprocess.py); the parent process
# never imports the controller or the GUI stubs. The driver installs the
# stubs only on headless hosts and restores every module and package
# attribute it touched, verified by before/after import-state snapshots
# (see test_legacy_controller_checks_leave_no_import_leakage below).


# --- Representative legacy project -------------------------------------


def test_legacy_project_fixture_parses_to_specified_state():
    state = _legacy_project_state()

    assert state.event_name == EVENT_NAME
    assert state.video_path == "C:/Users/kwtekken/Videos/2026-09-19_basement-brawl-7.mkv"
    assert state.output_dir == "C:/Users/kwtekken/Videos/2026-09-19_basement-brawl-7_matches"
    assert state.duration == 8672.581
    assert state.reencode is False
    assert state.description_boilerplate == ""
    assert [match.start for match in state.matches] == [219.669, 1129.528, 2506.716, 5829.826, 6764.938]
    assert [match.end for match in state.matches] == [962.377, None, 2942.378, 6648.895, None]
    assert state.players == ["Ag", "Buk", "CrispyBacon", "derpingtoast", "Mattiniero", "PWDDA | Ariz", "Spitfire2929"]
    assert state.characters == ["Alisa", "Azucena", "Claudio", "Nina", "Reina"]
    assert state.player_characters["pwdda | ariz"] == "Reina"
    assert state.player_characters["spitfire2929"] == "Azucena"
    assert state.overlay.p1name == "Matt"
    assert state.overlay.p1score == 3
    assert state.overlay.p2name == "Spitfire2929"
    assert state.overlay.p2score == 2
    assert state.overlay.subtitle == "Grand Final"
    assert state.obs.password == "obs-test-password"
    assert state.startgg.tournament_slug == "tournament/basement-brawl-7-cafe-edition"


def test_legacy_project_fixture_preserves_unicode_event_name():
    # The event name carries a real é (CAFÉ), not an escape placeholder.
    assert _legacy_project_state().event_name == "Basement Brawl #7 (CAF\u00c9 EDITION)"
    assert "CAF\u00c9" in _legacy_project_raw()["event_name"]


def test_legacy_project_fixture_round_trips_through_models():
    raw = _legacy_project_raw()

    assert ProjectState.from_dict(raw).to_dict() == raw


# --- Golden export tree: layout and independently specified values -----


def test_golden_export_tree_layout():
    entries = sorted(path.name for path in GOLDEN_EXPORT.iterdir())

    assert entries == sorted(
        [job["folder_name"] for job in EXPECTED_JOBS] + ["_youtube_uploads"]
    )
    for job in EXPECTED_JOBS:
        folder = GOLDEN_EXPORT / job["folder_name"]
        assert sorted(path.name for path in folder.iterdir()) == sorted(MATCH_SIDECAR_FILES)
    # Metadata-only golden: no clip files, and clips belong in
    # _youtube_uploads (never in match folders) — the code's actual layout.
    assert not list(GOLDEN_EXPORT.rglob("*.mp4"))
    assert [path.name for path in (GOLDEN_EXPORT / "_youtube_uploads").iterdir()] == ["manifest.json"]


def test_golden_upload_ids_match_independent_digests():
    manifest = json.loads((GOLDEN_EXPORT / "_youtube_uploads" / "manifest.json").read_text(encoding="utf-8"))
    assert [entry["upload_id"] for entry in manifest["entries"]] == [
        job["upload_id"] for job in EXPECTED_JOBS
    ]
    for expected, entry in zip(EXPECTED_JOBS, manifest["entries"]):
        match = json.loads((GOLDEN_EXPORT / expected["folder_name"] / "match.json").read_text(encoding="utf-8"))
        basis = "|".join(
            [
                match["event_name"],
                str(match["index"]),
                "{:.3f}".format(match["start"]),
                "{:.3f}".format(match["end"]),
                match["player1"],
                match["player2"],
                match["character1"],
                match["character2"],
                match["round_name"],
            ]
        )
        digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:6]
        assert entry["upload_id"] == "tvh-{:03d}-{}".format(expected["index"], digest)
        # The digest must come from the independently specified basis, not
        # just round-trip through the golden files.
        assert basis == EXPECTED_UPLOAD_ID_BASIS[expected["index"] - 1]


def test_golden_sidecar_titles_are_specified_literals():
    for expected in EXPECTED_JOBS:
        golden_title = GOLDEN_EXPORT / expected["folder_name"] / "title.txt"
        title = golden_title.read_text(encoding="utf-8")
        assert title == expected["title"] + "\n"
        # Static fixture byte contract: LF endings and exactly one
        # trailing newline, independent of reader newline modes.
        raw = golden_title.read_bytes()
        assert raw.endswith(b"\n") and not raw.endswith(b"\r\n")
    # Match 3 is the >100-char case: fit_video_title keeps the tournament
    # ("Basement Brawl #7") and drops the "(CAFÉ EDITION)" suffix.
    shortened = (GOLDEN_EXPORT / EXPECTED_JOBS[2]["folder_name"] / "title.txt").read_text(encoding="utf-8").strip()
    assert len(shortened) <= 100
    assert shortened.endswith(" - Basement Brawl #7")
    assert "CAFÉ" not in shortened


def test_golden_descriptions_use_default_boilerplate():
    # The fixture project leaves description_boilerplate empty, so every
    # export falls back to the built-in community boilerplate.
    for expected in EXPECTED_JOBS:
        description = (GOLDEN_EXPORT / expected["folder_name"] / "description.txt").read_text(encoding="utf-8")
        assert description == DEFAULT_DESCRIPTION_BOILERPLATE + "\n"


def test_golden_youtube_metadata_payload():
    payload = json.loads((GOLDEN_EXPORT / EXPECTED_JOBS[0]["folder_name"] / "youtube.json").read_text(encoding="utf-8"))

    assert set(payload) == {
        "upload_id",
        "video_file",
        "video_path",
        "match_folder",
        "title",
        "description",
        "thumbnail_path",
        "event_name",
        "match_index",
        "start",
        "end",
        "start_timestamp",
        "end_timestamp",
        "tags",
        "privacy_status",
        "self_declared_made_for_kids",
    }
    first = EXPECTED_JOBS[0]
    assert payload["upload_id"] == "tvh-001-7a33c8"
    assert payload["video_file"] == first["clip_name"]
    assert payload["video_path"] == VIRTUAL_ROOT + "/_youtube_uploads/" + first["clip_name"]
    assert payload["match_folder"] == first["folder_name"]
    assert payload["title"] == first["title"]
    assert payload["description"] == DEFAULT_DESCRIPTION_BOILERPLATE
    assert payload["thumbnail_path"] == VIRTUAL_ROOT + "/" + first["folder_name"] + "/thumbnail.jpg"
    assert payload["event_name"] == EVENT_NAME
    assert payload["match_index"] == 1
    assert payload["start"] == 219.669
    assert payload["end"] == 962.377
    assert payload["start_timestamp"] == "00:03:39.669"
    assert payload["end_timestamp"] == "00:16:02.377"
    assert payload["tags"] == ["KW Tekken", "Tekken", "Tekken 8"]
    assert payload["privacy_status"] == "private"
    assert payload["self_declared_made_for_kids"] is False


def test_golden_match_metadata_payload():
    payload = json.loads((GOLDEN_EXPORT / EXPECTED_JOBS[0]["folder_name"] / "match.json").read_text(encoding="utf-8"))

    assert set(payload) == {
        "start",
        "end",
        "player1",
        "player2",
        "character1",
        "character2",
        "round_name",
        "notes",
        "index",
        "start_timestamp",
        "end_timestamp",
        "duration",
        "upload_id",
        "clip",
        "clip_path",
        "thumbnail",
        "title_file",
        "description_file",
        "youtube_metadata_file",
        "event_name",
        "review",
    }
    assert payload["player1"] == "Ag"
    assert payload["player2"] == "CrispyBacon"
    assert payload["character1"] == "Claudio"
    assert payload["character2"] == "Alisa"
    assert payload["round_name"] == "Winners Round 1"
    assert payload["index"] == 1
    assert payload["start"] == 219.669
    assert payload["end"] == 962.377
    assert payload["start_timestamp"] == "00:03:39.669"
    assert payload["end_timestamp"] == "00:16:02.377"
    assert payload["duration"] == pytest.approx(742.708)
    assert payload["upload_id"] == "tvh-001-7a33c8"
    assert payload["clip"] == EXPECTED_JOBS[0]["clip_name"]
    assert payload["clip_path"] == VIRTUAL_ROOT + "/_youtube_uploads/" + EXPECTED_JOBS[0]["clip_name"]
    assert payload["thumbnail"] == "thumbnail.jpg"
    assert payload["event_name"] == EVENT_NAME
    # Planning an export runs the review panel over the same rows an export
    # writes, and the panel projects its reading onto every one of them. The
    # value is stated from the fixture, not from a run: each row names both
    # players and carries no recovery evidence, so the machine's own reading of
    # which side is which is "observed" rather than "unresolved", and the
    # project's decision journal is empty, so no human answer governs the row.
    assert payload["review"] == {"orientation": "observed", "decisions": []}


def test_golden_manifest_lists_all_jobs_with_origin_paths():
    manifest = json.loads((GOLDEN_EXPORT / "_youtube_uploads" / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["version"] == 1
    assert manifest["upload_directory"] == VIRTUAL_ROOT + "/_youtube_uploads"
    assert len(manifest["entries"]) == 5
    for entry, expected in zip(manifest["entries"], EXPECTED_JOBS):
        assert set(entry) == {
            "upload_id",
            "video_file",
            "video_path",
            "metadata_path",
            "thumbnail_path",
            "title_path",
            "description_path",
            "match_folder",
        }
        assert entry["upload_id"] == expected["upload_id"]
        assert entry["video_file"] == expected["clip_name"]
        assert entry["match_folder"] == expected["folder_name"]
        assert entry["video_path"] == VIRTUAL_ROOT + "/_youtube_uploads/" + expected["clip_name"]
        assert entry["metadata_path"] == VIRTUAL_ROOT + "/" + expected["folder_name"] + "/youtube.json"
    # The origin paths above are fixture data (an export tree that moved
    # machines); whether that fixed path exists on this host is host
    # state, not behavior, so it is not asserted here.


def test_golden_manifest_records_the_plan_summary():
    manifest = json.loads((GOLDEN_EXPORT / "_youtube_uploads" / "manifest.json").read_text(encoding="utf-8"))

    # The golden manifest is the writer's real output, so it carries the export
    # plan's own summary next to the three fields it always had, and every value
    # in it follows from the fixture's stated bounds.
    _assert_manifest_plan_summary(manifest)


# --- Shared helpers for the isolated controller checks ------------------
#
# The controller behavior checks themselves run in the subprocess driver;
# it imports these helpers so both processes share the same comparison
# semantics.


def _canonical(value) -> str:
    """Path string with platform separators normalized to forward slashes."""
    return str(value).replace("\\", "/")


def _sidecar_write_procedure(app, export_root: Path) -> None:
    """Build jobs rooted at ``export_root`` and write every metadata sidecar.

    ``export_root`` must be a real, writable path on this host (the
    callers pass a directory under ``tmp_path``). The virtual origin
    paths from the fixture data are never passed to the writers, and
    the process cwd is not changed.
    """
    export_root.mkdir(parents=True, exist_ok=True)
    jobs = app._build_export_jobs(str(export_root))
    for job in jobs:
        # The legacy workers create the folders; the sidecar writers
        # themselves only open files.
        Path(job.metadata_path).parent.mkdir(parents=True, exist_ok=True)
        app._write_match_metadata(job)
        app._write_upload_sidecars(job)


def _assert_json_sidecar(generated: Path, golden: Path, export_root: Path, path_fields: set) -> None:
    """Compare a generated JSON sidecar with its fixed golden semantically.

    Only the known path fields are translated from the temporary output
    root to the canonical fixture root (normalizing separators in those
    fields). Path ownership — the generated value rooted in the
    temporary export root — is asserted separately, before translation.
    Every other field must match exactly.
    """
    generated_payload = json.loads(generated.read_text(encoding="utf-8"))
    golden_payload = json.loads(golden.read_text(encoding="utf-8"))
    assert set(generated_payload) == set(golden_payload)
    root = _canonical(export_root)
    for key in sorted(golden_payload):
        value = generated_payload[key]
        expected = golden_payload[key]
        if key in path_fields:
            assert _canonical(value).startswith(root + "/"), (key, value)
            value = VIRTUAL_ROOT + _canonical(value)[len(root):]
        assert value == expected, (key, value, expected)


# --- Isolated controller behavior checks (subprocess driver) ------------


DRIVER_SCRIPT = Path(__file__).parent / "_legacy_controller_subprocess.py"


def test_legacy_controller_checks_leave_no_import_leakage():
    """F2 regression: legacy controller checks must leave no import state.

    The behavior checks (export planning, sidecar and manifest writers,
    write-target containment, relocation resolution, recovery dismissal)
    run in a dedicated subprocess that installs the GUI stubs only where
    needed and restores every module and package attribute it touched,
    including pre-existing identities and transitive Pillow/Tk imports.
    That subprocess snapshots the relevant import state before and after
    the checks — including a deliberate failure-path probe whose failure
    must not skip the restore — and fails on any residue. The parent
    pytest process never imports the legacy controller or GUI stubs, so
    no later test can depend on stub leakage. This supplies test
    isolation only; it does not claim headless production support.
    """
    result = subprocess.run(
        [sys.executable, str(DRIVER_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, "driver report:\n%s\nstderr:\n%s" % (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["clean"], report
    for name, check in report["checks"].items():
        if check.get("expected_failure"):
            assert not check["passed"], "failure-path probe unexpectedly passed: %s" % name
        else:
            assert check["passed"], "%s failed:\n%s" % (name, check.get("error", ""))


def test_manifest_writer_characterization_catches_sabotage():
    """F3 regression: the suite must actually exercise the manifest writer.

    Running the isolated checks with _write_youtube_manifest replaced
    by a no-op (in the driver process only) must fail the manifest
    characterization check. If the suite never invokes the writer, the
    sabotage goes undetected — no manifest check exists in the report —
    and this regression fails.
    """
    result = subprocess.run(
        [sys.executable, str(DRIVER_SCRIPT), "--sabotage-manifest-writer"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    report = json.loads(result.stdout)
    check = report["checks"].get("manifest_writer_reproduces_golden_manifest")
    assert check is not None, (
        "no manifest writer characterization check exists; a no-op "
        "_write_youtube_manifest would go undetected. driver report:\n" + result.stdout
    )
    assert check["passed"] is False, "sabotage not caught: %s" % check
    assert result.returncode == 1, result.stdout
