"""Playback preparation: pick a strategy, build the artifact once, cache it under budget.

Under the 2026-11-29 cross-platform browser/server-first decision in
``docs/full-stack-plan.md`` ("Media and file UX"), a standard browser plays H.264/AAC
MP4 by itself, an MKV/MOV/TS with compatible streams is remuxed into a cached MP4, and
anything a browser cannot play is transcoded into an H.264/AAC preview proxy. This
module owns those three decisions and the cache behind them. It deliberately owns no
route: packet 06's media delivery and packet 13's editor are the callers, and exports
keep reading the *original* source — a preview proxy can lie about a frame, and the
:class:`PreparedPlayback` hands ``original_source_path`` alongside ``playback_path`` so
no caller can confuse the two by accident.

Rules this module keeps, and why:

* Only grant ids come in. ``FileGrants.resolve`` is the sole path to a source path, so
  a client never names a filesystem location; a deleted file behind a live grant is
  ``media_not_found``, not a 500.
* No message a caller may show quotes a filesystem path. FFmpeg command lines are full
  of them; ``PlaybackError`` therefore carries fixed sanitized text plus a stable
  ``code``/``status`` pair, and the interesting detail (exit status, the ffprobe
  complaint) goes to the logger instead.
* Direct playback copies nothing: no probe artifact, no temp file, not even a cache
  directory. The plan's budget "no full-source copy for direct mode" is only meetable
  if the code path never touches the cache at all.
* The cache never returns an in-progress build. Finalized artifacts are ``<key>.mp4``
  with a ``<key>.meta.json`` sidecar; builds land in unique ``.tmp`` files that
  ``os.replace`` promotes atomically, so a crash or a cancel leaves at most an inert
  ``.tmp`` for :meth:`PlaybackCache.purge_incomplete`, never a half file a browser
  would be served as whole. Publication is transactional against the rest of the
  cache: victims, and a replaced same-key artifact and sidecar, are staged by
  rename; the sidecar is written and placed before the commit; the commit
  is a rename; and staged names are reclaimed (unlinked) only afterwards, each
  unlink proven first on a hardlink to the same inode. Any failure rolls every
  name the transaction moved back to where it was — a refused publication
  destroys no preexisting byte — and an eviction has not freed anything until
  the file is gone. Every cache filesystem failure (mkdir, mkstemp, stat,
  enumeration, write, rename and unlink) is translated into a sanitized
  ``PlaybackError``, and the incoming build is removed on every failure path.
* Eviction counts active holds. ``acquire``/``release``/``hold`` reference-count the
  entries a playback session is reading; LRU evicts inactive entries until a new
  artifact fits the budget, and raises ``disk_full`` rather than evicting a file
  someone is streaming or truncating the cache to make impossible room.
* The cache key is the source identity: resolved path, size, modification time and
  chosen strategy. Editing or re-timestamping the source silently invalidates, and a
  source that later deserves a different strategy never reads the old strategy's file.
* Timing survives preparation by being measured. The source's ``start_time`` and
  the variable-frame-rate verdict travel in :class:`SourceTimeMapping`, but the
  preview half of that mapping is never inferred from the command: the finished
  artifact is probed before it is published, its origin persisted in the sidecar,
  and a cache hit whose sidecar cannot be read measures again rather than assumes.
  A ``-avoid_negative_ts`` floor says what went into the muxer; only the file says
  where its presentation starts, and reordered streams prove the two can differ.
  A preview mark at ``p`` then names source time
  ``p - artifact_origin + source_start_time`` for any origin; direct playback maps
  to itself, its artifact being the source file.

Deliberate limits (reported, not hidden):

* ffprobe reports ``"matroska,webm"`` for both ``.mkv`` and ``.webm`` and
  ``"mov,mp4,m4a,3gp,3g2,mj2"`` for both ``.mp4`` and ``.mov``. The extension
  disambiguates when the caller supplies one; without it the hybrid container is
  treated as Matroska — MKV never plays direct on the strength of a codec list alone.
* Cancellation is cooperative at two points: before the child starts, and through the
  runner. A runner whose ``run`` accepts ``cancel_check`` gets the callable; otherwise
  a runner exposing ``cancel_requested`` (``ProcessRunner`` does) gets a temporary
  composition of its own callable with ``cancel_check``, restored in a ``finally``.
  A runner supporting neither can still only be cancelled before it starts, and a
  shared ``ProcessRunner`` is not safe for concurrent ``prepare`` calls — one runner
  per build is the documented usage, same as packet 11 prescribes.
* The budget counts every byte this cache keeps: finalized artifacts plus any
  ``<key>.evict-<n>.tmp`` or ``<key>.probe-<n>.tmp`` debris an interrupted or
  refused publication left behind. In-progress ``.tmp`` builds belong to their
  builders and sidecars are bookkeeping, so neither is counted; ``total_bytes``
  reports what is.
* Reclaim proving uses ``os.link``: the cache directory must support hardlinks
  to its own files, which any local filesystem this application runs on does. A
  directory where a probe cannot run refuses publication conservatively -
  nothing is deleted blind - and an unlink that fails after its own probe
  passed is a race, reported by :meth:`publish` rather than wished away.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import inspect
import itertools
import json
import logging
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..services.files import FileGrants
from .processes import ProcessCancelled, ProcessError, ProcessRunner

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------- contract bits

#: The three ways a recording reaches a browser. ``direct`` plays the original file,
#: ``remux`` stream-copies it into a cached MP4, ``proxy`` transcodes a preview.
PlaybackStrategy = Literal["direct", "remux", "proxy"]

#: Progress stages handed to ``on_progress``. Fixed strings so a caller can translate.
STAGE_PROBING = "probing"
STAGE_PREPARING = "preparing"
STAGE_PUBLISHING = "publishing"
STAGE_CACHE_HIT = "cache-hit"
STAGE_READY = "ready"

#: Code, status and sanitized default message of every error this module raises, as a
#: tuple of tuples: the module may not hold a dict at module level (no module-level
#: mutable state, same rule as the rest of ``runtime/``).
_ERROR_DEFAULTS = (
    ("media_not_found", 404, "The media file is no longer available."),
    ("probe_failed", 422, "The media file could not be probed."),
    ("preparation_cancelled", 499, "Playback preparation was cancelled."),
    ("disk_full",
     507,
     "The playback cache cannot fit this artifact: the disk is full, or active "
     "cached entries hold the budget."),
    ("preparation_failed", 500, "Playback preparation failed."),
)

# --------------------------------------------------------------------- browser facts
#
# What a "standard browser" is trusted to play without a job in front of it. Kept as
# named sets because every entry here is a policy statement, not a constant.

_HYBRID_MATROSKA = "matroska,webm"
_MP4_COMPOUND = "mov,mp4,m4a,3gp,3g2,mj2"
_MP4_NAMES = ("mp4", _MP4_COMPOUND)

#: Codecs an MP4 must hold to play directly; AV1-in-MP4 is in, HEVC in a browser
#: <video> element is famously not.
_BROWSABLE_MP4_VIDEO = frozenset({"h264", "av1"})
_BROWSABLE_MP4_AUDIO = frozenset({"", "aac", "mp3", "opus"})

#: WebM's own codec set. A codec pair legal in WebM is *not* a reason to serve an MKV
#: directly; container identity is checked before these are consulted.
_BROWSABLE_WEBM_VIDEO = frozenset({"vp8", "vp9", "av1"})
_BROWSABLE_WEBM_AUDIO = frozenset({"", "opus", "vorbis"})

#: Audio that rides along with H.264 in a stream copy to MP4. Everything else means
#: the audio has to be re-encoded, which means the whole stream copy is off.
_REMUXABLE_AUDIO = frozenset({"", "aac", "mp3", "opus"})

#: ``r_frame_rate`` and ``avg_frame_rate`` differing by more than this is called
# variable frame rate. OBS writes 30000/1001 nominal against an average that moves by
# far more than this when frames were actually dropped, and 1% absorbs rounding in a
# nominal-rate container without hiding a real drop.
_VFR_DIVERGENCE = 0.01

#: Cache layout. Artifacts are ``<key>.mp4`` (both remux and proxy outputs are MP4),
#: sidecars ``<key>.meta.json``, in-progress builds ``.tmp`` files.
_ARTIFACT_SUFFIX = ".mp4"
_META_SUFFIX = ".meta.json"
_TEMP_SUFFIX = ".tmp"
_TEMP_PREFIX = "playback-"
_KEY_DOMAIN = "tvh-playback-cache-v1"
_KEY_LENGTH = 64  # sha256 hexdigest; keys are content, never caller text.
_HEX_DIGITS = "0123456789abcdef"

#: Names a publication in flight creates, and an interrupted or rolled-back
#: one can leave behind. Victim and replaced-artifact names (``evict``) and
#: reclaim probes (``probe``, a hardlink to a counted inode) are kept media
#: bytes, so they count against the budget until gone; staged and pending
#: metadata names (``meta``, ``meta-old``) carry sidecar bytes, which the
#: budget excludes by design. All end in ``.tmp`` so ``lookup`` can never
#: serve them, and all are swept before admission and by purge_incomplete.
_DEBRIS_PATTERN = re.compile(r"[0-9a-f]{64}\.(?:evict|probe)-\d+\.tmp\Z")
_TRANSIENT_PATTERN = re.compile(
    r"[0-9a-f]{64}\.(?:evict|probe|meta|meta-old)-\d+\.tmp\Z"
)

#: The remux keeps both streams bit-identical (``-c copy``) — all the plan's
#: "without changing source timing" can mean for a stream copy — and floors the
#: decode timeline at zero with an explicit ``-avoid_negative_ts make_zero``, so a
#: negative-origin capture cannot produce negative media time. That flag pins a
#: decoder input, not an output fact: where a built file's *presentation* starts is
#: decided by reordering and muxer internals, so the mapping measures the finished
#: artifact instead (see :class:`SourceTimeMapping`). ``-copyts`` stays absent on
#: purpose — it would push the input's DTS origin into the artifact and fight the
#: floor.
_REMUX_ARGUMENTS = (
    "-c", "copy",
    "-avoid_negative_ts", "make_zero",
    "-movflags", "+faststart",
    "-f", "mp4",
)
_PROXY_ARGUMENTS = (
    "-fps_mode", "cfr",
    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
    "-c:a", "aac", "-b:a", "192k",
    "-movflags", "+faststart", "-f", "mp4",
)

# ----------------------------------------------------------------------------- errors


class PlaybackError(Exception):
    """A playback preparation failure with an HTTP-shaped identity and no paths.

    ``code`` is the stable string, ``status`` the HTTP status a route answers with, and
    the message fixed sanitized text: FFmpeg command lines carry media paths, so
    nothing built from a child's argv ever travels into a ``PlaybackError``. Details go
    to the logger.
    """

    def __init__(
        self,
        code: str,
        status: int | None = None,
        message: str | None = None,
    ) -> None:
        default_status, default_message = _error_defaults(code)
        self.code = code
        self.status = default_status if status is None else int(status)
        text = default_message if message is None else str(message)
        super().__init__(text)
        self.message = text


def _error_defaults(code: str) -> tuple[int, str]:
    for known_code, status, message in _ERROR_DEFAULTS:
        if known_code == code:
            return status, message
    return 500, "Playback preparation failed."


# ------------------------------------------------------------------------ probe value


@dataclass(frozen=True)
class MediaProbe:
    """What ffprobe said about a source, reduced to what playback policy reads.

    ``container`` keeps ffprobe's (lowercased) ``format_name`` verbatim — including the
    hybrid spellings like ``"matroska,webm"`` — because those names are exactly what
    needs disambiguating by file extension. ``audio_codec`` is ``""`` for a silent
    source; ``duration``/``start_time`` are seconds, with ``start_time`` carrying the
    timestamp origin a VOD recording actually starts at.
    """

    container: str
    video_codec: str
    audio_codec: str
    duration: float
    start_time: float = 0.0
    is_vfr: bool = False
    width: int = 0
    height: int = 0


# --------------------------------------------------------------------------- strategy


@dataclass(frozen=True)
class PlaybackDecision:
    """The chosen strategy and the non-empty human-readable why. The editor screen
    (packet 13) shows the reason verbatim, as the plan's "visible explanation"."""

    strategy: PlaybackStrategy
    reason: str


def _normalize_extension(extension: str) -> str:
    text = str(extension or "").strip().lower()
    return text[1:] if text.startswith(".") else text


def _container_shape(container: str, extension: str) -> str:
    """One of ``mp4``/``webm``/``matroska``/``mov``/anything-else, container + ext.

    ffprobe reports ``"matroska,webm"`` for both Matroska and WebM and the MP4 family
    name for both MP4 and MOV. A ``.webm`` extension promotes the hybrid name to WebM;
    ``.mkv`` or no extension at all keeps it Matroska, and Matroska is never
    container-shape enough for direct playback. ``.mov`` demotes the MP4 family name to
    MOV, which the plan remuxes rather than serves directly.
    """
    if container == "webm":
        return "webm"
    if container == _HYBRID_MATROSKA:
        return "webm" if extension == "webm" else "matroska"
    if container == "matroska":
        return "matroska"
    if container in _MP4_NAMES:
        return "mov" if extension == "mov" else "mp4"
    if container == "mov" or (not container and extension == "mov"):
        return "mov"
    return container or "unknown"


def _container_label(shape: str) -> str:
    return {
        "mp4": "MP4",
        "webm": "WebM",
        "matroska": "Matroska (MKV)",
        "mov": "QuickTime (MOV)",
    }.get(shape, shape.upper() or "This container")


def _codec_text(codec: str) -> str:
    return f"{codec} video" if codec else "no video"


def _audio_text(codec: str) -> str:
    return f"{codec} audio" if codec else "no audio"


def choose_playback_strategy(
    probe: MediaProbe, *, extension: str = ""
) -> PlaybackDecision:
    """Decide how this source reaches a browser, with the reason a UI can show.

    ``extension`` (``".mkv"``, ``"mkv"`` or ``""``) exists because ffprobe cannot tell
    MKV from WebM, or MP4 from MOV, from the container name alone; without it a hybrid
    container is treated as the never-direct Matroska and the compound MP4 name as MP4.
    A variable frame-rate source is always proxied: a preview with a constant frame
    rate is the point of the preview, and exact timing lives on the original source.
    """
    ext = _normalize_extension(extension)
    container = str(probe.container or "").strip().lower()
    video = str(probe.video_codec or "").strip().lower()
    audio = str(probe.audio_codec or "").strip().lower()
    shape = _container_shape(container, ext)

    if probe.is_vfr:
        return PlaybackDecision(
            "proxy",
            "The source reports a variable frame rate, so a constant-frame-rate "
            "H.264/AAC preview proxy is prepared; exact timing stays on the "
            "original source.",
        )
    if (
        shape == "mp4"
        and video in _BROWSABLE_MP4_VIDEO
        and audio in _BROWSABLE_MP4_AUDIO
    ):
        return PlaybackDecision(
            "direct",
            "MP4 with %s and %s plays directly in a standard browser; nothing is "
            "copied." % (_codec_text(video), _audio_text(audio)),
        )
    if (
        shape == "webm"
        and video in _BROWSABLE_WEBM_VIDEO
        and audio in _BROWSABLE_WEBM_AUDIO
    ):
        return PlaybackDecision(
            "direct",
            "WebM with %s and %s plays directly in a standard browser; nothing is "
            "copied." % (_codec_text(video), _audio_text(audio)),
        )
    if video == "h264" and audio in _REMUXABLE_AUDIO:
        return PlaybackDecision(
            "remux",
            "%s carries %s and %s, so the compatible streams are copied into a "
            "cached MP4 without re-encoding."
            % (_container_label(shape), _codec_text(video), _audio_text(audio)),
        )
    return PlaybackDecision(
        "proxy",
        "%s with %s and %s is not something a standard browser can play from the "
        "original, so an H.264/AAC preview proxy is prepared."
        % (_container_label(shape), _codec_text(video), _audio_text(audio)),
    )


# ------------------------------------------------------------------- source timing


@dataclass(frozen=True)
class SourceTimeMapping:
    """How preview seconds turn back into source seconds, and the original file.

    ``source_start_time`` is ffprobe's timestamp origin of the *original* recording;
    ``preview_start_time`` is the origin of the playable file *as measured from that
    file*: the source's own for direct playback (whose artifact is the source), and
    the built artifact's probed ``start_time`` for a remux or proxy - measured
    before publication, persisted in the sidecar, and re-measured on a hit whose
    sidecar cannot be read. The round trip is exact away from the clamp: values
    below a timeline's origin clamp to it, because a negative media time has no
    source frame to name.
    """

    source_start_time: float
    preview_start_time: float = 0.0
    is_vfr: bool = False
    original_source_path: Path = Path()

    def preview_to_source(self, preview_seconds: float) -> float:
        mapped = (
            float(preview_seconds) - self.preview_start_time + self.source_start_time
        )
        if mapped < self.source_start_time:
            return float(self.source_start_time)
        return mapped

    def source_to_preview(self, source_seconds: float) -> float:
        mapped = (
            float(source_seconds) - self.source_start_time + self.preview_start_time
        )
        return max(0.0, mapped)


# ------------------------------------------------------------------ source identity


@dataclass(frozen=True)
class SourceIdentity:
    """The file a cached artifact was built from, as far as the cache cares.

    Size or modification time moving produces a different key, so a re-recorded source
    invalidates its cached artifact without any explicit purge. The strategy is part of
    the identity because the artifact *is* strategy-dependent: remuxing and proxying
    the same file are two different files in the cache.
    """

    resolved_path: Path
    size: int
    mtime_ns: int
    strategy: PlaybackStrategy

    @classmethod
    def for_source(cls, path: Path, strategy: PlaybackStrategy) -> "SourceIdentity":
        """Stat ``path`` and take its identity, resolved the way ``FileGrants`` resolves."""
        resolved = Path(path)
        if not resolved.is_absolute():
            resolved = resolved.resolve()
        info = resolved.stat()
        return cls(
            resolved_path=resolved,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            strategy=strategy,
        )

    def cache_key(self) -> str:
        """A deterministic SHA-256 hex key over the identity. Versioned: the domain
        string is what lets a future layout change retire every old key at once."""
        parts = (
            _KEY_DOMAIN,
            str(self.resolved_path),
            str(int(self.size)),
            str(int(self.mtime_ns)),
            str(self.strategy),
        )
        digest = hashlib.sha256("\0".join(parts).encode("utf-8"))
        return digest.hexdigest()


# ------------------------------------------------------------------------- the cache


def _valid_key(key: str) -> bool:
    return (
        isinstance(key, str)
        and len(key) == _KEY_LENGTH
        and all(character in _HEX_DIGITS for character in key)
    )


def _filesystem_error(exc: OSError) -> PlaybackError:
    """Translate one of the cache's own filesystem failures into a sanitized error.

    mkdir, mkstemp, stat, directory enumeration and rename all carry absolute
    paths inside their ``OSError``; ENOSPC is exactly the contract's ``disk_full``
    condition and every other I/O failure is a preparation failure. The fixed
    ``PlaybackError`` text is what leaves this module — the ``OSError`` travels as
    the chained cause, for the log, never for a response.
    """
    if getattr(exc, "errno", None) == errno.ENOSPC:
        return PlaybackError("disk_full")
    return PlaybackError("preparation_failed")


class PlaybackCache:
    """Budgeted, hold-protected storage for prepared playback artifacts.

    Every number here is a byte this cache keeps: finalized ``<key>.mp4`` artifacts
    (sidecars excluded) plus the transient ``<key>.evict-<n>.tmp`` names - and
    their ``<key>.probe-<n>.tmp`` release proofs - whose unlink has not happened
    yet; space is freed by an unlink, never by a rename. The
    budget bounds what this cache adds to the disk, not what the disk has. A build
    is a unique ``.tmp`` file that :meth:`publish` moves in with ``os.replace``, so
    a lookup can never observe a partial file. Holds are per-instance reference
    counts: an entry somebody :meth:`acquire`d is never an eviction candidate,
    which is what lets a route stream a cached preview while new preparations keep
    the budget.

    Not thread-safe by design: one cache instance belongs to one application, and the
    later server packet hands single callables per request. Keys are sha256 hex and
    every path derived from one is validated, so a caller cannot walk out of the
    cache directory with a crafted key.
    """

    def __init__(self, cache_dir: Path, *, max_bytes: int) -> None:
        budget = int(max_bytes)
        if budget < 0:
            raise ValueError("The playback cache budget cannot be negative.")
        self._cache_dir = Path(cache_dir)
        self._max_bytes = budget
        self._holds: dict[str, int] = {}
        self._access: dict[str, int] = {}
        self._clock = itertools.count()

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    # ------------------------------------------------------------------- inspection

    def artifact_path(self, key: str) -> Path:
        """Where an artifact for ``key`` lives once published (it may not exist)."""
        if not _valid_key(key):
            raise ValueError("A playback cache key is a sha256 hex digest.")
        return self._cache_dir / (key + _ARTIFACT_SUFFIX)

    def _meta_path(self, key: str) -> Path:
        return self._cache_dir / (key + _META_SUFFIX)

    def active_count(self, key: str) -> int:
        if not _valid_key(key):
            raise ValueError("A playback cache key is a sha256 hex digest.")
        return self._holds.get(key, 0)

    def total_bytes(self) -> int:
        """Bytes this cache holds: finalized artifacts plus eviction debris not
        yet reclaimed. In-progress builds belong to their builders and sidecars
        are bookkeeping; neither is counted."""
        return sum(size for _, size in self._entries()) + self._debris_bytes()

    def _entries(self) -> list[tuple[str, int]]:
        """Finalized artifacts on disk as ``(key, bytes)``, sizes read honestly:
        a file that vanished between listing and stat is gone, and a file that
        refuses to be read fails the operation - treating an unreadable artifact
        as zero bytes is how a budget quietly lies."""
        if not self._cache_dir.is_dir():
            return []
        entries = []
        for path in self._cache_dir.glob("*" + _ARTIFACT_SUFFIX):
            if not _valid_key(path.stem):
                continue
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise _filesystem_error(exc) from exc
            if stat.S_ISREG(info.st_mode):
                entries.append((path.stem, info.st_size))
        return entries

    def _touch(self, key: str) -> None:
        self._access[key] = next(self._clock)

    # --------------------------------------------------------------------- holding

    def acquire(self, key: str) -> int:
        """Mark ``key`` as actively played; returns the new hold count."""
        if not _valid_key(key):
            raise ValueError("A playback cache key is a sha256 hex digest.")
        count = self._holds.get(key, 0) + 1
        self._holds[key] = count
        return count

    def release(self, key: str) -> int:
        """Drop one hold; returns the remaining count. Releasing what is not held
        stays at zero rather than raising: a dropped connection can double-release and
        that is not the caller's error to crash on."""
        if not _valid_key(key):
            raise ValueError("A playback cache key is a sha256 hex digest.")
        count = self._holds.get(key, 0)
        if count <= 1:
            self._holds.pop(key, None)
            return 0
        self._holds[key] = count - 1
        return count - 1

    @contextlib.contextmanager
    def hold(self, key: str) -> Iterator[str]:
        """``with cache.hold(key):`` — acquired for the block, released after it."""
        self.acquire(key)
        try:
            yield key
        finally:
            self.release(key)

    # ------------------------------------------------------------------ build space

    def new_temp_file(self) -> Path:
        """A unique ``.tmp`` path inside the cache dir, for the build to write to.

        The file is created empty and the descriptor closed here: FFmpeg wants a
        path it opens itself, and creation proves the directory is usable before an
        encoder has been paid for an attempt. Directory or creation failures are
        translated (ENOSPC -> disk_full, other I/O -> preparation_failed), so no
        raw OSError quoting the cache path escapes this module from build setup.
        """
        self._ensure_dir()
        try:
            handle, name = tempfile.mkstemp(
                dir=str(self._cache_dir), prefix=_TEMP_PREFIX, suffix=_TEMP_SUFFIX
            )
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        with contextlib.suppress(OSError):
            os.close(handle)
        return Path(name)

    def lookup(self, identity: SourceIdentity) -> Path | None:
        """The finalized artifact for ``identity``, or None. In-progress ``.tmp``
        builds are a different suffix and unreachable from here by construction;
        finding nothing is the normal miss, not an error."""
        artifact = self.artifact_path(identity.cache_key())
        if artifact.is_file():
            self._touch(artifact.stem)
            return artifact
        return None

    def load_preview_origin(self, identity: SourceIdentity) -> float | None:
        """The preview origin recorded when ``identity``'s artifact was published,
        or None when the sidecar is missing or unreadable. The sidecar is
        bookkeeping: its absence is a reason to measure the artifact, not an
        error."""
        try:
            payload = json.loads(
                self._meta_path(identity.cache_key()).read_text(encoding="utf-8")
            )
            return float(payload["mapping"]["preview_start_time"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def purge_incomplete(self) -> int:
        """Remove leftover ``.tmp`` builds and the ``<key>.evict-<n>.tmp`` debris
        of an interrupted or refused publication; returns how many. Debris also
        counts against the budget between purges, and :meth:`publish` sweeps it
        before planning. Finalized artifacts and holds are untouched."""
        if not self._cache_dir.is_dir():
            return 0
        removed = 0
        for path in self._cache_dir.glob("*" + _TEMP_SUFFIX):
            if path.is_file():
                with contextlib.suppress(OSError):
                    path.unlink()
                    removed += 1
        return removed

    # ---------------------------------------------------------------------- publish

    def publish(
        self,
        identity: SourceIdentity,
        temp_file: Path,
        *,
        mapping: SourceTimeMapping,
    ) -> Path:
        """Move ``temp_file`` in as ``identity``'s artifact under the budget.

        The whole lifecycle - directory, enumeration, sizing, staging,
        metadata, commit, proven reclaim - runs under one failure contract:
        any ``OSError`` is translated to a sanitized ``PlaybackError``
        (ENOSPC to ``disk_full``, other I/O to ``preparation_failed``), every
        name the transaction moved is put back byte-identically, and the
        incoming build is removed. A refused publication leaves the cache as
        it found it - victims, and a replaced same-key artifact and its
        sidecar, included.

        The phases, in order:

        1. *Admission.* Bytes held - artifacts (less the same key, whose old
           copy is staged in phase 2 and never silently overwritten) plus
           un-reclaimed transient debris - must make room after a minimum
           LRU-ordered set of inactive victims is planned up front. An
           impossible budget raises ``disk_full`` with nothing moved,
           including an artifact larger than the whole budget.
        2. *Stage (reversible).* Victims are renamed to
           ``<key>.evict-<n>.tmp``; so are an existing same-key artifact and
           its sidecar, so a replacement has a name rollback can hand back
           and reclaim can later release.
        3. *Metadata (reversible).* The new sidecar is written to a staged
           ``<key>.meta-<n>.tmp`` name and renamed into place before the
           artifact commits: metadata failure is discovered while everything
           can still be restored, and its ENOSPC is the contract's
           ``disk_full`` - never a silently swallowed warning.
        4. *Commit (reversible by rename).* The build moves into the artifact
           slot; a refusal rolls every staged name back.
        5. *Reclaim (irreversible, proven first).* Only now is any unlink
           attempted, and every staged name is first proven by
           :meth:`_probe_reclaimable` - a hardlink to the same inode,
           unlinked - so a filesystem that will not release a name is
           discovered before any cache byte is destroyed. Victims release
           newest-first and replaced metadata last. The one loss this
           contract cannot undo is an unlink that fails after its own probe
           already passed - a race, not a refused path - and its residue
           stays counted against the budget until it is swept.

        Debris that outlives a crash keeps counting against the budget: a
        ``.tmp`` name cannot exempt kept media from a disk limit.
        """
        temp = Path(temp_file)
        try:
            return self._publish_once(identity, temp, mapping=mapping)
        except PlaybackError:
            self._remove_quietly(temp)
            raise
        except OSError as exc:
            self._remove_quietly(temp)
            raise _filesystem_error(exc) from exc

    def _publish_once(
        self,
        identity: SourceIdentity,
        temp: Path,
        *,
        mapping: SourceTimeMapping,
    ) -> Path:
        key = identity.cache_key()
        artifact = self.artifact_path(key)
        sidecar = self._meta_path(key)
        self._ensure_dir()
        self._sweep_debris()

        # (staged name, original name, victim key or None), in staging order.
        pending: list[tuple[Path, Path, str | None]] = []
        released: set[str] = set()
        sidecar_written: Path | None = None
        sidecar_placed = False
        committed = False
        try:
            needed = temp.stat().st_size
            entries = []
            for entry_key, size in self._entries():
                if entry_key == key:
                    continue  # its own copy is staged below, never overwritten
                entries.append((entry_key, size))
            total = sum(size for _, size in entries) + self._debris_bytes()

            if total + needed > self._max_bytes:
                victims = sorted(
                    (entry for entry in entries if not self._holds.get(entry[0])),
                    key=lambda entry: (self._access.get(entry[0], -1), entry[0]),
                )
                plan: list[tuple[str, int]] = []
                planned = 0
                for entry_key, size in victims:
                    plan.append((entry_key, size))
                    planned += size
                    if total - planned + needed <= self._max_bytes:
                        break
                if total - planned + needed > self._max_bytes:
                    # Not enough reclaimable bytes exist; nothing has moved yet.
                    logger.warning(
                        "playback cache: %d held byte(s) plus %d needed exceed "
                        "the %d budget while %d is held active",
                        total, needed, self._max_bytes,
                        sum(1 for held in self._holds.values() if held),
                    )
                    raise PlaybackError("disk_full")
                for entry_key, size in plan:
                    staged_path = self._cache_dir / (
                        "%s.evict-%d%s" % (entry_key, next(self._clock), _TEMP_SUFFIX)
                    )
                    os.replace(self.artifact_path(entry_key), staged_path)
                    pending.append((staged_path, self.artifact_path(entry_key),
                                    entry_key))

            if artifact.is_file():
                staged_old = self._cache_dir / (
                    "%s.evict-%d%s" % (key, next(self._clock), _TEMP_SUFFIX)
                )
                os.replace(artifact, staged_old)
                pending.append((staged_old, artifact, None))
            if sidecar.is_file():
                staged_sidecar = self._cache_dir / (
                    "%s.meta-old-%d%s" % (key, next(self._clock), _TEMP_SUFFIX)
                )
                os.replace(sidecar, staged_sidecar)
                pending.append((staged_sidecar, sidecar, None))

            # Metadata joins the transaction before anything is destroyed:
            # its write can fail, and that answer must arrive while every
            # name can still be put back.
            sidecar_written = self._cache_dir / (
                "%s.meta-%d%s" % (key, next(self._clock), _TEMP_SUFFIX)
            )
            self._write_sidecar(sidecar_written, key, identity, needed, mapping)
            os.replace(sidecar_written, sidecar)
            sidecar_written = None
            sidecar_placed = True

            os.replace(temp, artifact)
            committed = True

            victim_releases = list(reversed(
                [move for move in pending if move[2] is not None]
            ))
            replacement_releases = [
                move for move in pending if move[2] is None
            ]
            reclaim = victim_releases + replacement_releases
            for staged_path, _original, _entry_key in reclaim:
                self._probe_reclaimable(staged_path)
            for staged_path, _original, entry_key in reclaim:
                staged_path.unlink()
                released.add(staged_path.name)
                if entry_key is not None:
                    self._remove_quietly(self._meta_path(entry_key))
                    self._access.pop(entry_key, None)
            self._touch(key)
            return artifact
        except (PlaybackError, OSError):
            self._rollback_publish(
                temp, artifact, sidecar, pending, released,
                sidecar_written, sidecar_placed, committed,
            )
            raise

    def _ensure_dir(self) -> None:
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _filesystem_error(exc) from exc

    def _probe_reclaimable(self, staged_path: Path) -> None:
        """Prove a staged name's unlink will work before any reclaim destroys
        anything.

        The probe is a hardlink to the same inode under a ``<key>.probe-<n>.tmp``
        name, and unlinking it is the very operation the reclaim is about to
        repeat: a filesystem (or an injected fault) that will not release one
        will not release the other, and the refusal now arrives while every
        real name is still intact and rollback is pure rename. The probe name
        carries the same key so a fault targeting the victim's staged names is
        caught at the probe too, and it stays a transient swept name either way.
        """
        probe = self._cache_dir / (
            "%s.probe-%d%s"
            % (staged_path.name.partition(".")[0], next(self._clock), _TEMP_SUFFIX)
        )
        try:
            os.link(staged_path, probe)
            probe.unlink()
        except OSError:
            self._remove_quietly(probe)
            raise

    def _rollback_publish(
        self,
        temp: Path,
        artifact: Path,
        sidecar: Path,
        pending: list[tuple[Path, Path, str | None]],
        released: set[str],
        sidecar_written: Path | None,
        sidecar_placed: bool,
        committed: bool,
    ) -> None:
        """Undo the reversible half of a refused publication, newest name first.

        The committed artifact moves back to its build file (a rename, so this
        rescue cannot fail the way an unlink does), the placed or pending
        metadata gives the slot back to the staged old sidecar, and every
        staged name not yet released - victims newest-first, then a replaced
        artifact and its sidecar - is renamed back. A name already released
        cannot be brought back; reclaim reaches that only after each one was
        proven by :meth:`_probe_reclaimable`, so anything lost here is a race,
        never a refused path.
        """
        if committed:
            try:
                os.replace(artifact, temp)
            except OSError:  # pragma: no cover - the rollback itself cannot move
                logger.error(
                    "playback cache: a refused publication could not move its "
                    "new artifact back to the build file; the bytes stay published"
                )
        if sidecar_placed:
            self._remove_quietly(sidecar)
        if sidecar_written is not None:
            self._remove_quietly(sidecar_written)
        for staged_path, original, _entry_key in reversed(pending):
            if staged_path.name in released:
                continue
            try:
                os.replace(staged_path, original)
            except OSError:  # pragma: no cover - second failure on the rescue path
                logger.error(
                    "playback cache: a staged publication name could not be "
                    "restored; the bytes survive only under %s", staged_path.name
                )

    @staticmethod
    def _remove_quietly(path: Path) -> bool:
        """Unlink, treating an absent file as success; True once the path is gone."""
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def _transient_paths(self) -> list[Path]:
        """Every staged, pending or probe name the publication machinery uses.

        ``lookup`` can never serve any of them; the media among them (staged
        victims, staged replacements, and the probes hardlinked to them) count
        against the budget until they are gone, and all of them are swept
        before admission and by :meth:`purge_incomplete`.
        """
        if not self._cache_dir.is_dir():
            return []
        return [
            path
            for path in self._cache_dir.glob("*" + _TEMP_SUFFIX)
            if _TRANSIENT_PATTERN.match(path.name)
        ]

    def _debris_paths(self) -> list[Path]:
        return [
            path
            for path in self._transient_paths()
            if _DEBRIS_PATTERN.match(path.name)
        ]

    def _debris_bytes(self) -> int:
        """Bytes the staged evictions of an interrupted or refused publication
        still hold. They are kept media, so the budget counts them until they are
        swept - and a size that cannot be read fails the operation rather than
        being counted as zero."""
        held = 0
        for path in self._debris_paths():
            try:
                held += path.stat().st_size
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise _filesystem_error(exc) from exc
        return held

    def _sweep_debris(self) -> int:
        """Best-effort reclaim of transient names before admission; a name that
        cannot die yet keeps its bytes counted, so a stuck sweep throttles
        publication instead of being routed around."""
        swept = 0
        for path in self._transient_paths():
            try:
                path.unlink()
                swept += 1
            except FileNotFoundError:
                continue
            except OSError:
                logger.warning(
                    "playback cache: a transient name could not be reclaimed; "
                    "if it holds media its bytes stay counted against the "
                    "budget (%s)", path.name
                )
        return swept

    def _write_sidecar(
        self,
        path: Path,
        key: str,
        identity: SourceIdentity,
        artifact_bytes: int,
        mapping: SourceTimeMapping,
    ) -> None:
        """Write the sidecar JSON to its staged name.

        Metadata is part of the publication, not a courtesy after it: a failed
        write - ENOSPC included - aborts the publication through the same
        translated, rolled-back failure contract, and no partial file survives
        the attempt to write one.
        """
        payload = {
            "cache_key": key,
            "strategy": identity.strategy,
            "artifact_bytes": int(artifact_bytes),
            "source": {
                "resolved_path": str(identity.resolved_path),
                "size": int(identity.size),
                "mtime_ns": int(identity.mtime_ns),
            },
            "mapping": {
                "source_start_time": float(mapping.source_start_time),
                "preview_start_time": float(mapping.preview_start_time),
                "is_vfr": bool(mapping.is_vfr),
                "original_source_path": str(mapping.original_source_path),
            },
        }
        try:
            path.write_text(
                json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
            )
        except OSError:
            self._remove_quietly(path)
            raise


# --------------------------------------------------------------------- ffprobe glue


def _parse_rate(value: object) -> float | None:
    """``"30000/1001"`` or ``"29.970029970029970"`` as a float; None when unusable."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if "/" in text:
            numerator, _, denominator = text.partition("/")
            bottom = float(denominator)
            if bottom == 0.0:
                return None
            return float(numerator) / bottom
        return float(text)
    except ValueError:
        return None


def _float_field(stream: dict, name: str) -> float:
    """A required-numeric stream field; a missing/``N/A`` value is 0.0 and a value
    that is present but nonsense means the probe output is not trustworthy."""
    value = stream.get(name)
    if value is None or (isinstance(value, str) and value.strip() in ("", "N/A")):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise PlaybackError("probe_failed") from exc


def _int_field(stream: dict, name: str) -> int:
    value = stream.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _detect_vfr(video: dict | None) -> bool:
    if not video:
        return False
    nominal = _parse_rate(video.get("r_frame_rate"))
    average = _parse_rate(video.get("avg_frame_rate"))
    if nominal is None or average is None:
        return False
    tallest = max(nominal, average)
    if tallest <= 0.0:
        return False
    return abs(nominal - average) / tallest > _VFR_DIVERGENCE


def probe_media_with_runner(
    path: Path, *, runner: ProcessRunner, ffprobe_path: str = "ffprobe"
) -> MediaProbe:
    """Run ffprobe over ``path`` through ``runner`` and read the playback facts.

    One call, fixed arguments (``-v error -print_format json -show_format
    -show_streams``); the JSON is then interpreted, never the text. Anything that stops
    us knowing the answer — a missing ffprobe, a non-zero exit, output that is not the
    JSON we asked for — is ``probe_failed``, because a strategy chosen on a broken
    probe is a wrong strategy presented as a considered one.
    """
    argv = [
        str(ffprobe_path),
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        result = runner.run(argv)
    except (ProcessError, OSError) as exc:
        logger.warning("ffprobe could not be run for this source: %s", exc)
        raise PlaybackError("probe_failed") from exc
    if result.returncode != 0:
        logger.warning(
            "ffprobe exited with status %d for this source", result.returncode
        )
        raise PlaybackError("probe_failed")
    return _parse_probe(result.stdout)


def _parse_probe(stdout: str) -> MediaProbe:
    try:
        payload = json.loads(stdout or "")
    except ValueError as exc:
        raise PlaybackError("probe_failed") from exc
    if not isinstance(payload, dict):
        raise PlaybackError("probe_failed")
    raw_streams = payload.get("streams")
    if raw_streams is None:
        raw_streams = []
    if not isinstance(payload.get("format"), (dict, type(None))) or not isinstance(
        raw_streams, list
    ):
        raise PlaybackError("probe_failed")
    streams = [stream for stream in raw_streams if isinstance(stream, dict)]
    fmt = payload.get("format")
    if not isinstance(fmt, dict):
        fmt = {}
    if not fmt and not streams:
        raise PlaybackError("probe_failed")

    container = str(fmt.get("format_name") or "").strip().lower()
    if not container:
        raise PlaybackError("probe_failed")

    video = next(
        (s for s in streams if str(s.get("codec_type")) == "video"), None
    )
    audio = next(
        (s for s in streams if str(s.get("codec_type")) == "audio"), None
    )
    video_codec = (
        str(video.get("codec_name") or "").strip().lower() if video else ""
    )
    audio_codec = (
        str(audio.get("codec_name") or "").strip().lower() if audio else ""
    )

    duration = _float_field(fmt, "duration")
    if duration == 0.0 and video is not None:
        duration = _float_field(video, "duration")
    start_time = _float_field(fmt, "start_time")
    if start_time == 0.0 and video is not None:
        start_time = _float_field(video, "start_time")

    return MediaProbe(
        container=container,
        video_codec=video_codec,
        audio_codec=audio_codec,
        duration=duration,
        start_time=start_time,
        is_vfr=_detect_vfr(video),
        width=_int_field(video or {}, "width") or _int_field(video or {}, "coded_width"),
        height=_int_field(video or {}, "height") or _int_field(video or {}, "coded_height"),
    )


# -------------------------------------------------------------------------- service


@dataclass(frozen=True)
class PreparedPlayback:
    """What ``prepare`` decided and built. Exports read ``original_source_path``; the
    player reads ``playback_path``; the two differ only when a cached artifact was
    needed, and the mapping says how preview time relates to source time."""

    grant_id: str
    strategy: PlaybackStrategy
    reason: str
    playback_path: Path
    original_source_path: Path
    cache_key: str | None
    cached: bool
    probe: MediaProbe
    time_mapping: SourceTimeMapping


def _emit(callback: Callable[[str], None] | None, stage: str) -> None:
    if callback is None:
        return
    try:
        callback(stage)
    except Exception:  # noqa: BLE001 - progress reporting may not break preparation
        logger.exception("the playback progress callback raised")


def _run_accepts_keyword(runner: object, name: str) -> bool:
    try:
        signature = inspect.signature(runner.run)  # type: ignore[attr-defined]
    except (TypeError, ValueError, AttributeError):
        return False
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if parameter.name == name and parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


class PlaybackService:
    """The policy in one object: grant in, playable file out, cache in between.

    ``grants`` is the packet 03 registry (only its ``resolve`` is used, so the service
    cannot be pointed at an unapproved path), ``cache`` the budgeted artifact store,
    ``runner`` the owned-process executor for both ffprobe and ffmpeg (one built
    lazily when not injected), and ``prober`` an override that lets tests and a
    future cache of probes answer the probe without a child process.
    """

    def __init__(
        self,
        grants: FileGrants,
        cache: PlaybackCache,
        *,
        runner: ProcessRunner | None = None,
        prober: Callable[[Path], MediaProbe] | None = None,
        ffmpeg_path: str = "ffmpeg",
        ffprobe_path: str = "ffprobe",
    ) -> None:
        self._grants = grants
        self._cache = cache
        self._runner = runner
        self._prober = prober
        self._ffmpeg_path = str(ffmpeg_path)
        self._ffprobe_path = str(ffprobe_path)

    @property
    def cache(self) -> PlaybackCache:
        return self._cache

    def prepare(
        self,
        grant_id: str,
        *,
        cancel_check: Callable[[], bool] | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> PreparedPlayback:
        """Resolve, probe, decide, and (only when needed) build or reuse an artifact.

        Direct playback returns the granted file untouched; a cached remux or proxy
        is returned from the cache with its recorded preview origin; a miss builds
        one into a temp file, checks ``cancel_check`` first, probes the finished
        build to fix the mapping's preview origin, and publishes atomically. The
        returned value always carries ``original_source_path`` next to the playable
        path, because an export that read the preview proxy would be silently wrong.
        """
        path = self._grants.resolve(grant_id)  # FileGrantError propagates unchanged
        try:
            info = path.stat()
        except OSError as exc:
            raise PlaybackError("media_not_found") from exc
        if not path.is_file():
            raise PlaybackError("media_not_found")

        _emit(on_progress, STAGE_PROBING)
        probe = self._probe_source(path)
        decision = choose_playback_strategy(probe, extension=path.suffix)

        if decision.strategy == "direct":
            _emit(on_progress, STAGE_READY)
            return PreparedPlayback(
                grant_id=grant_id,
                strategy="direct",
                reason=decision.reason,
                playback_path=path,
                original_source_path=path,
                cache_key=None,
                cached=False,
                probe=probe,
                time_mapping=SourceTimeMapping(
                    source_start_time=probe.start_time,
                    preview_start_time=probe.start_time,
                    is_vfr=probe.is_vfr,
                    original_source_path=path,
                ),
            )

        identity = SourceIdentity(
            resolved_path=path,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            strategy=decision.strategy,
        )
        key = identity.cache_key()
        artifact = self._cache.lookup(identity)
        if artifact is not None:
            # A hit's preview origin is the artifact's own: the one recorded at
            # publication, measured afresh from the file if its sidecar is gone.
            mapping = SourceTimeMapping(
                source_start_time=probe.start_time,
                preview_start_time=self._artifact_origin(identity, artifact),
                is_vfr=probe.is_vfr,
                original_source_path=path,
            )
            _emit(on_progress, STAGE_CACHE_HIT)
            return PreparedPlayback(
                grant_id=grant_id,
                strategy=decision.strategy,
                reason=decision.reason,
                playback_path=artifact,
                original_source_path=path,
                cache_key=key,
                cached=True,
                probe=probe,
                time_mapping=mapping,
            )

        if cancel_check is not None and cancel_check():
            raise PlaybackError("preparation_cancelled")

        temp = self._cache.new_temp_file()
        _emit(on_progress, STAGE_PREPARING)
        argv = self._build_command(decision.strategy, path, temp)
        try:
            result = self._run_build(argv, cancel_check)
        except ProcessCancelled as exc:
            self._discard(temp)
            raise PlaybackError("preparation_cancelled") from exc
        except ProcessError as exc:
            self._discard(temp)
            logger.warning("the media tool failed during playback preparation: %s", exc)
            raise PlaybackError("preparation_failed") from exc
        except OSError as exc:
            self._discard(temp)
            if getattr(exc, "errno", None) == errno.ENOSPC:
                raise PlaybackError("disk_full") from exc
            logger.warning("the media tool could not run during playback preparation")
            raise PlaybackError("preparation_failed") from exc
        if result.returncode != 0:
            self._discard(temp)
            logger.warning(
                "the media tool exited with status %d during playback preparation",
                result.returncode,
            )
            raise PlaybackError("preparation_failed")
        if cancel_check is not None and cancel_check():
            self._discard(temp)
            raise PlaybackError("preparation_cancelled")

        # Measure the finished build before publishing it: the command says
        # what went into the muxer, the file says where its presentation
        # starts, and reordered streams prove the two can differ.
        _emit(on_progress, STAGE_PROBING)
        try:
            built_probe = self._probe_source(temp)
        except Exception:  # noqa: BLE001 - no build may survive a failed preparation
            self._discard(temp)
            raise
        mapping = SourceTimeMapping(
            source_start_time=probe.start_time,
            preview_start_time=built_probe.start_time,
            is_vfr=probe.is_vfr,
            original_source_path=path,
        )

        _emit(on_progress, STAGE_PUBLISHING)
        artifact = self._cache.publish(identity, temp, mapping=mapping)
        _emit(on_progress, STAGE_READY)
        return PreparedPlayback(
            grant_id=grant_id,
            strategy=decision.strategy,
            reason=decision.reason,
            playback_path=artifact,
            original_source_path=path,
            cache_key=key,
            cached=False,
            probe=probe,
            time_mapping=mapping,
        )

    # -------------------------------------------------------------------- internals

    def _probe_source(self, path: Path) -> MediaProbe:
        if self._prober is not None:
            return self._prober(path)
        runner = self._runner if self._runner is not None else ProcessRunner()
        return probe_media_with_runner(
            path, runner=runner, ffprobe_path=self._ffprobe_path
        )

    def _artifact_origin(self, identity: SourceIdentity, artifact: Path) -> float:
        """Where a cached artifact's presentation starts: the origin recorded at
        publication if the sidecar still says it, otherwise a fresh measurement of
        the artifact through the same probe the build path uses. Zero is never the
        fallback - it is a claim about the file, and the file is right there.
        """
        persisted = self._cache.load_preview_origin(identity)
        if persisted is not None:
            return persisted
        return self._probe_source(artifact).start_time

    def _build_command(
        self, strategy: PlaybackStrategy, source: Path, temp: Path
    ) -> list[str]:
        command = [self._ffmpeg_path, "-hide_banner", "-y", "-i", str(source)]
        if strategy == "remux":
            command.extend(_REMUX_ARGUMENTS)
        else:
            command.extend(_PROXY_ARGUMENTS)
        command.append(str(temp))
        return command

    def _run_build(
        self, argv: list[str], cancel_check: Callable[[], bool] | None
    ) -> object:
        runner = self._runner
        if runner is None:
            runner = ProcessRunner(cancel_requested=cancel_check)
            return runner.run(argv)
        if cancel_check is None:
            return runner.run(argv)
        if _run_accepts_keyword(runner, "cancel_check"):
            return runner.run(argv, cancel_check=cancel_check)  # type: ignore[attr-defined]
        if hasattr(runner, "cancel_requested"):
            previous = runner.cancel_requested  # type: ignore[attr-defined]
            runner.cancel_requested = _combine_cancel(previous, cancel_check)
            try:
                return runner.run(argv)
            finally:
                runner.cancel_requested = previous  # type: ignore[attr-defined]
        return runner.run(argv)

    @staticmethod
    def _discard(temp: Path) -> None:
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)


def _combine_cancel(
    previous: Callable[[], bool] | None, cancel_check: Callable[[], bool]
) -> Callable[[], bool]:
    if previous is None:
        return lambda: bool(cancel_check())
    return lambda: bool(previous()) or bool(cancel_check())


__all__ = [
    "MediaProbe",
    "PlaybackCache",
    "PlaybackDecision",
    "PlaybackError",
    "PlaybackService",
    "PlaybackStrategy",
    "PreparedPlayback",
    "STAGE_CACHE_HIT",
    "STAGE_PREPARING",
    "STAGE_PROBING",
    "STAGE_PUBLISHING",
    "STAGE_READY",
    "SourceIdentity",
    "SourceTimeMapping",
    "choose_playback_strategy",
    "probe_media_with_runner",
]
