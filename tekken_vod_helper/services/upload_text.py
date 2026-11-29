"""The upload-facing text one clip carries: its ID, title, description and YouTube payload.

Extracted from the legacy controller in packet 14 so the HTTP layer, the desktop shell and a
test all ask the same four questions of the same four functions. Every value here is the value
the controller has always written; :mod:`tests.test_migration_fixtures` keeps the golden export
tree as the byte-for-byte witness, and the service takes plain arguments instead of reading a
widget tree.

Two inputs the controller read off ``self`` are named here instead:

* ``event_name`` — the project's event, which enters the upload-ID digest, the title and the
  metadata payload.
* ``boilerplate`` — the project's ``description_boilerplate``. The legacy
  ``_upload_description`` ignored the event name entirely and returned that field (or the
  built-in community text when it was blank), so ``upload_description`` takes it explicitly;
  ``event_name`` keeps the leading position because every sibling helper needs it.

``_fit_video_title`` is the one deliberate copy in this module. The shortening rule belongs to
:func:`tekken_vod_helper.youtube_client.fit_video_title`, and a service that pulled in the
YouTube transport would drag OAuth and Windows credential code after it, so the rule is
restated here and pinned against the original by
``tests/services/test_exports.py::test_title_shortening_still_matches_the_youtube_client``.
Change one and that check fails; neither half may drift alone.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Dict

from tekken_vod_helper.models import DEFAULT_DESCRIPTION_BOILERPLATE, ExportJob, MatchSegment
from tekken_vod_helper.util import seconds_to_timestamp

#: YouTube's title limit; a longer title is shortened rather than rejected.
TITLE_LIMIT = 100


def youtube_upload_id(event_name: str, match: MatchSegment, index: int, end: float) -> str:
    """The stable ``tvh-<index>-<digest>`` identity of this clip.

    The digest covers the whole row as it was planned (event, ordinal, both bounds at three
    decimals, both players, both characters, the round), which is what lets a saved YouTube
    video keep matching its clip after the export folder moves. It is a SHA-1 of a pipe-joined
    string truncated to 6 hex digits, and none of that may change without orphaning every
    upload the operator has already linked by ID.
    """
    basis = "|".join(
        [
            event_name,
            str(index),
            "{:.3f}".format(match.start),
            "{:.3f}".format(end),
            match.player1,
            match.player2,
            match.character1,
            match.character2,
            match.round_name,
        ]
    )
    digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:6]
    return "tvh-{:03d}-{}".format(index, digest)


def upload_title(event_name: str, match: MatchSegment) -> str:
    """``Player1 (Character1) vs Player2 (Character2) - Round - Event``, shortened to fit."""
    p1 = match.player1 or "Player 1"
    p2 = match.player2 or "Player 2"
    c1 = " ({})".format(match.character1) if match.character1 else ""
    c2 = " ({})".format(match.character2) if match.character2 else ""
    parts = ["{}{} vs {}{}".format(p1, c1, p2, c2)]
    if match.round_name:
        parts.append(match.round_name)
    if event_name:
        parts.append(event_name)
    return _fit_video_title(" - ".join(parts), event_name)


def upload_description(event_name: str, job: ExportJob, *, boilerplate: str = "") -> str:
    """The clip's description: the project's boilerplate, or the built-in community text.

    Nothing about the match ever went into the description, and it still does not: the match is
    what the title and ``youtube.json`` carry.
    """
    return (boilerplate or "").strip() or DEFAULT_DESCRIPTION_BOILERPLATE


def youtube_metadata_payload(event_name: str, job: ExportJob, title: str, description: str) -> Dict[str, object]:
    """One clip's ``youtube.json``, as the upload review and the submission path read it.

    Key order is part of the file's identity: the golden tree is compared byte-for-byte, and
    the writer dumps this dict with ``json.dumps(..., indent=2)`` and no sorting.
    """
    return {
        "upload_id": job.upload_id,
        "video_file": Path(job.clip_path).name,
        "video_path": job.clip_path,
        "match_folder": job.folder_name,
        "title": title,
        "description": description,
        "thumbnail_path": job.thumbnail_path,
        "event_name": event_name,
        "match_index": job.index,
        "start": job.start,
        "end": job.end,
        "start_timestamp": seconds_to_timestamp(job.start),
        "end_timestamp": seconds_to_timestamp(job.end),
        "tags": ["KW Tekken", "Tekken", "Tekken 8"],
        "privacy_status": "private",
        "self_declared_made_for_kids": False,
    }


def _fit_video_title(title: str, event_name: str = "") -> str:
    """Trim an over-long title down to :data:`TITLE_LIMIT`, keeping the tournament name.

    A verbatim port of ``youtube_client.fit_video_title``: it drops the round before it drops
    the tournament, and only hard-truncates (with an ellipsis) when even that is too long.
    """
    title = title.strip()
    if len(title) <= TITLE_LIMIT:
        return title
    suffix = " - " + event_name.strip()
    retained_suffix = ""
    if event_name.strip() and title.endswith(suffix):
        core = title[:-len(suffix)].rstrip()
        tournament = re.sub(r"\s*\([^()]*\)\s*$", "", event_name.strip()).split(" - ", 1)[0].strip()
        retained_suffix = " - " + tournament
        title = core + retained_suffix
        if len(title) > TITLE_LIMIT:
            # The last component before the tournament is the round.
            core = core.rsplit(" - ", 1)[0]
            title = core + retained_suffix
    if len(title) <= TITLE_LIMIT:
        return title
    # Retain the tournament even when exceptionally long player names need shortening.
    budget = TITLE_LIMIT - 1 - len(retained_suffix)
    if budget < 1:
        raise ValueError("Tournament name is too long for a YouTube title. Shorten the event name.")
    core = title[:-len(retained_suffix)] if retained_suffix else title
    shortened = core[:budget].rsplit(" ", 1)[0]
    return (shortened if shortened else core[:budget]).rstrip(" -") + "…" + retained_suffix
