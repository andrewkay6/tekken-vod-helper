"""Planning an export and writing what an export leaves on disk, with no widget in sight.

The legacy controller does both inline, on ``self``: :meth:`_build_export_jobs` reads the
project, the review panel and the output directory out of the Tk app, and the writers open the
sidecars one by one. This module is the same behaviour with those reads turned into arguments,
so the HTTP layer (packet 15's export job), the desktop shell and a test all drive one set of
rules. Nothing here imports ``app``, the HTTP layer, Tk or VLC.

What the export is, in the order this module produces it:

1. :func:`build_export_plan` asks :func:`tekken_vod_helper.boundary_review.export_plan` the one
   question that decides which clips exist: where does each row end, and which rows are held.
   The plan a reviewer sees and the plan an export obeys are the same object, which is the
   whole reason a held boundary used to be able to vanish silently.
2. :func:`plan_export_jobs` turns that plan into ``ExportJob`` rows -- folder names, clip path
   under ``_youtube_uploads``, upload ID, sidecar paths -- skipping held clips and any clip the
   plan cannot give a usable end for.
3. :func:`write_export_artifacts` and the writers beside it put one job's files on disk:
   ``thumbnail.jpg``, ``match.json``, ``title.txt``, ``description.txt``, ``youtube.json``, and
   for a cut clip the ``<clip>.cut-receipt.json`` that says what the cut promised.
4. :func:`write_youtube_manifest` lists every job, plus the holds, in ``_youtube_uploads``.
   :func:`execute_export` runs the whole sequence.

Three rules are load-bearing and each has a test that would fail if it were removed.

*Held means not cut.* A held clip appears in ``held`` with its reasons and never in ``entries``.
A folder of nine clips that quietly omits the tenth looks like it was never flagged.
*The layout is the contract.* Clips are written flat into ``_youtube_uploads`` and the sidecars
into the match folder, exactly as the controller writes them; the upload review reads that tree
back from the manifest, so relocating a file here breaks a consumer that never appears in this
module's imports.
*Byte-for-byte, or it is a different export.* The golden tree under
``tests/fixtures/migration/golden_export`` is the witness: every field, every key order, every
trailing newline.

The two paths the legacy worker resolved off the widgets -- the output directory and the portrait
directory -- are ordinary arguments. A caller with no portrait configuration passes nothing and
:func:`make_thumbnail` draws without them; this service deliberately does not second-guess that
fallback, because the app's default portrait folder is a shell policy, not an export rule.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from tekken_vod_helper import boundary_review
from tekken_vod_helper.ffmpeg_tools import slice_clip
from tekken_vod_helper.models import ExportJob, MatchSegment, ProjectState
from tekken_vod_helper.services import upload_text
from tekken_vod_helper.thumbnails import make_thumbnail
from tekken_vod_helper.util import safe_relative_name, seconds_to_timestamp, slugify

#: Folder the clips and their manifest live in, inside the export root.
YOUTUBE_UPLOAD_DIRNAME = "_youtube_uploads"

#: Name of the manifest inside that folder.
YOUTUBE_MANIFEST_FILENAME = "manifest.json"


@dataclass(frozen=True)
class ExportPlanResult:
    """What planning an export produces: the jobs, the plan they came from, and the holds.

    The plan travels with the jobs because the manifest has to carry the holds; a caller that
    planned once and wrote twice must not be able to make the second writer disagree with the
    first. ``held_report`` is the human-facing text :func:`format_held_clip_report` gives the
    plan, so a UI can show the operator what it is about to leave out without re-deriving it.
    """

    jobs: Tuple[ExportJob, ...]
    plan: Dict[str, object]
    held_report: str


def build_export_plan(state: ProjectState,
                      *,
                      review_project: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    """The clip list an export would write, from the same plan the review tab shows.

    ``review_project`` is the reviewer's own view of the project when the caller has one. The
    legacy controller always passed its review panel's project, because that panel is what
    projects the machine's reading (orientation, decisions) onto every row -- and a planned
    export writes that reading into each ``match.json``. A headless caller with no panel passes
    nothing and gets the plan straight off the project's own rows, which is the same arithmetic
    on slightly less evidence.
    """
    project = review_project if review_project is not None else {
        "duration": state.duration or None,
        "matches": [match.to_dict() for match in state.sorted_matches()],
    }
    return boundary_review.export_plan(project)


def format_held_clip_report(plan: Dict[str, object]) -> str:
    """One line per held clip and per unclaimed stretch of footage, as the app words them."""
    lines = ["Clip {} at {} is held: {}".format(clip["index"] + 1,
                                                seconds_to_timestamp(clip["start"] or 0.0),
                                                "; ".join(clip["reasons"]) or "unresolved boundary")
             for clip in plan["held"]]
    for row in plan["unplaced_play"]:
        lines.append("Uncovered footage %.3f-%.3f (%.1f s) that no clip claims"
                     % (row["from"], row["to"], row["seconds"]))
    return "\n".join(lines)


def plan_export_jobs(state: ProjectState,
                     output_dir: str | Path,
                     *,
                     plan: Optional[Dict[str, object]] = None,
                     logger: Optional[Callable[[str], None]] = None) -> ExportPlanResult:
    """Turn a plan into the jobs an export would write, rooted at ``output_dir``.

    A held clip is skipped without a log line because :func:`format_held_clip_report` and the
    manifest both carry it -- silence there would be a doubled complaint. A clip the plan puts
    out of order (no end, or an end at or before its start) *is* logged: that one is not the
    reviewer's decision, and an export that dropped it without a word would be a bug report
    waiting for a repro.
    """
    matches: List[MatchSegment] = state.sorted_matches()
    jobs: List[ExportJob] = []
    output_root = Path(output_dir)
    video_stem = safe_relative_name(state.video_path)
    upload_root = output_root / YOUTUBE_UPLOAD_DIRNAME
    plan = build_export_plan(state) if plan is None else plan

    for clip in plan["clips"]:
        index = int(clip["index"])
        match = matches[index]
        end = clip["end"]
        if clip["held"]:
            # Reported by the held-clip confirmation and written into the manifest: never silent, never cut.
            continue
        if end is None or end <= match.start:
            if logger:
                logger("Skipping match {}: the plan gives no end after the start.".format(index + 1))
            continue

        label = "{}_{}_vs_{}".format(
            "{:02d}".format(index + 1),
            slugify(match.player1 or "Player1"),
            slugify(match.player2 or "Player2"),
        )
        if match.character1 or match.character2:
            label += "_{}_vs_{}".format(slugify(match.character1 or "Character1"), slugify(match.character2 or "Character2"))

        folder_name = slugify(label, "match_{:02d}".format(index + 1))
        folder = output_root / folder_name
        upload_id = upload_text.youtube_upload_id(state.event_name, match, index + 1, end)
        upload_label = slugify(upload_text.upload_title(state.event_name, match),
                               "{}_{}".format(video_stem, folder_name))
        clip_path = str(upload_root / "{}__{}.mp4".format(upload_id, upload_label))

        jobs.append(
            ExportJob(
                match=match,
                index=index + 1,
                upload_id=upload_id,
                start=match.start,
                end=end,
                folder_name=folder_name,
                clip_path=clip_path,
                thumbnail_path=str(folder / "thumbnail.jpg"),
                metadata_path=str(folder / "match.json"),
                youtube_metadata_path=str(folder / "youtube.json"),
                title_path=str(folder / "title.txt"),
                description_path=str(folder / "description.txt"),
            )
        )

    return ExportPlanResult(jobs=tuple(jobs), plan=plan, held_report=format_held_clip_report(plan))


def cut_receipt_path(job: ExportJob) -> Path:
    """The receipt beside the clip it describes, named after that clip.

    Every clip is written flat into one upload folder, so a fixed filename would leave one
    receipt for a whole export, belonging to whichever clip finished last. The promise has to
    travel with the footage it is about.
    """
    clip = Path(job.clip_path)
    return clip.with_name(clip.stem + ".cut-receipt.json")


def write_cut_receipt(job: ExportJob, receipt: object,
                      *,
                      logger: Optional[Callable[[str], None]] = None) -> Optional[Path]:
    """Record, next to the clip, what the cut actually promised about its own bounds.

    The plan's start is a frame-exact instant; a stream copy cannot honour one. Until the
    receipt existed the export said nothing about that, so a folder of clips looked as precise
    as the boundary table behind it. The receipt names the requested bounds, the mode asked for
    and the mode used, and for a copy says plainly that the delivered source range was not
    verified.

    A receipt that is not a mapping (an older ``slice_clip`` returned nothing) is not a failure
    and writes nothing. An unwritable receipt is logged and swallowed: losing the disclaimer is
    not a reason to lose an export that already happened.
    """
    if not isinstance(receipt, dict):
        return None
    path = cut_receipt_path(job)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as exc:
        if logger:
            logger("Could not write cut receipt for {}: {}".format(job.folder_name, exc))
        return None
    return path


def write_match_metadata(event_name: str, job: ExportJob,
                         *,
                         logger: Optional[Callable[[str], None]] = None) -> Path:
    """Write ``match.json``: the row as saved, plus everything this export decided about it.

    The row comes from ``MatchSegment.to_dict()``, so a recovered clip carries its whole
    ``recovery`` block and a reviewed one carries its ``review`` block -- the evidence and the
    answers, not just the numbers. What the export added (the resolved end, the upload ID, the
    names of its own sibling files) goes on top.
    """
    payload = job.match.to_dict()
    payload.update(
        {
            "index": job.index,
            "start_timestamp": seconds_to_timestamp(job.start),
            "end": job.end,
            "end_timestamp": seconds_to_timestamp(job.end),
            "duration": job.end - job.start,
            "upload_id": job.upload_id,
            "clip": Path(job.clip_path).name,
            "clip_path": job.clip_path,
            "thumbnail": Path(job.thumbnail_path).name,
            "title_file": Path(job.title_path).name,
            "description_file": Path(job.description_path).name,
            "youtube_metadata_file": Path(job.youtube_metadata_path).name,
            "event_name": event_name,
        }
    )
    with open(job.metadata_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    if logger:
        logger("Metadata written: {}".format(job.metadata_path))
    return Path(job.metadata_path)


def write_youtube_metadata(event_name: str, job: ExportJob, title: str, description: str) -> Path:
    """Write ``youtube.json`` for one clip."""
    payload = upload_text.youtube_metadata_payload(event_name, job, title, description)
    Path(job.youtube_metadata_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return Path(job.youtube_metadata_path)


def write_upload_sidecars(event_name: str, job: ExportJob,
                          *,
                          boilerplate: str = "",
                          logger: Optional[Callable[[str], None]] = None) -> Tuple[Path, Path, Path]:
    """Write the three upload-facing files: ``title.txt``, ``description.txt``, ``youtube.json``."""
    title = upload_text.upload_title(event_name, job.match)
    description = upload_text.upload_description(event_name, job, boilerplate=boilerplate)
    title_path = Path(job.title_path)
    description_path = Path(job.description_path)
    title_path.write_text(title + "\n", encoding="utf-8")
    description_path.write_text(description + "\n", encoding="utf-8")
    youtube_path = write_youtube_metadata(event_name, job, title, description)
    if logger:
        logger("Upload text written: {}, {}".format(job.title_path, job.description_path))
    return title_path, description_path, youtube_path


def write_youtube_manifest(jobs: Sequence[ExportJob],
                           output_root: str | Path,
                           *,
                           plan: Optional[Dict[str, object]] = None,
                           logger: Optional[Callable[[str], None]] = None) -> Path:
    """Write ``_youtube_uploads/manifest.json``: the drag-and-drop queue, and what it left out.

    ``plan`` is the plan the jobs were just built from. Given it, the manifest also carries
    ``held``, ``unplaced_play`` and ``review_counts``, because a manifest that lists only what
    was cut reads as if the other clips never existed -- which is how a held boundary turns
    into a missing match. Omitted, the file keeps the three fields it has always had.
    """
    upload_root = Path(output_root) / YOUTUBE_UPLOAD_DIRNAME
    upload_root.mkdir(parents=True, exist_ok=True)
    entries = []
    for job in jobs:
        entries.append(
            {
                "upload_id": job.upload_id,
                "video_file": Path(job.clip_path).name,
                "video_path": job.clip_path,
                "metadata_path": job.youtube_metadata_path,
                "thumbnail_path": job.thumbnail_path,
                "title_path": job.title_path,
                "description_path": job.description_path,
                "match_folder": job.folder_name,
            }
        )
    payload: Dict[str, object] = {
        "version": 1,
        "upload_directory": str(upload_root),
        "entries": entries,
    }
    if plan:
        payload["held"] = [{"match_index": clip["index"] + 1, "start": clip["start"],
                            "end": clip["end"], "reasons": clip["reasons"],
                            "review_kind": clip["review_kind"]} for clip in plan.get("held", [])]
        payload["unplaced_play"] = plan.get("unplaced_play", [])
        payload["review_counts"] = plan.get("counts", {})
    manifest_path = upload_root / YOUTUBE_MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if logger:
        logger("YouTube upload manifest written: {}".format(manifest_path))
    return manifest_path


def write_export_artifacts(state: ProjectState,
                           job: ExportJob,
                           *,
                           portrait_dir: str | Path = "",
                           logger: Optional[Callable[[str], None]] = None,
                           thumbnail_maker: Callable[..., object] = make_thumbnail) -> None:
    """One job's non-video output: the thumbnail, then ``match.json``, then the upload sidecars.

    ``thumbnail_maker`` is the seam that keeps a test, and a machine with no FFmpeg in front of
    it, from having to render a 1280x720 JPEG. It is called with the legacy positional shape --
    video, match, start, end, output, portrait dir, ffmpeg path -- and the three keyword
    arguments the app has always passed, because that is the signature real callers hold.
    """
    thumbnail_maker(
        state.video_path,
        job.match,
        job.start,
        job.end,
        job.thumbnail_path,
        str(portrait_dir) if portrait_dir else "",
        state.ffmpeg_path,
        event_name=state.event_name,
        background_path=state.thumbnail_background_path,
        logger=logger,
    )
    write_match_metadata(state.event_name, job, logger=logger)
    write_upload_sidecars(state.event_name, job,
                          boilerplate=state.description_boilerplate, logger=logger)


def execute_export(state: ProjectState,
                   jobs: Sequence[ExportJob],
                   output_dir: str | Path,
                   *,
                   metadata_only: bool = False,
                   portrait_dir: str | Path = "",
                   plan: Optional[Dict[str, object]] = None,
                   logger: Optional[Callable[[str], None]] = None,
                   slicer: Callable[..., object] = slice_clip,
                   thumbnail_maker: Callable[..., object] = make_thumbnail,
                   runner=None) -> Path:
    """Write an whole export and return the manifest it ends with.

    ``metadata_only`` is the difference between generating the upload queue and cutting the
    footage: the folders, the thumbnail and every sidecar are written either way, so an
    operator can review text before committing to a cut, and no clip is produced.

    ``slicer`` and ``runner`` are the media seam. The default slicer is the real
    :func:`tekken_vod_helper.ffmpeg_tools.slice_clip` with the legacy synchronous default, and
    ``runner`` is forwarded only when a caller supplies one (packet 11's owned-process runner),
    so a caller that knows nothing about runners keeps the behaviour of a caller that used the
    controller. The receipt the slicer returns is written next to the clip it describes.
    """
    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    for job in jobs:
        folder = output_root / job.folder_name
        folder.mkdir(parents=True, exist_ok=True)
        if metadata_only:
            if logger:
                logger("Generating metadata for match {}.".format(job.index))
        else:
            Path(job.clip_path).parent.mkdir(parents=True, exist_ok=True)
            if logger:
                logger("Exporting match {}.".format(job.index))
            slicer_kwargs: Dict[str, object] = {"logger": logger,
                                                "ffprobe_path": state.ffprobe_path}
            if runner is not None:
                slicer_kwargs["runner"] = runner
            receipt = slicer(state.video_path, job.start, job.end, job.clip_path,
                             state.ffmpeg_path, state.reencode, **slicer_kwargs)
            write_cut_receipt(job, receipt, logger=logger)
        write_export_artifacts(state, job, portrait_dir=portrait_dir, logger=logger,
                               thumbnail_maker=thumbnail_maker)
    return write_youtube_manifest(jobs, output_root, plan=plan, logger=logger)
