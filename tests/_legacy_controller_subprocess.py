"""Isolated subprocess driver for the legacy controller behavior checks.

tests/test_migration_fixtures.py launches this file as a separate
interpreter (the leading underscore keeps ordinary pytest from
collecting it, and it must not be imported by the parent process).
This process is the only one that imports the legacy controller and,
on hosts without tkinter, installs the minimal GUI stubs; it restores
every module and package attribute it touched afterwards, so stub
state can never leak into the parent pytest process or into later
tests.

The driver also snapshots the relevant import and package-attribute
state before and after the checks — including a deliberate
failure-path probe — and reports any residue, so an incomplete
cleanup fails the run instead of hiding.

Usage:
    python tests/_legacy_controller_subprocess.py [--sabotage-manifest-writer]

--sabotage-manifest-writer replaces
TekkenVodHelperApp._write_youtube_manifest with a no-op in this driver
process only (F3 acceptance probe): the manifest characterization
check must then fail, proving the suite actually invokes the real
writer.

Prints a JSON report on stdout:
    {"clean": bool,
     "state_issues": [str, ...],
     "checks": {name: {"passed": bool, "expected_failure": bool,
                       "error": str (on failure)}}}
Exit code is 0 iff the report is clean (no state residue, every
non-probe check passed, the probe failed as expected).
"""

import builtins
import json
import os
import shutil
import sys
import tempfile
import traceback
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for _entry in (str(REPO_ROOT), str(TESTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from test_migration_fixtures import (  # noqa: E402
    EVENT_NAME,
    EXPECTED_JOBS,
    GOLDEN_EXPORT,
    MANIFEST_TOP_LEVEL_FIELDS,
    VIRTUAL_ROOT,
    _assert_json_sidecar,
    _assert_manifest_plan_summary,
    _canonical,
    _legacy_project_state,
    _sidecar_write_procedure,
)

RECOVERY_CONTENT = "stale-recovery-content\n"


def _install_headless_gui_stubs() -> list:
    """Register minimal tkinter/customtkinter stand-ins on headless hosts.

    ``app.py`` imports tkinter at module level even for the UI-independent
    controller methods these checks exercise. Where a real Tk installation
    exists the real modules are used and nothing is installed. The
    stand-ins are import-time placeholders only: no check constructs a
    widget or calls into tkinter. Returns the sys.modules keys added so
    the driver can restore the previous import state.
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


def _make_controller(app_module, state):
    """Controller instance without GUI construction (legacy test pattern)."""
    app = app_module.TekkenVodHelperApp.__new__(app_module.TekkenVodHelperApp)
    app.project_state = state
    app.loading_form = False
    app.log_messages = []
    app.log = app.log_messages.append
    app._thread_log = app.log_messages.append
    return app


def _recovery_app(app_module, state, workdir: Path):
    app = _make_controller(app_module, state)
    app.project_path = None
    app.temporary_project_path = workdir / "recovery.tvh.json"
    app.temporary_project_dismissed_path = workdir / "recovery.tvh.json.deleted"
    app.temporary_project_dismissed = False
    app.temporary_project_after_id = None
    return app


# --- Import-state snapshots (F2 acceptance) ------------------------------


def _snapshot_state() -> dict:
    """Snapshot the import state the driver must leave unchanged.

    Records module identities for every sys.modules entry, the
    tekken_vod_helper.app package attribute (holding the object so its
    identity can be restored), and the tkinter reference held by
    PIL.ImageTk.
    """
    import tekken_vod_helper

    imagetk = sys.modules.get("PIL.ImageTk")
    imagetk_tk = getattr(imagetk, "tkinter", None) if imagetk is not None else None
    pkg_attr = getattr(tekken_vod_helper, "app", None)
    return {
        "modules": {key: id(mod) for key, mod in sys.modules.items()},
        "package_attr_id": id(pkg_attr) if pkg_attr is not None else None,
        "package_attr": pkg_attr,
        "imagetk_tkinter_id": id(imagetk_tk) if imagetk_tk is not None else None,
    }


def _diff_state(before: dict, after: dict) -> list:
    issues = []
    before_mods, after_mods = before["modules"], after["modules"]
    leaked_added = sorted(set(after_mods) - set(before_mods))
    leaked_removed = sorted(set(before_mods) - set(after_mods))
    leaked_replaced = sorted(
        key for key in set(before_mods) & set(after_mods) if before_mods[key] != after_mods[key]
    )
    if leaked_added:
        issues.append("modules left behind: " + ", ".join(leaked_added))
    if leaked_removed:
        issues.append("pre-existing modules removed: " + ", ".join(leaked_removed))
    if leaked_replaced:
        issues.append("pre-existing modules replaced: " + ", ".join(leaked_replaced))
    if before["package_attr_id"] is None and after["package_attr_id"] is not None:
        issues.append("package attribute tekken_vod_helper.app left behind")
    elif before["package_attr_id"] is not None and after["package_attr_id"] != before["package_attr_id"]:
        issues.append("package attribute tekken_vod_helper.app identity changed")
    if before["imagetk_tkinter_id"] is None and after["imagetk_tkinter_id"] is not None:
        issues.append("PIL.ImageTk now references a tkinter module that was absent before")
    return issues


def _restore_state(before: dict) -> None:
    """Restore every module and package attribute the import added.

    Pre-existing modules keep their identities; a pre-existing
    package attribute is put back (or deleted) to match the snapshot.
    """
    for key in [key for key in sys.modules if key not in before["modules"]]:
        del sys.modules[key]
    import tekken_vod_helper

    current = getattr(tekken_vod_helper, "app", None)
    if before["package_attr"] is None:
        if current is not None:
            delattr(tekken_vod_helper, "app")
    elif current is not before["package_attr"]:
        tekken_vod_helper.app = before["package_attr"]


# --- Behavior checks -----------------------------------------------------


def _check_failure_path_probe(controller, workdir: Path) -> None:
    # Runs first, before the real checks: its failure must not abort the
    # driver or skip the state restore (verified by the final snapshot).
    raise AssertionError("failure-path probe: a check failed on purpose")


def _check_export_planning(controller, workdir: Path) -> None:
    app = _make_controller(controller, _legacy_project_state())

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


def _check_sidecar_writers(controller, workdir: Path) -> None:
    app = _make_controller(controller, _legacy_project_state())
    export_root = workdir / "export"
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


def _check_sidecar_writer_targets(controller, workdir: Path) -> None:
    """F1 regression: every write target stays under the temporary root."""
    recorded = []
    real_open = builtins.open

    def recording_open(file, *args, **kwargs):
        recorded.append(os.fspath(file))
        return real_open(file, *args, **kwargs)

    real_write_text = Path.write_text

    def recording_write_text(self, data, *args, **kwargs):
        recorded.append(str(self))
        return real_write_text(self, data, *args, **kwargs)

    app = _make_controller(controller, _legacy_project_state())
    export_root = workdir / "export"
    builtins.open = recording_open
    Path.write_text = recording_write_text
    try:
        _sidecar_write_procedure(app, export_root)
    finally:
        builtins.open = real_open
        Path.write_text = real_write_text

    assert recorded, "sidecar writers opened no files"
    for target in recorded:
        # Every write target stays under the temporary root on every
        # platform, even though the fixture data carries Windows-style
        # origin paths (C:/...), which must remain data only.
        assert Path(target).is_relative_to(workdir), target
        assert VIRTUAL_ROOT not in _canonical(target), target


def _check_manifest_writer(controller, workdir: Path) -> None:
    """F3: the real _write_youtube_manifest output must match the golden.

    Jobs are rooted in the temporary workdir; the complete JSON output is
    compared against the fixed golden manifest -- every top-level key, with
    the same narrowly scoped path translation as the sidecar checks. The
    numbers behind held/unplaced_play/review_counts are additionally
    re-derived here from the independently specified export plan, so the
    golden is not the only thing vouching for them.
    """
    app = _make_controller(controller, _legacy_project_state())
    export_root = workdir / "export"
    jobs = app._build_export_jobs(str(export_root))
    app._write_youtube_manifest(jobs, export_root)

    generated = json.loads(
        (export_root / "_youtube_uploads" / "manifest.json").read_text(encoding="utf-8")
    )
    golden = json.loads((GOLDEN_EXPORT / "_youtube_uploads" / "manifest.json").read_text(encoding="utf-8"))

    assert generated["version"] == golden["version"] == 1
    # A manifest written from an export plan carries the plan's own summary next
    # to the fixed three fields, and nothing else, on either side.
    assert set(generated) == set(golden) == MANIFEST_TOP_LEVEL_FIELDS
    root = _canonical(export_root)
    path_fields = {"video_path", "metadata_path", "thumbnail_path", "title_path", "description_path"}
    # Upload root: the generated value is owned by the temporary export
    # root and translates to the canonical fixture root.
    assert _canonical(generated["upload_directory"]).startswith(root + "/"), generated["upload_directory"]
    assert (
        VIRTUAL_ROOT + _canonical(generated["upload_directory"])[len(root):]
        == golden["upload_directory"]
    )

    def to_fixture_root(value, key=None):
        """Generated value with the temporary export root renamed to the fixture root."""
        if isinstance(value, dict):
            return {name: to_fixture_root(item, name) for name, item in value.items()}
        if isinstance(value, list):
            return [to_fixture_root(item, key) for item in value]
        if isinstance(value, str) and (key == "upload_directory" or key in path_fields):
            return VIRTUAL_ROOT + _canonical(value)[len(root):]
        return value

    # The complete payload against the golden, every top-level key included: the
    # golden is the writer's real output, wording fields of unplaced_play and all.
    assert to_fixture_root(generated) == golden

    # And the same independently specified contract holds for both sides, so the
    # golden cannot drift from the plan and the plan cannot drift from the fixture.
    _assert_manifest_plan_summary(generated)
    _assert_manifest_plan_summary(golden)

    # Entry order and count (fixed golden values).
    assert len(generated["entries"]) == len(golden["entries"]) == 5
    for position, (entry, expected) in enumerate(zip(generated["entries"], golden["entries"]), start=1):
        literal = EXPECTED_JOBS[position - 1]
        assert set(entry) == set(expected)
        assert entry["upload_id"] == expected["upload_id"] == literal["upload_id"]
        assert entry["video_file"] == expected["video_file"] == literal["clip_name"]
        assert entry["match_folder"] == expected["match_folder"] == literal["folder_name"]
        for field in sorted(expected):
            value = entry[field]
            if field in path_fields:
                assert _canonical(value).startswith(root + "/"), (field, value)
                value = VIRTUAL_ROOT + _canonical(value)[len(root):]
            assert value == expected[field], (field, value, expected[field])


def _check_relocated_manifest(controller, workdir: Path) -> None:
    app = _make_controller(controller, _legacy_project_state())
    export_root = workdir / "export"
    upload_root = export_root / "_youtube_uploads"
    shutil.copytree(GOLDEN_EXPORT, export_root)
    manifest_path = upload_root / "manifest.json"

    # Make the origin references deterministic on every host: point the
    # temporary manifest's origin paths at a root under the temporary
    # workdir that is guaranteed to be missing. Resolution then has no
    # origin content to find and must fall back to the match folder
    # layout.
    missing_root = workdir / "origin-missing"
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


def _check_recovery_dismissal(controller, workdir: Path) -> None:
    app = _recovery_app(controller, _legacy_project_state(), workdir)
    app.temporary_project_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app._temporary_project_recovery_choice = lambda: "delete"

    app._offer_temporary_project_recovery()

    assert not app.temporary_project_path.exists()
    assert app.temporary_project_dismissed_path.read_text(encoding="utf-8") == RECOVERY_CONTENT
    assert app.temporary_project_dismissed
    assert app.log_messages[-1] == "Marked recovery copy deleted: {}".format(app.temporary_project_dismissed_path)


def _check_recovery_skip(controller, workdir: Path) -> None:
    app = _recovery_app(controller, _legacy_project_state(), workdir)
    app.temporary_project_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app._temporary_project_recovery_choice = lambda: "skip"

    app._offer_temporary_project_recovery()

    assert app.temporary_project_path.read_text(encoding="utf-8") == RECOVERY_CONTENT
    assert not app.temporary_project_dismissed_path.exists()
    assert not app.temporary_project_dismissed
    assert app.log_messages == []


def _check_dismissed_save_tick(controller, workdir: Path) -> None:
    app = _recovery_app(controller, _legacy_project_state(), workdir)
    app.temporary_project_dismissed_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app.temporary_project_dismissed = True
    app.after = lambda interval_ms, callback: "scheduled-{}".format(interval_ms)
    app.after_cancel = lambda after_id: None

    app._save_temporary_project()

    assert not app.temporary_project_path.exists()
    assert app.temporary_project_dismissed_path.read_text(encoding="utf-8") == RECOVERY_CONTENT
    # The periodic save is rescheduled even when dismissed; only the
    # write is suppressed.
    assert app.temporary_project_after_id == "scheduled-30000"
    assert app.log_messages == []


def _check_successful_save(controller, workdir: Path) -> None:
    app = _recovery_app(controller, _legacy_project_state(), workdir)
    app.temporary_project_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app.temporary_project_dismissed_path.write_text(RECOVERY_CONTENT, encoding="utf-8")
    app.temporary_project_dismissed = True
    app.project_path = workdir / "saved.tvh.json"
    app.apply_match_details = lambda show_errors=False: None
    app._sync_paths_to_state = lambda: None

    app._save_project_to(app.project_path)

    saved = json.loads(app.project_path.read_text(encoding="utf-8"))
    assert saved["event_name"] == EVENT_NAME
    assert not app.temporary_project_path.exists()
    assert not app.temporary_project_dismissed_path.exists()
    assert not app.temporary_project_dismissed
    assert app.log_messages[-1] == "Saved project: {}".format(app.project_path)


# Insertion order is the check order; the probe runs first so its
# failure is exercised before the real checks.
CHECKS = {
    "__failure_path_probe__": _check_failure_path_probe,
    "export_planning_reproduces_golden_plan": _check_export_planning,
    "sidecar_writers_reproduce_golden_files": _check_sidecar_writers,
    "sidecar_writer_targets_stay_under_tmp_path": _check_sidecar_writer_targets,
    "manifest_writer_reproduces_golden_manifest": _check_manifest_writer,
    "relocated_manifest_resolves_sidecars_by_match_folder": _check_relocated_manifest,
    "recovery_dismissal_renames_copy_and_marks_deleted": _check_recovery_dismissal,
    "recovery_skip_keeps_copy_untouched": _check_recovery_skip,
    "dismissed_recovery_is_not_rewritten_by_save_tick": _check_dismissed_save_tick,
    "successful_project_save_removes_recovery_copies": _check_successful_save,
}


def main() -> int:
    sabotage_manifest_writer = "--sabotage-manifest-writer" in sys.argv[1:]
    base = Path(tempfile.mkdtemp(prefix="tvh-legacy-driver-"))
    report = {"clean": False, "state_issues": [], "checks": {}}
    try:
        before = _snapshot_state()
        added = _install_headless_gui_stubs()
    except Exception:
        report["state_issues"].append("stub installation failed: " + traceback.format_exc(limit=5))
        _finish(report)
        return 1
    try:
        import tekken_vod_helper.app as controller
    except Exception:
        report["state_issues"].append("controller import failed: " + traceback.format_exc(limit=5))
        _restore_state(before)
        _finish(report)
        return 1
    if sabotage_manifest_writer:
        # F3 acceptance probe: the manifest characterization check must
        # fail when the writer does nothing. The patch lives only in
        # this driver process and is removed with it.
        controller.TekkenVodHelperApp._write_youtube_manifest = (
            lambda self, jobs, output_root: None
        )
    try:
        for name, check in CHECKS.items():
            workdir = base / name.replace("__", "-")
            workdir.mkdir()
            try:
                check(controller, workdir)
                report["checks"][name] = {"passed": True}
            except Exception:
                report["checks"][name] = {
                    "passed": False,
                    "expected_failure": name == "__failure_path_probe__",
                    "error": traceback.format_exc(limit=5),
                }
    finally:
        # Cleanup runs even when a check failed (failure-path
        # acceptance); the final snapshot below verifies it.
        _restore_state(before)
        for key in added:
            sys.modules.pop(key, None)
    report["state_issues"] = _diff_state(before, _snapshot_state())
    _finish(report)
    return 0 if report["clean"] else 1


def _finish(report: dict) -> None:
    checks_ok = all(
        check["passed"] or check.get("expected_failure") for check in report["checks"].values()
    ) if report["checks"] else False
    report["clean"] = bool(report["checks"]) and checks_ok and not report["state_issues"]
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    sys.exit(main())
