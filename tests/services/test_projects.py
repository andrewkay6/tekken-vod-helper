"""Packet 07 — the project repository and the recovery copy.

Everything here drives the Python API in :mod:`tekken_vod_helper.services.projects`:
a ``ProjectRepository`` over a recovery path inside ``tmp_path`` and project files a
test writes itself. No widgets, no HTTP, no Tk and no free-running time; nothing in
this module imports ``tekken_vod_helper.app`` in-process. Where the legacy writer is
needed (the byte-parity check) it runs in a child interpreter, the same way
tests/test_project_recovery.py builds the controller without a display.

The contract these checks hold to:

* ``load`` reads UTF-8 JSON into ``ProjectState.from_dict``, fills default characters
  only when the loaded list is empty, resets the dismissed flag, and writes nothing at
  all -- including the recovery files.
* ``save`` writes exactly the bytes the legacy ``_write_project_json`` writes
  (``json.dumps(state.to_dict(), indent=2)`` as UTF-8) through an atomic replace of a
  uniquely named temporary file in the target directory, so a failure at any step
  leaves the previous file byte-identical and no temporary file behind.
* Opening or recovering never overwrites a user project: only ``save`` writes to a
  path a caller supplied.
* The recovery copy follows the legacy autosave rule -- skipped once dismissed,
  removed when the saved project already matches -- and ``accept_recovery`` leaves the
  file in place until the next save.
* Every ``ProjectError`` carries a code, a status and a message naming no path, file
  name or JSON content; the underlying exception is chained, not quoted.
"""

import ast
import dataclasses
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tekken_vod_helper.models import ProjectState
from tekken_vod_helper.services import projects as projects_module
from tekken_vod_helper.services.projects import (
    LoadedProject,
    ProjectError,
    ProjectRepository,
    RecoveryStatus,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LEGACY_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "migration" / "legacy_project.tvh.json"

PROJECT_FILENAME = "project.tvh.json"
RECOVERY_FILENAME = "recovery.tvh.json"
DISMISSED_FILENAME = RECOVERY_FILENAME + ".deleted"

#: The GUI dependencies a headless service import must never need (the same list as
#: tests/runtime/test_jobs.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: a service has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")

#: Reads one project JSON file and writes it back with the legacy controller's own
#: ``_write_project_json``, in a process this test module never has to import Tk into.
_LEGACY_WRITER = """
import json
import sys
from pathlib import Path

from tekken_vod_helper.app import TekkenVodHelperApp
from tekken_vod_helper.models import ProjectState

source, target = sys.argv[1], sys.argv[2]
app = TekkenVodHelperApp.__new__(TekkenVodHelperApp)
app.project_state = ProjectState.from_dict(
    json.loads(Path(source).read_text(encoding="utf-8"))
)
app._write_project_json(Path(target))
"""


# --------------------------------------------------------------------- helpers


def make_repo(recovery_path, **kwargs):
    return ProjectRepository(Path(recovery_path), **kwargs)


def repo_at(tmp_path, **kwargs):
    """A repository whose recovery copy lives directly in ``tmp_path``."""
    return make_repo(tmp_path / RECOVERY_FILENAME, **kwargs)


def dismissed_path(tmp_path):
    """The dismissed copy, derived the way the legacy app derives it."""
    return tmp_path / DISMISSED_FILENAME


def write_text(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def write_bytes(path, payload):
    path.write_bytes(payload)
    return path


def project_file(tmp_path, payload=None, name=PROJECT_FILENAME):
    """A project file holding ``payload`` (by default, the legacy fixture)."""
    if payload is None:
        payload = json.loads(LEGACY_FIXTURE.read_text(encoding="utf-8"))
    return write_text(tmp_path / name, json.dumps(payload))


def write_recovery_file(tmp_path, text="stale"):
    return write_text(tmp_path / RECOVERY_FILENAME, text)


def write_dismissed_file(tmp_path, text="older"):
    return write_text(dismissed_path(tmp_path), text)


def media_payload(tmp_path, *, video=None, thumbnail=None, portrait=None):
    return {
        "event_name": "Basement Brawl",
        "video_path": str(video) if video else "",
        "thumbnail_background_path": str(thumbnail) if thumbnail else "",
        "portrait_dir": str(portrait) if portrait else "",
    }


def legacy_bytes(state):
    """The exact bytes the legacy writer produces for ``state``."""
    return json.dumps(state.to_dict(), indent=2).encode("utf-8")


def run_legacy_writer(source, target):
    """Write ``target`` from ``source`` using the legacy controller, in a child."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    result = subprocess.run(
        [sys.executable, "-c", _LEGACY_WRITER, str(source), str(target)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )
    assert result.returncode == 0, (
        "legacy writer failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    return target


def snapshot(root):
    """Every file and directory under ``root``, by content and timestamps."""
    entries = {}
    for path in sorted(root.rglob("*")):
        key = str(path.relative_to(root))
        info = path.stat()
        if path.is_dir():
            entries[key] = ("dir", info.st_mtime_ns)
        elif path.is_file():
            entries[key] = (path.read_bytes(), info.st_mtime_ns, info.st_ctime_ns)
    return entries


def assert_names_no_path(message, tmp_path, *extra_names):
    """An error message may not quote a location, a file name or JSON content."""
    assert "/" not in message
    assert "\\" not in message
    assert "{" not in message and "}" not in message
    assert str(tmp_path) not in message
    assert tmp_path.name not in message
    for name in (PROJECT_FILENAME, RECOVERY_FILENAME, DISMISSED_FILENAME) + tuple(extra_names):
        assert name not in message


def error_from(call, tmp_path, code, status, *extra_names):
    """Run ``call``, expecting a ``ProjectError`` whose message names nothing."""
    with pytest.raises(ProjectError) as info:
        call()
    error = info.value
    assert error.code == code
    assert error.status == status
    assert_names_no_path(str(error), tmp_path, *extra_names)
    return error


# ----------------------------------------------------------------- the fixture


def test_legacy_fixture_round_trips_byte_for_byte(tmp_path):
    raw = json.loads(LEGACY_FIXTURE.read_text(encoding="utf-8"))
    expected = legacy_bytes(ProjectState.from_dict(raw))
    repo = repo_at(tmp_path)

    loaded = repo.load(LEGACY_FIXTURE)
    target = tmp_path / PROJECT_FILENAME
    assert repo.save(loaded.state, target) is None

    written = target.read_bytes()
    assert written == expected
    assert ProjectState.from_dict(json.loads(written.decode("utf-8"))).to_dict() == json.loads(written.decode("utf-8"))
    # The legacy writer escapes non-ASCII exactly as json.dump does; the text survives.
    assert b"\\u00c9" in written
    assert loaded.state.event_name == "Basement Brawl #7 (CAF\u00c9 EDITION)"

    reloaded = repo.load(target)
    assert reloaded.state.to_dict() == loaded.state.to_dict()
    assert reloaded.state.event_name == loaded.state.event_name


def test_saved_bytes_match_the_legacy_writer(tmp_path):
    """``save`` and the legacy ``_write_project_json`` agree byte for byte."""
    cases = {
        "legacy-fixture": LEGACY_FIXTURE,
        "empty-project": write_text(tmp_path / "empty.raw.json", json.dumps(ProjectState().to_dict())),
        "non-ascii": write_text(
            tmp_path / "unicode.raw.json",
            json.dumps(ProjectState(event_name="Caf\u00e9 \u00b1 #7 \u2014 \u30ab\u30d5\u30a8").to_dict()),
        ),
    }
    repo = repo_at(tmp_path)

    for name, source in cases.items():
        raw = json.loads(Path(source).read_text(encoding="utf-8"))
        legacy_target = run_legacy_writer(source, tmp_path / (name + ".legacy.json"))

        service_target = tmp_path / (name + ".service.json")
        repo.save(ProjectState.from_dict(raw), service_target)

        assert service_target.read_bytes() == legacy_target.read_bytes(), name
    assert not list(tmp_path.glob("*.tmp"))


def test_the_legacy_fixture_reports_only_its_video_as_missing(tmp_path):
    loaded = repo_at(tmp_path).load(LEGACY_FIXTURE)

    # portrait_dir and thumbnail_background_path are empty in the fixture, and an
    # empty field is not a missing file.
    assert loaded.missing_media == ("video_path",)
    assert loaded.state.video_path == "C:/Users/kwtekken/Videos/2026-09-19_basement-brawl-7.mkv"


# ------------------------------------------------------------------- loading


def test_load_returns_the_state_and_the_path_it_came_from(tmp_path):
    path = project_file(tmp_path)
    loaded = repo_at(tmp_path).load(path)

    assert isinstance(loaded, LoadedProject)
    assert loaded.source_path == path
    assert loaded.state.event_name == "Basement Brawl #7 (CAF\u00c9 EDITION)"
    assert len(loaded.state.matches) == 5


def missing_project(tmp_path):
    return tmp_path / "absent.tvh.json"


def non_utf8_project(tmp_path):
    return write_bytes(tmp_path / "binary.tvh.json", b'{"event_name": "\xff\xfe"}')


def not_json_project(tmp_path):
    return write_text(tmp_path / "broken.tvh.json", "{not json")


def json_list_project(tmp_path):
    return project_file(tmp_path, payload=[1, 2, 3], name="list.tvh.json")


def unbuildable_project(tmp_path):
    return project_file(tmp_path, payload={"duration": "not-a-number"}, name="bad.tvh.json")


@pytest.mark.parametrize(
    "prepare,code,status,cause",
    [
        (missing_project, "project_not_found", 404, FileNotFoundError),
        (non_utf8_project, "project_invalid", 422, UnicodeDecodeError),
        (not_json_project, "project_invalid", 422, ValueError),
        (json_list_project, "project_invalid", 422, None),
        (unbuildable_project, "project_invalid", 422, Exception),
    ],
    ids=["missing", "not-utf8", "not-json", "json-list", "from_dict-raises"],
)
def test_load_errors_carry_the_frozen_code_status_and_no_path(tmp_path, prepare, code, status, cause):
    repo = repo_at(tmp_path)
    path = prepare(tmp_path)

    error = error_from(lambda: repo.load(path), tmp_path, code, status, path.name)

    if cause is None:
        assert error.__cause__ is None
    else:
        assert isinstance(error.__cause__, cause)


def test_a_directory_is_not_a_project(tmp_path):
    directory = tmp_path / PROJECT_FILENAME
    directory.mkdir()

    error_from(lambda: repo_at(tmp_path).load(directory), tmp_path, "project_invalid", 422)


def test_default_characters_are_applied_only_to_an_empty_list(tmp_path):
    without = project_file(tmp_path, {"event_name": "Basement Brawl"})
    with_some = project_file(tmp_path, {"event_name": "Basement Brawl", "characters": ["Nina"]}, name="named.tvh.json")
    repo = repo_at(tmp_path, default_characters=("Alisa", "King"))

    assert repo.load(without).state.characters == ["Alisa", "King"]
    assert repo.load(with_some).state.characters == ["Nina"]
    assert repo_at(tmp_path).load(without).state.characters == []


def test_each_load_gets_its_own_character_list(tmp_path):
    path = project_file(tmp_path, {"event_name": "Basement Brawl"})
    repo = repo_at(tmp_path, default_characters=("Alisa",))

    first = repo.load(path)
    first.state.characters.append("Reina")
    second = repo.load(path)

    assert first.state.characters == ["Alisa", "Reina"]
    assert second.state.characters == ["Alisa"]


# ------------------------------------------------------------- missing media


def test_missing_media_lists_every_absent_path_in_the_frozen_order(tmp_path):
    payload = media_payload(
        tmp_path,
        video=tmp_path / "vod.mkv",
        thumbnail=tmp_path / "background.png",
        portrait=tmp_path / "portraits",
    )

    loaded = repo_at(tmp_path).load(project_file(tmp_path, payload))

    assert loaded.missing_media == ("video_path", "thumbnail_background_path", "portrait_dir")


def test_missing_media_ignores_paths_that_exist(tmp_path):
    video = write_bytes(tmp_path / "vod.mkv", b"\x1a\x45\xdf\xa3")
    thumbnail = write_bytes(tmp_path / "background.png", b"\x89PNG\r\n")
    portrait = tmp_path / "portraits"
    portrait.mkdir()
    payload = media_payload(tmp_path, video=video, thumbnail=thumbnail, portrait=portrait)

    loaded = repo_at(tmp_path).load(project_file(tmp_path, payload))

    assert loaded.missing_media == ()


def test_missing_media_needs_a_file_for_media_and_a_directory_for_portraits(tmp_path):
    video = tmp_path / "vod.mkv"
    video.mkdir()                                   # a directory is not a recording
    portrait = write_text(tmp_path / "portraits", "not a directory")
    payload = media_payload(tmp_path, video=video, portrait=portrait)

    loaded = repo_at(tmp_path).load(project_file(tmp_path, payload))

    assert loaded.missing_media == ("video_path", "portrait_dir")


def test_missing_media_skips_fields_the_project_never_set(tmp_path):
    payload = media_payload(tmp_path, video=tmp_path / "vod.mkv")

    loaded = repo_at(tmp_path).load(project_file(tmp_path, payload))

    assert loaded.missing_media == ("video_path",)


def test_loading_never_rewrites_a_path_that_is_missing(tmp_path):
    wanted = str(tmp_path / "gone.mkv")
    repo = repo_at(tmp_path)

    loaded = repo.load(project_file(tmp_path, media_payload(tmp_path, video=Path(wanted))))

    assert loaded.state.video_path == wanted
    assert loaded.state.to_dict()["video_path"] == wanted
    assert loaded.state.portrait_dir == ""
    assert loaded.state.thumbnail_background_path == ""


def test_a_path_a_filesystem_cannot_name_is_still_missing_media(tmp_path):
    payload = media_payload(tmp_path, video=Path("/dev/null\x00mkv"))

    loaded = repo_at(tmp_path).load(project_file(tmp_path, payload))

    assert loaded.missing_media == ("video_path",)


# ------------------------------------------------------------- writing a project


def test_save_replaces_the_previous_project(tmp_path):
    target = tmp_path / PROJECT_FILENAME
    repo = repo_at(tmp_path)
    repo.save(ProjectState(event_name="First"), target)
    first = target.read_bytes()

    repo.save(ProjectState(event_name="Second"), target)

    assert target.read_bytes() != first
    assert json.loads(target.read_text(encoding="utf-8"))["event_name"] == "Second"
    assert sorted(path.name for path in target.parent.iterdir()) == [PROJECT_FILENAME]


def test_save_writes_a_new_file_when_replace_is_refused_but_none_exists(tmp_path):
    target = tmp_path / PROJECT_FILENAME

    repo_at(tmp_path).save(ProjectState(event_name="Basement Brawl"), target, allow_replace=False)

    assert json.loads(target.read_text(encoding="utf-8"))["event_name"] == "Basement Brawl"


def test_a_refused_save_touches_nothing(tmp_path):
    target = write_text(tmp_path / PROJECT_FILENAME, '{"event_name": "the operator keeps this"}')
    before = snapshot(tmp_path)

    error_from(
        lambda: repo_at(tmp_path).save(ProjectState(event_name="Draft"), target, allow_replace=False),
        tmp_path,
        "project_exists",
        409,
    )

    assert snapshot(tmp_path) == before


def test_save_creates_a_missing_parent_directory(tmp_path):
    target = tmp_path / "projects" / "2026-11" / PROJECT_FILENAME

    repo_at(tmp_path).save(ProjectState(event_name="Basement Brawl"), target)

    assert json.loads(target.read_text(encoding="utf-8"))["event_name"] == "Basement Brawl"


def test_a_failed_replace_leaves_the_previous_project_untouched(tmp_path, monkeypatch):
    assert_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch, "replace")


def test_a_failed_fsync_leaves_the_previous_project_untouched(tmp_path, monkeypatch):
    assert_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch, "fsync")


def assert_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch, broken_name):
    repo = repo_at(tmp_path)
    target = tmp_path / PROJECT_FILENAME
    repo.save(ProjectState(event_name="On disk"), target)

    def explode(*args, **kwargs):
        raise OSError(5, "cannot complete the write")

    monkeypatch.setattr(projects_module.os, broken_name, explode)
    before = target.read_bytes()

    error = error_from(
        lambda: repo.save(ProjectState(event_name="In memory"), target),
        tmp_path,
        "project_write_failed",
        500,
    )
    assert isinstance(error.__cause__, OSError)

    assert target.read_bytes() == before
    assert sorted(path.name for path in target.parent.iterdir()) == [PROJECT_FILENAME]


def test_a_state_that_cannot_be_serialised_fails_without_writing(tmp_path):
    class BrokenState(ProjectState):
        def to_dict(self):
            raise TypeError("this project cannot be written")

    target = tmp_path / PROJECT_FILENAME
    repo = repo_at(tmp_path)
    repo.save(ProjectState(event_name="On disk"), target)
    before = target.read_bytes()

    error = error_from(lambda: repo.save(BrokenState(event_name="Draft"), target), tmp_path, "project_write_failed", 500)

    assert isinstance(error.__cause__, TypeError)
    assert target.read_bytes() == before
    assert sorted(path.name for path in target.parent.iterdir()) == [PROJECT_FILENAME]


def test_the_temporary_file_is_unique_and_lives_next_to_the_project(tmp_path, monkeypatch):
    repo = repo_at(tmp_path)
    target = tmp_path / PROJECT_FILENAME
    seen = []
    real_replace = os.replace

    def record(source, destination, *args, **kwargs):
        seen.append((Path(source), Path(destination)))
        return real_replace(source, destination, *args, **kwargs)

    monkeypatch.setattr(projects_module.os, "replace", record)
    repo.save(ProjectState(event_name="First"), target)
    repo.save(ProjectState(event_name="Second"), target)

    assert [destination for source, destination in seen] == [target, target]
    temporaries = [source for source, destination in seen]
    assert all(path.parent == target.parent for path in temporaries)
    assert all(path.name != target.name for path in temporaries)
    assert len({path.name for path in temporaries}) == 2
    assert all(not path.exists() for path in temporaries)
    assert sorted(path.name for path in target.parent.iterdir()) == [PROJECT_FILENAME]


def test_a_failed_write_is_reported_even_with_no_previous_file(tmp_path, monkeypatch):
    def explode(*args, **kwargs):
        raise OSError(28, "no space left on device")

    monkeypatch.setattr(projects_module.os, "replace", explode)

    error_from(
        lambda: repo_at(tmp_path).save(ProjectState(), tmp_path / "newdir" / PROJECT_FILENAME),
        tmp_path,
        "project_write_failed",
        500,
    )


# ------------------------------------------------------------------- recovery


def test_write_recovery_creates_the_recovery_copy(tmp_path):
    repo = repo_at(tmp_path)
    state = ProjectState(event_name="Unsaved draft")

    assert repo.write_recovery(state, None) is True

    recovery = tmp_path / RECOVERY_FILENAME
    assert recovery.read_bytes() == legacy_bytes(state)
    assert json.loads(recovery.read_text(encoding="utf-8"))["event_name"] == "Unsaved draft"
    assert repo.recovery_status() == RecoveryStatus(available=True, dismissed_copy=False)
    assert sorted(path.name for path in tmp_path.iterdir()) == [RECOVERY_FILENAME]


def test_write_recovery_creates_a_missing_parent_directory(tmp_path):
    repo = make_repo(tmp_path / "app-data" / "recovery" / RECOVERY_FILENAME)

    assert repo.write_recovery(ProjectState(event_name="Basement Brawl"), None) is True

    assert (tmp_path / "app-data" / "recovery" / RECOVERY_FILENAME).is_file()


def test_write_recovery_clears_both_copies_when_the_saved_project_matches(tmp_path):
    repo = repo_at(tmp_path)
    state = ProjectState(event_name="Saved Event")
    saved = tmp_path / "saved" / PROJECT_FILENAME
    repo.save(state, saved)
    write_recovery_file(tmp_path, "stale")
    write_dismissed_file(tmp_path, "older")

    assert repo.write_recovery(state, saved) is False

    assert not (tmp_path / RECOVERY_FILENAME).exists()
    assert not dismissed_path(tmp_path).exists()
    assert repo.dismissed is False


def test_write_recovery_keeps_a_copy_when_the_saved_project_differs(tmp_path):
    repo = repo_at(tmp_path)
    saved = tmp_path / PROJECT_FILENAME
    repo.save(ProjectState(event_name="Saved Event"), saved)

    assert repo.write_recovery(ProjectState(event_name="Edited since saving"), saved) is True

    assert json.loads((tmp_path / RECOVERY_FILENAME).read_text(encoding="utf-8"))["event_name"] == "Edited since saving"


@pytest.mark.parametrize(
    "kind",
    ["unsaved", "missing", "corrupt", "json-list"],
    ids=["unsaved", "missing", "corrupt", "json-list"],
)
def test_write_recovery_keeps_a_copy_for_anything_but_a_matching_saved_project(tmp_path, kind):
    saved = {
        "unsaved": None,
        "missing": tmp_path / "gone.tvh.json",
        "corrupt": write_text(tmp_path / "corrupt.tvh.json", "{not json"),
        "json-list": write_text(tmp_path / "list.tvh.json", "[1, 2, 3]"),
    }[kind]

    assert repo_at(tmp_path).write_recovery(ProjectState(event_name="Draft"), saved) is True

    assert (tmp_path / RECOVERY_FILENAME).is_file()


def test_a_dismissed_repository_writes_no_recovery_copy(tmp_path):
    repo = repo_at(tmp_path)
    assert repo.dismiss_recovery() is False

    assert repo.write_recovery(ProjectState(event_name="Draft"), None) is False
    assert repo.write_recovery(ProjectState(event_name="Draft"), tmp_path / PROJECT_FILENAME) is False

    assert not (tmp_path / RECOVERY_FILENAME).exists()
    assert repo.dismissed is True


def test_a_failed_recovery_write_is_reported(tmp_path, monkeypatch):
    def explode(*args, **kwargs):
        raise OSError(5, "cannot complete the write")

    repo = repo_at(tmp_path)
    write_recovery_file(tmp_path, "the copy the operator can still recover")
    monkeypatch.setattr(projects_module.os, "replace", explode)

    error = error_from(
        lambda: repo.write_recovery(ProjectState(event_name="Draft"), None),
        tmp_path,
        "project_write_failed",
        500,
    )
    assert isinstance(error.__cause__, OSError)
    # The copy that was there before is still the one the operator can recover.
    assert (tmp_path / RECOVERY_FILENAME).read_text(encoding="utf-8") == "the copy the operator can still recover"
    assert sorted(path.name for path in tmp_path.iterdir()) == [RECOVERY_FILENAME]


def test_recovery_status_reports_both_copies(tmp_path):
    repo = repo_at(tmp_path)
    assert repo.recovery_status() == RecoveryStatus(available=False, dismissed_copy=False)

    write_recovery_file(tmp_path)
    assert repo.recovery_status() == RecoveryStatus(available=True, dismissed_copy=False)

    write_dismissed_file(tmp_path)
    assert repo.recovery_status() == RecoveryStatus(available=True, dismissed_copy=True)

    (tmp_path / RECOVERY_FILENAME).unlink()
    assert repo.recovery_status() == RecoveryStatus(available=False, dismissed_copy=True)


def test_accept_recovery_returns_the_copy_without_deleting_it(tmp_path):
    repo = repo_at(tmp_path)
    state = ProjectState(event_name="Unsaved draft")
    repo.write_recovery(state, None)
    before = snapshot(tmp_path)

    loaded = repo.accept_recovery()

    assert snapshot(tmp_path) == before
    assert isinstance(loaded, LoadedProject)
    assert loaded.source_path is None
    assert loaded.state.to_dict() == state.to_dict()
    assert loaded.missing_media == ()


def test_accept_recovery_reports_a_missing_media_path_without_changing_it(tmp_path):
    wanted = str(tmp_path / "gone.mkv")
    repo = repo_at(tmp_path)
    repo.write_recovery(ProjectState(event_name="Draft", video_path=wanted), None)

    loaded = repo.accept_recovery()

    assert loaded.missing_media == ("video_path",)
    assert loaded.state.video_path == wanted
    assert loaded.source_path is None


def test_accept_recovery_fills_default_characters_and_resets_dismissed(tmp_path):
    write_recovery_file(tmp_path, json.dumps({"event_name": "Draft"}))
    repo = repo_at(tmp_path, default_characters=("Alisa", "King"))
    repo.dismissed = True

    loaded = repo.accept_recovery()

    assert loaded.state.characters == ["Alisa", "King"]
    assert repo.dismissed is False


def test_accept_recovery_reports_a_missing_copy(tmp_path):
    error = error_from(lambda: repo_at(tmp_path).accept_recovery(), tmp_path, "recovery_not_found", 404)
    assert isinstance(error.__cause__, FileNotFoundError)


def test_accept_recovery_reports_a_corrupt_copy(tmp_path):
    write_recovery_file(tmp_path, "{not json")

    error = error_from(lambda: repo_at(tmp_path).accept_recovery(), tmp_path, "project_invalid", 422)
    assert isinstance(error.__cause__, ValueError)


def test_a_missing_recovery_copy_is_reported_even_without_the_presence_check(tmp_path, monkeypatch):
    """The pre-check is not what decides the code: the failed open has to say so too."""
    repo = repo_at(tmp_path)
    real_exists = Path.exists

    def lying_exists(self):
        if self.name == RECOVERY_FILENAME:
            return True
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", lying_exists)

    error_from(repo.accept_recovery, tmp_path, "recovery_not_found", 404)


def test_dismiss_recovery_moves_the_copy_onto_the_dismissed_path(tmp_path):
    repo = repo_at(tmp_path)
    write_recovery_file(tmp_path, "the draft")

    assert repo.dismiss_recovery() is True

    assert not (tmp_path / RECOVERY_FILENAME).exists()
    assert dismissed_path(tmp_path).read_text(encoding="utf-8") == "the draft"
    assert repo.dismissed is True


def test_dismiss_recovery_replaces_an_older_dismissed_copy(tmp_path):
    repo = repo_at(tmp_path)
    write_recovery_file(tmp_path, "the first draft")
    write_dismissed_file(tmp_path, "a draft dismissed last week")

    assert repo.dismiss_recovery() is True

    assert dismissed_path(tmp_path).read_text(encoding="utf-8") == "the first draft"
    assert sorted(path.name for path in tmp_path.iterdir()) == [DISMISSED_FILENAME]


def test_dismiss_recovery_without_a_copy_only_sets_the_flag(tmp_path):
    repo = repo_at(tmp_path)

    assert repo.dismiss_recovery() is False

    assert repo.dismissed is True
    assert not dismissed_path(tmp_path).exists()
    assert snapshot(tmp_path) == {}


def test_a_dismissed_copy_stops_the_next_recovery_write_until_a_load(tmp_path):
    repo = repo_at(tmp_path)
    write_recovery_file(tmp_path, "the draft")
    path = project_file(tmp_path, {"event_name": "On disk"})

    assert repo.dismiss_recovery() is True
    assert repo.write_recovery(ProjectState(event_name="New draft"), None) is False

    repo.load(path)

    assert repo.dismissed is False
    assert repo.write_recovery(ProjectState(event_name="New draft"), None) is True
    assert repo.recovery_status() == RecoveryStatus(available=True, dismissed_copy=True)


def test_delete_recovery_removes_both_copies_and_counts(tmp_path):
    repo = repo_at(tmp_path)
    write_recovery_file(tmp_path)
    write_dismissed_file(tmp_path)
    repo.dismissed = True

    assert repo.delete_recovery() == 2

    assert snapshot(tmp_path) == {}
    assert repo.dismissed is False


def test_delete_recovery_counts_only_what_was_there(tmp_path):
    assert repo_at(tmp_path).delete_recovery() == 0

    write_recovery_file(tmp_path)
    assert repo_at(tmp_path).delete_recovery() == 1

    write_dismissed_file(tmp_path)
    assert repo_at(tmp_path).delete_recovery() == 1
    assert snapshot(tmp_path) == {}


def test_a_save_clears_both_recovery_copies_and_the_flag(tmp_path):
    repo = repo_at(tmp_path)
    write_recovery_file(tmp_path)
    write_dismissed_file(tmp_path)
    repo.dismissed = True

    repo.save(ProjectState(event_name="Saved Event"), tmp_path / PROJECT_FILENAME)

    assert not (tmp_path / RECOVERY_FILENAME).exists()
    assert not dismissed_path(tmp_path).exists()
    assert repo.dismissed is False


def test_a_save_still_succeeds_when_a_recovery_copy_cannot_be_removed(tmp_path):
    repo = repo_at(tmp_path)
    target = tmp_path / PROJECT_FILENAME
    write_recovery_file(tmp_path, "stale")
    dismissed = dismissed_path(tmp_path)
    dismissed.mkdir()                                   # unlinking this raises IsADirectoryError

    repo.save(ProjectState(event_name="Saved Event"), target)

    assert json.loads(target.read_text(encoding="utf-8"))["event_name"] == "Saved Event"
    assert not (tmp_path / RECOVERY_FILENAME).exists()
    assert dismissed.is_dir()
    assert repo.dismissed is False


def test_a_load_resets_the_dismissed_flag(tmp_path):
    repo = repo_at(tmp_path)
    repo.dismiss_recovery()
    assert repo.dismissed is True

    repo.load(project_file(tmp_path, {"event_name": "On disk"}))

    assert repo.dismissed is False
    assert repo.write_recovery(ProjectState(event_name="Draft"), None) is True


# ------------------------------------------- opening and recovering never write


def test_load_never_writes_anything(tmp_path):
    repo = repo_at(tmp_path, default_characters=("Alisa",))
    path = project_file(tmp_path, media_payload(tmp_path, video=tmp_path / "gone.mkv"))
    write_recovery_file(tmp_path, json.dumps({"event_name": "not asked about"}))
    write_dismissed_file(tmp_path, "an older one")
    before = snapshot(tmp_path)

    loaded = repo.load(path)

    assert loaded.missing_media == ("video_path",)
    assert loaded.state.characters == ["Alisa"]
    assert snapshot(tmp_path) == before


def test_no_method_other_than_save_writes_a_user_project(tmp_path):
    repo = repo_at(tmp_path)
    path = project_file(tmp_path, {"event_name": "On disk"})
    write_recovery_file(tmp_path, json.dumps({"event_name": "Draft"}))
    before = (path.read_bytes(), path.stat().st_mtime_ns)

    repo.load(path)
    repo.accept_recovery()
    repo.recovery_status()
    repo.write_recovery(ProjectState(event_name="Newer draft"), path)
    repo.dismiss_recovery()
    repo.delete_recovery()

    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


# ------------------------------------------------------------------ the shape


def test_the_error_carries_a_code_a_status_and_no_path():
    message = "There is no project file to load."
    error = ProjectError(404, "project_not_found", message)

    assert isinstance(error, Exception)
    assert error.code == "project_not_found"
    assert error.status == 404
    assert str(error) == message


def test_the_value_types_are_frozen():
    loaded = LoadedProject(state=ProjectState(), source_path=None, missing_media=())
    status = RecoveryStatus(available=True, dismissed_copy=False)

    with pytest.raises(dataclasses.FrozenInstanceError):
        loaded.state = ProjectState(event_name="mutated")
    with pytest.raises(dataclasses.FrozenInstanceError):
        loaded.missing_media = ()
    with pytest.raises(dataclasses.FrozenInstanceError):
        status.available = False

    assert dataclasses.is_dataclass(loaded) and dataclasses.is_dataclass(status)


def test_two_repositories_share_nothing(tmp_path):
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    first = make_repo(tmp_path / "one" / RECOVERY_FILENAME)
    second = make_repo(tmp_path / "two" / RECOVERY_FILENAME, default_characters=("King",))
    path = project_file(tmp_path, {"event_name": "Basement Brawl"})

    first.write_recovery(ProjectState(event_name="Draft"), None)
    assert first.dismiss_recovery() is True

    assert first.dismissed is True
    assert second.dismissed is False
    assert second.recovery_status() == RecoveryStatus(available=False, dismissed_copy=False)
    assert second.delete_recovery() == 0
    assert first.recovery_status() == RecoveryStatus(available=False, dismissed_copy=True)
    assert second.load(path).state.characters == ["King"]
    assert first.load(path).state.characters == []


def test_the_repository_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(projects_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (ProjectRepository, LoadedProject, RecoveryStatus) + locks), (
            f"{name} is module-level state"
        )
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
    assert callable(ProjectRepository)


def test_the_service_imports_only_the_standard_library_and_models():
    """What a service may depend on: the standard library plus ``models``."""
    tree = ast.parse(Path(projects_module.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module)

    allowed = {
        "__future__",
        "contextlib",
        "dataclasses",
        "json",
        "os",
        "pathlib",
        "tempfile",
        "tekken_vod_helper.models",
        "typing",
    }
    assert "tekken_vod_helper.models" in imported
    assert sorted(imported - allowed) == []


# --------------------------------------------------------------- headless import


def _run_blocked(body: str, blocked: tuple) -> subprocess.CompletedProcess:
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/services/test_projects.py: " + name)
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


_USE_THE_SERVICE = """
import importlib, sys, tempfile
from pathlib import Path

projects = importlib.import_module('tekken_vod_helper.services.projects')
from tekken_vod_helper.models import ProjectState

with tempfile.TemporaryDirectory() as raw:
    root = Path(raw)
    repo = projects.ProjectRepository(root / 'recovery.tvh.json', default_characters=('Alisa',))
    target = root / 'project.tvh.json'
    state = ProjectState(event_name='Basement Brawl #7 (CAF\\u00c9 EDITION)', characters=['Nina'])
    repo.save(state, target)
    loaded = repo.load(target)
    assert loaded.state.to_dict() == state.to_dict()
    assert loaded.source_path == target
    assert loaded.missing_media == ()
    assert repo.write_recovery(loaded.state, target) is False
    assert repo.write_recovery(loaded.state, None) is True
    recovered = repo.accept_recovery()
    assert recovered.source_path is None
    assert recovered.state.characters == ['Nina']
    bare = root / 'bare.tvh.json'
    bare.write_text('{"event_name": "Basement Brawl"}', encoding='utf-8')
    assert repo.load(bare).state.characters == ['Alisa']
    assert repo.dismiss_recovery() is True
    assert repo.delete_recovery() == 1
    assert not (root / 'recovery.tvh.json.deleted').exists()
assert 'tekken_vod_helper.app' not in sys.modules, sorted(
    name for name in sys.modules if name.startswith('tekken_vod_helper'))
assert 'tekken_vod_helper.server' not in sys.modules, sorted(sys.modules)
print('OK')
"""


def test_the_service_imports_with_gui_dependencies_blocked():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_GUI))


def test_the_service_needs_no_http_layer_or_legacy_controller():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_WEB + BLOCKED_GUI))


def test_the_service_is_its_own_module():
    assert (REPO_ROOT / "tekken_vod_helper" / "services" / "projects.py").is_file()
    assert projects_module.__name__ == "tekken_vod_helper.services.projects"
    assert projects_module.__package__ == "tekken_vod_helper.services"
