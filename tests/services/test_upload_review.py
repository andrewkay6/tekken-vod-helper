"""Packet 19 — the upload matching and local review service.

Everything here drives :mod:`tekken_vod_helper.services.upload_review` in Python: no network, no
provider, no display, and no import of ``tekken_vod_helper.app`` in-process. The live video list
is written here in the same shape ``youtube_client.videos_as_rows`` produces (``video_id``,
``title``, ``privacy_status``, ``upload_status``, ``processing_status``, ``tags``), because this
packet's whole promise is that reading YouTube is somebody else's job.

The contract these checks hold to:

* A relocated export loads cleanly: ``_youtube_uploads/manifest.json`` names sidecars by the
  absolute paths of the machine that wrote them, and every one of them has to be found next to
  the manifest instead. ``tests/fixtures/migration/golden_export`` is a real export tree, so it
  is the witness for that -- including the ``thumbnail.jpg`` and ``youtube.json`` inside.
* An export ID matches whatever separator the operator's Studio left behind: ``tvh-001-7a33c8``,
  ``tvh_001_7A33C8`` and ``tvh 001 7a33c8`` are one clip.
* A confirmed saved match beats every heuristic, and one video belongs to one row. Two rows that
  saved-match the same video are both refused rather than one winning by iteration order; a row
  that already has its video is reserved *before* heuristics run, so it cannot strand a second
  row next to a free video. Two videos carrying one ID, or one video claimed by two rows, come
  back ambiguous with a reason and the candidate list.
* An edit is in memory and a save is a local file, never anything else: editing writes zero
  bytes, saving rewrites only its own row's ``youtube.json`` and its two text sidecars, through a
  temporary file, and the manifest and every sibling row survive byte-for-byte.
* Default visibility never demotes a published video, and the error type carries a code, a status
  and text that names no path -- including a manifest whose bytes are not valid UTF-8, which is
  the one read failure that would otherwise escape as a ``UnicodeDecodeError``.
* ``upload_review`` needs neither Tk nor the HTTP layer, imports nothing but the standard library
  and :mod:`tekken_vod_helper.services.exports`, and keeps no module-level mutable state, so two
  sessions over one export cannot see each other's pending edits.
"""

import ast
import hashlib
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tekken_vod_helper.services import upload_review as upload_review_module
from tekken_vod_helper.services.upload_review import (
    UploadReviewError,
    UploadReviewSession,
    extract_upload_id,
    load_export_entries,
    match_videos_to_entries,
    upload_title_match_key,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_EXPORT = REPO_ROOT / "tests" / "fixtures" / "migration" / "golden_export"
ORIGIN_ROOT = "C:/exports/basement-brawl-7"

#: The five export IDs the golden fixture carries, in manifest order.
GOLDEN_IDS = [
    "tvh-001-7a33c8",
    "tvh-002-c8c9b8",
    "tvh-003-7cd20f",
    "tvh-004-134d68",
    "tvh-005-48fd22",
]

BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")
BLOCKED_NETWORK = ("socket", "ssl", "urllib", "http", "requests", "googleapiclient")

SIDECAR_FIELDS = ("metadata_path", "thumbnail_path", "title_path", "description_path")


# ------------------------------------------------------------------------------- fixtures


def video(video_id, title="", **extra):
    """One YouTube video, in the shape ``youtube_client.videos_as_rows`` hands the review."""
    row = {
        "video_id": video_id,
        "title": title,
        "description": "",
        "privacy_status": "public",
        "upload_status": "processed",
        "processing_status": "succeeded",
        "tags": "KW Tekken, Tekken",
    }
    row.update(extra)
    return row


def build_export(root, rows, *, origin_root=ORIGIN_ROOT):
    """Write an export tree whose manifest still names the machine that produced it.

    ``rows`` is a list of per-clip mappings (``upload_id``, optional ``folder``, ``title``,
    ``description``, ``privacy_status``, ``tags`` and ``sidecars``). Sidecars are written into the
    match folder as a relocated export finds them, while every recorded path is under
    ``origin_root`` -- a root that does not exist on this host, which is exactly the state the
    resolver has to survive.
    """
    upload_root = Path(root) / "_youtube_uploads"
    upload_root.mkdir(parents=True, exist_ok=True)
    entries = []
    for spec in rows:
        upload_id = spec["upload_id"]
        folder = spec.get("folder") or upload_id
        match_dir = Path(root) / folder
        match_dir.mkdir(parents=True, exist_ok=True)
        metadata = {
            "upload_id": upload_id,
            "video_file": spec.get("video_file", "{}__clip.mp4".format(upload_id)),
            "match_folder": folder,
            "title": spec.get("title", "Title of {}".format(upload_id)),
            "description": spec.get("description", "Description of {}".format(upload_id)),
            "thumbnail_path": "{}/{}/thumbnail.jpg".format(origin_root, folder),
            "event_name": spec.get("event_name", "Basement Brawl #7"),
            "match_index": spec.get("match_index", 1),
            "start": spec.get("start", 10.0),
            "end": spec.get("end", 90.0),
            "tags": spec.get("tags", ["KW Tekken", "Tekken"]),
            "privacy_status": spec.get("privacy_status", "private"),
            "self_declared_made_for_kids": False,
        }
        (match_dir / "youtube.json").write_text(json.dumps(metadata, indent=2) + "\n",
                                                encoding="utf-8")
        for name in spec.get("sidecars", ("title.txt", "description.txt", "thumbnail.jpg")):
            (match_dir / name).write_bytes(("placeholder " + name).encode("utf-8"))
        entries.append({
            "upload_id": upload_id,
            "video_file": metadata["video_file"],
            "video_path": "{}/_youtube_uploads/{}".format(origin_root, metadata["video_file"]),
            "metadata_path": "{}/{}/youtube.json".format(origin_root, folder),
            "thumbnail_path": "{}/{}/thumbnail.jpg".format(origin_root, folder),
            "title_path": "{}/{}/title.txt".format(origin_root, folder),
            "description_path": "{}/{}/description.txt".format(origin_root, folder),
            "match_folder": folder,
        })
    write_manifest(Path(root), entries)
    return Path(root)


def write_manifest(root, entries, **extra):
    payload = {"version": 1, "upload_directory": "{}/_youtube_uploads".format(ORIGIN_ROOT),
               "entries": entries}
    payload.update(extra)
    manifest_path = Path(root) / "_youtube_uploads" / "manifest.json"
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def manifest_of(root):
    path = Path(root) / "_youtube_uploads" / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def disk_state(root):
    """Content and timestamps of every file under ``root``, keyed by relative path."""
    state = {}
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        stat = path.stat()
        state[str(path.relative_to(root))] = (
            hashlib.sha256(path.read_bytes()).hexdigest(),
            stat.st_mtime_ns,
            stat.st_size,
        )
    return state


def entry_row(upload_id, **extra):
    row = {"upload_id": upload_id}
    row.update(extra)
    return row


@pytest.fixture
def export(tmp_path):
    """A copy of the real relocated golden export, safe to write into."""
    destination = tmp_path / "export"
    shutil.copytree(GOLDEN_EXPORT, destination)
    return destination


def review_session(export_dir, videos, **kwargs):
    return UploadReviewSession.from_export(export_dir, videos, **kwargs)


# ------------------------------------------------------------------ loading a relocated export


def test_the_golden_export_loads_every_queued_clip(export):
    entries = load_export_entries(export)
    assert [entry["upload_id"] for entry in entries] == GOLDEN_IDS
    assert all(entry["metadata"] for entry in entries), "a row loaded with no metadata"


def test_the_upload_folder_itself_is_accepted_too(export):
    from_root = load_export_entries(export)
    from_upload_folder = load_export_entries(export / "_youtube_uploads")
    assert from_upload_folder == from_root


def test_every_relocated_sidecar_resolves_to_a_file_on_disk(export):
    entries = load_export_entries(export)
    for entry in entries:
        for field in SIDECAR_FIELDS:
            recorded = "{}/{}".format(ORIGIN_ROOT, entry["match_folder"])
            assert entry[field].startswith(str(export)), (field, entry[field])
            assert recorded not in entry[field]
            assert Path(entry[field]).is_file(), (field, entry[field])
        assert Path(entry["metadata_path"]).name == "youtube.json"
        assert Path(entry["thumbnail_path"]).name == "thumbnail.jpg"


def test_the_relocated_youtube_json_is_the_one_that_was_read(export):
    entry = load_export_entries(export)[0]
    copied = export / entry["match_folder"] / "youtube.json"
    on_disk = json.loads(copied.read_text(encoding="utf-8"))
    # The one field the loader rewrites is the thumbnail, whose origin path is dead here too.
    on_disk.pop("thumbnail_path")
    metadata = dict(entry["metadata"])
    metadata.pop("thumbnail_path")
    assert metadata == on_disk
    assert entry["metadata"]["upload_id"] == "tvh-001-7a33c8"
    assert entry["metadata"]["title"] == (
        "Ag (Claudio) vs CrispyBacon (Alisa) - Winners Round 1 - Basement Brawl #7 (CAFÉ EDITION)"
    )


def test_the_relocated_thumbnail_inside_the_metadata_is_rewritten_too(export):
    entry = load_export_entries(export)[0]
    thumbnail = Path(entry["metadata"]["thumbnail_path"])
    assert not str(thumbnail).startswith(ORIGIN_ROOT)
    assert thumbnail == Path(entry["thumbnail_path"])
    assert thumbnail.is_file() and thumbnail.stat().st_size > 0


def test_the_video_path_is_left_as_recorded(export):
    entry = load_export_entries(export)[0]
    assert entry["video_path"].startswith(ORIGIN_ROOT)
    assert entry["video_file"].startswith("tvh-001-7a33c8__")


def test_loading_the_export_writes_nothing_at_all(export):
    before = disk_state(export)
    load_export_entries(export)
    session = review_session(export, [video("v1", "tvh_001_7a33c8 x")])
    session.list_rows()
    session.edit_row("tvh-001-7a33c8", title="Draft")
    assert disk_state(export) == before


def test_the_recorded_path_wins_when_it_exists(tmp_path):
    real = tmp_path / "origin" / "01_clip"
    real.mkdir(parents=True)
    (real / "youtube.json").write_text(json.dumps({"upload_id": "tvh-001-abc123",
                                                   "title": "From the origin path"}),
                                       encoding="utf-8")
    root = tmp_path / "export"
    build_export(root, [entry_row("tvh-001-abc123", title="From the relocated copy")])
    entries = manifest_of(root)["entries"]
    entries[0]["metadata_path"] = str(real / "youtube.json")
    write_manifest(root, entries)

    entry = load_export_entries(root)[0]
    assert Path(entry["metadata_path"]) == real / "youtube.json"
    assert entry["metadata"]["title"] == "From the origin path"


def test_a_sidecar_that_is_nowhere_keeps_the_recorded_path(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-abc123")])
    shutil.rmtree(root / "tvh-001-abc123")

    entry = load_export_entries(root)[0]
    assert entry["metadata"] == {}
    assert entry["metadata_path"] == "{}/tvh-001-abc123/youtube.json".format(ORIGIN_ROOT)


def test_a_corrupt_sidecar_is_no_metadata_rather_than_no_row(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-abc123")])
    (root / "tvh-001-abc123" / "youtube.json").write_text("{ not json", encoding="utf-8")

    entry = load_export_entries(root)[0]
    assert entry["metadata"] == {}
    assert entry["upload_id"] == "tvh-001-abc123"


def test_the_upload_id_falls_back_to_the_sidecar_it_names(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-abc123")])
    entries = manifest_of(root)["entries"]
    entries[0].pop("upload_id")
    write_manifest(root, entries)

    assert load_export_entries(root)[0]["upload_id"] == "tvh-001-abc123"


def test_entries_that_are_not_objects_are_skipped(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-abc123")])
    write_manifest(root, ["nope", 3, entry_row("tvh-002-bbbbbb")])

    assert [entry["upload_id"] for entry in load_export_entries(root)] == ["tvh-002-bbbbbb"]


def test_every_entry_keeps_the_fields_the_manifest_carried(export):
    recorded = manifest_of(export)["entries"][0]
    entry = load_export_entries(export)[0]
    for field in recorded:
        assert field in entry, field
    assert entry["match_folder"] == recorded["match_folder"]


# ------------------------------------------------------------------------- manifest failures


def assert_path_free(error, *needles):
    text = str(error) + " " + error.message + " " + repr(error.args)
    assert error.message, "an error with no text is not reportable"
    for needle in needles:
        assert str(needle) not in text, (needle, text)
    assert "/" not in error.message or "https://" in error.message, error.message


def test_a_missing_manifest_is_reported_without_naming_a_folder(tmp_path):
    with pytest.raises(UploadReviewError) as error:
        load_export_entries(tmp_path / "deeply" / "nested" / "missing")
    assert error.value.code == "manifest_not_found"
    assert error.value.status == 404
    assert_path_free(error.value, tmp_path)


def test_a_manifest_that_is_a_directory_is_not_a_manifest(tmp_path):
    root = tmp_path / "export"
    (root / "_youtube_uploads" / "manifest.json").mkdir(parents=True)
    with pytest.raises(UploadReviewError) as error:
        load_export_entries(root)
    assert error.value.code == "manifest_not_found"
    assert error.value.status == 404


@pytest.mark.parametrize("name", ["manifest.JSON", "youtube_manifest.json"])
def test_a_similarly_named_file_does_not_count(tmp_path, name):
    root = tmp_path / "export"
    (root / "_youtube_uploads").mkdir(parents=True)
    (root / "_youtube_uploads" / name).write_text('{"entries": []}', encoding="utf-8")
    with pytest.raises(UploadReviewError) as error:
        load_export_entries(root)
    assert error.value.code == "manifest_not_found"


@pytest.mark.parametrize(
    "body",
    [
        b"\xff",
        b"\xff\xfe",
        b'{"version": 1, "entries": []}\xff',
        b'{"version": 1, "entries": [{"upload_id": "tvh-001-\xc3"]}',
        b"\x00\x01\x02\x03",
    ],
    ids=["single-byte", "bom-like", "trailing-byte", "inside-a-string", "binary"],
)
def test_a_manifest_that_is_not_valid_utf8_is_refused_as_a_manifest(export, body):
    # The regression this pins: ``Path.read_text`` raises UnicodeDecodeError before JSON ever
    # runs, and that error names the file and its encoding. A caller must see 422 instead.
    manifest_path = export / "_youtube_uploads" / "manifest.json"
    manifest_path.write_bytes(body)
    with pytest.raises(UploadReviewError) as error:
        load_export_entries(export)
    assert error.value.code == "manifest_invalid"
    assert error.value.status == 422
    assert not isinstance(error.value, UnicodeDecodeError)
    assert_path_free(error.value, export, manifest_path.parent)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"not json at all",
        b"[]",
        b'"a string"',
        b'{"entries": {}}',
        b'{"entries": 3}',
    ],
    ids=["empty", "open-brace", "text", "list-root", "string-root", "mapping-entries",
         "number-entries"],
)
def test_a_manifest_that_is_not_a_readableObject_is_refused(export, body):
    (export / "_youtube_uploads" / "manifest.json").write_bytes(body)
    with pytest.raises(UploadReviewError) as error:
        load_export_entries(export)
    assert error.value.code == "manifest_invalid"
    assert error.value.status == 422
    assert_path_free(error.value, export)


def test_a_manifest_that_is_valid_json_still_loads_an_empty_queue(tmp_path):
    root = tmp_path / "export"
    (root / "_youtube_uploads").mkdir(parents=True)
    (root / "_youtube_uploads" / "manifest.json").write_text('{"version": 1}', encoding="utf-8")
    assert load_export_entries(root) == []


# ------------------------------------------------------------------------- export ID parsing


@pytest.mark.parametrize(
    "text",
    [
        "tvh-001-7a33c8",
        "tvh_001_7a33c8",
        "tvh 001 7a33c8",
        "TVH-001-7A33C8",
        "tvh_001_7A33c8__Mattiniero_Reina.mp4",
        "Watch tvh 002 c8c9b8 next",
        "  tvh-003-7cd20f  -  Grand Final",
        "prefix tvh_004_134d68 suffix",
    ],
)
def test_an_export_id_is_read_out_of_any_spelling(text):
    found = extract_upload_id(text)
    assert found.startswith("tvh-")
    assert found == found.lower()
    assert "_" not in found and " " not in found
    assert extract_upload_id(found) == found


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no id here",
        "tvh-1-7a33c8",
        "tvh-0001-7a33c8",
        "tvh-001-7a33c",
        "tvh-001-7a33c89",
        "tvh-001-zzzzzz",
        "attvh-001-7a33c8",
        "tvh-001-7a33c8x",
    ],
)
def test_something_that_is_not_an_export_id_stays_unmatched(text):
    assert extract_upload_id(text) == ""


@pytest.mark.parametrize(
    "text, expected",
    [
        ("tvh-001-7a33c8", ["tvh-001-7a33c8"]),
        ("tvh-001-7a33c8 and tvh_002_c8c9b8", ["tvh-001-7a33c8", "tvh-002-c8c9b8"]),
        ("tvh-001-7a33c8 again tvh-001-7a33c8", ["tvh-001-7a33c8"]),
        ("TVH 003 7CD20F", ["tvh-003-7cd20f"]),
        ("no id", []),
        ("", []),
    ],
    ids=["one", "two", "repeat", "spaced-case", "none", "empty"],
)
def test_every_id_a_title_carries_is_counted(text, expected):
    assert upload_review_module.upload_ids_in(text) == expected


def test_the_title_key_folds_accents_punctuation_and_the_id():
    plain = upload_title_match_key("Ag (Claudio) vs CrispyBacon (Alisa) - Basement Brawl #7")
    spaced = upload_title_match_key("  Ag   (Claudio)  vs  CrispyBacon  (Alisa)  Basement Brawl 7 ")
    accented = upload_title_match_key("Ag Café vs CrispyBacon - Basement Brawl #7")
    folded = upload_title_match_key("Ag Cafe vs CrispyBacon - Basement Brawl #7")
    assert plain == spaced
    assert accented == folded
    with_id = upload_title_match_key("tvh_001_7a33c8 - Ag (Claudio) vs CrispyBacon (Alisa) "
                                     "- Basement Brawl #7")
    assert with_id == plain
    assert upload_title_match_key("tvh-001-7a33c8") == ""
    assert upload_title_match_key("") == ""


# ------------------------------------------------------------------------- matching videos


@pytest.mark.parametrize(
    "title",
    ["tvh-001-7a33c8 Ag vs Crispy", "tvh_001_7A33C8 Ag vs Crispy", "tvh 001 7a33c8 Ag vs Crispy"],
    ids=["hyphen", "underscore", "space"],
)
def test_underscores_spaces_and_hyphens_are_one_identity(tmp_path, title):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    rows = match_videos_to_entries(load_export_entries(root), [video("vid-a", title)])
    assert rows[0]["matched_video_id"] == "vid-a"
    assert rows[0]["match_method"] == "upload ID in title"
    assert not rows[0]["ambiguous"]


def test_a_filename_carries_the_identity_when_the_title_lost_it(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    rows = match_videos_to_entries(
        load_export_entries(root),
        [video("vid-a", "Re-titled by the operator", video_file="tvh_001_7A33C8__Ag_vs.mp4")],
    )
    assert rows[0]["matched_video_id"] == "vid-a"
    assert rows[0]["match_method"] == "upload ID in filename"


def test_a_title_that_agrees_is_matched_even_without_the_id(tmp_path):
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8",
                                   title="Ag (Claudio) vs CrispyBacon (Alisa) - Basement Brawl #7")])
    rows = match_videos_to_entries(
        load_export_entries(root),
        [video("vid-a", "Ag (Claudio) vs CrispyBacon (Alisa)  Basement Brawl 7")],
    )
    assert rows[0]["matched_video_id"] == "vid-a"
    assert rows[0]["match_method"] == "metadata title"


def test_a_video_naming_two_clips_is_evidence_for_both_and_a_match_for_neither(tmp_path):
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8"), entry_row("tvh-002-c8c9b8")])
    rows = match_videos_to_entries(
        load_export_entries(root),
        [video("vid-a", "tvh-001-7a33c8 also tvh-002-c8c9b8")],
    )
    for row in rows:
        assert row["ambiguous"] is True, row
        assert row["matched_video_id"] == ""
        assert row["ambiguity_reason"] == "multiple_entries"
        assert row["candidates"] == ["vid-a"]


def test_one_video_claimed_by_two_rows_refuses_both_of_them(tmp_path):
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8", title="Grand Final"),
                         entry_row("tvh-002-c8c9b8", title="Grand Final")])
    rows = match_videos_to_entries(load_export_entries(root), [video("vid-a", "Grand Final")])
    for row in rows:
        assert row["ambiguous"] is True, row
        assert row["matched_video_id"] == ""
        assert row["ambiguity_reason"] == "multiple_entries"


def test_an_id_and_an_agreeing_title_are_two_candidates_not_a_preference(tmp_path):
    # Legacy read a title's single ID and stopped; a re-upload that keeps the old title is
    # evidence about two videos, and choosing the "stronger" kind silently is a guess.
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8",
                                                        title="Ag (Claudio) vs CrispyBacon")])
    rows = match_videos_to_entries(
        load_export_entries(root),
        [video("vid-exact", "Ag (Claudio) vs CrispyBacon"),
         video("vid-id", "tvh-001-7a33c8 (revised)")],
    )
    assert rows[0]["ambiguous"] is True
    assert rows[0]["ambiguity_reason"] == "multiple_videos"
    assert sorted(rows[0]["candidates"]) == ["vid-exact", "vid-id"]
    alone = match_videos_to_entries(load_export_entries(root), [video("vid-id",
                                                                     "tvh-001-7a33c8 (revised)")])
    assert alone[0]["matched_video_id"] == "vid-id"
    assert alone[0]["match_method"] == "upload ID in title"


def test_a_saved_match_overrides_what_the_heuristics_would_have_said(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    entries = load_export_entries(root)
    rows = match_videos_to_entries(
        entries,
        [video("vid-by-id", "tvh-001-7a33c8 Ag vs Crispy"), video("vid-saved", "something else")],
        saved_matches={"tvh-001-7a33c8": "vid-saved"},
    )
    assert rows[0]["matched_video_id"] == "vid-saved"
    assert rows[0]["match_method"] == "saved video ID"
    assert not rows[0]["ambiguous"]


def test_a_saved_match_to_a_video_that_is_gone_falls_back_to_the_id(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    rows = match_videos_to_entries(
        load_export_entries(root),
        [video("vid-live", "tvh-001-7a33c8 Ag vs Crispy")],
        saved_matches={"tvh-001-7a33c8": "vid-deleted"},
    )
    assert rows[0]["matched_video_id"] == "vid-live"
    assert rows[0]["match_method"] == "upload ID in title"
    assert rows[0]["saved_video_id"] == "vid-deleted"


def test_saved_ids_may_arrive_in_any_separator_spelling(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    rows = match_videos_to_entries(load_export_entries(root), [video("vid-a", "anything")],
                                   saved_matches={"TVH_001_7A33C8": "vid-a"})
    assert rows[0]["matched_video_id"] == "vid-a"


def test_two_videos_carrying_one_id_are_refused_rather_than_pick_one(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    rows = match_videos_to_entries(
        load_export_entries(root),
        [video("vid-a", "tvh-001-7a33c8 first upload"),
         video("vid-b", "tvh_001_7a33c8 duplicate upload")],
    )
    row = rows[0]
    assert row["ambiguous"] is True
    assert row["matched_video_id"] == ""
    assert row["video"] is None
    assert row["ambiguity_reason"] == "multiple_videos"
    assert sorted(row["candidates"]) == ["vid-a", "vid-b"]
    assert row["ambiguity_detail"]


def test_two_rows_saved_against_one_video_are_both_refused(tmp_path):
    # The conflict the reviewer named: a saved map that names one video twice must never come
    # back with that video on two rows, because the second row's edits would be submitted
    # against the first row's footage.
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8"), entry_row("tvh-002-c8c9b8")])
    entries = load_export_entries(root)
    videos = [video("vid-a", "tvh-001-7a33c8 first"), video("vid-b", "tvh-002-c8c9b8 second")]
    rows = match_videos_to_entries(entries, videos,
                                   saved_matches={"tvh-001-7a33c8": "vid-a",
                                                  "tvh-002-c8c9b8": "vid-a"})
    holders = [row for row in rows if row["matched_video_id"] == "vid-a"]
    assert holders == []
    for row in rows[:2]:
        assert row["ambiguous"] is True, row
        assert row["ambiguity_reason"] == "conflicting_saved_matches"
        assert row["matched_video_id"] == ""
    assert [row["ambiguity_reason"] for row in rows[2:]] == []


def test_a_conflict_is_refused_even_though_each_row_could_have_matched_alone(tmp_path):
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8"), entry_row("tvh-002-c8c9b8")])
    videos = [video("vid-a", "tvh-001-7a33c8 first"), video("vid-b", "tvh-002-c8c9b8 second")]
    rows = match_videos_to_entries(load_export_entries(root), videos,
                                   saved_matches={"tvh-001-7a33c8": "vid-a",
                                                  "tvh-002-c8c9b8": "vid-a"})
    assert [row["matched_video_id"] for row in rows] == ["", ""]
    assert all(row["candidates"] == ["vid-a"] for row in rows)


def test_a_row_that_already_has_its_video_does_not_strand_a_free_one(tmp_path):
    # The other half of the same rule, and the reason reservation happens before heuristics:
    # row A's saved claim is settled, so its own title must not occupy vid-b and leave row B
    # with nothing to match.
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8", title="Grand Final"),
                         entry_row("tvh-002-c8c9b8", title="Grand Final")])
    entries = load_export_entries(root)
    videos = [video("vid-a", "tvh-001-7a33c8 (already titled)"), video("vid-b", "Grand Final")]
    without_saved = match_videos_to_entries(entries, videos)
    assert [row["ambiguity_reason"] for row in without_saved] == ["multiple_videos",
                                                                  "multiple_entries"]
    assert [row["matched_video_id"] for row in without_saved] == ["", ""]

    rows = match_videos_to_entries(entries, videos, saved_matches={"tvh-001-7a33c8": "vid-a"})
    assert [row["matched_video_id"] for row in rows] == ["vid-a", "vid-b"]
    assert rows[0]["match_method"] == "saved video ID"
    assert rows[1]["match_method"] == "metadata title"
    assert not any(row["ambiguous"] for row in rows)


def test_a_video_someone_else_saved_cannot_be_handed_to_a_second_row(tmp_path):
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8"), entry_row("tvh-002-c8c9b8")])
    rows = match_videos_to_entries(
        load_export_entries(root),
        [video("vid-a", "tvh-001-7a33c8 and tvh-002-c8c9b8")],
        saved_matches={"tvh-001-7a33c8": "vid-a"},
    )
    assert rows[0]["matched_video_id"] == "vid-a"
    assert rows[1]["ambiguous"] is True
    assert rows[1]["ambiguity_reason"] == "video_matched_elsewhere"
    assert rows[1]["candidates"] == ["vid-a"]


def test_two_rows_sharing_one_export_id_are_ambiguous_for_both(tmp_path):
    root = build_export(tmp_path / "export",
                        [entry_row("tvh-001-7a33c8", folder="first"),
                         entry_row("tvh-001-7a33c8", folder="second")])
    rows = match_videos_to_entries(load_export_entries(root),
                                   [video("vid-a", "tvh-001-7a33c8")])
    for row in rows:
        assert row["ambiguous"] is True
        assert row["ambiguity_reason"] == "duplicate_upload_id"
        assert row["matched_video_id"] == ""


def test_a_row_without_an_export_id_is_simply_unmatched(tmp_path):
    root = tmp_path / "export"
    build_export(root, [entry_row("tvh-001-7a33c8")])
    entries = manifest_of(root)["entries"]
    entries.append({"upload_id": "", "match_folder": "", "metadata_path": "", "video_file": ""})
    write_manifest(root, entries)

    rows = match_videos_to_entries(load_export_entries(root), [video("vid-a", "tvh-001-7a33c8")])
    assert len(rows) == 2, "a manifest row is still a row, even an anonymous one"
    assert rows[0]["matched_video_id"] == "vid-a"
    assert rows[1]["upload_id"] == ""
    assert rows[1]["matched_video_id"] == ""
    assert rows[1]["ambiguous"] is False
    assert rows[1]["ambiguity_reason"] == ""
    assert rows[1]["unmatched_reason"] == "missing_upload_id"


def test_rows_with_nothing_to_match_stay_clean_and_unmatched(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    rows = match_videos_to_entries(load_export_entries(root),
                                   [video("vid-a", "an unrelated live video")])
    assert rows[0]["matched_video_id"] == ""
    assert rows[0]["ambiguous"] is False
    assert rows[0]["ambiguity_reason"] == ""
    assert rows[0]["unmatched_reason"] == "no_video_match"


def test_videos_without_an_id_are_not_candidates_at_all(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    rows = match_videos_to_entries(load_export_entries(root),
                                   [{"title": "tvh-001-7a33c8", "video_id": ""}])
    assert rows[0]["matched_video_id"] == ""
    assert rows[0]["ambiguity_reason"] == ""


def test_results_are_one_per_entry_in_entry_order_with_their_own_snapshot(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8"),
                                              entry_row("tvh-002-c8c9b8")])
    entries = load_export_entries(root)
    rows = match_videos_to_entries(entries, [video("vid-b", "tvh-002-c8c9b8")])
    assert [row["upload_id"] for row in rows] == ["tvh-001-7a33c8", "tvh-002-c8c9b8"]
    assert rows[1]["video"]["video_id"] == "vid-b"
    assert rows[0]["video"] is None
    assert rows[0]["metadata"]["upload_id"] == "tvh-001-7a33c8"
    assert set(rows[0]) >= {"upload_id", "matched_video_id", "ambiguous", "ambiguity_reason",
                            "ambiguity_detail", "match_method", "saved_video_id", "candidates",
                            "entry", "metadata", "video"}


def test_matching_is_a_function_of_its_arguments_only(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8")])
    entries = load_export_entries(root)
    videos = [video("vid-a", "tvh-001-7a33c8")]
    first = match_videos_to_entries(entries, videos)
    second = match_videos_to_entries(entries, videos)
    assert first == second
    first[0]["candidates"].append("tampered")
    first[0]["metadata"]["title"] = "tampered"
    assert second == match_videos_to_entries(entries, videos)


def test_matching_refuses_an_entry_that_is_not_a_mapping(tmp_path):
    with pytest.raises(UploadReviewError) as error:
        match_videos_to_entries(["a bare string"], [])
    assert error.value.code == "manifest_invalid"


def test_an_empty_review_matches_nothing():
    assert match_videos_to_entries([], []) == []
    assert match_videos_to_entries([], [video("vid-a", "tvh-001-7a33c8")]) == []


# --------------------------------------------------------------------------- the session


def test_a_session_from_a_relocated_export_reads_all_five_rows(export):
    session = review_session(export, [])
    rows = session.list_rows()
    assert [row["upload_id"] for row in rows] == GOLDEN_IDS
    assert all(row["matched_video_id"] == "" for row in rows)
    assert all(row["effective_metadata"]["privacy_status"] == "private" for row in rows)
    assert all(not row["dirty"] and not row["saved_locally"] for row in rows)


def test_list_rows_reports_every_field_the_review_screen_needs(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8",
                                            local_thumbnail_path="/live/thumb.jpg")])
    row = session.list_rows()[0]
    for field in ("upload_id", "matched_video_id", "ambiguous", "dirty", "saved_locally",
                  "effective_metadata", "live_metadata"):
        assert field in row, field
    assert row["live_metadata"]["thumbnail_path"] == "/live/thumb.jpg"
    assert row["live_metadata"]["tags"] == ["KW Tekken", "Tekken"], "comma text is a list here"
    assert row["effective_metadata"]["thumbnail_path"] == row["metadata"]["thumbnail_path"]
    assert Path(row["entry"]["metadata_path"]).is_file()


def test_a_session_reports_a_conflicting_saved_map_as_ambiguous(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8"),
                                      video("vid-b", "tvh-002-c8c9b8")],
                             saved_matches={"tvh-001-7a33c8": "vid-a",
                                            "tvh-002-c8c9b8": "vid-a"})
    rows = session.list_rows()
    assert [row["matched_video_id"] for row in rows[:2]] == ["", ""]
    assert all(row["ambiguous"] for row in rows[:2])
    assert all(row["ambiguity_reason"] == "conflicting_saved_matches" for row in rows[:2])


def test_a_saved_match_in_a_session_does_not_block_a_free_video(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8"),
                                      video("vid-b", "tvh-002-c8c9b8")],
                             saved_matches={"tvh-001-7a33c8": "vid-a"})
    rows = session.list_rows()
    assert [row["matched_video_id"] for row in rows[:2]] == ["vid-a", "vid-b"]
    assert not any(row["ambiguous"] for row in rows)


def test_set_manual_match_records_the_pairing_and_re_matches(export):
    session = review_session(export, [video("vid-a", "an unrelated title"),
                                      video("vid-b", "another unrelated title")])
    assert all(row["matched_video_id"] == "" for row in session.list_rows())

    row = session.set_manual_match("tvh-001-7a33c8", "vid-a")
    assert row["matched_video_id"] == "vid-a"
    assert row["match_method"] == "saved video ID"
    assert session.saved_matches == {"tvh-001-7a33c8": "vid-a"}
    assert session.list_rows()[0]["matched_video_id"] == "vid-a"
    assert session.list_rows()[1]["matched_video_id"] == ""


def test_set_manual_match_overrides_a_wrong_automatic_match(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8"),
                                      video("vid-b", "tvh-001-7a33c8 duplicate")])
    assert session.list_rows()[0]["ambiguous"] is True

    row = session.set_manual_match("tvh-001-7a33c8", "vid-b")
    assert row["matched_video_id"] == "vid-b"
    assert row["ambiguity_reason"] == ""
    assert not session.list_rows()[0]["ambiguous"]


def test_set_manual_match_refuses_a_video_another_row_saved(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8"),
                                      video("vid-b", "tvh-002-c8c9b8")],
                             saved_matches={"tvh-002-c8c9b8": "vid-b"})
    with pytest.raises(UploadReviewError) as error:
        session.set_manual_match("tvh-001-7a33c8", "vid-b")
    assert error.value.code == "ambiguous_match"
    assert error.value.status == 409
    assert session.saved_matches == {"tvh-002-c8c9b8": "vid-b"}
    assert session.list_rows()[1]["matched_video_id"] == "vid-b"


def test_set_manual_match_can_untie_a_saved_conflict(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8"),
                                      video("vid-b", "tvh-002-c8c9b8")],
                             saved_matches={"tvh-001-7a33c8": "vid-a",
                                            "tvh-002-c8c9b8": "vid-a"})
    assert all(row["ambiguous"] for row in session.list_rows()[:2])

    session.set_manual_match("tvh-002-c8c9b8", "vid-b")
    rows = session.list_rows()
    assert [row["matched_video_id"] for row in rows[:2]] == ["vid-a", "vid-b"]
    assert not any(row["ambiguous"] for row in rows[:2])
    assert session.saved_matches == {"tvh-001-7a33c8": "vid-a", "tvh-002-c8c9b8": "vid-b"}


def test_set_manual_match_displaces_a_row_that_had_only_a_heuristic(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-7a33c8"),
                                              entry_row("tvh-002-c8c9b8")])
    session = review_session(root, [video("vid-a", "tvh-002-c8c9b8")])
    assert session.list_rows()[1]["matched_video_id"] == "vid-a"

    session.set_manual_match("tvh-001-7a33c8", "vid-a")
    rows = session.list_rows()
    assert rows[0]["matched_video_id"] == "vid-a"
    assert rows[1]["matched_video_id"] == ""
    assert rows[1]["ambiguous"] is True
    assert rows[1]["ambiguity_reason"] == "video_matched_elsewhere"


def test_set_manual_match_drops_the_edits_written_for_the_old_pairing(export):
    session = review_session(export, [video("vid-a", "one"), video("vid-b", "two")])
    session.edit_row("tvh-001-7a33c8", title="Written for vid-a")
    row = session.set_manual_match("tvh-001-7a33c8", "vid-a")
    assert row["dirty"] is False
    assert row["effective_metadata"]["title"] != "Written for vid-a"


@pytest.mark.parametrize(
    "upload_id, video_id, code",
    [
        ("tvh-999-999999", "vid-a", "row_not_found"),
        ("", "vid-a", "row_not_found"),
        ("tvh-001-7a33c8", "vid-missing", "invalid_metadata"),
        ("tvh-001-7a33c8", "", "invalid_metadata"),
    ],
    ids=["unknown-row", "blank-row", "unknown-video", "blank-video"],
)
def test_set_manual_match_refuses_a_pair_it_cannot_name(export, upload_id, video_id, code):
    session = review_session(export, [video("vid-a", "one")])
    with pytest.raises(UploadReviewError) as error:
        session.set_manual_match(upload_id, video_id)
    assert error.value.code == code
    assert_path_free(error.value, export)


# ------------------------------------------------------------------------------ edits


def test_an_edit_is_marked_dirty_and_touches_no_file(export):
    before = disk_state(export)
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])

    row = session.edit_row("tvh-001-7a33c8", title="Ag vs Crispy - Winners Round 1")
    assert row["dirty"] is True
    assert row["pending"] == {"title": "Ag vs Crispy - Winners Round 1"}
    assert row["effective_metadata"]["title"] == "Ag vs Crispy - Winners Round 1"
    assert row["saved_locally"] is False
    assert disk_state(export) == before, "an edit must not write anything"


def test_an_edit_leaves_every_other_row_alone(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    session.edit_row("tvh-001-7a33c8", title="Only this row")
    rows = session.list_rows()
    assert rows[0]["dirty"] is True
    assert all(not row["dirty"] for row in rows[1:])
    assert rows[1]["effective_metadata"]["title"] == rows[1]["metadata"]["title"]


def test_edits_accumulate_and_each_field_is_independent(export):
    session = review_session(export, [])
    session.edit_row("tvh-001-7a33c8", title="First")
    row = session.edit_row("tvh-001-7a33c8", description="Second", tags=["A", "B"])
    assert row["pending"] == {"title": "First", "description": "Second", "tags": ["A", "B"]}
    assert row["effective_metadata"]["title"] == "First"
    assert row["effective_metadata"]["thumbnail_path"] == row["metadata"]["thumbnail_path"]


@pytest.mark.parametrize(
    "value, expected",
    [
        (["A", "B"], ["A", "B"]),
        ("A, B", ["A", "B"]),
        ("  A ,, B  ", ["A", "B"]),
        ([], []),
        ("", []),
        (("Tekken 8",), ["Tekken 8"]),
    ],
    ids=["list", "comma-text", "sloppy-text", "empty-list", "empty-text", "tuple"],
)
def test_tags_arrive_as_a_list_however_the_editor_had_them(export, value, expected):
    session = review_session(export, [])
    row = session.edit_row("tvh-001-7a33c8", tags=value)
    assert row["effective_metadata"]["tags"] == expected


def test_reverting_a_field_to_what_the_row_says_leaves_it_clean(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8",
                                            privacy_status="public")])
    original = session.list_rows()[0]["metadata"]["title"]
    row = session.edit_row("tvh-001-7a33c8", title=original)
    assert row["dirty"] is False
    assert row["pending"] == {}

    changed = session.edit_row("tvh-001-7a33c8", title="Something else")
    assert changed["dirty"] is True
    assert session.edit_row("tvh-001-7a33c8", title=original)["dirty"] is False


def test_asking_for_the_visibility_the_row_already_shows_is_not_an_edit(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    assert session.default_visibility("tvh-001-7a33c8") == "public"
    row = session.edit_row("tvh-001-7a33c8", privacy_status="public")
    assert row["dirty"] is False
    assert session.edit_row("tvh-001-7a33c8", privacy_status="private")["dirty"] is True


@pytest.mark.parametrize("value", [None, 5, ["ok", 7], {"a": 1}, True],
                         ids=["none", "number", "mixed-list", "mapping", "boolean"])
def test_an_edit_that_is_not_text_or_a_tag_list_is_refused(export, value):
    session = review_session(export, [])
    with pytest.raises(UploadReviewError) as error:
        session.edit_row("tvh-001-7a33c8", title=value)
    assert error.value.code == "invalid_metadata"
    assert error.value.status == 422
    assert session.list_rows()[0]["dirty"] is False


@pytest.mark.parametrize("value", ["unlisted ", "PUBLIC", "private"], ids=["trim", "case", "plain"])
def test_a_visibility_the_review_cannot_offer_is_refused(export, value):
    # Only the three YouTube accepts; "unlisted " with a trailing space is one of them.
    session = review_session(export, [])
    row = session.edit_row("tvh-001-7a33c8", privacy_status=value)
    assert row["effective_metadata"]["privacy_status"] == value.strip().lower()


@pytest.mark.parametrize("value", ["secret", "", "Public!", None],
                         ids=["unknown", "blank", "punctuated", "none"])
def test_an_unusable_visibility_is_refused_rather_than_guessed(export, value):
    session = review_session(export, [])
    with pytest.raises(UploadReviewError) as error:
        session.edit_row("tvh-001-7a33c8", privacy_status=value)
    assert error.value.code == "invalid_metadata"


def test_tags_must_be_tags(export):
    session = review_session(export, [])
    with pytest.raises(UploadReviewError) as error:
        session.edit_row("tvh-001-7a33c8", tags=7)
    assert error.value.code == "invalid_metadata"


@pytest.mark.parametrize("upload_id", ["tvh-999-999999", ""])
def test_editing_a_row_that_is_not_there_is_a_404(export, upload_id):
    session = review_session(export, [])
    with pytest.raises(UploadReviewError) as error:
        session.edit_row(upload_id, title="x")
    assert error.value.code == "row_not_found"
    assert error.value.status == 404
    assert_path_free(error.value, export)


def test_an_edit_never_reaches_the_disk_of_another_row(export):
    before = disk_state(export)
    session = review_session(export, [])
    for upload_id in GOLDEN_IDS:
        session.edit_row(upload_id, title="Draft " + upload_id)
    assert disk_state(export) == before


# --------------------------------------------------------------------- default visibility


def test_an_unmatched_row_keeps_the_private_default_the_export_wrote(export):
    session = review_session(export, [])
    assert session.default_visibility("tvh-001-7a33c8") == "private"
    assert all(row["effective_metadata"]["privacy_status"] == "private"
               for row in session.list_rows())


@pytest.mark.parametrize("live", ["public", "private", "unlisted"],
                         ids=["public", "private", "unlisted"])
def test_a_matched_row_with_export_metadata_never_defaults_to_private(export, live):
    # Every export sidecar says private. Submitting that for a video the operator is looking at
    # live is how a public clip gets demoted, so legacy forced public here and this keeps it.
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8", privacy_status=live)])
    row = session.list_rows()[0]
    assert row["matched_video_id"] == "vid-a"
    assert row["metadata"]["privacy_status"] == "private"
    assert session.default_visibility("tvh-001-7a33c8") == "public"
    assert row["effective_metadata"]["privacy_status"] == "public"


def test_an_explicit_choice_beats_the_default(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    assert session.default_visibility("tvh-001-7a33c8") == "public"
    row = session.edit_row("tvh-001-7a33c8", privacy_status="unlisted")
    assert session.default_visibility("tvh-001-7a33c8") == "unlisted"
    assert row["effective_metadata"]["privacy_status"] == "unlisted"


def test_a_saved_choice_survives_a_later_look_at_the_row(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    session.edit_row("tvh-001-7a33c8", privacy_status="private")
    session.save_row_locally("tvh-001-7a33c8")
    assert session.default_visibility("tvh-001-7a33c8") == "private"
    assert session.list_rows()[0]["effective_metadata"]["privacy_status"] == "private"


# The four checks below are the round-3 review fix. An earlier implementation compared an edited
# visibility against the row's *current* visibility, which already contains the pending choice, so
# a second identical request cancelled the first: a screen that re-submits the form on every blur,
# or a caller that replays a request, would silently throw the operator's visibility away and save
# the default instead. The comparison is therefore against the row's baseline -- the value it
# showed before any pending edit -- for matched and unmatched rows alike.


@pytest.mark.parametrize("live", ["public", "private", "unlisted"],
                         ids=["live-public", "live-private", "live-unlisted"])
def test_repeating_a_visibility_request_keeps_it_pending_and_is_what_saves(export, live):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8", privacy_status=live)])
    target = Path(session.list_rows()[0]["entry"]["metadata_path"])
    assert session.list_rows()[0]["metadata"]["privacy_status"] == "private"
    assert session.default_visibility("tvh-001-7a33c8") == "public"

    for call in (1, 2, 3):
        row = session.edit_row("tvh-001-7a33c8", privacy_status="private")
        assert row["dirty"] is True, "call {} cancelled the previous explicit choice".format(call)
        assert row["pending"] == {"privacy_status": "private"}
        assert row["effective_metadata"]["privacy_status"] == "private"

    session.save_row_locally("tvh-001-7a33c8")
    assert json.loads(target.read_text(encoding="utf-8"))["privacy_status"] == "private"
    reopened = review_session(export, [video("vid-a", "tvh-001-7a33c8", privacy_status=live)])
    assert reopened.list_rows()[0]["metadata"]["privacy_status"] == "private"


def test_repeating_a_visibility_request_on_an_unmatched_row_keeps_it_pending(export):
    session = review_session(export, [])
    target = Path(session.list_rows()[0]["entry"]["metadata_path"])
    assert session.default_visibility("tvh-001-7a33c8") == "private"

    assert session.edit_row("tvh-001-7a33c8", privacy_status="unlisted")["dirty"] is True
    row = session.edit_row("tvh-001-7a33c8", privacy_status="unlisted")
    assert row["dirty"] is True
    assert row["pending"] == {"privacy_status": "unlisted"}

    session.save_row_locally("tvh-001-7a33c8")
    assert json.loads(target.read_text(encoding="utf-8"))["privacy_status"] == "unlisted"


def test_returning_a_visibility_to_what_the_row_showed_before_the_edit_is_not_an_edit(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8", privacy_status="public")])
    assert session.edit_row("tvh-001-7a33c8", privacy_status="private")["dirty"] is True

    row = session.edit_row("tvh-001-7a33c8", privacy_status="public")

    assert row["dirty"] is False
    assert row["pending"] == {}
    assert row["effective_metadata"]["privacy_status"] == "public"
    assert session.default_visibility("tvh-001-7a33c8") == "public"


def test_a_saved_visibility_becomes_the_baseline_later_edits_are_compared_to(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    session.edit_row("tvh-001-7a33c8", privacy_status="private")
    session.save_row_locally("tvh-001-7a33c8")

    same = session.edit_row("tvh-001-7a33c8", privacy_status="private")
    assert same["dirty"] is False, "the saved value is what the row says now"
    assert session.edit_row("tvh-001-7a33c8", privacy_status="unlisted")["dirty"] is True
    assert session.edit_row("tvh-001-7a33c8", privacy_status="private")["dirty"] is False


def test_an_explicit_visibility_survives_an_edit_to_another_field(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    target = Path(session.list_rows()[0]["entry"]["metadata_path"])
    session.edit_row("tvh-001-7a33c8", privacy_status="private")

    row = session.edit_row("tvh-001-7a33c8", title="Renamed")

    assert row["pending"] == {"privacy_status": "private", "title": "Renamed"}
    assert row["effective_metadata"]["privacy_status"] == "private"
    session.save_row_locally("tvh-001-7a33c8")
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["privacy_status"] == "private" and payload["title"] == "Renamed"


def test_a_row_with_no_local_metadata_shows_what_is_live(tmp_path):
    root = tmp_path / "export"
    build_export(root, [entry_row("tvh-001-7a33c8")])
    shutil.rmtree(root / "tvh-001-7a33c8")
    session = review_session(root, [video("vid-a", "tvh-001-7a33c8", privacy_status="unlisted")])
    assert session.default_visibility("tvh-001-7a33c8") == "unlisted"
    assert session.list_rows()[0]["effective_metadata"]["title"] == "tvh-001-7a33c8"


def test_a_reverted_row_shows_what_is_live_not_what_was_exported(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8", privacy_status="public",
                                            description="Live text",
                                            local_thumbnail_path="/live/thumb.jpg")])
    row = session.revert_row_to_live("tvh-001-7a33c8")
    assert row["effective_metadata"]["title"] == "tvh-001-7a33c8"
    assert row["effective_metadata"]["description"] == "Live text"
    assert row["effective_metadata"]["privacy_status"] == "public"
    assert row["effective_metadata"] == row["live_metadata"]


def test_visibility_can_be_asked_of_a_row_dict(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    row = session.list_rows()[0]
    assert session.default_visibility(row) == "public"
    assert session.default_visibility(row["upload_id"]) == "public"


def test_a_matched_row_that_is_ambiguous_gets_no_visibility_invention(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8"),
                                      video("vid-b", "tvh_001_7a33c8")])
    row = session.list_rows()[0]
    assert row["ambiguous"] is True
    assert session.default_visibility("tvh-001-7a33c8") == "private"


def test_default_visibility_of_an_unknown_row_is_a_404(export):
    session = review_session(export, [])
    with pytest.raises(UploadReviewError) as error:
        session.default_visibility({"upload_id": "tvh-999-999999"})
    assert error.value.code == "row_not_found"


# --------------------------------------------------------------------------- local saves


def test_saving_a_row_rewrites_its_own_youtube_json(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    target = Path(session.list_rows()[0]["entry"]["metadata_path"])
    before = json.loads(target.read_text(encoding="utf-8"))

    session.edit_row("tvh-001-7a33c8", title="Renamed clip", tags="KW Tekken, Tekken 8")
    written = session.save_row_locally("tvh-001-7a33c8")

    assert written == target
    after = json.loads(target.read_text(encoding="utf-8"))
    assert after["title"] == "Renamed clip"
    assert after["tags"] == ["KW Tekken", "Tekken 8"]
    assert after["privacy_status"] == "public"
    for field in ("upload_id", "video_file", "match_folder", "event_name", "match_index",
                  "start", "end", "start_timestamp", "end_timestamp",
                  "self_declared_made_for_kids"):
        assert after[field] == before[field], field
    assert list(after) == list(before), "a save must not reshuffle the file's keys"


def test_saving_a_row_also_refreshes_the_text_sidecars_it_has(export):
    folder = export / "01_Ag_vs_CrispyBacon_Claudio_vs_Alisa"
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    session.edit_row("tvh-001-7a33c8", title="Renamed", description="New description")

    session.save_row_locally("tvh-001-7a33c8")

    assert (folder / "title.txt").read_text(encoding="utf-8") == "Renamed\n"
    assert (folder / "description.txt").read_text(encoding="utf-8") == "New description\n"


def test_saving_skips_a_sidecar_the_export_never_wrote(tmp_path):
    root = tmp_path / "export"
    build_export(root, [entry_row("tvh-001-abc123", sidecars=("thumbnail.jpg",))])
    entries = manifest_of(root)["entries"]
    entries[0].pop("title_path")
    entries[0]["description_path"] = ""
    write_manifest(root, entries)

    session = review_session(root, [])
    session.edit_row("tvh-001-abc123", title="Renamed")
    session.save_row_locally("tvh-001-abc123")

    assert not (root / "tvh-001-abc123" / "title.txt").exists()
    assert not (root / "tvh-001-abc123" / "description.txt").exists()
    assert json.loads((root / "tvh-001-abc123" / "youtube.json").read_text())["title"] == "Renamed"


def test_a_saved_row_is_clean_and_marked_saved_locally(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    session.edit_row("tvh-001-7a33c8", title="Renamed")
    session.save_row_locally("tvh-001-7a33c8")

    row = session.list_rows()[0]
    assert row["dirty"] is False
    assert row["saved_locally"] is True
    assert row["pending"] == {}
    assert row["effective_metadata"]["title"] == "Renamed"


def test_a_save_goes_through_a_temporary_file_and_leaves_nothing_behind(export, monkeypatch):
    session = review_session(export, [])
    session.edit_row("tvh-001-7a33c8", title="Renamed")
    seen = []
    real_replace = Path.replace

    def spy(self, target):
        seen.append((self.name, Path(target).name))
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    session.save_row_locally("tvh-001-7a33c8")

    assert [name for _, name in seen], "the write was not a rename at all"
    assert all(name.startswith("youtube.json.tmp") or name.startswith("title.txt.tmp")
               or name.startswith("description.txt.tmp") for name, _ in seen), seen
    assert [path.name for path in export.rglob("*.tmp")] == []


def test_a_failed_rename_leaves_the_old_file_readable(export, monkeypatch):
    session = review_session(export, [])
    target = Path(session.list_rows()[0]["entry"]["metadata_path"])
    original = target.read_text(encoding="utf-8")
    session.edit_row("tvh-001-7a33c8", title="Never written")

    def refuse(self, target_path):
        raise OSError(5, "device is busy")

    monkeypatch.setattr(Path, "replace", refuse)
    with pytest.raises(UploadReviewError) as error:
        session.save_row_locally("tvh-001-7a33c8")

    assert error.value.code == "save_failed"
    assert error.value.status == 500
    assert_path_free(error.value, export, target)
    assert target.read_text(encoding="utf-8") == original
    assert [path.name for path in export.rglob("*.tmp")] == []
    assert session.list_rows()[0]["dirty"] is True


def test_saving_into_a_folder_that_is_not_there_fails_as_save_failed(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-abc123")])
    entries = manifest_of(root)["entries"]
    # No match folder either, so the relocated-sidecar search has nothing to fall back to.
    entries[0]["metadata_path"] = str(tmp_path / "gone" / "youtube.json")
    entries[0]["match_folder"] = ""
    write_manifest(root, entries)

    session = review_session(root, [])
    session.edit_row("tvh-001-abc123", title="Nowhere to write")
    with pytest.raises(UploadReviewError) as error:
        session.save_row_locally("tvh-001-abc123")
    assert error.value.code == "save_failed"
    assert error.value.status == 500
    assert_path_free(error.value, tmp_path)


def test_saving_creates_no_file_outside_its_own_row(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    own = "01_Ag_vs_CrispyBacon_Claudio_vs_Alisa"
    session.edit_row("tvh-001-7a33c8", title="Renamed")
    before = disk_state(export)

    session.save_row_locally("tvh-001-7a33c8")

    after = disk_state(export)
    assert set(after) == set(before)
    changed = {name for name in after if after[name][:1] != before[name][:1]}
    assert all(name.startswith(own + "/") for name in changed), changed
    assert "manifest.json" not in changed


def test_the_manifest_and_every_other_row_survive_a_save(export):
    session = review_session(export, [])
    manifest_path = export / "_youtube_uploads" / "manifest.json"
    manifest_before = manifest_path.read_bytes()
    before = disk_state(export)
    untouched = [
        name for name in before
        if not name.startswith("01_Ag_vs_CrispyBacon_Claudio_vs_Alisa/")
    ]

    for upload_id in GOLDEN_IDS[1:]:
        session.edit_row(upload_id, title="Not saved")
    session.save_row_locally(GOLDEN_IDS[0])

    assert manifest_path.read_bytes() == manifest_before
    after = disk_state(export)
    assert all(after[name][:1] == before[name][:1] for name in untouched)
    assert {row["upload_id"] for row in session.list_rows() if row["dirty"]} == set(GOLDEN_IDS[1:])


def test_a_save_round_trips_through_a_fresh_session(export):
    first = review_session(export, [])
    first.edit_row("tvh-001-7a33c8", title="Renamed", description="Written",
                   tags=["KW Tekken"], privacy_status="unlisted")
    first.save_row_locally("tvh-001-7a33c8")

    second = review_session(export, [])
    row = second.list_rows()[0]
    assert row["effective_metadata"]["title"] == "Renamed"
    assert row["effective_metadata"]["description"] == "Written"
    assert row["effective_metadata"]["tags"] == ["KW Tekken"]
    assert row["metadata"]["privacy_status"] == "unlisted"
    assert row["dirty"] is False and row["saved_locally"] is False


def test_saving_a_row_nobody_touched_is_idempotent(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    target = Path(session.list_rows()[0]["entry"]["metadata_path"])
    before = json.loads(target.read_text(encoding="utf-8"))

    session.save_row_locally("tvh-001-7a33c8")

    after = json.loads(target.read_text(encoding="utf-8"))
    assert after["title"] == before["title"]
    assert after["tags"] == before["tags"]
    assert after["privacy_status"] == "public", "a matched row saves the visibility it shows"


def test_saving_an_unknown_row_is_a_404(export):
    session = review_session(export, [])
    with pytest.raises(UploadReviewError) as error:
        session.save_row_locally("tvh-999-999999")
    assert error.value.code == "row_not_found"
    assert_path_free(error.value, export)


def test_save_all_writes_every_dirty_row_and_nothing_else(export):
    session = review_session(export, [video("vid-a", "tvh-001-7a33c8")])
    assert session.save_all_locally() == []

    session.edit_row("tvh-001-7a33c8", title="One")
    session.edit_row("tvh-003-7cd20f", title="Three")
    written = session.save_all_locally()

    folders = ["01_Ag_vs_CrispyBacon_Claudio_vs_Alisa",
               "03_PWDDA_Ariz_vs_derpingtoast_Reina_vs_Nina"]
    assert [path.parent.name for path in written] == folders
    for folder, title in zip(folders, ["One", "Three"]):
        payload = json.loads((export / folder / "youtube.json").read_text(encoding="utf-8"))
        assert payload["title"] == title
    untouched = ["02_Mattiniero_vs_Buk_Reina_vs_Nina", "04_Mattiniero_vs_derpingtoast_Reina_vs_Nina"]
    for folder in untouched:
        payload = json.loads((export / folder / "youtube.json").read_text(encoding="utf-8"))
        assert payload["title"] != "One"
    assert all(not row["dirty"] for row in session.list_rows())


def test_save_all_returns_the_files_it_wrote(export):
    session = review_session(export, [])
    session.edit_row("tvh-002-c8c9b8", description="Only a description")
    written = session.save_all_locally()
    assert [path.name for path in written] == ["youtube.json"]
    assert written[0].parent.name == "02_Mattiniero_vs_Buk_Reina_vs_Nina"


def test_save_all_stops_at_a_row_it_cannot_write_after_saving_the_ones_it_could(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-abc123"),
                                              entry_row("tvh-002-bbccee")])
    entries = manifest_of(root)["entries"]
    entries[1]["metadata_path"] = str(tmp_path / "gone" / "youtube.json")
    entries[1]["match_folder"] = ""
    write_manifest(root, entries)

    session = review_session(root, [])
    session.edit_row("tvh-001-abc123", title="Saved")
    session.edit_row("tvh-002-bbccee", title="Stuck")
    with pytest.raises(UploadReviewError) as error:
        session.save_all_locally()

    assert error.value.code == "save_failed"
    assert json.loads((root / "tvh-001-abc123" / "youtube.json").read_text())["title"] == "Saved"
    rows = {row["upload_id"]: row for row in session.list_rows()}
    assert rows["tvh-001-abc123"]["saved_locally"] is True
    assert rows["tvh-002-bbccee"]["dirty"] is True


def test_a_revert_discards_pending_edits_and_shows_the_live_video(export):
    live = video("vid-a", "Live title", description="Live description", tags=["Live"],
                 local_thumbnail_path="/live/thumb.jpg", privacy_status="public")
    session = review_session(export, [live], saved_matches={"tvh-001-7a33c8": "vid-a"})
    assert session.list_rows()[0]["matched_video_id"] == "vid-a"
    session.edit_row("tvh-001-7a33c8", title="Typed", description="Typed too",
                     tags=["Mine"], privacy_status="private")
    assert session.list_rows()[0]["dirty"] is True

    row = session.revert_row_to_live("tvh-001-7a33c8")

    assert row["dirty"] is False and row["saved_locally"] is False
    assert row["pending"] == {}
    assert row["effective_metadata"] == row["live_metadata"]
    assert row["effective_metadata"]["title"] == "Live title"
    assert row["effective_metadata"]["tags"] == ["Live"]
    assert row["effective_metadata"]["thumbnail_path"] == "/live/thumb.jpg"


def test_a_revert_undoes_a_local_save_in_memory_only(export):
    target = export / "01_Ag_vs_CrispyBacon_Claudio_vs_Alisa" / "youtube.json"
    live = video("vid-a", "Live title", privacy_status="public")
    session = review_session(export, [live], saved_matches={"tvh-001-7a33c8": "vid-a"})
    session.edit_row("tvh-001-7a33c8", title="Saved then regretted")
    session.save_row_locally("tvh-001-7a33c8")
    written = target.read_text(encoding="utf-8")

    row = session.revert_row_to_live("tvh-001-7a33c8")

    assert target.read_text(encoding="utf-8") == written, "a revert is not an undo of the file"
    assert row["effective_metadata"]["title"] == "Live title"
    assert row["saved_locally"] is False
    assert json.loads(written)["title"] == "Saved then regretted"


def test_reverting_an_unmatched_row_leaves_it_empty_of_local_metadata(export):
    session = review_session(export, [])
    row = session.revert_row_to_live("tvh-001-7a33c8")
    assert row["live_metadata"] == {}
    assert row["effective_metadata"]["upload_id"] == "tvh-001-7a33c8"
    assert row["effective_metadata"]["privacy_status"] == "private"
    assert session.effective_metadata("tvh-001-7a33c8")["title"] == ""


def test_revert_and_save_refuse_a_row_the_export_did_not_name(export):
    session = review_session(export, [])
    for call in (lambda: session.revert_row_to_live("tvh-999-999999"),
                 lambda: session.effective_metadata("tvh-999-999999")):
        with pytest.raises(UploadReviewError) as error:
            call()
        assert error.value.code == "row_not_found"


def test_a_row_whose_id_two_rows_share_cannot_be_edited(tmp_path):
    root = build_export(tmp_path / "export", [entry_row("tvh-001-abc123", folder="one"),
                                              entry_row("tvh-001-abc123", folder="two")])
    session = review_session(root, [])
    assert all(row["ambiguous"] for row in session.list_rows())
    with pytest.raises(UploadReviewError) as error:
        session.edit_row("tvh-001-abc123", title="Which one?")
    assert error.value.code == "ambiguous_match"
    assert error.value.status == 409


# ---------------------------------------------------------------- session isolation


def test_a_session_holds_its_state_and_leaves_the_callers_copies_alone(export):
    entries = load_export_entries(export)
    videos = [video("vid-a", "tvh-001-7a33c8"), video("vid-b", "an unrelated title")]
    saved = {"tvh-002-c8c9b8": "vid-a"}
    entries_copy = json.loads(json.dumps(entries))
    videos_copy = json.loads(json.dumps(videos))
    saved_copy = dict(saved)

    session = UploadReviewSession(entries, videos, saved_matches=saved)
    session.edit_row("tvh-001-7a33c8", title="Renamed")
    session.set_manual_match("tvh-003-7cd20f", "vid-b")
    session.entries[0]["upload_id"] = "tampered"
    session.videos[0]["video_id"] = "tampered"
    session.saved_matches["tvh-004-134d68"] = "tampered"

    assert entries == entries_copy
    assert videos == videos_copy
    assert saved == saved_copy
    assert session.list_rows()[2]["matched_video_id"] == "vid-b"


def test_two_sessions_over_one_export_do_not_share_edits(export):
    videos = [video("vid-a", "tvh-001-7a33c8")]
    first = review_session(export, videos)
    second = review_session(export, videos)

    first.edit_row("tvh-001-7a33c8", title="Only mine")
    first.set_manual_match("tvh-002-c8c9b8", "vid-a")

    assert second.list_rows()[0]["dirty"] is False
    assert second.list_rows()[0]["effective_metadata"]["title"] != "Only mine"
    assert second.saved_matches == {}
    assert first.saved_matches == {"tvh-002-c8c9b8": "vid-a"}
    assert second.list_rows()[1]["matched_video_id"] == ""


def test_a_saved_pairing_survives_being_handed_to_a_new_session(export):
    session = review_session(export, [video("vid-a", "no id in this title")])
    session.set_manual_match("tvh-004-134d68", "vid-a")
    reopened = review_session(export, session.videos, saved_matches=session.saved_matches)
    rows = reopened.list_rows()
    assert rows[3]["matched_video_id"] == "vid-a"
    assert rows[3]["match_method"] == "saved video ID"


def test_a_session_needs_no_videos_at_all(export):
    session = review_session(export, [])
    assert len(session.list_rows()) == len(GOLDEN_IDS)
    assert session.videos == ()


# --------------------------------------------------------------- error contract and codes


def test_every_contract_code_carries_the_status_the_contract_pairs_it_with():
    expected = {
        "manifest_not_found": 404,
        "manifest_invalid": 422,
        "row_not_found": 404,
        "invalid_metadata": 422,
        "ambiguous_match": 409,
        "save_failed": 500,
    }
    for code, status in expected.items():
        error = UploadReviewError(code, "Fixed text.")
        assert error.code == code
        assert error.status == status
        assert str(error) == "Fixed text."
        assert isinstance(error, Exception)
    assert UploadReviewError("made_up_code", "?").status == 500


def test_no_failure_path_repeats_where_the_export_lives(tmp_path):
    deep = tmp_path / "a" / "b" / "c" / "export with spaces"
    deep.mkdir(parents=True)
    (deep / "_youtube_uploads").mkdir()
    (deep / "_youtube_uploads" / "manifest.json").write_bytes(b'{"entries": \xff}')
    needles = [str(tmp_path), str(deep), "manifest.json", "_youtube_uploads"]

    with pytest.raises(UploadReviewError) as missing:
        load_export_entries(deep / ".." / ".." / "nowhere")
    with pytest.raises(UploadReviewError) as invalid:
        load_export_entries(deep)
    session = review_session(GOLDEN_EXPORT, [])
    with pytest.raises(UploadReviewError) as unknown_row:
        session.edit_row("tvh-999-999999", title="x")
    with pytest.raises(UploadReviewError) as bad_metadata:
        session.edit_row("tvh-001-7a33c8", privacy_status="sort of public")
    with pytest.raises(UploadReviewError) as ambiguous:
        session.set_manual_match("tvh-001-7a33c8", "vid-nope")

    for error in (missing, invalid, unknown_row, bad_metadata, ambiguous):
        value = error.value
        assert value.code and value.status
        for needle in needles:
            assert needle not in str(value), (value.code, needle)
    assert missing.value.code == "manifest_not_found"
    assert invalid.value.code == "manifest_invalid"


def test_an_error_never_chains_a_filesystem_exception(export):
    (export / "_youtube_uploads" / "manifest.json").write_bytes(b"\xff")
    with pytest.raises(UploadReviewError) as error:
        load_export_entries(export)
    assert error.value.__cause__ is None


# --------------------------------------------------------------- import boundary and state


def _imported_modules():
    tree = ast.parse(Path(upload_review_module.__file__).read_text(encoding="utf-8-sig"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module)
    return imported


def test_the_service_imports_only_the_standard_library_and_the_export_service():
    imported = _imported_modules()
    assert "tekken_vod_helper.services.exports" in imported
    assert sorted(imported - {
        "__future__",
        "collections.abc",
        "json",
        "pathlib",
        "re",
        "tekken_vod_helper.services.exports",
        "typing",
        "unicodedata",
    }) == []


def test_the_service_never_names_the_controller_or_the_http_layer():
    for module in _imported_modules():
        for forbidden in ("tekken_vod_helper.app", "tekken_vod_helper.server", "tkinter", "vlc"):
            assert module != forbidden and not module.startswith(forbidden + "."), module


def test_the_service_names_no_provider_and_no_transport():
    source = Path(upload_review_module.__file__).read_text(encoding="utf-8-sig")
    for never in ("youtube_client", "urllib", "requests", "socket", "subprocess", "threading",
                  "customtkinter", "ImageTk", "import vlc", "oauth", "googleapiclient",
                  "time.sleep", "urlopen"):
        assert never not in source, never


def test_the_service_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(upload_review_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (dict, list, set, bytearray)), (
            "{} is a mutable module-level container".format(name)
        )
        assert not isinstance(value, (UploadReviewSession, UploadReviewError) + locks), (
            "{} is module-level state".format(name)
        )
    assert callable(UploadReviewSession)
    assert callable(load_export_entries)


def test_the_module_is_its_own_module():
    assert (REPO_ROOT / "tekken_vod_helper" / "services" / "upload_review.py").is_file()
    assert upload_review_module.__name__ == "tekken_vod_helper.services.upload_review"
    assert upload_review_module.__package__ == "tekken_vod_helper.services"


def test_the_package_init_still_exports_nothing():
    # Re-exports are optional in the contract and every sibling service is imported by module,
    # so this packet must not silently change that convention.
    init = (REPO_ROOT / "tekken_vod_helper" / "services" / "__init__.py").read_text("utf-8")
    assert "upload_review" not in init.split('"""', 2)[-1]


def _run_blocked(body, blocked):
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/services/test_upload_review.py: " + name)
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


def _assert_ok(result):
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


_USE_THE_SERVICE = """
import importlib, json, shutil, sys, tempfile
from pathlib import Path

review = importlib.import_module('tekken_vod_helper.services.upload_review')
GOLDEN = Path('tests/fixtures/migration/golden_export')

videos = [
    {'video_id': 'v1', 'title': 'tvh_001_7a33c8 Ag vs Crispy', 'privacy_status': 'public'},
    {'video_id': 'v2', 'title': 'tvh-002-c8c9b8 Mattiniero vs Buk', 'privacy_status': 'public'},
]
with tempfile.TemporaryDirectory() as raw:
    export = Path(raw) / 'export'
    shutil.copytree(GOLDEN, export)
    session = review.UploadReviewSession.from_export(
        export, videos, saved_matches={'tvh-003-7cd20f': 'v2'})
    rows = session.list_rows()
    assert [row['matched_video_id'] for row in rows[:3]] == ['v1', '', 'v2'], rows[:3]
    assert rows[1]['ambiguous'] and rows[1]['ambiguity_reason'] == 'video_matched_elsewhere'
    row = session.edit_row('tvh-001-7a33c8', title='Renamed', tags='A, B')
    assert row['dirty'] and row['effective_metadata']['tags'] == ['A', 'B']
    assert row['effective_metadata']['privacy_status'] == 'public'
    written = session.save_row_locally('tvh-001-7a33c8')
    payload = json.loads(written.read_text(encoding='utf-8'))
    assert payload['title'] == 'Renamed' and payload['upload_id'] == 'tvh-001-7a33c8'
    assert (export / '01_Ag_vs_CrispyBacon_Claudio_vs_Alisa' / 'title.txt').read_text(
        encoding='utf-8') == 'Renamed\\n'
    assert session.save_all_locally() == []
    conflict = review.UploadReviewSession.from_export(
        export, videos, saved_matches={'tvh-001-7a33c8': 'v1', 'tvh-002-c8c9b8': 'v1'})
    assert all(row['ambiguous'] for row in conflict.list_rows()[:2])
    try:
        review.load_export_entries(export.parent / 'nowhere')
    except review.UploadReviewError as error:
        assert (error.code, error.status) == ('manifest_not_found', 404), error.code
        assert str(raw) not in str(error)
    else:
        raise AssertionError('a missing manifest must be refused')
assert not [name for name in vars(review)
            if not name.startswith('__') and isinstance(getattr(review, name), (dict, list, set))]
for forbidden in ('tkinter', 'customtkinter', 'vlc', 'PIL.ImageTk'):
    assert forbidden not in sys.modules, forbidden
for name in sorted(sys.modules):
    assert not name.startswith(('tekken_vod_helper.app', 'tekken_vod_helper.server')), name
print('OK')
"""


def test_the_service_imports_and_runs_with_gui_dependencies_blocked():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_GUI))


def test_the_service_needs_no_http_layer_or_legacy_controller():
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_WEB + BLOCKED_GUI))


def test_the_whole_review_never_needs_a_network_module():
    # The blocked finder makes the import itself fail, so this is the strongest statement this
    # packet can make about zero external mutation: the whole flow, saves included, runs with no
    # socket, no TLS library and no HTTP client reachable from the process.
    _assert_ok(_run_blocked(_USE_THE_SERVICE, BLOCKED_NETWORK + BLOCKED_WEB + BLOCKED_GUI))


# ---------------------------------------------------------------------- golden expectations


@pytest.mark.parametrize("upload_id", GOLDEN_IDS)
def test_each_golden_row_resolves_its_own_folder(export, upload_id):
    entry = next(row for row in load_export_entries(export) if row["upload_id"] == upload_id)
    folder = entry["match_folder"]
    assert folder and (export / folder).is_dir()
    for field in SIDECAR_FIELDS:
        assert Path(entry[field]).parent == export / folder, (upload_id, field)
    assert entry["metadata"]["match_folder"] == folder
