"""Upload matching and local review: which YouTube video is which clip, and what to change about it.

The legacy controller keeps all of this in Tk state. :meth:`_read_upload_queue_entries`
reads ``_youtube_uploads/manifest.json`` and the sidecar beside it, :meth:`_upload_review_rows`
decides which YouTube video belongs to which exported clip, the editor widgets hold the
pending edits, and ``save_*``/``revert_*`` move that state between rows. This module is the same
three questions -- what did the export leave on disk, which video is it, what does the operator
want now -- with the widgets turned into arguments, so the HTTP layer (packet 21), the desktop
shell and a test all drive one set of rules, and so the review can run with no display at all.

Four rules are load-bearing and each has a test that would fail if it were removed.

*One video, one row.* A saved match is reserved before any heuristic runs, and the heuristic
claims are computed only among the rows still eligible for one. A row that already has its video
must not be able to block a second row from a free video, and two rows claiming one video must
both be refused rather than one of them winning by iteration order. The same holds for a saved
map that names one video twice: both rows come back ambiguous and unmatched, because guessing
here renames somebody's footage.

*A rejected match is reported, not hidden.* When two videos carry the same export ID, or one
video is claimed by two rows, the row is marked ambiguous with a reason and its candidate list.
Silence here is how a clip ends up with the wrong title on a public channel.

*Nothing in this module talks to YouTube.* Reading the live video list is packet 20's job; a
review session takes the snapshots it is given. The only writes are local files, and the only
local files a save touches are the row's own ``youtube.json`` and its two text sidecars.

*Default visibility never demotes a published video.* The export writes ``privacy_status``
``private`` on every clip, while the video the operator is reviewing is already live and usually
public. Legacy resolved that by forcing ``public`` on a matched row the operator has not edited
(:meth:`TekkenVodHelperApp._default_upload_visibility`), and that is what
:meth:`UploadReviewSession.default_visibility` does: an explicit choice always wins, and a row
with no local metadata keeps what the live video says instead of being switched to private.

The error type carries a code, an HTTP status and fixed text. None of it quotes an exception
from the filesystem, because a ``UnicodeDecodeError`` or ``OSError`` repeats the absolute path it
choked on, and that path belongs in a traceback rather than a response body.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from tekken_vod_helper.services.exports import (
    YOUTUBE_MANIFEST_FILENAME,
    YOUTUBE_UPLOAD_DIRNAME,
)

#: A ``tvh-NNN-xxxxxx`` export ID as a title or a filename may carry it. The separators are
#: hyphens, underscores or runs of whitespace because YouTube Studio rewrites the filename an
#: operator drags in, and the digest is case-insensitive for the same reason. Ported verbatim
#: from ``app.YOUTUBE_UPLOAD_ID_PATTERN``: the guards on either side stop ``attvh-001-abc123x``
#: from being read as an ID, and changing them changes which videos match which clips.
_UPLOAD_ID_PATTERN = re.compile(
    r"(?<![a-z0-9])tvh[-_\s]+(\d{3})[-_\s]+([0-9a-f]{6})(?![a-z0-9])", re.IGNORECASE
)

#: The five fields the review editor owns. Everything else in ``youtube.json`` -- the bounds,
#: the event name, the match index -- is export output and is carried through a save untouched.
EDITABLE_FIELDS = ("title", "description", "tags", "thumbnail_path", "privacy_status")

#: The privacy values YouTube accepts. Anything else is coerced to ``private``, as the legacy
#: editor did when it filled its dropdown from a metadata file.
PRIVACY_STATUSES = frozenset({"private", "unlisted", "public"})

#: Match methods, in the order the legacy review tree spelled them.
METHOD_SAVED = "saved video ID"
METHOD_TITLE_ID = "upload ID in title"
METHOD_FILENAME_ID = "upload ID in filename"
METHOD_METADATA_TITLE = "metadata title"

#: Why a row was refused a match. Stable strings: the review screen shows the reason and a test
#: asserts on it, so it is API even though nothing here is a wire format yet.
REASON_CONFLICTING_SAVED = "conflicting_saved_matches"
REASON_DUPLICATE_UPLOAD_ID = "duplicate_upload_id"
REASON_MULTIPLE_VIDEOS = "multiple_videos"
REASON_MULTIPLE_ENTRIES = "multiple_entries"
REASON_VIDEO_MATCHED_ELSEWHERE = "video_matched_elsewhere"
REASON_MISSING_UPLOAD_ID = "missing_upload_id"
REASON_NO_VIDEO = "no_video_match"

# Fixed error text. None of it interpolates a path, an OS message or a value read from disk.
_MANIFEST_NOT_FOUND_MESSAGE = (
    "No YouTube upload manifest was found in the selected export folder. Export the clips first."
)
_MANIFEST_INVALID_MESSAGE = (
    "The YouTube upload manifest could not be read. Export the clips again and reload the folder."
)
_ROW_NOT_FOUND_MESSAGE = "No upload review row matches that export ID."
_INVALID_METADATA_MESSAGE = "That metadata cannot be saved."
_AMBIGUOUS_MATCH_MESSAGE = "This export row cannot be matched to one YouTube video automatically."
_SAVE_FAILED_MESSAGE = "The local metadata file for this row could not be written."

#: "not supplied" for the keyword-only edits. ``None`` is a real value an operator can clear a
#: field with, so it could not double as the sentinel.
class _Unset:
    """The type of the :data:`_UNSET` marker; a name, not a value a caller can pass."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - tracebacks only
        return "unset"


_UNSET = _Unset()


class UploadReviewError(Exception):
    """A review operation that failed, named by a stable code and an HTTP status.

    ``code`` and ``status`` are what an API layer answers with; ``message`` is fixed text that
    quotes nothing it touched -- not a path, not an OS error string, not a value from the
    manifest -- so a caller can show or log it without leaking where the export lives. The
    underlying exception is dropped rather than chained, because ``OSError`` and
    ``UnicodeDecodeError`` both put the absolute path into their own text.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = self._status_for(code)

    @staticmethod
    def _status_for(code: str) -> int:
        """The HTTP status the frozen contract pairs with each code."""
        statuses = {
            "manifest_not_found": 404,
            "manifest_invalid": 422,
            "row_not_found": 404,
            "invalid_metadata": 422,
            "ambiguous_match": 409,
            "save_failed": 500,
        }
        return statuses.get(code, 500)


# ------------------------------------------------------------------------------- id helpers


def extract_upload_id(text: str) -> str:
    """The canonical ``tvh-NNN-xxxxxx`` inside ``text``, or ``""`` when it holds none.

    Canonical means the separators are hyphens and the digest is lowercase, which is what lets a
    video titled ``tvh-001-7A33C8 ...`` match the clip the export named ``tvh-001-7a33c8``. The
    legacy controller had two private helpers doing this (:meth:`_extract_upload_id` for the ID
    and :meth:`_upload_title_match_key` for the title around it); both halves are here now.
    """
    match = _UPLOAD_ID_PATTERN.search(str(text or ""))
    if not match:
        return ""
    return "tvh-{}-{}".format(match.group(1), match.group(2).lower())


def upload_ids_in(text: str) -> list[str]:
    """Every distinct export ID a piece of text carries, in canonical form.

    ``extract_upload_id`` answers "which ID is this?"; this answers "how many clips does this
    title claim?" A video whose title names two clips is evidence about both of them, and reading
    only the first -- which is what legacy's single ``search`` did -- hands the second clip's
    identity to whichever row happened to be looked at first.
    """
    found: list[str] = []
    for match in _UPLOAD_ID_PATTERN.finditer(str(text or "")):
        upload_id = "tvh-{}-{}".format(match.group(1), match.group(2).lower())
        if upload_id not in found:
            found.append(upload_id)
    return found


def upload_title_match_key(title: str) -> str:
    """The comparison key for a title: export ID removed, accents folded, punctuation dropped.

    Filenames are slugs and titles are not, so matching on this key is how a clip still finds
    its video after the operator retitled it in YouTube Studio. The export ID is stripped before
    the fold because it is the one part of a title that differs for a purely mechanical reason.
    """
    text = str(title or "")
    if extract_upload_id(text):
        text = _UPLOAD_ID_PATTERN.sub("", text)
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", normalized.lower())


def canonical_upload_id(value: object) -> str:
    """An export ID in canonical form, whatever case or separators the caller had."""
    text = str(value or "").strip()
    if not text:
        return ""
    return extract_upload_id(text) or text.lower()


def _clean_visibility(value: object) -> str:
    """One of the three privacy YouTube accepts, defaulting to ``private``."""
    text = str(value or "").strip().lower()
    return text if text in PRIVACY_STATUSES else "private"


def _video_text(video: Mapping[str, object], *fields: str) -> str:
    for field in fields:
        text = str(video.get(field, "") or "").strip()
        if text:
            return text
    return ""


# --------------------------------------------------------------------------------- loading


def _manifest_path(directory: Path) -> Path:
    """``manifest.json`` in ``directory`` or in its ``_youtube_uploads`` folder."""
    candidates = (
        directory / YOUTUBE_MANIFEST_FILENAME,
        directory / YOUTUBE_UPLOAD_DIRNAME / YOUTUBE_MANIFEST_FILENAME,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise UploadReviewError("manifest_not_found", _MANIFEST_NOT_FOUND_MESSAGE)


def _read_manifest(path: Path) -> dict[str, object]:
    """The manifest as a mapping, refusing anything that is not one.

    Every read failure -- invalid UTF-8, invalid JSON, a list where an object belongs, an
    ``entries`` key that is not a list -- is ``manifest_invalid``. A decoded-byte error matters
    most here: it is a ``ValueError`` subclass that ``json.loads`` would report cleanly, but
    ``Path.read_text`` raises it before JSON ever runs, and letting it out would hand a caller a
    traceback naming the file and its encoding instead of a status code.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError, ValueError):
        raise UploadReviewError("manifest_invalid", _MANIFEST_INVALID_MESSAGE) from None
    try:
        payload = json.loads(text)
    except ValueError:
        raise UploadReviewError("manifest_invalid", _MANIFEST_INVALID_MESSAGE) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("entries", []), list):
        raise UploadReviewError("manifest_invalid", _MANIFEST_INVALID_MESSAGE)
    return payload


def _resolve_relocated_sidecar(
    manifest_path: Path,
    export_root: Path,
    recorded: object,
    match_folder: str,
    fallback_name: str,
) -> Optional[Path]:
    """Where this file actually is, which after a copy off the export machine is not what
    ``manifest.json`` says.

    The manifest records absolute paths from the machine that wrote it (``C:/exports/...``), so
    on every other host they point at nothing. The legacy controller looked for the file next to
    the manifest, under the row's own match folder and then directly in the export root
    (:meth:`_resolve_relocated_upload_sidecar`); this is the same three-step search. When none of
    them exist the recorded path is returned unchanged -- a caller that relocation cannot help is
    better served by the truth than by a guess.
    """
    raw = str(recorded or "").strip()
    if not raw:
        return None
    configured = Path(raw)
    if configured.exists():
        return configured
    candidates = []
    if match_folder:
        candidates.append(export_root / match_folder / fallback_name)
    if configured.name:
        candidates.append(export_root / configured.name)
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return configured


def _read_metadata(path: Optional[Path]) -> dict[str, object]:
    """A row's ``youtube.json``, or ``{}`` when it is missing or unreadable.

    A corrupt sidecar is not a load failure: the manifest still names the clip, and the operator
    needs the rest of the queue to review. Legacy swallowed ``JSONDecodeError`` the same way.
    """
    if path is None:
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError, OSError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_export_entries(export_or_upload_dir: Path | str) -> list[dict[str, object]]:
    """Every clip an export queued, with its sidecars resolved to paths that exist.

    ``export_or_upload_dir`` may be the export root or its ``_youtube_uploads`` folder, matching
    the two shapes the legacy folder picker accepted. Each returned entry is the manifest's own
    mapping, plus:

    * ``metadata_path``, ``thumbnail_path``, ``title_path`` and ``description_path`` rewritten to
      the relocated file when the recorded origin path does not exist (``video_path`` is left as
      recorded: clips are the one thing a metadata-only export does not carry, so guessing where
      footage went would be a guess about a file nobody has opened);
    * ``metadata`` -- that ``youtube.json`` read from disk, with its own ``thumbnail_path``
      rewritten the same way, because the editor shows and re-saves that field.
    """
    directory = Path(export_or_upload_dir)
    manifest_path = _manifest_path(directory)
    payload = _read_manifest(manifest_path)
    upload_root = manifest_path.parent
    export_root = upload_root.parent if upload_root.name == YOUTUBE_UPLOAD_DIRNAME else upload_root

    entries: list[dict[str, object]] = []
    for raw_entry in payload.get("entries", []):
        if not isinstance(raw_entry, dict):
            continue
        entry = dict(raw_entry)
        match_folder = str(entry.get("match_folder", "") or "").strip()
        sidecars = {
            "metadata_path": "youtube.json",
            "thumbnail_path": "thumbnail.jpg",
            "title_path": "title.txt",
            "description_path": "description.txt",
        }
        resolved: dict[str, Optional[Path]] = {}
        for field, fallback_name in sidecars.items():
            path = _resolve_relocated_sidecar(
                manifest_path, export_root, entry.get(field), match_folder, fallback_name
            )
            resolved[field] = path
            entry[field] = str(path) if path is not None else ""
        metadata = _read_metadata(resolved["metadata_path"])
        if metadata:
            thumbnail = _resolve_relocated_sidecar(
                manifest_path, export_root, metadata.get("thumbnail_path"), match_folder, "thumbnail.jpg"
            )
            if thumbnail is not None:
                metadata["thumbnail_path"] = str(thumbnail)
        entry["metadata"] = metadata
        entry["upload_id"] = canonical_upload_id(entry.get("upload_id") or metadata.get("upload_id"))
        entries.append(entry)
    return entries


# ------------------------------------------------------------------------------- matching


def _normalize_saved_matches(saved_matches: object) -> dict[str, str]:
    """``upload_id -> video_id``, canonicalized, refusing anything unmappable.

    The direction is the service's own: a caller that has the legacy ``video_matches.json``
    (``video_id -> upload_id``) inverts it before handing it over. Accepting a sequence of pairs
    as well as a mapping costs one ``dict()`` call and keeps the contract's ``()`` default legal.
    """
    if not saved_matches:
        return {}
    try:
        pairs = dict(saved_matches)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise UploadReviewError("invalid_metadata", _INVALID_METADATA_MESSAGE) from None
    normalized: dict[str, str] = {}
    for key, value in pairs.items():
        upload_id = canonical_upload_id(key)
        video_id = str(value or "").strip()
        if upload_id and video_id:
            normalized[upload_id] = video_id
    return normalized


def _entry_upload_id(entry: Mapping[str, object]) -> str:
    metadata = entry.get("metadata")
    from_metadata = metadata.get("upload_id") if isinstance(metadata, Mapping) else ""
    return canonical_upload_id(entry.get("upload_id") or from_metadata)


def _entry_match_keys(entry: Mapping[str, object]) -> set[str]:
    """The normalized titles this row can be recognized by: its metadata title and its clip name."""
    metadata = entry.get("metadata")
    title = str(metadata.get("title", "") or "") if isinstance(metadata, Mapping) else ""
    keys = set()
    for candidate in (title, str(entry.get("video_file", "") or "")):
        key = upload_title_match_key(candidate)
        if key:
            keys.add(key)
    return keys


def _heuristic_claims(
    entry: Mapping[str, object],
    upload_id: str,
    videos_by_id: Mapping[str, Mapping[str, object]],
    title_keys: set[str],
) -> dict[str, str]:
    """Which videos this row could be, by export ID or title, and by which method.

    The ID in a title is the strong evidence and the ID in a filename the next; a matching
    normalized title is the weak one, and it is only consulted when the ID route found nothing,
    so a retitled clip never displaces one that still carries its ID.
    """
    claims: dict[str, str] = {}
    for video_id, video in videos_by_id.items():
        title = str(video.get("title", "") or "")
        filename = _video_text(video, "video_file", "filename", "name", "original_filename")
        if upload_id in upload_ids_in(title):
            claims[video_id] = METHOD_TITLE_ID
        elif filename and upload_id in upload_ids_in(filename):
            claims[video_id] = METHOD_FILENAME_ID
        elif title_keys:
            for candidate in (title, filename):
                if candidate and upload_title_match_key(candidate) in title_keys:
                    claims[video_id] = METHOD_METADATA_TITLE
                    break
    return claims


def match_videos_to_entries(
    entries: Sequence[Mapping[str, object]],
    videos: Sequence[Mapping[str, object]],
    *,
    saved_matches: Mapping[str, str] = (),
) -> list[dict[str, object]]:
    """Pair each export row with the one YouTube video it is, refusing to guess.

    Returns one result per entry, in entry order. Each carries ``upload_id``,
    ``matched_video_id`` (``""`` when there is no single answer), ``match_method``,
    ``ambiguous``, ``ambiguity_reason`` (set only when ``ambiguous``), ``unmatched_reason`` (set
    when nothing was matched), ``ambiguity_detail``, ``saved_video_id``, ``candidates``, plus the
    ``entry``, its ``metadata`` and the matched ``video`` snapshot.

    Three sources of a match, in the order they are allowed to speak:

    1. ``saved_matches`` -- an ``upload_id -> video_id`` the operator already confirmed. It wins
       over every heuristic, but only while that video is in ``videos``; a stale saved ID (the
       clip was deleted in Studio) falls through to the heuristics with ``saved_video_id`` still
       showing what was on file.
    2. The export ID inside the video's title or filename, in either separator spelling.
    3. The row's metadata title against the video title, ignoring accents, punctuation and case.

    Ownership is settled before heuristics run, which is the whole point of doing it in this
    order. Saved assignments are reserved first; a video two rows both saved-match to is
    contested and both rows are refused; heuristic claims are then computed only among the rows
    still looking, so a row that already has its video cannot occupy a free video and strand a
    second row next to it. What is left over is a conflict of fact, not of preference: two videos
    carrying one export ID, or one video claimed by two rows. Either way both rows come back
    ambiguous with the candidate IDs, because picking the first one is how the wrong title lands
    on the wrong footage.
    """
    saved = _normalize_saved_matches(saved_matches)
    video_rows = [dict(video) for video in videos if isinstance(video, Mapping)]
    videos_by_id: dict[str, dict[str, object]] = {}
    for video in video_rows:
        video_id = str(video.get("video_id", "") or "").strip()
        if video_id:
            videos_by_id.setdefault(video_id, video)

    entry_list: list[Mapping[str, object]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise UploadReviewError("manifest_invalid", _MANIFEST_INVALID_MESSAGE)
        entry_list.append(entry)
    upload_ids = [_entry_upload_id(entry) for entry in entry_list]
    id_uses: dict[str, int] = {}
    for upload_id in upload_ids:
        if upload_id:
            id_uses[upload_id] = id_uses.get(upload_id, 0) + 1

    # 1. Saved assignments, reserved before any heuristic looks at a video.
    saved_video: dict[int, str] = {}
    owners: dict[str, list[str]] = {}
    for index, upload_id in enumerate(upload_ids):
        video_id = saved.get(upload_id, "") if upload_id else ""
        if not video_id or video_id not in videos_by_id:
            continue
        saved_video[index] = video_id
        owners.setdefault(video_id, []).append(upload_id)
    contested_videos = {video_id for video_id, holders in owners.items() if len(holders) > 1}
    reserved_videos = {
        video_id: holders[0] for video_id, holders in owners.items() if len(holders) == 1
    }
    contested_rows = {
        index for index, video_id in saved_video.items() if video_id in contested_videos
    }

    # 2. Heuristics, among the rows still looking only.
    eligible = {
        index
        for index in range(len(entry_list))
        if index not in saved_video and upload_ids[index] and id_uses.get(upload_ids[index], 0) == 1
    }
    claims: dict[int, dict[str, str]] = {}
    claimed_by: dict[str, list[int]] = {}
    for index in sorted(eligible):
        title_keys = _entry_match_keys(entry_list[index])
        found = _heuristic_claims(entry_list[index], upload_ids[index], videos_by_id, title_keys)
        if not found:
            continue
        claims[index] = found
        for video_id in found:
            claimed_by.setdefault(video_id, []).append(index)

    results: list[dict[str, object]] = []
    for index, entry in enumerate(entry_list):
        upload_id = upload_ids[index]
        metadata = entry.get("metadata")
        row: dict[str, object] = {
            "upload_id": upload_id,
            "matched_video_id": "",
            "ambiguous": False,
            "ambiguity_reason": "",
            "ambiguity_detail": "",
            "unmatched_reason": "",
            "match_method": "",
            "saved_video_id": saved.get(upload_id, "") if upload_id else "",
            "candidates": [],
            "entry": dict(entry),
            "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
            "video": None,
        }

        def refuse(reason: str, detail: str, candidates: list[str]) -> None:
            row["ambiguous"] = True
            row["ambiguity_reason"] = reason
            row["ambiguity_detail"] = detail
            row["candidates"] = list(candidates)

        def unmatched(reason: str, detail: str = "") -> None:
            row["unmatched_reason"] = reason
            row["ambiguity_detail"] = detail

        if index in contested_rows:
            refuse(
                REASON_CONFLICTING_SAVED,
                "Two export rows are saved against the same YouTube video.",
                [str(row["saved_video_id"])],
            )
        elif index in saved_video:
            _assign(row, saved_video[index], METHOD_SAVED, videos_by_id)
        elif not upload_id:
            unmatched(
                REASON_MISSING_UPLOAD_ID,
                "This export row carries no tvh-NNN-xxxxxx ID.",
            )
        elif id_uses.get(upload_id, 0) > 1:
            refuse(
                REASON_DUPLICATE_UPLOAD_ID,
                "Two rows in this export carry the same ID, so neither can be matched safely.",
                [],
            )
        else:
            found = claims.get(index, {})
            candidates = sorted(found)
            taken_elsewhere = [
                candidate
                for candidate in candidates
                if candidate in contested_videos
                or (reserved_videos.get(candidate, "") and reserved_videos[candidate] != upload_id)
            ]
            shared = [
                candidate for candidate in candidates if len(claimed_by.get(candidate, [])) > 1
            ]
            if len(candidates) > 1:
                refuse(
                    REASON_MULTIPLE_VIDEOS,
                    "{} YouTube videos carry this export ID.".format(len(candidates)),
                    candidates,
                )
            elif taken_elsewhere:
                refuse(
                    REASON_VIDEO_MATCHED_ELSEWHERE,
                    "That YouTube video is already matched to another export row.",
                    candidates,
                )
            elif shared:
                refuse(
                    REASON_MULTIPLE_ENTRIES,
                    "That YouTube video is claimed by more than one export row.",
                    candidates,
                )
            elif candidates:
                _assign(row, candidates[0], found[candidates[0]], videos_by_id)
            else:
                unmatched(REASON_NO_VIDEO)
        results.append(row)
    return results


def _assign(
    row: dict[str, object],
    video_id: str,
    method: str,
    videos_by_id: Mapping[str, Mapping[str, object]],
) -> None:
    """Record the one video a row got, its evidence, and the snapshot that goes with it."""
    row["matched_video_id"] = video_id
    row["match_method"] = method
    row["candidates"] = [video_id]
    row["video"] = dict(videos_by_id[video_id])


# -------------------------------------------------------------------------------- session


def _validated_edit(field: str, value: object) -> Any:
    """One edited field in the shape ``youtube.json`` stores it in, or ``invalid_metadata``.

    Tags arrive either as the list the file holds or as the comma-separated text an editor widget
    would show; both are the same intent. A title is a string or nothing -- the review screen
    never invents one, and the shortening rule belongs to the upload text service.
    """
    if field == "tags":
        if isinstance(value, str):
            return [tag.strip() for tag in value.split(",") if tag.strip()]
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return [str(tag).strip() for tag in value if str(tag).strip()]
        raise UploadReviewError("invalid_metadata", _INVALID_METADATA_MESSAGE)
    if field == "privacy_status":
        if not isinstance(value, str):
            raise UploadReviewError("invalid_metadata", _INVALID_METADATA_MESSAGE)
        cleaned = value.strip().lower()
        if cleaned not in PRIVACY_STATUSES:
            raise UploadReviewError("invalid_metadata", _INVALID_METADATA_MESSAGE)
        return cleaned
    if not isinstance(value, str):
        raise UploadReviewError("invalid_metadata", _INVALID_METADATA_MESSAGE)
    return value.strip()


def _sidecar_target(entry: Mapping[str, object], field: str) -> Optional[Path]:
    raw = str(entry.get(field, "") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.name else None


def _write_text_atomic(path: Path, text: str) -> None:
    """Write a sidecar through a temporary file, so a failure leaves the old one readable.

    The legacy project writer did exactly this (:meth:`_save_project`) because a half-written
    ``youtube.json`` is worse than an out-of-date one: the next load reads it as corrupt and the
    row shows up with no title at all.
    """
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise UploadReviewError("save_failed", _SAVE_FAILED_MESSAGE) from None


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> Path:
    """Serialize first, then write: a value that cannot be JSON is not an excuse for a stub file."""
    try:
        text = json.dumps(payload, indent=2) + "\n"
    except (TypeError, ValueError):
        raise UploadReviewError("save_failed", _SAVE_FAILED_MESSAGE) from None
    _write_text_atomic(path, text)
    return path


class UploadReviewSession:
    """One review sitting: the export rows, the live videos, and what the operator has changed.

    All state is per instance -- the loaded entries, the video snapshots, the pending edits and
    the saved ``upload_id -> video_id`` matches -- so two sessions over the same export cannot
    see each other's edits and no caller can reach a shared dict by importing this module.
    Nothing here writes a file or calls a provider: :meth:`edit_row` is in-memory, and only
    :meth:`save_row_locally` and :meth:`save_all_locally` touch disk, always local, always the
    row's own files.

    ``saved_matches`` is the operator's confirmed pairing (the inverse of the legacy
    ``video_matches.json``, which is keyed by video ID); a caller holding that file inverts it.
    """

    def __init__(
        self,
        entries: Sequence[Mapping[str, object]],
        videos: Sequence[Mapping[str, object]],
        *,
        saved_matches: Optional[Mapping[str, str]] = None,
    ) -> None:
        entry_list = [dict(entry) for entry in entries if isinstance(entry, Mapping)]
        if len(entry_list) != len(list(entries)):
            raise UploadReviewError("manifest_invalid", _MANIFEST_INVALID_MESSAGE)
        self._entries: list[dict[str, object]] = entry_list
        self._videos: list[dict[str, object]] = [
            dict(video) for video in videos if isinstance(video, Mapping)
        ]
        self._saved = _normalize_saved_matches(saved_matches)
        #: Per-row edit state, keyed by row index: row order is stable, export IDs are not.
        self._state: dict[int, dict[str, object]] = {}
        self._matches: list[dict[str, object]] = []
        self._rows_by_upload: dict[str, list[int]] = {}
        self._rematch()

    @classmethod
    def from_export(
        cls,
        export_or_upload_dir: Path | str,
        videos: Sequence[Mapping[str, object]],
        *,
        saved_matches: Optional[Mapping[str, str]] = None,
    ) -> "UploadReviewSession":
        """Load ``load_export_entries`` and review it, which is how every caller starts."""
        return cls(
            load_export_entries(export_or_upload_dir),
            videos,
            saved_matches=saved_matches,
        )

    # --------------------------------------------------------------------------- structure

    def _rematch(self) -> None:
        self._matches = match_videos_to_entries(
            self._entries, self._videos, saved_matches=self._saved
        )
        if len(self._matches) != len(self._entries):
            raise UploadReviewError("manifest_invalid", _MANIFEST_INVALID_MESSAGE)
        self._rows_by_upload = {}
        for index, row in enumerate(self._matches):
            upload_id = str(row.get("upload_id", "") or "")
            if upload_id:
                self._rows_by_upload.setdefault(upload_id, []).append(index)

    def _index_for(self, row_or_id: object) -> int:
        """The one row an export ID (or a row carrying one) names.

        Unknown is ``row_not_found``; an ID shared by two manifest rows is ``ambiguous_match``
        rather than a coin toss, because editing or saving either one would be a guess about
        which clip the operator meant.
        """
        if isinstance(row_or_id, Mapping):
            wanted = canonical_upload_id(row_or_id.get("upload_id", ""))
        else:
            wanted = canonical_upload_id(row_or_id)
        if not wanted:
            raise UploadReviewError("row_not_found", _ROW_NOT_FOUND_MESSAGE)
        holders = self._rows_by_upload.get(wanted, [])
        if not holders:
            raise UploadReviewError("row_not_found", _ROW_NOT_FOUND_MESSAGE)
        if len(holders) > 1:
            raise UploadReviewError("ambiguous_match", _AMBIGUOUS_MATCH_MESSAGE)
        return holders[0]

    def _state_for(self, index: int) -> dict[str, object]:
        return self._state.setdefault(index, {"pending": {}, "saved_metadata": None, "reverted": False})

    @property
    def entries(self) -> tuple[dict[str, object], ...]:
        """The loaded rows, sidecar paths resolved, exactly as the session reads them."""
        return tuple(dict(entry) for entry in self._entries)

    @property
    def videos(self) -> tuple[dict[str, object], ...]:
        """The live YouTube video snapshots this session was built with."""
        return tuple(dict(video) for video in self._videos)

    @property
    def saved_matches(self) -> dict[str, str]:
        """Confirmed ``upload_id -> video_id`` pairs, including ones a later match refused."""
        return dict(self._saved)

    # ----------------------------------------------------------------------------- rows

    def _local_metadata(self, index: int) -> dict[str, object]:
        """The row's export metadata, or ``{}`` once a revert discarded it in favour of live."""
        if bool(self._state_for(index).get("reverted")):
            return {}
        metadata = self._entries[index].get("metadata")
        return dict(metadata) if isinstance(metadata, Mapping) else {}

    def _live_metadata(self, index: int) -> dict[str, object]:
        """What the live video says, in editor shape -- legacy ``_upload_editor_metadata_for_row``."""
        video = self._matches[index].get("video")
        if not isinstance(video, Mapping):
            return {}
        raw_tags = video.get("tags", [])
        if isinstance(raw_tags, str):
            tags = [tag.strip() for tag in raw_tags.split(",") if tag.strip()]
        elif isinstance(raw_tags, Sequence):
            tags = [str(tag).strip() for tag in raw_tags if str(tag).strip()]
        else:
            tags = []
        return {
            "upload_id": str(self._matches[index].get("upload_id", "") or ""),
            "title": str(video.get("title", "") or ""),
            "description": str(video.get("description", "") or ""),
            "tags": tags,
            "thumbnail_path": str(video.get("local_thumbnail_path", "") or ""),
            "privacy_status": _clean_visibility(video.get("privacy_status")),
            "self_declared_made_for_kids": False,
        }

    def _base_metadata(self, index: int) -> dict[str, object]:
        """What the row says before the operator's pending edits: saved, then export, then live."""
        state = self._state_for(index)
        saved = state.get("saved_metadata")
        if isinstance(saved, Mapping) and saved:
            return dict(saved)
        local = self._local_metadata(index)
        if local:
            return local
        return self._live_metadata(index)

    def default_visibility(self, row_or_id: object) -> str:
        """The visibility this row should carry when the operator has not chosen one.

        Legacy rule, kept exactly: a row matched to a live video that still has its export
        metadata shows ``public``, because every export sidecar says ``private`` and the clip is
        already published -- defaulting to the file would demote the video the moment metadata was
        submitted. Anything deliberate beats that: a pending edit, a locally saved choice. A row
        with no match keeps its export value, which is ``private``, and a row matched to a video
        it has no local metadata for keeps what is live rather than inventing either.
        """
        return self._effective_visibility(self._index_for(row_or_id))

    def _effective_visibility(self, index: int, *, ignore_pending: bool = False) -> str:
        """What this row shows for visibility -- or, with ``ignore_pending``, what it would show
        were it not for the pending edits.

        The second question is the one an edit has to be measured against. Comparing a requested
        visibility against the first question answers "is this different from what the row shows
        now?", and what the row shows now is the operator's own last choice, so a second request
        for the same visibility would cancel the first: the pending edit is dropped, the row goes
        clean, and the next save writes the default the operator explicitly rejected. A baseline
        is what an edit returns to, not what an edit says.
        """
        state = self._state_for(index)
        pending = state.get("pending")
        if not ignore_pending and isinstance(pending, Mapping) and "privacy_status" in pending:
            return _clean_visibility(pending["privacy_status"])
        saved = state.get("saved_metadata")
        if isinstance(saved, Mapping) and saved:
            return _clean_visibility(saved.get("privacy_status"))
        local = self._local_metadata(index)
        if not str(self._matches[index].get("matched_video_id", "") or ""):
            return _clean_visibility(local.get("privacy_status"))
        if local:
            return "public"
        video = self._matches[index].get("video")
        return _clean_visibility(video.get("privacy_status") if isinstance(video, Mapping) else "")

    def effective_metadata(self, upload_id: str) -> dict[str, object]:
        """The metadata this row would save: pending edits over saved, export or live values."""
        return self._effective_metadata(self._index_for(upload_id))

    def _effective_metadata(self, index: int) -> dict[str, object]:
        effective = dict(self._base_metadata(index))
        effective.setdefault("upload_id", str(self._matches[index].get("upload_id", "") or ""))
        pending = self._state_for(index).get("pending")
        if isinstance(pending, Mapping):
            effective.update(pending)
        tags = effective.get("tags")
        effective["tags"] = (
            [str(tag) for tag in tags if str(tag).strip()] if isinstance(tags, Sequence) and not isinstance(tags, (str, bytes)) else []
        )
        for field in ("title", "description", "thumbnail_path"):
            if not isinstance(effective.get(field), str):
                effective[field] = str(effective.get(field, "") or "")
        effective["privacy_status"] = self._effective_visibility(index)
        return effective

    def _row_view(self, index: int) -> dict[str, object]:
        row = self._matches[index]
        state = self._state_for(index)
        pending = state.get("pending")
        return {
            "upload_id": str(row.get("upload_id", "") or ""),
            "matched_video_id": str(row.get("matched_video_id", "") or ""),
            "ambiguous": bool(row.get("ambiguous")),
            "ambiguity_reason": str(row.get("ambiguity_reason", "") or ""),
            "ambiguity_detail": str(row.get("ambiguity_detail", "") or ""),
            "match_method": str(row.get("match_method", "") or ""),
            "saved_video_id": str(row.get("saved_video_id", "") or ""),
            "candidates": list(row.get("candidates", []) or []),
            "dirty": bool(pending),
            "saved_locally": bool(state.get("saved_metadata")),
            "reverted": bool(state.get("reverted")),
            "pending": dict(pending) if isinstance(pending, Mapping) else {},
            "effective_metadata": self._effective_metadata(index),
            "live_metadata": self._live_metadata(index),
            "metadata": dict(row.get("metadata") or {}),
            "video": dict(row["video"]) if isinstance(row.get("video"), Mapping) else None,
            "entry": dict(self._entries[index]),
        }

    def list_rows(self) -> list[dict[str, object]]:
        """Every row's status: what it matched, whether that was refused, and what is pending."""
        return [self._row_view(index) for index in range(len(self._entries))]

    # -------------------------------------------------------------------------- matching

    def set_manual_match(self, upload_id: str, video_id: str) -> dict[str, object]:
        """Confirm a pairing the operator chose, and let it override every heuristic.

        The assignment is recorded in ``saved_matches``, which :func:`match_videos_to_entries`
        reserves before heuristics, so it survives every later recompute. Reassigning a row
        discards its pending edits and its locally saved values: those were written against the
        video being replaced, and carrying them onto a different clip is exactly the silent
        mix-up the rest of this module refuses to make.

        Refused with ``ambiguous_match`` when another row holds a saved claim on that video --
        an explicit choice by the operator cannot un-tie a knot for them, and quietly taking a
        video two rows both claim would leave the second row pointing at nothing it was told.
        A row that only heuristically claimed the video is displaced instead, and comes back
        ambiguous for the next :meth:`list_rows`.
        """
        index = self._index_for(upload_id)
        wanted = str(video_id or "").strip()
        known = {
            str(video.get("video_id", "") or "").strip() for video in self._videos
        }
        if not wanted or wanted not in known:
            raise UploadReviewError("invalid_metadata", _INVALID_METADATA_MESSAGE)
        for holder_upload, holder_video in self._saved.items():
            if holder_video == wanted and holder_upload != canonical_upload_id(upload_id):
                raise UploadReviewError("ambiguous_match", _AMBIGUOUS_MATCH_MESSAGE)
        self._saved[canonical_upload_id(upload_id)] = wanted
        self._state[index] = {"pending": {}, "saved_metadata": None, "reverted": False}
        self._rematch()
        return self._row_view(index)

    # --------------------------------------------------------------------------- editing

    def edit_row(self,
                 upload_id: str,
                 *,
                 title: Any = _UNSET,
                 description: Any = _UNSET,
                 tags: Any = _UNSET,
                 privacy_status: Any = _UNSET,
                 thumbnail_path: Any = _UNSET) -> dict[str, object]:
        """Change one row's metadata in memory, marking it dirty. Writes nothing anywhere.

        Omitting a keyword leaves that field alone; passing it replaces it. Tags arrive either as
        the list ``youtube.json`` holds or as the comma-separated text an editor widget shows, and
        a privacy value outside the three YouTube accepts is ``invalid_metadata`` rather than a
        silent ``private``. A value equal to what the row already says is dropped instead of
        remembered, so an operator who retypes a title and deletes the edit again ends up clean
        and :meth:`save_all_locally` never rewrites a row nobody changed. Pending edits live
        entirely in this instance: no file and no provider is touched until
        :meth:`save_row_locally` is called, which is the whole difference between editing and
        saving.
        """
        index = self._index_for(upload_id)
        requested = {
            "title": title,
            "description": description,
            "tags": tags,
            "privacy_status": privacy_status,
            "thumbnail_path": thumbnail_path,
        }
        state = self._state_for(index)
        pending = dict(state.get("pending") or {})
        # The comparison is against what the row said before any of this -- the file, or the live
        # video once a revert discarded it -- with visibility taken from the row's baseline rather
        # than from what it currently displays: a matched row displays public, so asking for public
        # is not an edit, and asking twice for a deliberate choice must keep it. Measuring an edit
        # against the row's own pending value instead would make the second identical request
        # cancel the first, and the next save would write back the default that was rejected.
        baseline = dict(self._base_metadata(index))
        baseline["privacy_status"] = self._effective_visibility(index, ignore_pending=True)
        for field, value in requested.items():
            if isinstance(value, _Unset):
                continue
            cleaned = _validated_edit(field, value)
            if baseline.get(field) == cleaned:
                pending.pop(field, None)
            else:
                pending[field] = cleaned
        state["pending"] = pending
        return self._row_view(index)

    def _write_row_files(self, index: int) -> Path:
        row = self._matches[index]
        entry = self._entries[index]
        effective = self._effective_metadata(index)
        target = _sidecar_target(entry, "metadata_path")
        if target is None or not target.parent.exists():
            raise UploadReviewError("save_failed", _SAVE_FAILED_MESSAGE)
        payload = dict(entry.get("metadata") or {}) if isinstance(entry.get("metadata"), Mapping) else {}
        payload.setdefault("upload_id", str(row.get("upload_id", "") or ""))
        for field in EDITABLE_FIELDS:
            payload[field] = effective[field]
        _write_json_atomic(target, payload)
        written = [target]
        for field, key in (("title_path", "title"), ("description_path", "description")):
            sidecar = _sidecar_target(entry, field)
            if sidecar is None or not sidecar.is_file():
                continue
            _write_text_atomic(sidecar, str(effective.get(key, "") or "") + "\n")
            written.append(sidecar)
        state = self._state_for(index)
        state["saved_metadata"] = dict(effective)
        state["pending"] = {}
        state["reverted"] = False
        self._entries[index] = {**entry, "metadata": {**payload}}
        return target

    def save_row_locally(self, upload_id: str) -> Path:
        """Write this row's updated ``youtube.json``, plus ``title.txt``/``description.txt`` when
        the export left them there. Local files only -- no provider call exists in this module.

        Every write is atomic and the file keeps the keys the export wrote: a save changes the
        five fields the editor owns and carries the bounds, the event name and the match index
        straight through, because the upload review is not what decides where a clip starts.
        The row's own match decision is left alone; renaming a clip is not evidence about which
        video it is.
        """
        return self._write_row_files(self._index_for(upload_id))

    def save_all_locally(self) -> list[Path]:
        """Save every dirty row in row order and return the files written.

        No rollback: rows are independent files, so a row that cannot be written (its folder is
        off an unmounted drive) raises ``save_failed`` after its predecessors were saved. The
        failing row and the rows after it stay dirty, which is what a caller should report.
        """
        paths: list[Path] = []
        for index in range(len(self._entries)):
            state = self._state_for(index)
            pending = state.get("pending")
            if not (isinstance(pending, Mapping) and pending):
                continue
            paths.append(self._write_row_files(index))
        return paths

    def revert_row_to_live(self, upload_id: str) -> dict[str, object]:
        """Throw away this row's local side and show the live video instead.

        Legacy emptied the row's metadata so the editor refilled from the YouTube snapshot
        (:meth:`revert_selected_upload_changes_to_live`), which is the point: an operator who
        does not like what they typed goes back to what is actually published. The export file on
        disk is left as it is -- a revert promises to stop showing an edit, not to rewrite the
        export -- and a later save writes what the row shows then.
        """
        index = self._index_for(upload_id)
        self._state[index] = {"pending": {}, "saved_metadata": None, "reverted": True}
        return self._row_view(index)
