"""Packet 12 — playback preparation and cache (:mod:`tekken_vod_helper.runtime.playback`).

The module answers one question with three possible jobs: can this browser play the
granted file directly, does it need a stream-copy to MP4, or does it need a
transcoded preview proxy? The rules under test are the ones the plan froze: direct
playback copies nothing, artifacts are cached by source identity (path/size/mtime/
strategy) and invalidated when the source moves, preview time always maps back to
source time with the ffprobe origin preserved, in-progress builds are never served,
active entries are never evicted, and an impossible budget is a ``disk_full`` error
rather than a surprise — while exports keep holding the original path.

No FFmpeg and no ffprobe are ever executed: strategy and probe parsing are driven with
fakes (``FakeMediaTool`` answers ffprobe with canned realistic JSON and ffmpeg by
writing a payload), and the cache is driven with plain temp files. Nothing sleeps;
cancellation is scripted through call counters and attribute snapshots, never through
delays. The headless checks run in a fresh interpreter with GUI and web imports
blocked, the same pattern packets 10 and 11 pinned.
"""

import ast
import dataclasses
import errno
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest

from tekken_vod_helper.runtime import playback as playback_module
from tekken_vod_helper.runtime.playback import (
    MediaProbe,
    PlaybackCache,
    PlaybackDecision,
    PlaybackError,
    PlaybackService,
    PlaybackStrategy,
    PreparedPlayback,
    SourceIdentity,
    SourceTimeMapping,
    choose_playback_strategy,
    probe_media_with_runner,
)
from tekken_vod_helper.runtime.processes import (
    ProcessCancelled,
    ProcessResult,
    ProcessStartError,
    ProcessTimeout,
)
from tekken_vod_helper.services.files import FileGrantError, FileGrants

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The GUI dependencies a headless runtime import must never need (the same list as
#: tests/test_headless_imports.py, repeated so this contract stays independent).
BLOCKED_GUI = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

#: The HTTP layer belongs to ``server/``: ``runtime`` has to work with none of it.
BLOCKED_WEB = ("fastapi", "starlette", "pydantic", "uvicorn")

DEFAULT_PROBE = MediaProbe(
    container="matroska,webm",
    video_codec="h264",
    audio_codec="aac",
    duration=3600.0,
    start_time=0.0,
    is_vfr=False,
    width=2560,
    height=1440,
)


def make_probe(**overrides):
    values = {
        "container": "mp4",
        "video_codec": "h264",
        "audio_codec": "aac",
        "duration": 60.0,
    }
    values.update(overrides)
    return MediaProbe(**values)


def _result(command, *, returncode=0, stdout="", stderr=""):
    return ProcessResult(
        argv=tuple(command),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=False,
        stderr_truncated=False,
        seconds=0.25,
    )


class FakeMediaTool:
    """A ProcessRunner-shaped fake for both media tools, never a real child.

    ``argv[0]`` names the tool: ``ffprobe`` answers with the canned JSON payload,
    anything else is treated as the encoder and writes ``artifact`` to the last
    argument (the temp path). The frozen ``ProcessRunner.run`` keyword surface plus
    the contract's ``cancel_check`` keyword are accepted so the service's signature
    probe takes the documented forwarding path.
    """

    def __init__(self, *, artifact=b"prepared-media", probe_stdout="{}", exit_code=0,
                 error=None, honor_cancel=False):
        self.artifact = artifact
        self.probe_stdout = probe_stdout
        self.exit_code = exit_code
        self.error = error
        self.honor_cancel = honor_cancel
        self.commands = []
        self.cancel_checks = []

    def run(self, argv, *, timeout=None, cwd=None, env=None, on_stderr_line=None,
            cancel_check=None):
        command = [str(part) for part in argv]
        self.commands.append(command)
        self.cancel_checks.append(cancel_check)
        if self.error is not None:
            raise self.error
        if Path(str(command[0])).name.startswith("ffprobe"):
            return _result(command, returncode=self.exit_code,
                           stdout=self.probe_stdout)
        if cancel_check is not None and self.honor_cancel and cancel_check():
            raise ProcessCancelled("ffmpeg was cancelled.", "", 0.0)
        Path(command[-1]).write_bytes(self.artifact)
        return _result(command, returncode=self.exit_code)


class AttributeCancelRunner:
    """A runner shaped like ``ProcessRunner``: no ``cancel_check`` keyword, but a
    ``cancel_requested`` attribute that is polled the way the real runner polls it."""

    def __init__(self, *, on_run=None, artifact=b"prepared-media"):
        self.cancel_requested = None
        self.on_run = on_run
        self.artifact = artifact
        self.commands = []
        self.observed_cancel = "never-called"

    def run(self, argv, *, timeout=None, cwd=None, env=None, on_stderr_line=None):
        command = [str(part) for part in argv]
        self.commands.append(command)
        self.observed_cancel = self.cancel_requested
        if self.on_run is not None:
            self.on_run()
        cancel = self.cancel_requested
        if cancel is not None and cancel():
            raise ProcessCancelled("ffmpeg was cancelled.", "", 0.0)
        Path(command[-1]).write_bytes(self.artifact)
        return _result(command)


def build(tmp_path, *, name="grand-final.mkv", payload=b"master recording",
          probe_value=None, runner=None, max_bytes=1 << 20, cache_dir=None,
          prober="default", ffmpeg_path="ffmpeg", ffprobe_path="ffprobe"):
    """A service wired to a real FileGrants registry over a fake tool.

    ``prober`` defaults to a fixed :class:`MediaProbe`, so tests decide what the
    source "is" without a canned ffprobe transcript; pass ``prober=None`` to let the
    service probe through the runner exactly as production does.
    """
    videos = tmp_path / "videos"
    videos.mkdir(parents=True, exist_ok=True)
    source = videos / name
    source.write_bytes(payload)
    grants = FileGrants([videos])
    grant = grants.register(grants.roots()[0].root_id, name)
    cache = PlaybackCache(
        cache_dir if cache_dir is not None else (tmp_path / "playback-cache"),
        max_bytes=max_bytes,
    )
    if runner is None:
        runner = FakeMediaTool()
    if prober == "default":
        prober = lambda path: probe_value or DEFAULT_PROBE  # noqa: E731
    service = PlaybackService(
        grants, cache, runner=runner, prober=prober,
        ffmpeg_path=ffmpeg_path, ffprobe_path=ffprobe_path,
    )
    return SimpleNamespace(
        service=service, grants=grants, grant_id=grant.grant_id, source=source,
        cache=cache, runner=runner, cache_dir=cache.cache_dir,
    )


def identity_for(path, strategy="remux"):
    return SourceIdentity.for_source(path, strategy)


def write_temp(cache, payload=b"x" * 100):
    temp = cache.new_temp_file()
    temp.write_bytes(payload)
    return temp


def assert_no_path_leak(exc, *forbidden):
    text = str(exc)
    assert "/" not in text and "\\" not in text, text
    for name in forbidden:
        assert str(name) not in text


# ------------------------------------------------------------------ the error value


def test_the_error_codes_carry_their_frozen_statuses_and_clean_messages():
    frozen = {
        "media_not_found": 404,
        "probe_failed": 422,
        "preparation_failed": 500,
        "preparation_cancelled": 499,
        "disk_full": 507,
    }
    for code, status in frozen.items():
        error = PlaybackError(code)
        assert error.code == code
        assert error.status == status
        assert error.message == str(error)
        assert_no_path_leak(error)
        assert isinstance(error, Exception)
    explicit = PlaybackError(code="disk_full", status=507)
    assert explicit.status == 507
    custom = PlaybackError("probe_failed", 422, "The probe answer was unreadable.")
    assert str(custom) == "The probe answer was unreadable."
    unknown = PlaybackError("made_up_code")
    assert unknown.status == 500


# --------------------------------------------------------------------- the strategy


@pytest.mark.parametrize(
    ("probe", "extension", "expected"),
    [
        (make_probe(container="mov,mp4,m4a,3gp,3g2,mj2"), "", "direct"),
        (make_probe(container="mp4"), "mp4", "direct"),
        (make_probe(container="mp4", video_codec="av1", audio_codec="opus"),
         ".mp4", "direct"),
        (make_probe(container="mp4", audio_codec=""), "mp4", "direct"),
        (make_probe(container="matroska,webm", video_codec="vp9", audio_codec="opus"),
         ".webm", "direct"),
        (make_probe(container="webm", video_codec="av1", audio_codec="vorbis"),
         "webm", "direct"),
        (make_probe(container="matroska,webm"), "mkv", "remux"),
        (make_probe(container="matroska", audio_codec=""), "mkv", "remux"),
        (make_probe(container="mov,mp4,m4a,3gp,3g2,mj2"), "mov", "remux"),
        (make_probe(container="mpegts", audio_codec="mp3"), "ts", "remux"),
        (make_probe(container="matroska,webm", video_codec="hevc"), "mkv", "proxy"),
        (make_probe(container="mp4", video_codec="hevc"), "mp4", "proxy"),
        (make_probe(container="mp4", video_codec="mpeg2video"), "mp4", "proxy"),
        (make_probe(container="matroska,webm", audio_codec="pcm_s16le"),
         "mkv", "proxy"),
        (make_probe(container="matroska,webm", audio_codec="flac"), "mkv", "proxy"),
        (make_probe(container="mp4", is_vfr=True), "mp4", "proxy"),
        (make_probe(container="matroska,webm", is_vfr=True), "mkv", "proxy"),
        # Without an extension the hybrid name is never trusted as WebM...
        (make_probe(container="matroska,webm", video_codec="vp9", audio_codec="opus"),
         "", "proxy"),
        # ...and a WebM-codec MKV is not direct either.
        (make_probe(container="matroska", video_codec="vp9", audio_codec="opus"),
         "mkv", "proxy"),
    ],
)
def test_the_strategy_table_matches_the_frozen_policy(probe, extension, expected):
    decision = choose_playback_strategy(probe, extension=extension)
    assert isinstance(decision, PlaybackDecision)
    assert decision.strategy == expected
    assert decision.reason.strip(), "the reason must be visible to a user"
    assert decision.strategy in get_args(PlaybackStrategy)


def test_a_variable_frame_rate_source_is_never_direct_or_remuxed():
    decision = choose_playback_strategy(make_probe(is_vfr=True), extension="mp4")
    assert decision.strategy == "proxy"
    assert "frame rate" in decision.reason.lower()
    webm_vfr = choose_playback_strategy(
        make_probe(container="matroska,webm", video_codec="vp9", audio_codec="opus",
                   is_vfr=True),
        extension="webm",
    )
    assert webm_vfr.strategy == "proxy"


def test_the_playback_decision_is_frozen():
    decision = choose_playback_strategy(make_probe())
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.strategy = "proxy"


def test_the_probe_defaults_are_the_frozen_ones():
    probe = MediaProbe(container="mp4", video_codec="h264", audio_codec="aac",
                       duration=1.0)
    assert probe.start_time == 0.0
    assert probe.is_vfr is False
    assert probe.width == 0 and probe.height == 0
    with pytest.raises(dataclasses.FrozenInstanceError):
        probe.duration = 2.0


# ------------------------------------------------------------------- ffprobe parsing


FFPROBE_MKV_JSON = json.dumps({
    "streams": [
        {
            "index": 0, "codec_name": "h264", "codec_type": "video",
            "width": 2560, "height": 1440, "coded_width": 2560, "coded_height": 1440,
            "r_frame_rate": "30000/1001", "avg_frame_rate": "30000/1001",
            "start_time": "12.5", "duration": "3600.021000",
        },
        {
            "index": 1, "codec_name": "aac", "codec_type": "audio",
            "start_time": "12.5", "duration": "3600.011000",
        },
    ],
    "format": {
        "filename": "/home/andy/videos/grand-final.mkv",
        "format_name": "matroska,webm",
        "start_time": "12.5",
        "duration": "3600.021000",
        "nb_streams": 2,
    },
})

FFPROBE_VFR_JSON = json.dumps({
    "streams": [{
        "index": 0, "codec_type": "video", "codec_name": "H264",
        "width": 1920, "height": 1080,
        "r_frame_rate": "30000/1001", "avg_frame_rate": "28000/1001",
        "start_time": "0.067", "duration": "120.0",
    }],
    "format": {"format_name": "Matroska,WebM", "start_time": "0.067",
               "duration": "120.0"},
})


def test_the_probe_command_is_the_frozen_ffprobe_argv():
    runner = FakeMediaTool(probe_stdout=FFPROBE_MKV_JSON)
    probe_media_with_runner(
        Path("/home/andy/videos/grand-final.mkv"), runner=runner
    )
    assert runner.commands == [[
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "/home/andy/videos/grand-final.mkv",
    ]]


def test_the_probe_reads_container_codecs_timing_and_dimensions():
    runner = FakeMediaTool(probe_stdout=FFPROBE_MKV_JSON)
    probe = probe_media_with_runner(Path("/home/andy/videos/grand-final.mkv"),
                                    runner=runner)
    assert isinstance(probe, MediaProbe)
    assert probe.container == "matroska,webm"
    assert probe.video_codec == "h264"
    assert probe.audio_codec == "aac"
    assert probe.duration == pytest.approx(3600.021)
    assert probe.start_time == pytest.approx(12.5)
    assert probe.is_vfr is False
    assert (probe.width, probe.height) == (2560, 1440)


def test_the_probe_flags_variable_frame_rate_and_lowercases_codecs():
    runner = FakeMediaTool(probe_stdout=FFPROBE_VFR_JSON)
    probe = probe_media_with_runner(Path("/x/y.mkv"), runner=runner)
    assert probe.is_vfr is True
    assert probe.video_codec == "h264"
    assert probe.audio_codec == ""
    assert probe.start_time == pytest.approx(0.067)


def test_a_zero_divided_by_zero_rate_is_not_vfr_and_an_absent_video_is_not_either():
    zero = json.dumps({
        "streams": [{"codec_type": "video", "codec_name": "h264",
                     "r_frame_rate": "30000/1001", "avg_frame_rate": "0/0"}],
        "format": {"format_name": "mp4", "duration": "5.0"},
    })
    runner = FakeMediaTool(probe_stdout=zero)
    assert probe_media_with_runner(Path("/x.mp4"), runner=runner).is_vfr is False
    runner2 = FakeMediaTool(probe_stdout=json.dumps(
        {"streams": [{"codec_type": "audio", "codec_name": "aac"}],
         "format": {"format_name": "mp4", "duration": "5.0"}}))
    audio_only = probe_media_with_runner(Path("/x.m4a"), runner=runner2)
    assert audio_only.video_codec == ""
    assert audio_only.is_vfr is False


def test_the_probe_falls_back_to_the_video_stream_for_duration_and_start():
    payload = json.dumps({
        "streams": [{"codec_type": "video", "codec_name": "h264",
                     "r_frame_rate": "25/1", "avg_frame_rate": "25/1",
                     "start_time": "1.5", "duration": "30.0"}],
        "format": {"format_name": "matroska,webm"},
    })
    runner = FakeMediaTool(probe_stdout=payload)
    probe = probe_media_with_runner(Path("/x.mkv"), runner=runner)
    assert probe.duration == pytest.approx(30.0)
    assert probe.start_time == pytest.approx(1.5)


def test_the_configured_ffprobe_path_is_the_command_name(tmp_path):
    runner = FakeMediaTool(probe_stdout=FFPROBE_MKV_JSON)
    probe_media_with_runner(tmp_path / "a.mkv", runner=runner,
                            ffprobe_path="/opt/tools/ffprobe")
    assert runner.commands[0][0] == "/opt/tools/ffprobe"


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param({"returncode": 1}, id="non-zero-exit"),
        pytest.param({"stdout": "not json at all"}, id="unparseable-output"),
        pytest.param({"stdout": "[1, 2]"}, id="json-but-not-an-object"),
        pytest.param({"stdout": "{}"}, id="no-format-no-streams"),
        pytest.param({"stdout": json.dumps(
            {"streams": [], "format": {"format_name": "mp4",
                                       "duration": "bogus"}})},
            id="unparseable-duration"),
        pytest.param({"error": ProcessStartError("ffprobe could not be started.")},
                     id="ffprobe-missing"),
        pytest.param({"error": OSError("permission denied")}, id="os-error"),
    ],
)
def test_a_probe_that_cannot_answer_is_probe_failed(outcome):
    runner = FakeMediaTool(probe_stdout="{}")
    runner.exit_code = outcome.get("returncode", 0)
    runner.probe_stdout = outcome.get("stdout", "{}")
    runner.error = outcome.get("error")
    with pytest.raises(PlaybackError) as excinfo:
        probe_media_with_runner(Path("/home/andy/videos/secret-name.mkv"),
                                runner=runner)
    assert excinfo.value.code == "probe_failed"
    assert excinfo.value.status == 422
    assert_no_path_leak(excinfo.value, "secret-name")


# -------------------------------------------------------------- the time mapping


def test_the_mapping_round_trips_through_a_nonzero_origin_and_clamps_below_it():
    mapping = SourceTimeMapping(
        source_start_time=12.5, preview_start_time=0.0, is_vfr=True,
        original_source_path=Path("/src/master.mkv"),
    )
    assert mapping.source_to_preview(12.5) == pytest.approx(0.0)
    assert mapping.preview_to_source(0.0) == pytest.approx(12.5)
    assert mapping.preview_to_source(300.0) == pytest.approx(312.5)
    for source_seconds in (12.5, 60.0, 1234.567):
        assert mapping.preview_to_source(
            mapping.source_to_preview(source_seconds)
        ) == pytest.approx(source_seconds)
    for preview_seconds in (0.0, 3.25, 987.6):
        assert mapping.source_to_preview(
            mapping.preview_to_source(preview_seconds)
        ) == pytest.approx(preview_seconds)
    # A negative preview time cannot name a frame before the source begins.
    assert mapping.preview_to_source(-5.0) == pytest.approx(12.5)
    assert mapping.source_to_preview(6.0) == pytest.approx(0.0)
    assert mapping.is_vfr is True


def test_a_timing_preserving_mapping_is_the_identity_on_the_source_side():
    mapping = SourceTimeMapping(
        source_start_time=12.5, preview_start_time=12.5,
        original_source_path=Path("/src/master.mkv"),
    )
    assert mapping.preview_to_source(600.0) == pytest.approx(600.0)
    assert mapping.source_to_preview(600.0) == pytest.approx(600.0)
    assert mapping.preview_to_source(-3.0) == pytest.approx(12.5)


# ---------------------------------------------------------------- source identity


def test_the_identity_key_is_deterministic_and_moves_with_the_source():
    first = SourceIdentity(Path("/videos/a.mkv"), 1000, 55_000, "remux")
    same = SourceIdentity(Path("/videos/a.mkv"), 1000, 55_000, "remux")
    assert first.cache_key() == same.cache_key()
    key = first.cache_key()
    assert len(key) == 64 and all(c in "0123456789abcdef" for c in key)
    assert SourceIdentity(Path("/videos/b.mkv"), 1000, 55_000, "remux") \
        .cache_key() != key
    assert SourceIdentity(Path("/videos/a.mkv"), 1001, 55_000, "remux") \
        .cache_key() != key
    assert SourceIdentity(Path("/videos/a.mkv"), 1000, 55_001, "remux") \
        .cache_key() != key
    assert SourceIdentity(Path("/videos/a.mkv"), 1000, 55_000, "proxy") \
        .cache_key() != key


def test_the_identity_reads_size_and_mtime_from_the_filesystem(tmp_path):
    target = tmp_path / "clip.mkv"
    target.write_bytes(b"one")
    first = SourceIdentity.for_source(target, "remux")
    assert first.size == 3
    target.write_bytes(b"longer")
    second = SourceIdentity.for_source(target, "remux")
    assert second.size == 6
    assert second.cache_key() != first.cache_key()


# ------------------------------------------------------------------------- cache


def test_publish_moves_the_temp_in_atomically_and_lookups_find_it(tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"master")
    identity = SourceIdentity.for_source(source, "remux")
    assert cache.lookup(identity) is None

    temp = write_temp(cache, b"artifact-bytes")
    mapping = SourceTimeMapping(0.0, original_source_path=source)
    artifact = cache.publish(identity, temp, mapping=mapping)

    assert artifact == cache.artifact_path(identity.cache_key())
    assert artifact.is_file() and artifact.read_bytes() == b"artifact-bytes"
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.lookup(identity) == artifact

    meta = artifact.with_name(artifact.stem + ".meta.json")
    assert meta.is_file()
    payload = json.loads(meta.read_text(encoding="utf-8"))
    assert payload["strategy"] == "remux"
    assert payload["artifact_bytes"] == len(b"artifact-bytes")
    assert payload["mapping"]["source_start_time"] == 0.0


def test_temp_files_are_never_cache_hits_and_purge_removes_them(tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"master")
    identity = SourceIdentity.for_source(source, "remux")

    cache.cache_dir.mkdir(parents=True, exist_ok=True)
    (cache.cache_dir / (identity.cache_key() + ".tmp")).write_bytes(b"half-built")
    (cache.cache_dir / "playback-leftover.tmp").write_bytes(b"older debris")

    assert cache.lookup(identity) is None
    assert cache.purge_incomplete() == 2
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.lookup(identity) is None
    assert cache.purge_incomplete() == 0  # idempotent, and on a missing dir too
    fresh = PlaybackCache(tmp_path / "no-such-cache", max_bytes=1000)
    assert fresh.purge_incomplete() == 0


def test_lru_evicts_the_oldest_inactive_entry_first(tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=800)
    sources = []
    for index in range(3):
        source = tmp_path / f"master{index}.mkv"
        source.write_bytes(b"a" * index)
        sources.append(source)
    keys = []
    for index in range(2):
        identity = SourceIdentity.for_source(sources[index], "remux")
        keys.append(identity.cache_key())
        cache.publish(identity, write_temp(cache, b"b" * 300),
                      mapping=SourceTimeMapping(0.0, original_source_path=sources[index]))
    # Re-access the first entry so the second one becomes the oldest.
    assert cache.lookup(SourceIdentity.for_source(sources[0], "remux")) is not None

    third = SourceIdentity.for_source(sources[2], "proxy")
    keys.append(third.cache_key())
    cache.publish(third, write_temp(cache, b"b" * 300),
                  mapping=SourceTimeMapping(0.0, original_source_path=sources[2]))
    assert cache.artifact_path(keys[1]).is_file() is False
    assert (cache.cache_dir / (keys[1] + ".meta.json")).is_file() is False
    assert cache.artifact_path(keys[0]).is_file()
    assert cache.artifact_path(keys[2]).is_file()
    assert cache.total_bytes() == 600


def test_an_active_hold_is_never_evicted_and_an_impossible_budget_is_disk_full(
        tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    held_source = tmp_path / "held.mkv"
    held_source.write_bytes(b"1")
    other_source = tmp_path / "other.mkv"
    other_source.write_bytes(b"2")
    held = SourceIdentity.for_source(held_source, "remux")
    other = SourceIdentity.for_source(other_source, "remux")

    cache.publish(held, write_temp(cache, b"b" * 400),
                  mapping=SourceTimeMapping(0.0, original_source_path=held_source))
    cache.acquire(held.cache_key())
    cache.publish(other, write_temp(cache, b"b" * 400),
                  mapping=SourceTimeMapping(0.0, original_source_path=other_source))
    cache.acquire(other.cache_key())

    # 400 active + 400 active + 400 new exceeds 1000, and nothing held may go:
    # the publish is refused rather than the budget being quietly exceeded.
    big_source = tmp_path / "big.mkv"
    big_source.write_bytes(b"3")
    big = SourceIdentity.for_source(big_source, "remux")
    temp = write_temp(cache, b"b" * 400)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(big, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=big_source))
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert not temp.exists(), "the rejected build's temp file must not be left behind"
    assert cache.artifact_path(held.cache_key()).is_file()
    assert cache.artifact_path(other.cache_key()).is_file()
    assert cache.artifact_path(big.cache_key()).is_file() is False
    assert list(cache.cache_dir.glob("*.tmp")) == []

    # Releasing one hold turns the same publish into an LRU eviction of that entry
    # alone; the still-active entry is never disturbed.
    cache.release(other.cache_key())
    temp = write_temp(cache, b"b" * 400)
    published = cache.publish(big, temp,
                              mapping=SourceTimeMapping(0.0,
                                                        original_source_path=big_source))
    assert published.is_file()
    assert cache.artifact_path(held.cache_key()).is_file()
    assert cache.artifact_path(other.cache_key()).is_file() is False
    assert cache.total_bytes() == 800


def test_hold_is_a_context_manager_and_release_is_forgiving(tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    key = SourceIdentity(Path("/videos/a.mkv"), 1, 1, "remux").cache_key()
    assert cache.active_count(key) == 0
    with cache.hold(key) as held:
        assert held == key
        assert cache.active_count(key) == 1
        assert cache.acquire(key) == 2
        assert cache.release(key) == 1
    assert cache.active_count(key) == 0
    assert cache.release(key) == 0  # releasing what is not held stays at zero


def test_an_enospc_from_the_os_is_disk_full_without_disturbing_the_cache(tmp_path,
                                                                         monkeypatch):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"master")
    identity = SourceIdentity.for_source(source, "remux")
    survivor = SourceIdentity(Path("/videos/other.mkv"), 9, 9, "remux")
    cache.publish(survivor, write_temp(cache, b"b" * 100),
                  mapping=SourceTimeMapping(0.0, original_source_path=source))
    survivor_path = cache.artifact_path(survivor.cache_key())

    def refuse_replace(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", refuse_replace)
    temp = write_temp(cache, b"b" * 200)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert not temp.exists()
    assert survivor_path.is_file() and survivor_path.read_bytes() == b"b" * 100


def test_republishing_a_key_replaces_the_artifact_and_refuses_an_oversized_rebuild(
        tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=350)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"master")
    identity = SourceIdentity.for_source(source, "remux")
    cache.publish(identity, write_temp(cache, b"a" * 100),
                  mapping=SourceTimeMapping(0.0, original_source_path=source))
    artifact = cache.artifact_path(identity.cache_key())

    # A bigger rebuild of the same identity fits (its own bytes are already counted).
    cache.publish(identity, write_temp(cache, b"b" * 300),
                  mapping=SourceTimeMapping(0.0, original_source_path=source))
    assert artifact.read_bytes() == b"b" * 300
    assert cache.total_bytes() == 300

    # Now over-budget even replacing: the published artifact survives untouched.
    temp = write_temp(cache, b"c" * 400)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    assert excinfo.value.code == "disk_full"
    assert artifact.read_bytes() == b"b" * 300
    assert not temp.exists()


def test_publish_needs_an_existing_temp_and_keys_are_hex_only(tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"master")
    identity = SourceIdentity.for_source(source, "remux")
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, cache.cache_dir / "never-built.tmp",
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    assert excinfo.value.code == "preparation_failed"
    for bad_key in ("", "../etc/passwd", "A" * 64, "z" * 64, "abc"):
        with pytest.raises(ValueError):
            cache.acquire(bad_key)
        with pytest.raises(ValueError):
            cache.artifact_path(bad_key)
    with pytest.raises(ValueError):
        PlaybackCache(tmp_path / "negative", max_bytes=-1)


def test_new_temp_files_are_unique_tmp_paths_in_the_cache_dir(tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    first = cache.new_temp_file()
    second = cache.new_temp_file()
    assert first != second
    assert first.suffix == ".tmp" and second.suffix == ".tmp"
    assert first.parent == cache.cache_dir and first.is_file()


# ------------------------------------------------------------------ service flows


def test_direct_playback_touches_no_cache_and_builds_nothing(tmp_path):
    made = build(tmp_path, name="vod.mp4",
                 probe_value=make_probe(container="mp4"))
    prepared = made.service.prepare(made.grant_id)
    resolved = made.grants.resolve(made.grant_id)
    assert prepared.strategy == "direct"
    assert prepared.playback_path == resolved
    assert prepared.original_source_path == resolved
    assert prepared.cached is False
    assert prepared.cache_key is None
    assert prepared.reason
    assert made.runner.commands == []
    assert not made.cache_dir.exists(), "direct must not even create the cache"
    # Direct timing is the source's own: identity mapping at the source origin.
    assert prepared.time_mapping.source_start_time == 0.0
    assert prepared.time_mapping.preview_to_source(30.0) == pytest.approx(30.0)
    assert prepared.time_mapping.original_source_path == resolved


def test_a_remux_build_is_published_and_the_second_prepare_hits_the_cache(tmp_path):
    made = build(tmp_path)
    stages = []
    first = made.service.prepare(made.grant_id, on_progress=stages.append)
    resolved = made.grants.resolve(made.grant_id)

    assert first.strategy == "remux"
    assert first.cached is False and first.cache_key
    assert first.playback_path == made.cache.artifact_path(first.cache_key)
    assert first.playback_path.is_file()
    assert first.playback_path.read_bytes() == b"prepared-media"
    assert first.original_source_path == resolved
    assert first.original_source_path != first.playback_path
    assert list(made.cache_dir.glob("*.tmp")) == []
    assert stages == [
        playback_module.STAGE_PROBING,
        playback_module.STAGE_PREPARING,
        playback_module.STAGE_PROBING,
        playback_module.STAGE_PUBLISHING,
        playback_module.STAGE_READY,
    ], "the finished build is probed before it is published"

    command = made.runner.commands[-1]
    assert command[0] == "ffmpeg"
    assert "-i" in command and str(resolved) in command
    for fragment in ("-c", "copy"), ("-movflags", "+faststart"), ("-f", "mp4"):
        assert fragment[0] in command and fragment[1] in command
    assert "libx264" not in command, "a remux must not re-encode"

    stages_2 = []
    second = made.service.prepare(made.grant_id, on_progress=stages_2.append)
    assert second.cached is True
    assert second.playback_path == first.playback_path
    assert second.cache_key == first.cache_key
    assert second.original_source_path == resolved
    assert len(made.runner.commands) == 1, "a cache hit must not invoke ffmpeg"
    assert stages_2 == [playback_module.STAGE_PROBING,
                        playback_module.STAGE_CACHE_HIT]


def test_size_only_and_mtime_only_source_changes_both_invalidate(tmp_path):
    made = build(tmp_path)
    first = made.service.prepare(made.grant_id)
    assert first.cached is False

    before = made.source.stat()
    made.source.write_bytes(b"master recording with an appended scene")
    os.utime(made.source, ns=(before.st_atime_ns, before.st_mtime_ns))
    after_size = made.service.prepare(made.grant_id)
    assert after_size.cached is False
    assert after_size.cache_key != first.cache_key
    assert len(made.runner.commands) == 2

    before = made.source.stat()
    os.utime(made.source, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000))
    after_mtime = made.service.prepare(made.grant_id)
    assert after_mtime.cached is False
    assert after_mtime.cache_key not in (first.cache_key, after_size.cache_key)
    assert len(made.runner.commands) == 3
    # The old artifact stays published until the budget evicts it.
    assert made.cache.artifact_path(first.cache_key).is_file()


def test_a_changed_strategy_for_the_same_source_is_a_different_artifact(tmp_path):
    probes = [DEFAULT_PROBE,
              dataclasses.replace(DEFAULT_PROBE, video_codec="hevc")]
    artifact_dir = tmp_path / "playback-cache"
    made = build(
        tmp_path,
        prober=lambda path: probes.pop(0) if path.parent != artifact_dir
        else DEFAULT_PROBE,
    )
    remuxed = made.service.prepare(made.grant_id)
    proxied = made.service.prepare(made.grant_id)
    assert remuxed.strategy == "remux" and proxied.strategy == "proxy"
    assert proxied.cache_key != remuxed.cache_key
    assert proxied.playback_path != remuxed.playback_path
    proxied_command = made.runner.commands[-1]
    for fragment in ("-c:v", "libx264"), ("-c:a", "aac"), ("-fps_mode", "cfr"), \
                    ("-movflags", "+faststart"):
        assert fragment[0] in proxied_command
        assert fragment[1] in proxied_command


def test_the_proxy_mapping_keeps_a_nonzero_origin_and_the_vfr_flag(tmp_path):
    source_probe = dataclasses.replace(
        DEFAULT_PROBE, video_codec="hevc", start_time=12.5, is_vfr=True)
    artifact_dir = tmp_path / "playback-cache"
    made = build(
        tmp_path, name="obs-rec.mkv",
        prober=lambda path: source_probe if path.parent != artifact_dir
        else DEFAULT_PROBE,  # the re-encoded preview measures in at zero
    )
    prepared = made.service.prepare(made.grant_id)
    assert prepared.strategy == "proxy"
    mapping = prepared.time_mapping
    assert mapping.source_start_time == pytest.approx(12.5)
    assert mapping.preview_start_time == pytest.approx(0.0)
    assert mapping.is_vfr is True
    assert mapping.original_source_path == made.grants.resolve(made.grant_id)
    # A mark at source 6012.5s is preview 6000s, and preview 6000s is source 6012.5s.
    assert mapping.source_to_preview(6012.5) == pytest.approx(6000.0)
    assert mapping.preview_to_source(6000.0) == pytest.approx(6012.5)
    assert mapping.preview_to_source(-2.0) == pytest.approx(12.5)

    cached = made.service.prepare(made.grant_id)
    assert cached.cached is True
    assert cached.time_mapping == mapping
    assert cached.original_source_path == made.grants.resolve(made.grant_id)
    assert cached.original_source_path != cached.playback_path


def test_the_service_probes_through_the_runner_when_no_prober_is_injected(tmp_path):
    runner = FakeMediaTool(probe_stdout=FFPROBE_MKV_JSON)
    made = build(tmp_path, runner=runner, prober=None)
    prepared = made.service.prepare(made.grant_id)
    assert prepared.strategy == "remux"
    assert prepared.probe.start_time == pytest.approx(12.5)
    assert prepared.probe.duration == pytest.approx(3600.021)
    mapping = prepared.time_mapping
    assert mapping.source_start_time == pytest.approx(12.5)
    assert mapping.preview_start_time == pytest.approx(12.5), \
        "the preview origin is the artifact's probed start_time, not a guess"
    assert runner.commands[0][:7] == [
        "ffprobe", "-v", "error", "-print_format", "json", "-show_format",
        "-show_streams",
    ]
    assert runner.commands[0][0] == "ffprobe"
    assert len(runner.commands) == 3  # probe, exactly one ffmpeg, probe of the build
    build_probe = runner.commands[2]
    assert build_probe[0] == "ffprobe"
    assert str(made.cache_dir) in build_probe[-1], \
        "the second probe reads the artifact inside the cache, never the source"
    cached = made.service.prepare(made.grant_id)
    assert cached.cached is True
    assert cached.time_mapping == mapping
    assert len(runner.commands) == 4  # probed again, built and measured zero more


def test_preparation_reads_the_source_path_from_the_grant_registry_only(tmp_path):
    made = build(tmp_path)
    seen = []
    made.service = PlaybackService(
        made.grants, made.cache, runner=made.runner,
        prober=lambda path: seen.append(path) or DEFAULT_PROBE,
    )
    prepared = made.service.prepare(made.grant_id)
    assert seen[0] == made.grants.resolve(made.grant_id)
    assert all(path.parent == made.cache_dir for path in seen[1:]), \
        "after the granted source, only the cache's own builds are probed"
    assert prepared.probe is DEFAULT_PROBE


def test_an_unregistered_grant_id_is_a_file_grant_error(tmp_path):
    made = build(tmp_path)
    with pytest.raises(FileGrantError) as excinfo:
        made.service.prepare("no-such-grant")
    assert excinfo.value.code == "grant_not_found"
    assert made.runner.commands == []


def test_a_vanished_source_is_media_not_found(tmp_path):
    made = build(tmp_path)
    made.source.unlink()
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    assert excinfo.value.code == "media_not_found"
    assert excinfo.value.status == 404
    assert_no_path_leak(excinfo.value, "grand-final", "videos")


def test_a_directory_grant_is_media_not_found(tmp_path):
    videos = tmp_path / "videos"
    videos.mkdir()
    (videos / "folder").mkdir()
    grants = FileGrants([videos])
    grant = grants.register(grants.roots()[0].root_id, "folder")
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    service = PlaybackService(grants, cache, runner=FakeMediaTool(),
                              prober=lambda p: DEFAULT_PROBE)
    with pytest.raises(PlaybackError) as excinfo:
        service.prepare(grant.grant_id)
    assert excinfo.value.code == "media_not_found"


# ---------------------------------------------------------------- cancellation


def test_a_cancel_before_the_child_starts_builds_nothing(tmp_path):
    made = build(tmp_path)
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id, cancel_check=lambda: True)
    assert excinfo.value.code == "preparation_cancelled"
    assert excinfo.value.status == 499
    assert_no_path_leak(excinfo.value)
    assert made.runner.commands == []
    assert list(made.cache_dir.glob("*")) == []


def test_cancellation_arrives_at_the_runner_and_cleans_the_temp(tmp_path):
    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        return calls["n"] > 1  # False at the pre-spawn gate, True inside the run

    made = build(tmp_path, runner=FakeMediaTool(honor_cancel=True))
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id, cancel_check=cancel_check)
    assert excinfo.value.code == "preparation_cancelled"
    assert excinfo.value.status == 499
    assert made.runner.cancel_checks[-1] is not None, \
        "the cancel callable must be forwarded to runner.run"
    assert list(made.cache_dir.glob("*.tmp")) == []
    assert list(made.cache_dir.glob("*.mp4")) == []
    assert made.cache.lookup(SourceIdentity.for_source(
        made.grants.resolve(made.grant_id), "remux")) is None


def test_a_process_cancelled_from_underneath_the_runner_is_honoured(tmp_path):
    made = build(tmp_path, runner=FakeMediaTool(error=ProcessCancelled(
        "ffmpeg was cancelled.", "", 0.5)))
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    assert excinfo.value.code == "preparation_cancelled"
    assert excinfo.value.status == 499
    assert list(made.cache_dir.glob("*.tmp")) == []
    assert list(made.cache_dir.glob("*.mp4")) == []


def test_a_runner_without_a_cancel_check_keyword_gets_its_cancel_requested_composed(
        tmp_path):
    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        return calls["n"] > 1

    made = build(tmp_path, runner=AttributeCancelRunner())
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id, cancel_check=cancel_check)
    assert excinfo.value.code == "preparation_cancelled"
    runner = made.runner
    assert runner.observed_cancel is not None, \
        "the composed cancellation callable must be installed before the run"
    assert runner.observed_cancel() is True
    assert runner.cancel_requested is None, \
        "the runner's cancellation attribute must be restored afterwards"
    assert list(made.cache_dir.glob("*.tmp")) == []


def test_an_existing_cancel_requested_callable_is_still_honoured(tmp_path):
    original = lambda: True  # noqa: E731 - a named test double, exactly what runs
    made = build(tmp_path, runner=AttributeCancelRunner())
    made.runner.cancel_requested = original
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id, cancel_check=lambda: False)
    assert excinfo.value.code == "preparation_cancelled"
    assert made.runner.cancel_requested is original


# ------------------------------------------------------------- failure responses


def test_a_non_zero_ffmpeg_exit_is_preparation_failed(tmp_path):
    made = build(tmp_path, runner=FakeMediaTool(exit_code=1, artifact=b""))
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    assert excinfo.value.code == "preparation_failed"
    assert excinfo.value.status == 500
    assert_no_path_leak(excinfo.value, "grand-final")
    assert list(made.cache_dir.glob("*.tmp")) == []
    assert list(made.cache_dir.glob("*.mp4")) == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ProcessStartError("ffmpeg could not be started."), "preparation_failed"),
        (ProcessTimeout("ffmpeg did not finish in time.", "", 30.0),
         "preparation_failed"),
        (OSError(errno.ENOSPC, "No space left on device"), "disk_full"),
        (OSError(errno.EIO, "Input/output error"), "preparation_failed"),
    ],
)
def test_runner_errors_map_to_the_frozen_playback_codes(tmp_path, error, code):
    made = build(tmp_path, runner=FakeMediaTool(error=error))
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    assert excinfo.value.code == code
    assert list(made.cache_dir.glob("*.tmp")) == []
    assert list(made.cache_dir.glob("*.mp4")) == []


def test_a_full_budget_surfaces_from_publish_as_disk_full(tmp_path):
    made = build(tmp_path, max_bytes=12, runner=FakeMediaTool(artifact=b"z" * 400))
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert_no_path_leak(excinfo.value)
    assert list(made.cache_dir.glob("*.tmp")) == []
    assert list(made.cache_dir.glob("*.mp4")) == []


def test_a_cancelled_after_the_build_but_before_publishing_is_cancelled(tmp_path):
    calls = {"n": 0}

    def cancel_check():
        calls["n"] += 1
        # pre-spawn False, post-build True: the finished artifact must not publish.
        return calls["n"] == 2

    made = build(tmp_path)
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id, cancel_check=cancel_check)
    assert excinfo.value.code == "preparation_cancelled"
    assert list(made.cache_dir.glob("*.tmp")) == []
    assert list(made.cache_dir.glob("*.mp4")) == []


# --------------------------------------------------------------- value-shape rules


def test_prepared_playback_is_frozen_and_carries_both_paths(tmp_path):
    made = build(tmp_path)
    prepared = made.service.prepare(made.grant_id)
    assert isinstance(prepared, PreparedPlayback)
    with pytest.raises(dataclasses.FrozenInstanceError):
        prepared.playback_path = Path("/etc/shadow")
    assert dataclasses.fields(prepared)[0].name == "grant_id"
    names = [field.name for field in dataclasses.fields(prepared)]
    assert names == ["grant_id", "strategy", "reason", "playback_path",
                     "original_source_path", "cache_key", "cached", "probe",
                     "time_mapping"]


def test_preparation_never_returns_the_original_as_the_artifact_or_vice_versa(
        tmp_path):
    made = build(tmp_path)
    first = made.service.prepare(made.grant_id)
    hit = made.service.prepare(made.grant_id)
    resolved = made.grants.resolve(made.grant_id)
    assert first.original_source_path == resolved
    assert hit.original_source_path == resolved
    assert first.playback_path != resolved
    assert hit.playback_path == first.playback_path
    assert resolved.read_bytes() == b"master recording", \
        "the original source is never rewritten by preparation"


# ---------------------------------------------------------------- module discipline


def test_the_playback_module_keeps_no_module_level_state():
    locks = (
        type(threading.Lock()),
        type(threading.RLock()),
        type(threading.Condition()),
        type(threading.Semaphore()),
        type(threading.Event()),
    )
    for name, value in vars(playback_module).items():
        if name.startswith("__"):
            continue
        assert not isinstance(value, (PlaybackCache, PlaybackService) + locks), (
            f"{name} is module-level state"
        )
        assert not isinstance(value, (dict, list, set)), (
            f"{name} is a mutable module-level container"
        )
    assert callable(PlaybackService) and callable(PlaybackCache)


def test_the_playback_module_imports_only_stdlib_and_its_two_neighbors():
    """An allowlist: no Tk, no VLC, no web framework, no app, no server."""
    source = (REPO_ROOT / "tekken_vod_helper" / "runtime" / "playback.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                imported.add("<relative>")
            elif node.module:
                imported.add(node.module.split(".")[0])

    allowed = {"__future__", "contextlib", "errno", "hashlib", "inspect", "itertools",
               "json", "logging", "os", "re", "stat", "tempfile", "collections",
               "dataclasses", "pathlib", "typing", "<relative>"}
    assert imported <= allowed, sorted(imported - allowed)

    # The only package-internal neighbors the contract allows: runtime.processes and
    # services.files (runtime.jobs is permitted but unneeded here).
    relative_imports = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level
    }
    assert relative_imports == {"processes", "services.files"}, relative_imports


# ------------------------------------------------- review round 2 regressions (cache)


def test_an_impossible_budget_fails_without_destroying_inactive_entries(tmp_path):
    """A refused publish must not have evicted anybody to discover the refusal."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    active_source = tmp_path / "active.mkv"
    active_source.write_bytes(b"1")
    idle_source = tmp_path / "idle.mkv"
    idle_source.write_bytes(b"2")
    active = SourceIdentity.for_source(active_source, "remux")
    idle = SourceIdentity.for_source(idle_source, "remux")
    cache.publish(active, write_temp(cache, b"a" * 600),
                  mapping=SourceTimeMapping(0.0, original_source_path=active_source))
    cache.acquire(active.cache_key())
    cache.publish(idle, write_temp(cache, b"i" * 200),
                  mapping=SourceTimeMapping(0.0, original_source_path=idle_source))

    big_source = tmp_path / "big.mkv"
    big_source.write_bytes(b"3")
    big = SourceIdentity.for_source(big_source, "remux")
    temp = write_temp(cache, b"b" * 500)
    # 600 active + 200 idle + 500 incoming needs 1300 of 1000: even evicting the
    # idle entry cannot fit it, so nothing may be evicted.
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(big, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=big_source))
    assert excinfo.value.code == "disk_full"
    idle_artifact = cache.artifact_path(idle.cache_key())
    assert idle_artifact.is_file() and idle_artifact.read_bytes() == b"i" * 200
    assert (cache.cache_dir / (idle.cache_key() + ".meta.json")).is_file()
    assert cache.artifact_path(active.cache_key()).read_bytes() == b"a" * 600
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.total_bytes() == 800


def test_an_artifact_larger_than_the_whole_budget_fails_without_evicting(tmp_path):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "one.mkv"
    source.write_bytes(b"1")
    one = SourceIdentity.for_source(source, "remux")
    cache.publish(one, write_temp(cache, b"a" * 100),
                  mapping=SourceTimeMapping(0.0, original_source_path=source))

    giant_source = tmp_path / "giant.mkv"
    giant_source.write_bytes(b"2")
    giant = SourceIdentity.for_source(giant_source, "remux")
    temp = write_temp(cache, b"g" * 1500)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(giant, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=giant_source))
    assert excinfo.value.code == "disk_full"
    assert cache.artifact_path(one.cache_key()).is_file()
    assert cache.total_bytes() == 100
    assert not temp.exists()


def test_a_commit_refusal_after_staged_eviction_restores_the_victim(tmp_path,
                                                                    monkeypatch):
    """The plan said the victim goes; ENOSPC at the move must bring it back."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    victim_source = tmp_path / "victim.mkv"
    victim_source.write_bytes(b"v")
    victim = SourceIdentity.for_source(victim_source, "remux")
    cache.publish(victim, write_temp(cache, b"v" * 700),
                  mapping=SourceTimeMapping(0.0, original_source_path=victim_source))
    victim_artifact = cache.artifact_path(victim.cache_key())
    victim_meta = cache.cache_dir / (victim.cache_key() + ".meta.json")
    assert victim_meta.is_file()

    incoming_source = tmp_path / "incoming.mkv"
    incoming_source.write_bytes(b"i")
    incoming = SourceIdentity.for_source(incoming_source, "remux")
    target = cache.artifact_path(incoming.cache_key())
    temp = write_temp(cache, b"n" * 500)
    real_replace = os.replace

    def refuse_the_commit(src, dst, *args, **kwargs):
        if Path(src) == temp and Path(dst) == target:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", refuse_the_commit)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(incoming, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=incoming_source))
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert victim_artifact.is_file()
    assert victim_artifact.read_bytes() == b"v" * 700, \
        "the evicted artifact must be restored byte-for-byte"
    assert victim_meta.is_file()
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.total_bytes() == 700


def test_a_staging_failure_restores_earlier_victims_and_counts_nothing_reclaimed(
        tmp_path, monkeypatch):
    """Bytes are reclaimed only by a rename that actually moved them."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=500)
    sources = []
    for index in range(3):
        source = tmp_path / ("s%d.mkv" % index)
        source.write_bytes(bytes([index]))
        sources.append(source)
    identities = [SourceIdentity.for_source(source, "remux") for source in sources]
    for identity in identities:
        cache.publish(identity, write_temp(cache, b"x" * 150),
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=sources[0]))

    incoming_source = tmp_path / "s9.mkv"
    incoming_source.write_bytes(b"9")
    incoming = SourceIdentity.for_source(incoming_source, "remux")
    second_victim = cache.artifact_path(identities[1].cache_key())
    real_replace = os.replace

    def refuse_the_second_stage(src, dst, *args, **kwargs):
        if Path(src) == second_victim:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", refuse_the_second_stage)
    temp = write_temp(cache, b"y" * 350)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(incoming, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=incoming_source))
    assert excinfo.value.code == "preparation_failed"
    assert excinfo.value.status == 500
    assert_no_path_leak(excinfo.value, "s0", "cache")
    for identity in identities:
        artifact = cache.artifact_path(identity.cache_key())
        assert artifact.is_file() and artifact.read_bytes() == b"x" * 150, (
            "a failed publication may not destroy or leak any existing artifact"
        )
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.total_bytes() == 450


def test_a_reclaim_failure_rolls_the_publication_back(tmp_path, monkeypatch):
    """A staged victim whose unlink fails was never evicted: the publish is
    refused, the commit is un-done, and the victim returns byte-for-byte."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    victim_source = tmp_path / "victim.mkv"
    victim_source.write_bytes(b"v")
    victim = SourceIdentity.for_source(victim_source, "remux")
    cache.publish(victim, write_temp(cache, b"v" * 700),
                  mapping=SourceTimeMapping(0.0, original_source_path=victim_source))
    victim_artifact = cache.artifact_path(victim.cache_key())
    victim_meta = cache.cache_dir / (victim.cache_key() + ".meta.json")
    assert victim_meta.is_file()

    incoming_source = tmp_path / "incoming.mkv"
    incoming_source.write_bytes(b"i")
    incoming = SourceIdentity.for_source(incoming_source, "remux")
    target = cache.artifact_path(incoming.cache_key())
    temp = write_temp(cache, b"n" * 500)

    real_unlink = Path.unlink

    def refuse_debris(self, *args, **kwargs):
        if ".evict-" in self.name:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_debris)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(incoming, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=incoming_source))
    monkeypatch.undo()
    assert excinfo.value.code == "preparation_failed"
    assert excinfo.value.status == 500
    assert_no_path_leak(excinfo.value, "victim", "incoming")
    assert victim_artifact.is_file()
    assert victim_artifact.read_bytes() == b"v" * 700, \
        "the un-reclaimed victim must come back whole, sidecar and all"
    assert victim_meta.is_file()
    assert target.is_file() is False, "the refused artifact must not be published"
    assert not temp.exists(), "nor may the refused build linger"
    assert list(cache.cache_dir.glob("*.evict-*.tmp")) == []
    assert cache.total_bytes() == 700


def test_retained_eviction_debris_counts_against_the_budget(tmp_path, monkeypatch):
    """A .tmp suffix cannot exempt kept media from the persistent budget."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=500)
    first_source = tmp_path / "first.mkv"
    first_source.write_bytes(b"1")
    first = SourceIdentity.for_source(first_source, "remux")
    cache.publish(first, write_temp(cache, b"a" * 150),
                  mapping=SourceTimeMapping(0.0, original_source_path=first_source))

    # Simulate the debris of a crash between commit and reclaim.
    debris = cache.cache_dir / (("d" * 64) + ".evict-7.tmp")
    debris.write_bytes(b"z" * 400)
    assert cache.total_bytes() == 550, \
        "kept bytes count whether they are named .mp4 or .evict-*.tmp"

    # A publish sweeps the debris it can, and its bytes stop blocking the budget.
    second_source = tmp_path / "second.mkv"
    second_source.write_bytes(b"2")
    second = SourceIdentity.for_source(second_source, "remux")
    cache.publish(second, write_temp(cache, b"b" * 150),
                  mapping=SourceTimeMapping(0.0, original_source_path=second_source))
    assert not debris.exists(), "stale debris is reclaimed before planning"
    assert cache.total_bytes() == 300

    # A second debris that cannot be reclaimed keeps its claim: even though
    # both entries could be evicted, the retained 400 bytes cannot fit with
    # the incoming artifact, and no bytes are treated as free before they are.
    debris.write_bytes(b"z" * 400)
    real_unlink = Path.unlink

    def refuse_debris(self, *args, **kwargs):
        if ".evict-" in self.name:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_debris)
    third_source = tmp_path / "third.mkv"
    third_source.write_bytes(b"3")
    third = SourceIdentity.for_source(third_source, "remux")
    temp = write_temp(cache, b"c" * 250)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(third, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=third_source))
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert not temp.exists()
    assert debris.is_file()
    assert cache.artifact_path(first.cache_key()).is_file()
    assert cache.artifact_path(second.cache_key()).is_file()
    assert cache.artifact_path(third.cache_key()).is_file() is False
    assert cache.purge_incomplete() == 1
    assert cache.total_bytes() == 300


def test_a_publish_that_cannot_read_an_existing_size_fails_sanitized(
        tmp_path, monkeypatch):
    """An unreadable existing artifact is not zero bytes; it is a refusal."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    victim_source = tmp_path / "sized.mkv"
    victim_source.write_bytes(b"s")
    victim = SourceIdentity.for_source(victim_source, "remux")
    cache.publish(victim, write_temp(cache, b"s" * 300),
                  mapping=SourceTimeMapping(0.0, original_source_path=victim_source))
    victim_name = cache.artifact_path(victim.cache_key()).name

    incoming_source = tmp_path / "newcomer.mkv"
    incoming_source.write_bytes(b"n")
    incoming = SourceIdentity.for_source(incoming_source, "remux")
    temp = write_temp(cache, b"n" * 100)
    real_stat = Path.stat

    def blind_stat(self, *args, **kwargs):
        if self.name == victim_name:
            raise OSError(errno.EIO, "Input/output error")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", blind_stat)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(incoming, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=incoming_source))
    monkeypatch.undo()
    assert excinfo.value.code == "preparation_failed"
    assert excinfo.value.status == 500
    assert_no_path_leak(excinfo.value, "sized", "newcomer")
    assert not temp.exists()
    assert cache.artifact_path(victim.cache_key()).read_bytes() == b"s" * 300
    assert cache.artifact_path(incoming.cache_key()).is_file() is False


def test_a_publish_that_cannot_touch_its_directory_cleans_the_incoming_temp(
        tmp_path, monkeypatch):
    """mkdir and enumeration failures translate, and never leave the build."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"master")
    identity = SourceIdentity.for_source(source, "remux")
    temp = write_temp(cache, b"b" * 100)
    real_mkdir = Path.mkdir

    def refusing_mkdir(self, *args, **kwargs):
        if self == cache.cache_dir:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", refusing_mkdir)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    assert excinfo.value.code == "disk_full"
    assert_no_path_leak(excinfo.value, "master")
    monkeypatch.undo()
    assert not temp.exists()

    temp2 = write_temp(cache, b"b" * 100)
    real_glob = Path.glob

    def refusing_glob(self, *args, **kwargs):
        if self == cache.cache_dir:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_glob(self, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", refusing_glob)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, temp2,
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert_no_path_leak(excinfo.value, "master")
    assert not temp2.exists()
    assert list(cache.cache_dir.glob("*.mp4")) == []


# ----------------------------------------- review round 2 regressions (fs failures)


def test_a_temp_build_that_cannot_be_created_is_disk_full(tmp_path, monkeypatch):
    """mkstemp lives outside prepare's try-blocks; it must still sanitize ENOSPC."""
    made = build(tmp_path)

    def refusing_mkstemp(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device: /tmp/cached/here")

    monkeypatch.setattr(tempfile, "mkstemp", refusing_mkstemp)
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert_no_path_leak(excinfo.value, "grand-final", "playback-cache", "No space")
    assert made.runner.commands == []
    assert list(made.cache_dir.glob("*")) == []


def test_an_unusable_cache_directory_is_a_sanitized_preparation_failed(tmp_path):
    blocker = tmp_path / "playback-cache"
    blocker.write_bytes(b"not-a-directory")
    made = build(tmp_path, cache_dir=blocker)
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    assert excinfo.value.code == "preparation_failed"
    assert excinfo.value.status == 500
    assert_no_path_leak(excinfo.value, "playback-cache", "grand-final")
    assert made.runner.commands == []
    assert blocker.read_bytes() == b"not-a-directory"


def test_an_enumeration_failure_after_a_build_is_a_sanitized_disk_full(tmp_path,
                                                                       monkeypatch):
    made = build(tmp_path)
    real_glob = Path.glob

    def refusing_glob(self, *args, **kwargs):
        if self == made.cache.cache_dir:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_glob(self, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", refusing_glob)
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert_no_path_leak(excinfo.value, "grand-final", "playback-cache")
    assert len(made.runner.commands) == 1, "the build ran; the publication did not"
    assert list(made.cache_dir.glob("*")) == []


def test_a_mkdir_failure_after_a_build_is_translated_and_cleans_the_build(
        tmp_path, monkeypatch):
    made = build(tmp_path)
    real_mkdir = Path.mkdir
    mkdir_calls = {"n": 0}

    def second_mkdir_fails(self, *args, **kwargs):
        if self == made.cache.cache_dir:
            mkdir_calls["n"] += 1
            if mkdir_calls["n"] == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", second_mkdir_fails)
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert_no_path_leak(excinfo.value, "grand-final", "playback-cache")
    assert len(made.runner.commands) == 1
    assert list(made.cache_dir.glob("*")) == []


def test_a_failing_temp_stat_at_publication_is_translated(tmp_path, monkeypatch):
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"master")
    identity = SourceIdentity.for_source(source, "remux")
    temp = write_temp(cache, b"b" * 10)
    real_stat = Path.stat

    def refusing_stat(self, *args, **kwargs):
        if self == temp:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", refusing_stat)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert not temp.exists()


# ------------------------------------- review round 2 regressions (remux timestamps)


def test_a_nonzero_origin_remux_maps_the_measured_output_origin(tmp_path):
    """Finding 2: the mapping's preview origin is the built file's own start.

    The source reports 12.5 s; the reordered artifact reports 1.5 s (the decode
    floor at zero still leaves the first presented frame later than the first
    decoded one). The mapping must say 1.5, because that is what the finished
    file says, not what the command's flags imply.
    """
    source_probe = dataclasses.replace(DEFAULT_PROBE, start_time=12.5)
    artifact_probe = dataclasses.replace(
        make_probe(container="mp4"), start_time=1.5)
    artifact_dir = tmp_path / "playback-cache"
    probed = []

    def prober(path):
        probed.append(path)
        return source_probe if path.parent != artifact_dir else artifact_probe

    made = build(tmp_path, prober=prober)
    prepared = made.service.prepare(made.grant_id)
    assert prepared.strategy == "remux"

    command = made.runner.commands[-1]
    assert "-copyts" not in command, \
        "a copied DTS origin would fight the decode floor"
    index = command.index("-avoid_negative_ts")
    assert command[index + 1] == "make_zero"
    assert command[command.index("-c") + 1] == "copy"

    assert probed[0] == prepared.original_source_path
    assert probed[1].parent == artifact_dir and probed[1].suffix == ".tmp", \
        "the finished build is probed before it is published, not after"

    mapping = prepared.time_mapping
    assert mapping.source_start_time == pytest.approx(12.5)
    assert mapping.preview_start_time == pytest.approx(1.5), \
        "the origin comes from measuring the artifact, never from the argv"
    assert mapping.preview_to_source(1.5) == pytest.approx(12.5)
    assert mapping.source_to_preview(6012.5) == pytest.approx(6001.5)
    assert mapping.preview_to_source(
        mapping.source_to_preview(6012.5)
    ) == pytest.approx(6012.5)

    meta = json.loads(
        (made.cache_dir / (prepared.cache_key + ".meta.json"))
        .read_text(encoding="utf-8")
    )
    assert meta["mapping"]["preview_start_time"] == pytest.approx(1.5)
    assert meta["mapping"]["source_start_time"] == pytest.approx(12.5)

    probed.clear()
    cached = made.service.prepare(made.grant_id)
    assert cached.cached is True
    assert cached.time_mapping == mapping
    assert probed == [prepared.original_source_path], \
        "a hit with its sidecar reads the persisted origin and probes nothing else"
    assert len(made.runner.commands) == 1, "a hit rebuilds nothing"

    (made.cache_dir / (prepared.cache_key + ".meta.json")).unlink()
    probed.clear()
    remeasured = made.service.prepare(made.grant_id)
    assert remeasured.cached is True
    assert remeasured.time_mapping == mapping
    assert probed == [prepared.original_source_path, cached.playback_path], \
        "a missing sidecar is replaced by measuring the artifact, never by a zero"
    assert len(made.runner.commands) == 1


def test_a_nonzero_origin_direct_playback_maps_to_itself(tmp_path):
    made = build(tmp_path, name="vod.mp4",
                 probe_value=make_probe(container="mp4", start_time=12.5))
    prepared = made.service.prepare(made.grant_id)
    assert prepared.strategy == "direct"
    mapping = prepared.time_mapping
    assert mapping.source_start_time == pytest.approx(12.5)
    assert mapping.preview_start_time == pytest.approx(12.5), \
        "the direct artifact is the source file; its own origin is the source origin"
    assert mapping.preview_to_source(300.0) == pytest.approx(300.0)
    assert mapping.source_to_preview(300.0) == pytest.approx(300.0)


# ------------------------------- review round 5 regressions (proven reclaim)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (OSError(errno.ENOSPC, "No space left on device"), "disk_full"),
        (PermissionError(errno.EACCES, "Permission denied"), "preparation_failed"),
    ],
)
def test_a_refused_reclaim_of_the_newest_victim_restores_every_older_one(
        tmp_path, monkeypatch, error, code):
    """Review round 5, finding 1: releases run newest-victim-first after every
    staged name was proven by a same-inode probe, so a refused unlink arrives
    while every older victim is still intact - the sequential loss path (A
    destroyed, B refused) must not exist."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    older_source = tmp_path / "older.mkv"
    older_source.write_bytes(b"1")
    newer_source = tmp_path / "newer.mkv"
    newer_source.write_bytes(b"2")
    older = SourceIdentity.for_source(older_source, "remux")
    newer = SourceIdentity.for_source(newer_source, "remux")
    cache.publish(older, write_temp(cache, b"a" * 400),
                  mapping=SourceTimeMapping(0.0, original_source_path=older_source))
    cache.publish(newer, write_temp(cache, b"b" * 400),
                  mapping=SourceTimeMapping(0.0, original_source_path=newer_source))

    incoming_source = tmp_path / "incoming.mkv"
    incoming_source.write_bytes(b"3")
    incoming = SourceIdentity.for_source(incoming_source, "remux")
    temp = write_temp(cache, b"i" * 700)
    newer_key = newer.cache_key()
    real_unlink = Path.unlink

    def refuse_newest_staged(self, *args, **kwargs):
        if self.name.startswith(newer_key + ".evict-"):
            raise error
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_newest_staged)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(incoming, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=incoming_source))
    monkeypatch.undo()
    assert excinfo.value.code == code
    assert_no_path_leak(excinfo.value, "older", "newer", "incoming")
    for identity, payload in ((older, b"a" * 400), (newer, b"b" * 400)):
        artifact = cache.artifact_path(identity.cache_key())
        assert artifact.is_file() and artifact.read_bytes() == payload, \
            "a refused publication must destroy no victim, not even an earlier one"
        meta = cache.cache_dir / (identity.cache_key() + ".meta.json")
        assert meta.is_file()
        assert json.loads(meta.read_text(encoding="utf-8"))["artifact_bytes"] == 400
    assert cache.artifact_path(incoming.cache_key()).is_file() is False
    assert (cache.cache_dir / (incoming.cache_key() + ".meta.json")).is_file() is False
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.total_bytes() == 800


def test_a_refused_probe_shields_every_victim_from_the_reclaim(tmp_path, monkeypatch):
    """The probe is the same unlink the reclaim is about to attempt, on the
    same inode in the same directory: a refusal it detects costs nothing but
    the attempt, and its leaked name stays swept and budget-counted debris."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    older_source = tmp_path / "older.mkv"
    older_source.write_bytes(b"1")
    newer_source = tmp_path / "newer.mkv"
    newer_source.write_bytes(b"2")
    older = SourceIdentity.for_source(older_source, "remux")
    newer = SourceIdentity.for_source(newer_source, "remux")
    cache.publish(older, write_temp(cache, b"a" * 400),
                  mapping=SourceTimeMapping(0.0, original_source_path=older_source))
    cache.publish(newer, write_temp(cache, b"b" * 400),
                  mapping=SourceTimeMapping(0.0, original_source_path=newer_source))

    older_key = older.cache_key()
    real_unlink = Path.unlink

    def refuse_older_probes(self, *args, **kwargs):
        if self.name.startswith(older_key + ".probe-"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_older_probes)
    incoming_source = tmp_path / "incoming.mkv"
    incoming_source.write_bytes(b"3")
    incoming = SourceIdentity.for_source(incoming_source, "remux")
    temp = write_temp(cache, b"i" * 700)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(incoming, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=incoming_source))
    monkeypatch.undo()
    assert excinfo.value.code == "preparation_failed"
    for identity, payload in ((older, b"a" * 400), (newer, b"b" * 400)):
        artifact = cache.artifact_path(identity.cache_key())
        assert artifact.is_file() and artifact.read_bytes() == payload, \
            "a refusal proven at probe time must destroy nothing"
        assert (cache.cache_dir / (identity.cache_key() + ".meta.json")).is_file()
    assert cache.artifact_path(incoming.cache_key()).is_file() is False
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.evict-*.tmp")) == []
    assert cache.purge_incomplete() == 1  # the leaked probe, swept
    assert cache.total_bytes() == 800


def test_a_same_key_replacement_refused_at_reclaim_restores_the_prior_final(
        tmp_path, monkeypatch):
    """Review round 5: a replacement is staged, never silently overwritten, so
    a refused reclaim hands the prior artifact AND its sidecar back whole."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    bystander_source = tmp_path / "bystander.mkv"
    bystander_source.write_bytes(b"v")
    bystander = SourceIdentity.for_source(bystander_source, "remux")
    source = tmp_path / "master.mkv"
    source.write_bytes(b"m")
    identity = SourceIdentity.for_source(source, "remux")
    key = identity.cache_key()
    cache.publish(bystander, write_temp(cache, b"v" * 400),
                  mapping=SourceTimeMapping(0.0,
                                            original_source_path=bystander_source))
    cache.publish(identity, write_temp(cache, b"w1" * 200),
                  mapping=SourceTimeMapping(0.0, original_source_path=source))
    artifact = cache.artifact_path(key)
    prior_bytes = artifact.read_bytes()
    prior_meta = (cache.cache_dir / (key + ".meta.json")).read_text(encoding="utf-8")

    bystander_key = bystander.cache_key()
    real_unlink = Path.unlink

    def refuse_victim_staged(self, *args, **kwargs):
        if self.name.startswith(bystander_key + ".evict-"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse_victim_staged)
    temp = write_temp(cache, b"w2" * 385)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert artifact.read_bytes() == prior_bytes, \
        "the prior final must be restored, not the refused replacement's bytes"
    assert (cache.cache_dir / (key + ".meta.json")).read_text(
        encoding="utf-8") == prior_meta, "the old sidecar bytes must survive the retry"
    bystander_artifact = cache.artifact_path(bystander_key)
    assert bystander_artifact.is_file()
    assert bystander_artifact.read_bytes() == b"v" * 400
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.total_bytes() == 800


def _patch_metadata_writes(monkeypatch, error):
    """Make every staged-sidecar ``write_text`` fail; other writes pass through.

    The predicate matches the ``<key>.meta-<n>.tmp`` staged name, so the only
    metadata write it can hit is a publication's own sidecar, never a fixture.
    """
    real_write_text = Path.write_text

    def refusing(self, *args, **kwargs):
        if ".meta-" in self.name:
            raise error
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refusing)


def test_metadata_enospc_refuses_the_publish_before_anything_is_destroyed(
        tmp_path, monkeypatch):
    """Review round 5, finding 2: the sidecar joins the transaction before the
    commit, so its ENOSPC is the contract's disk_full - not a swallowed
    warning after an irreversible eviction."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    victim_source = tmp_path / "victim.mkv"
    victim_source.write_bytes(b"v")
    victim = SourceIdentity.for_source(victim_source, "remux")
    cache.publish(victim, write_temp(cache, b"v" * 700),
                  mapping=SourceTimeMapping(0.0, original_source_path=victim_source))
    victim_artifact = cache.artifact_path(victim.cache_key())
    victim_meta = cache.cache_dir / (victim.cache_key() + ".meta.json")
    prior_bytes = victim_artifact.read_bytes()
    prior_meta = victim_meta.read_text(encoding="utf-8")

    _patch_metadata_writes(monkeypatch, OSError(errno.ENOSPC,
                                                "No space left on device"))
    incoming_source = tmp_path / "incoming.mkv"
    incoming_source.write_bytes(b"i")
    incoming = SourceIdentity.for_source(incoming_source, "remux")
    temp = write_temp(cache, b"n" * 500)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(incoming, temp,
                      mapping=SourceTimeMapping(0.0,
                                                original_source_path=incoming_source))
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert_no_path_leak(excinfo.value, "victim", "incoming")
    assert victim_artifact.is_file() and victim_artifact.read_bytes() == prior_bytes, \
        "metadata failure must arrive while the eviction can still go back"
    assert victim_meta.read_text(encoding="utf-8") == prior_meta
    assert cache.artifact_path(incoming.cache_key()).is_file() is False
    assert (cache.cache_dir / (incoming.cache_key() + ".meta.json")).is_file() is False
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == [], \
        "no partial incoming metadata survives the abort"
    assert cache.total_bytes() == 700


def test_a_same_key_metadata_failure_keeps_both_original_files(tmp_path, monkeypatch):
    """A same-key retry refused at metadata moves neither artifact nor sidecar
    bytes, and leaves no partial file of either generation."""
    cache = PlaybackCache(tmp_path / "cache", max_bytes=1000)
    source = tmp_path / "master.mkv"
    source.write_bytes(b"m")
    identity = SourceIdentity.for_source(source, "remux")
    key = identity.cache_key()
    cache.publish(identity, write_temp(cache, b"s" * 300),
                  mapping=SourceTimeMapping(0.0, original_source_path=source))
    artifact = cache.artifact_path(key)
    meta = cache.cache_dir / (key + ".meta.json")
    prior_bytes = artifact.read_bytes()
    prior_meta = meta.read_text(encoding="utf-8")

    _patch_metadata_writes(monkeypatch, OSError(errno.ENOSPC,
                                                "No space left on device"))
    temp = write_temp(cache, b"t" * 320)
    with pytest.raises(PlaybackError) as excinfo:
        cache.publish(identity, temp,
                      mapping=SourceTimeMapping(0.0, original_source_path=source))
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert artifact.read_bytes() == prior_bytes
    assert meta.read_text(encoding="utf-8") == prior_meta
    assert not temp.exists()
    assert list(cache.cache_dir.glob("*.tmp")) == []
    assert cache.total_bytes() == 300


def test_a_metadata_write_failure_in_prepare_is_a_sanitized_disk_full(tmp_path,
                                                                      monkeypatch):
    """Service level: the build ran, the transaction refused at metadata, and
    the cache directory ends exactly as empty as it started."""
    made = build(tmp_path)
    _patch_metadata_writes(monkeypatch, OSError(errno.ENOSPC,
                                                "No space left on device"))
    with pytest.raises(PlaybackError) as excinfo:
        made.service.prepare(made.grant_id)
    monkeypatch.undo()
    assert excinfo.value.code == "disk_full"
    assert excinfo.value.status == 507
    assert_no_path_leak(excinfo.value, "grand-final", "playback-cache")
    assert len(made.runner.commands) == 1, "the build ran; the publication did not"
    assert list(made.cache_dir.glob("*")) == []


# ------------------------------------------------------------------ headless imports


def _run_blocked(body: str, blocked: tuple[str, ...]) -> subprocess.CompletedProcess:
    source = """
import sys


class _DependencyBlocker:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)
        self._prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/runtime/test_playback.py: " + name)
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


def test_the_playback_module_imports_with_gui_dependencies_blocked():
    _assert_ok(
        _run_blocked(
            "import importlib\n"
            "module = importlib.import_module('tekken_vod_helper.runtime.playback')\n"
            "probe = module.MediaProbe(container='mp4', video_codec='h264',\n"
            "                           audio_codec='aac', duration=1.0)\n"
            "assert module.choose_playback_strategy(probe).strategy == 'direct'\n"
            "assert module.PlaybackError and module.PlaybackCache\n"
            "assert module.PlaybackService and module.PreparedPlayback\n"
            "assert module.SourceIdentity and module.SourceTimeMapping\n"
            "assert module.probe_media_with_runner\n"
            "print('OK')\n",
            BLOCKED_GUI,
        )
    )


def test_the_playback_service_runs_a_direct_prepare_with_the_web_layer_blocked(
        tmp_path):
    body = (
        "import importlib, sys, tempfile\n"
        "from pathlib import Path\n"
        "pb = importlib.import_module('tekken_vod_helper.runtime.playback')\n"
        "pkg = importlib.import_module('tekken_vod_helper.runtime')\n"
        "assert pkg.PlaybackService is pb.PlaybackService\n"
        "files = importlib.import_module('tekken_vod_helper.services.files')\n"
        "with tempfile.TemporaryDirectory(dir=%r) as raw:\n"
        "    root = Path(raw) / 'videos'\n"
        "    root.mkdir()\n"
        "    media = root / 'clip.mp4'\n"
        "    media.write_bytes(b'motion pictures')\n"
        "    grants = files.FileGrants([root])\n"
        "    grant = grants.register(grants.roots()[0].root_id, 'clip.mp4')\n"
        "    cache = pb.PlaybackCache(Path(raw) / 'cache', max_bytes=4096)\n"
        "    probe = pb.MediaProbe(container='mov,mp4,m4a,3gp,3g2,mj2',\n"
        "                          video_codec='h264', audio_codec='aac',\n"
        "                          duration=2.0)\n"
        "    service = pb.PlaybackService(grants, cache,\n"
        "                                 prober=lambda path: probe)\n"
        "    prepared = service.prepare(grant.grant_id)\n"
        "    assert prepared.strategy == 'direct', prepared.strategy\n"
        "    assert prepared.playback_path == media.resolve()\n"
        "    assert not (Path(raw) / 'cache').exists()\n"
        "assert 'tekken_vod_helper.app' not in sys.modules, sorted(\n"
        "    name for name in sys.modules if name.startswith('tekken_vod_helper'))\n"
        "assert not [name for name in sys.modules if name in %r], sorted(sys.modules)\n"
        "print('OK')\n"
        % (str(tmp_path), list(BLOCKED_WEB) + list(BLOCKED_GUI))
    )
    _assert_ok(_run_blocked(body, BLOCKED_WEB))
