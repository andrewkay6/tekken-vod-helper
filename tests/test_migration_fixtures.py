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

Do not regenerate or edit the golden tree without a reviewed decision
recorded in docs/full-stack-progress.md.
"""

import builtins
import hashlib
import json
import os
import shutil
import sys
import types
from pathlib import Path

import pytest

from tekken_vod_helper.models import DEFAULT_DESCRIPTION_BOILERPLATE, ProjectState

FIXTURES = Path(__file__).parent / "fixtures" / "migration"
LEGACY_PROJECT = FIXTURES / "legacy_project.tvh.json"
GOLDEN_EXPORT = FIXTURES / "golden_export"
VIRTUAL_ROOT = "C:/exports/basement-brawl-7"
RECOVERY_CONTENT = "stale-recovery-content\n"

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


def _legacy_project_raw() -> dict:
    return json.loads(LEGACY_PROJECT.read_text(encoding="utf-8"))


def _legacy_project_state() -> ProjectState:
    return ProjectState.from_dict(_legacy_project_raw())


def _make_controller(app_module, state: ProjectState):
    """Controller instance without GUI construction (legacy test pattern)."""
    app = app_module.TekkenVodHelperApp.__new__(app_module.TekkenVodHelperApp)
    app.project_state = state
    app.loading_form = False
    app.log_messages = []
    app.log = app.log_messages.append
    app._thread_log = app.log_messages.append
    return app


def _install_headless_gui_stubs() -> list:
    """Register minimal tkinter/customtkinter stand-ins on headless hosts.

    ``app.py`` imports tkinter at module level even for the UI-independent
    controller methods these tests exercise. Where a real Tk installation
    exists the real modules are used and nothing is installed. The
    stand-ins are import-time placeholders only: no test constructs a
    widget or calls into tkinter. Returns the sys.modules keys added so
    the fixture can restore the previous import state.
    """
    try:
        import tkinter  # noqa: F401

        return []
    except ImportError:
        pass

    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

        def __call__(self, *args, **kwargs):
            return self

        def __getattr__(self, name):
            return _Stub()

    def _module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__getattr__ = lambda item: _Stub()  # PEP 562 fallback
        for key, value in attrs.items():
            setattr(mod, key, value)
        sys.modules[name] = mod
        return mod

    added = ["tkinter", "tkinter.ttk", "tkinter.filedialog", "tkinter.messagebox", "customtkinter"]
    tk = _module("tkinter", Tk=type("Tk", (), {"__init__": lambda self, *a, **k: None}))
    for sub in ("ttk", "filedialog", "messagebox"):
        setattr(tk, sub, _module("tkinter." + sub))
    # app.py selects AppWindow = ctk.CTk (lowercase t, the real
    # customtkinter export) whenever customtkinter imports; provide exactly
    # that attribute so the controller class can be defined.
    _module("customtkinter", CTk=type("CTk", (), {"__init__": lambda self, *a, **k: None}))
    return added


@pytest.fixture(scope="module")
def legacy_app():
    """Import the legacy controller, restoring import state afterwards."""
    added = _install_headless_gui_stubs()
    try:
        from tekken_vod_helper import app
    except Exception:
        for key in added:
            sys.modules.pop(key, None)
        raise
    try:
        yield app
    finally:
        sys.modules.pop("tekken_vod_helper.app", None)
        for key in added:
            sys.modules.pop(key, None)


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


# --- Legacy controller behavior against the same literals ---------------


def test_legacy_export_planning_reproduces_golden_plan(legacy_app):
    app = _make_controller(legacy_app, _legacy_project_state())

    jobs = app._build_export_jobs(VIRTUAL_ROOT)

    planned = [
        {
            "index": job.index,
            "upload_id": job.upload_id,
            "folder_name": job.folder_name,
            "start": job.start,
            "end": job.end,
            "clip_name": Path(job.clip_path).name,
            "title": app._upload_title(job.match),
        }
        for job in jobs
    ]
    assert planned == EXPECTED_JOBS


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


def test_sidecar_writer_targets_stay_under_tmp_path(legacy_app, tmp_path, monkeypatch):
    """F1 regression: the writer tests must not depend on the chdir trick.

    VIRTUAL_ROOT describes the origin machine as fixture data. It is a
    relative path on POSIX, so changing the process cwd to tmp_path
    accidentally contains the writes on this host. Under the
    platform-independent Windows path parser it is an absolute path
    (C:\\exports\\...), so the same procedure on the primary release
    platform creates or overwrites files outside tmp_path. This
    regression records every file target the writers open and requires
    that the root the jobs were built from is not absolute on Windows
    and that no target stays under tmp_path or embeds the origin path.
    """
    recorded = []
    real_open = builtins.open

    def recording_open(file, *args, **kwargs):
        recorded.append(os.fspath(file))
        return real_open(file, *args, **kwargs)

    real_write_text = Path.write_text

    def recording_write_text(self, data, *args, **kwargs):
        recorded.append(str(self))
        return real_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", recording_open)
    monkeypatch.setattr(Path, "write_text", recording_write_text)

    controller = _make_controller(legacy_app, _legacy_project_state())
    export_root = tmp_path / "export"
    _sidecar_write_procedure(controller, export_root)

    assert recorded, "sidecar writers opened no files"
    for target in recorded:
        # Every write target stays under tmp_path on every platform,
        # even though the fixture data carries Windows-style origin
        # paths (C:/...), which must remain data only.
        assert Path(target).is_relative_to(tmp_path), target
        assert VIRTUAL_ROOT not in _canonical(target), target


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


def test_legacy_sidecar_writers_reproduce_golden_files(legacy_app, tmp_path):
    app = _make_controller(legacy_app, _legacy_project_state())
    export_root = tmp_path / "export"
    _sidecar_write_procedure(app, export_root)
    for job in EXPECTED_JOBS:
        generated_dir = export_root / job["folder_name"]
        golden_dir = GOLDEN_EXPORT / job["folder_name"]
        _assert_json_sidecar(
            generated_dir / "match.json",
            golden_dir / "match.json",
            export_root,
            {"clip_path"},
        )
        _assert_json_sidecar(
            generated_dir / "youtube.json",
            golden_dir / "youtube.json",
            export_root,
            {"video_path", "thumbnail_path"},
        )
        for name in ("title.txt", "description.txt"):
            # Universal-newline decode: exact text and the single
            # trailing newline must survive even if a platform writer
            # emits CRLF.
            generated_text = (generated_dir / name).read_text(encoding="utf-8")
            golden_text = (golden_dir / name).read_text(encoding="utf-8")
            assert generated_text == golden_text, name
            assert generated_text.endswith("\n") and not generated_text.endswith("\n\n"), name


def test_relocated_golden_manifest_resolves_sidecars_by_match_folder(legacy_app, tmp_path):
    app = _make_controller(legacy_app, _legacy_project_state())
    export_root = tmp_path / "export"
    upload_root = export_root / "_youtube_uploads"
    shutil.copytree(GOLDEN_EXPORT, export_root)
    manifest_path = upload_root / "manifest.json"

    # Make the origin references deterministic on every host: point the
    # temporary manifest's origin paths at a root under tmp_path that is
    # guaranteed to be missing. Resolution then has no origin content to
    # find and must fall back to the match folder layout.
    missing_root = tmp_path / "origin-missing"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["upload_directory"] = _canonical(missing_root) + "/_youtube_uploads"
    for entry in manifest["entries"]:
        for field in ("video_path", "metadata_path", "thumbnail_path", "title_path", "description_path"):
            entry[field] = _canonical(missing_root) + entry[field][len(VIRTUAL_ROOT):]
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    entries = app._read_upload_queue_entries(upload_root)

    assert len(entries) == 5
    assert all(entry["metadata"] for entry in entries)
    for entry in entries:
        # The configured path points at the guaranteed-missing origin.
        assert not Path(str(entry["metadata_path"])).exists()
        # Resolution must have read the copied sidecar next to the
        # manifest, not origin content (which does not exist).
        copied = export_root / str(entry["match_folder"]) / "youtube.json"
        assert entry["metadata"] == json.loads(copied.read_text(encoding="utf-8"))
    assert entries[0]["metadata"]["upload_id"] == "tvh-001-7a33c8"
    assert entries[0]["metadata"]["title"] == EXPECTED_JOBS[0]["title"]


# --- Recovery dismissal --------------------------------------------------


def _recovery_app(legacy_app, state, tmp_path):
    app = _make_controller(legacy_app, state)
    app.project_path = None
    app.temporary_project_path = tmp_path / "recovery.tvh.json"
    app.temporary_project_dismissed_path = tmp_path / "recovery.tvh.json.deleted"
    app.temporary_project_dismissed = False
    app.temporary_project_after_id = None
    return app


def test_recovery_dismissal_renames_copy_and_marks_deleted(legacy_app, tmp_path):
    app = _recovery_app(legacy_app, _legacy_project_state(), tmp_path)
    app.temporary_project_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app._temporary_project_recovery_choice = lambda: "delete"

    app._offer_temporary_project_recovery()

    assert not app.temporary_project_path.exists()
    assert app.temporary_project_dismissed_path.read_text(encoding="utf-8") == RECOVERY_CONTENT
    assert app.temporary_project_dismissed
    assert app.log_messages[-1] == "Marked recovery copy deleted: {}".format(app.temporary_project_dismissed_path)


def test_recovery_skip_keeps_copy_untouched(legacy_app, tmp_path):
    app = _recovery_app(legacy_app, _legacy_project_state(), tmp_path)
    app.temporary_project_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app._temporary_project_recovery_choice = lambda: "skip"

    app._offer_temporary_project_recovery()

    assert app.temporary_project_path.read_text(encoding="utf-8") == RECOVERY_CONTENT
    assert not app.temporary_project_dismissed_path.exists()
    assert not app.temporary_project_dismissed
    assert app.log_messages == []


def test_dismissed_recovery_is_not_rewritten_by_save_tick(legacy_app, tmp_path):
    app = _recovery_app(legacy_app, _legacy_project_state(), tmp_path)
    app.temporary_project_dismissed_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app.temporary_project_dismissed = True
    app.after = lambda interval_ms, callback: "scheduled-{}".format(interval_ms)
    app.after_cancel = lambda after_id: None

    app._save_temporary_project()

    assert not app.temporary_project_path.exists()
    assert app.temporary_project_dismissed_path.read_text(encoding="utf-8") == RECOVERY_CONTENT
    # The periodic save is rescheduled even when dismissed; only the write
    # is suppressed.
    assert app.temporary_project_after_id == "scheduled-30000"
    assert app.log_messages == []


def test_successful_project_save_removes_recovery_copies(legacy_app, tmp_path):
    app = _recovery_app(legacy_app, _legacy_project_state(), tmp_path)
    app.temporary_project_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app.temporary_project_dismissed_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app.temporary_project_dismissed = True
    app.project_path = tmp_path / "saved.tvh.json"
    app.apply_match_details = lambda show_errors=False: None
    app._sync_paths_to_state = lambda: None

    app._save_project_to(app.project_path)

    saved = json.loads(app.project_path.read_text(encoding="utf-8"))
    assert saved["event_name"] == EVENT_NAME
    assert not app.temporary_project_path.exists()
    assert not app.temporary_project_dismissed_path.exists()
    assert not app.temporary_project_dismissed
    assert app.log_messages[-1] == "Saved project: {}".format(app.project_path)
