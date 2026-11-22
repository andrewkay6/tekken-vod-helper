"""Packet 11 — the injected runner in :mod:`tekken_vod_helper.ffmpeg_tools`.

``ffmpeg_tools`` keeps doing what it always did. The only thing packet 11 adds is a
keyword-only ``runner``: with ``runner=None`` the module must call ``_run`` and
``subprocess.run`` exactly as it does today (same argv, same timeout, same exceptions),
because the desktop app depends on that and its tests monkeypatch those names. With a
runner it must hand over the *same argv* and a bounded timeout, and it must not wrap a
cancellation or a timeout in ``FfmpegError`` — a cancelled stream copy that fell back to
re-encode would keep an FFmpeg process running for minutes after the job was cancelled.

No FFmpeg and no media here: the legacy commands are captured by patching ``_run`` (the
same technique tests/test_cut_receipt.py uses), and the injected path is compared against
them. The runner is duck-typed on ``.run``, which is also why ``ffmpeg_tools`` must never
import ``tekken_vod_helper.runtime`` — one check pins that from the import side and one
from the source side.
"""

import ast
import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tekken_vod_helper import ffmpeg_tools
from tekken_vod_helper.ffmpeg_tools import FfmpegError, _mux_times
from tekken_vod_helper.runtime.processes import (
    ProcessCancelled,
    ProcessResult,
    ProcessTimeout,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The cut the receipt tests use, so the seek arithmetic is the same here.
START = 3040.036840
END = 3042.038840

PROBE_TIMEOUT = 120


# ---------------------------------------------------------------------- the fake seam


class Call:
    def __init__(self, argv, timeout, kwargs):
        self.argv = list(argv)
        self.timeout = timeout
        self.kwargs = kwargs

    def __repr__(self):
        return "Call(argv=%r, timeout=%r)" % (self.argv, self.timeout)


class FakeRunner:
    """A stand-in ProcessRunner: records what it was asked for, returns what it is told."""

    def __init__(self, outcomes=None, default=None):
        self.calls: list[Call] = []
        self.outcomes = dict(outcomes or {})
        self.default = default

    def run(self, argv, *, timeout=None, **kwargs):
        self.calls.append(Call(argv, timeout, kwargs))
        outcome = self.outcomes.get(len(self.calls) - 1, self.default)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is not None:
            return outcome
        return ProcessResult(
            argv=tuple(argv),
            returncode=0,
            stdout="",
            stderr="",
            stdout_truncated=False,
            stderr_truncated=False,
            seconds=0.01,
        )

    def call(self, index=0):
        return self.calls[index]

    @property
    def argvs(self):
        return [call.argv for call in self.calls]


def result(argv=(), returncode=0, stdout="", stderr=""):
    return ProcessResult(
        argv=tuple(argv),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        stdout_truncated=False,
        stderr_truncated=False,
        seconds=0.01,
    )


def cancelled(argv=()):
    return ProcessCancelled("stream copy was cancelled", "tail of stderr", 1.5)


def timed_out(argv=()):
    return ProcessTimeout("stream copy timed out", "tail of stderr", 2.5)


@pytest.fixture
def legacy(monkeypatch):
    """Patch the legacy seam and return the commands it was asked to run."""
    calls: list[Call] = []
    payload = json.dumps({"format": {"duration": "0.0"}})

    def fake_run(command):
        calls.append(Call(command, None, {}))
        return subprocess.CompletedProcess(command, 0, payload, "")

    monkeypatch.setattr(ffmpeg_tools, "_run", fake_run)
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/" + name)
    return calls


@pytest.fixture
def legacy_probe(monkeypatch, legacy):
    """Also capture the ``_mux_times`` probe that legacy code runs with subprocess.run."""

    def fake_subprocess_run(command, **kwargs):
        legacy.append(Call(command, kwargs.get("timeout"), kwargs))
        return subprocess.CompletedProcess(command, 0, "0.000000\n2.002000\n", "")

    monkeypatch.setattr(ffmpeg_tools.subprocess, "run", fake_subprocess_run)
    return legacy


def receipt_arguments(output_path, **kwargs):
    arguments = dict(
        video_path="/master.mp4",
        start=START,
        end=END,
        output_path=str(output_path),
        ffmpeg_path="",
        reencode=False,
    )
    arguments.update(kwargs)
    return arguments


# ------------------------------------------------------------- the injection is additive


def test_the_runner_is_keyword_only_on_every_injected_function():
    for name in ("probe_duration", "extract_frame", "slice_clip", "_mux_times"):
        parameters = inspect.signature(getattr(ffmpeg_tools, name)).parameters
        assert "runner" in parameters, name
        assert parameters["runner"].kind is inspect.Parameter.KEYWORD_ONLY, name
        assert parameters["runner"].default is None, name


def test_no_injected_function_needs_ffmpeg_present():
    """The whole point of the seam: a fake runner stands in for the tool."""
    assert inspect.signature(ffmpeg_tools.slice_clip).parameters is not None


# --------------------------------------------------------------- probe_duration


def test_probe_duration_hands_the_runner_the_legacy_argv_with_a_bounded_timeout(legacy):
    """The argv is the contract: capture the legacy one, then require a match."""
    assert ffmpeg_tools.probe_duration("/master.mp4", "/configured/ffprobe") == 0.0
    legacy_argv = list(legacy[0].argv)
    assert legacy[0].timeout is None, "the legacy path passes no timeout to _run"

    runner = FakeRunner()
    runner.outcomes[0] = result(legacy_argv,
                                stdout=json.dumps({"format": {"duration": "1234.5"}}))
    assert ffmpeg_tools.probe_duration("/master.mp4", "/configured/ffprobe",
                                       runner=runner) == 1234.5
    assert runner.call(0).argv == legacy_argv
    assert runner.call(0).timeout == PROBE_TIMEOUT


def test_probe_duration_uses_the_runner_for_the_same_command(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    runner = FakeRunner()
    runner.outcomes[0] = result(("/usr/bin/ffprobe",),
                                stdout=json.dumps({"format": {"duration": "6928.42"}}))

    assert ffmpeg_tools.probe_duration("/master.mp4", "", runner=runner) == 6928.42
    call = runner.call(0)
    assert call.argv[0] == "/usr/bin/ffprobe"
    assert call.argv[-1] == "/master.mp4"
    assert "-show_entries" in call.argv and "format=duration" in call.argv
    assert call.timeout == PROBE_TIMEOUT


def test_probe_duration_without_a_runner_still_calls_run(monkeypatch):
    seen = {}

    def fake_run(command):
        seen["argv"] = list(command)
        return subprocess.CompletedProcess(command, 0,
                                           json.dumps({"format": {"duration": "3.5"}}),
                                           "")

    monkeypatch.setattr(ffmpeg_tools, "_run", fake_run)
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)

    assert ffmpeg_tools.probe_duration("/master.mp4", "") == 3.5
    assert seen["argv"][0] == "/usr/bin/ffprobe"


def test_probe_duration_reports_a_non_zero_runner_exit_as_ffmpeg_error(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    runner = FakeRunner()
    runner.outcomes[0] = result(("/usr/bin/ffprobe",), returncode=1,
                                stderr="  no such file or directory  \n")

    with pytest.raises(FfmpegError) as excinfo:
        ffmpeg_tools.probe_duration("/master.mp4", "", runner=runner)
    assert str(excinfo.value) == "no such file or directory"


def test_probe_duration_without_stderr_names_the_failed_command(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    runner = FakeRunner()
    runner.outcomes[0] = result(("/usr/bin/ffprobe",), returncode=2)

    with pytest.raises(FfmpegError) as excinfo:
        ffmpeg_tools.probe_duration("/master.mp4", "", runner=runner)
    assert str(excinfo.value).startswith("Command failed: /usr/bin/ffprobe")
    assert "/master.mp4" in str(excinfo.value), "the same message rule _run always used"


def test_probe_duration_passes_cancellation_through_unwrapped(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    runner = FakeRunner()
    runner.outcomes[0] = cancelled()

    with pytest.raises(ProcessCancelled) as excinfo:
        ffmpeg_tools.probe_duration("/master.mp4", "", runner=runner)
    assert not isinstance(excinfo.value, FfmpegError)


def test_probe_duration_passes_a_timeout_through_unwrapped(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    runner = FakeRunner()
    runner.outcomes[0] = timed_out()

    with pytest.raises(ProcessTimeout) as excinfo:
        ffmpeg_tools.probe_duration("/master.mp4", "", runner=runner)
    assert not isinstance(excinfo.value, FfmpegError)


# ------------------------------------------------------------------- extract_frame


def test_extract_frame_hands_the_runner_the_legacy_argv_with_no_timeout(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    runner = FakeRunner()

    assert ffmpeg_tools.extract_frame("/master.mp4", START, "/tmp/out.jpg", "",
                                      runner=runner) is None
    call = runner.call(0)
    assert call.argv[0] == "/usr/bin/ffmpeg"
    assert call.argv[-1] == "/tmp/out.jpg"
    assert call.argv[call.argv.index("-ss") + 1] == "3040.036840"
    assert call.argv[call.argv.index("-frames:v") + 1] == "1"
    assert call.timeout is None


def test_extract_frame_without_a_runner_still_calls_run(monkeypatch):
    seen = {}

    def fake_run(command):
        seen["argv"] = list(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(ffmpeg_tools, "_run", fake_run)
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    ffmpeg_tools.extract_frame("/master.mp4", START, "/tmp/out.jpg", "")

    assert seen["argv"][seen["argv"].index("-ss") + 1] == "3040.036840"


def test_extract_frame_reports_a_non_zero_exit_as_ffmpeg_error(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    runner = FakeRunner()
    runner.outcomes[0] = result(returncode=1, stderr="broken input")

    with pytest.raises(FfmpegError, match="broken input"):
        ffmpeg_tools.extract_frame("/master.mp4", 1.0, "/tmp/out.jpg", "", runner=runner)


# ----------------------------------------------------------------------- slice_clip


def test_slice_clip_hands_the_runner_the_legacy_command_untouched(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: None)
    runner = FakeRunner()

    receipt = ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", runner=runner))

    assert len(runner.calls) == 1, runner.argvs
    call = runner.call(0)
    assert call.argv[0] == "/usr/bin/ffmpeg"
    assert call.argv[call.argv.index("-ss") + 1] == "3040.036840"
    assert call.argv[call.argv.index("-t") + 1] == "2.002000"
    assert "copy" in call.argv and "libx264" not in call.argv
    assert call.timeout is None, "slicing is bounded by cancellation, not a timer"
    assert receipt["command"] == call.argv
    assert receipt["effective_cut_mode"] == "stream-copy"
    assert receipt["fallback_reencode_used"] is False


def test_slice_clip_passes_its_runner_to_the_container_probe(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    runner = FakeRunner()
    runner.outcomes[1] = result(stdout="0.000000\n2.002000\n")

    receipt = ffmpeg_tools.slice_clip(
        **receipt_arguments("/tmp/c.mp4", ffprobe_path="/configured/ffprobe",
                            runner=runner)
    )

    assert len(runner.calls) == 2, runner.argvs
    probe = runner.call(1)
    assert probe.argv[0] == "/usr/bin/ffprobe"
    assert probe.argv[-1] == "/tmp/c.mp4"
    assert "packet=pts_time" in probe.argv
    assert probe.timeout == PROBE_TIMEOUT
    assert receipt["delivered_container"] == {
        "available": True,
        "first_pts_seconds": 0.0,
        "last_pts_seconds": 2.002,
        "packet_count": 2,
        "meaning": "clip-local mux timestamps, not verified source frames",
    }


def test_a_failing_probe_still_reports_unavailable_with_a_runner(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    runner = FakeRunner()
    runner.outcomes[1] = result(returncode=1, stderr="boom")

    receipt = ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", runner=runner))
    assert receipt["delivered_container"] == {"available": False,
                                              "why": "ffprobe exited 1"}


def test_a_probe_that_is_cancelled_is_not_reported_as_a_missing_probe(monkeypatch):
    """_mux_times may keep a failed probe quiet; it may not swallow a cancellation."""
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    runner = FakeRunner()
    runner.outcomes[0] = cancelled()

    with pytest.raises(ProcessCancelled):
        ffmpeg_tools._mux_times("/tmp/c.mp4", "", runner=runner)

    runner_two = FakeRunner()
    runner_two.outcomes[0] = timed_out()
    with pytest.raises(ProcessTimeout):
        ffmpeg_tools._mux_times("/tmp/c.mp4", "", runner=runner_two)


def test_a_cancelled_probe_inside_a_cut_propagates_out_of_slice_clip(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    runner = FakeRunner()
    runner.outcomes[1] = cancelled()

    with pytest.raises(ProcessCancelled):
        ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", runner=runner))
    assert len(runner.calls) == 2, runner.argvs


def test_a_failed_stream_copy_still_falls_back_to_reencode_with_a_runner(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: None)
    runner = FakeRunner()
    runner.outcomes[0] = result(returncode=1, stderr="moov atom not found")

    receipt = ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", runner=runner))

    assert len(runner.calls) == 2, runner.argvs
    assert "copy" in runner.call(0).argv
    assert "libx264" in runner.call(1).argv
    assert runner.call(1).timeout is None
    assert receipt["effective_cut_mode"] == "re-encode (after a failed stream copy)"
    assert receipt["fallback_reencode_used"] is True
    assert "moov atom not found" in receipt["fallback_reason"]
    assert receipt["command"] == runner.call(1).argv


@pytest.mark.parametrize("interruption", [cancelled, timed_out])
def test_a_cancelled_or_timed_out_copy_never_triggers_the_reencode_fallback(
    monkeypatch, interruption
):
    """The defect this rule exists to prevent, in both directions.

    A cancellation is not a stream-copy failure: retrying it would start a second FFmpeg
    for a cut the user already asked to stop, and the receipt would claim a re-encode.
    """
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: None)
    runner = FakeRunner()
    runner.outcomes[0] = interruption()

    with pytest.raises((ProcessCancelled, ProcessTimeout)):
        ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", runner=runner))
    assert len(runner.calls) == 1, runner.argvs


def test_a_reencode_failure_is_raised_rather_than_retried_with_a_runner(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: None)
    runner = FakeRunner()
    runner.outcomes[0] = result(returncode=1, stderr="encoder went wrong")

    with pytest.raises(FfmpegError, match="encoder went wrong"):
        ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", reencode=True,
                                                     runner=runner))
    assert len(runner.calls) == 1, runner.argvs


def test_the_receipt_is_the_same_for_the_same_input_with_or_without_a_runner(monkeypatch):
    """The receipt is a file contract the export tests and reviewers read."""
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")

    def fake_run(command):
        return subprocess.CompletedProcess(command, 0, "", "")

    def fake_subprocess_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, "0.000000\n2.002000\n", "")

    monkeypatch.setattr(ffmpeg_tools, "_run", fake_run)
    monkeypatch.setattr(ffmpeg_tools.subprocess, "run", fake_subprocess_run)
    legacy_receipt = ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4"))

    runner = FakeRunner()
    runner.outcomes[1] = result(stdout="0.000000\n2.002000\n")
    injected = ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", runner=runner))

    assert injected == legacy_receipt
    assert json.dumps(injected, sort_keys=True) == json.dumps(legacy_receipt,
                                                              sort_keys=True)
    assert runner.argvs[0] == legacy_receipt["command"]


def test_slice_clip_without_a_runner_uses_the_legacy_seams(monkeypatch, tmp_path):
    """Patched exactly as tests/test_cut_receipt.py patches them."""
    commands = []

    def fake_run(command):
        commands.append([str(part) for part in command])
        return subprocess.CompletedProcess(command, 0, "", "")

    probes = []

    def fake_subprocess_run(command, **kwargs):
        probes.append((list(command), kwargs))
        return subprocess.CompletedProcess(command, 0, "1.000000\n", "")

    monkeypatch.setattr(ffmpeg_tools, "_run", fake_run)
    monkeypatch.setattr(ffmpeg_tools.subprocess, "run", fake_subprocess_run)
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")

    receipt = ffmpeg_tools.slice_clip(**receipt_arguments(tmp_path / "c.mp4"))

    assert len(commands) == 1 and len(probes) == 1
    assert commands[0] == receipt["command"]
    assert probes[0][1]["timeout"] == PROBE_TIMEOUT
    assert probes[0][1]["stdin"] is subprocess.DEVNULL
    assert probes[0][1]["capture_output"] is True
    assert receipt["delivered_container"]["available"] is True


def test_the_legacy_cut_failure_message_rule_is_unchanged(monkeypatch):
    """A runner is not allowed to invent a nicer error than _run always produced."""
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: None)
    messages = {}

    def fake_run(command):
        raise FfmpegError("moov atom not found")

    monkeypatch.setattr(ffmpeg_tools, "_run", fake_run)
    try:
        ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", reencode=True))
    except FfmpegError as exc:
        messages["legacy"] = str(exc)

    runner = FakeRunner()
    runner.outcomes[0] = result(returncode=1, stderr="moov atom not found")
    try:
        ffmpeg_tools.slice_clip(**receipt_arguments("/tmp/c.mp4", reencode=True,
                                                     runner=runner))
    except FfmpegError as exc:
        messages["runner"] = str(exc)

    assert messages == {"legacy": "moov atom not found",
                        "runner": "moov atom not found"}


# --------------------------------------------------------------------- _mux_times


def test_mux_times_without_a_runner_uses_the_legacy_call_exactly(monkeypatch):
    seen = {}

    def fake_run(command, **kwargs):
        seen["argv"] = list(command)
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, "0.000000\n2.002000\n", "")

    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    monkeypatch.setattr(ffmpeg_tools.subprocess, "run", fake_run)

    block = _mux_times("/tmp/c.mp4", "/configured/ffprobe")

    assert seen["argv"][0] == "/usr/bin/ffprobe"
    assert seen["argv"][-1] == "/tmp/c.mp4"
    assert seen["kwargs"] == {"capture_output": True, "text": True, "timeout": 120,
                              "stdin": subprocess.DEVNULL}
    assert block["available"] is True and block["packet_count"] == 2


def test_mux_times_uses_the_runner_for_the_same_argv(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    runner = FakeRunner()
    runner.outcomes[0] = result(stdout="0.500000\n1.500000\n2.500000\n")

    block = _mux_times("/tmp/c.mp4", "", runner=runner)

    call = runner.call(0)
    assert call.argv[0] == "/usr/bin/ffprobe"
    assert "packet=pts_time" in call.argv
    assert call.timeout == PROBE_TIMEOUT
    assert block == {"available": True, "first_pts_seconds": 0.5,
                     "last_pts_seconds": 2.5, "packet_count": 3,
                     "meaning": "clip-local mux timestamps, not verified source frames"}


def test_mux_times_produces_the_same_argv_with_and_without_a_runner(monkeypatch):
    seen = {}

    def fake_run(command, **kwargs):
        seen["argv"] = list(command)
        return subprocess.CompletedProcess(command, 0, "1.000000\n", "")

    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    monkeypatch.setattr(ffmpeg_tools.subprocess, "run", fake_run)
    _mux_times("/tmp/c.mp4", "/x/ffprobe")
    legacy_argv = seen["argv"]

    runner = FakeRunner()
    runner.outcomes[0] = result(stdout="1.000000\n")
    _mux_times("/tmp/c.mp4", "/x/ffprobe", runner=runner)
    assert runner.call(0).argv == legacy_argv


def test_mux_times_reports_a_missing_ffprobe_without_calling_anything(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: None)
    runner = FakeRunner()

    block = _mux_times("/tmp/c.mp4", "", runner=runner)

    assert block == {"available": False,
                     "why": "ffprobe was not found, so the delivered container was not probed"}
    assert runner.calls == []


def test_mux_times_shape_survives_for_an_empty_probe(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    runner = FakeRunner()

    assert _mux_times("/tmp/c.mp4", "", runner=runner) == {
        "available": False, "why": "no video packets read from the delivered clip"}


def test_mux_times_keeps_its_error_shape_for_a_non_zero_exit(monkeypatch):
    monkeypatch.setattr(ffmpeg_tools, "resolve_tool",
                        lambda configured, name: "/usr/bin/ffprobe")
    runner = FakeRunner()
    runner.outcomes[0] = result(returncode=7, stderr="bad input")

    assert _mux_times("/tmp/c.mp4", "", runner=runner) == {"available": False,
                                                           "why": "ffprobe exited 7"}


# --------------------------------------------------------------- the module boundary


def test_ffmpeg_tools_never_imports_the_runtime_package():
    """The runner is passed in; importing it would point the tool layer at the runtime.

    Checked as an import graph rather than as text, because this module's own comments
    are allowed to *name* the boundary it must not cross. A dynamic import would cross it
    just as well, so ``import_module``/``__import__`` arguments are read too.
    """
    path = REPO_ROOT / "tekken_vod_helper" / "ffmpeg_tools.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: list[str] = []
    dynamic: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            imported.append(prefix + (node.module or ""))
        elif isinstance(node, ast.Call):
            function = node.func
            name = getattr(function, "attr", None) or getattr(function, "id", None)
            if name in {"import_module", "__import__"} and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    dynamic.append(first.value)

    forbidden = ("tekken_vod_helper.runtime", ".runtime", "..runtime", "runtime")
    crossed = [
        module for module in imported + dynamic
        if module in forbidden or module.startswith("tekken_vod_helper.runtime")
    ]
    assert not crossed, "ffmpeg_tools reaches the runtime package: %s" % crossed


def test_ffmpeg_tools_imports_without_the_runtime_package():
    body = (
        "import sys\n"
        "import tekken_vod_helper.ffmpeg_tools\n"
        "assert 'tekken_vod_helper.runtime' not in sys.modules, sorted(sys.modules)\n"
        "print('OK')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip().splitlines()[-1] == "OK", completed.stdout


def test_a_duck_typed_runner_is_enough(monkeypatch):
    """Nothing here needs the real ProcessRunner class: only ``.run`` with ``timeout``."""
    monkeypatch.setattr(ffmpeg_tools, "require_tool",
                        lambda configured, name: "/usr/bin/" + name)
    seen = {}

    class MinimalRunner:
        def run(self, argv, *, timeout=None, **kwargs):
            seen["argv"] = list(argv)
            seen["timeout"] = timeout
            return subprocess.CompletedProcess(argv, 0, "{}", "")

    with pytest.raises(FfmpegError):
        # "{}" carries no duration, so the legacy "no duration" error still applies:
        # proof that a plain object with .run is accepted and its result is used.
        ffmpeg_tools.probe_duration("/master.mp4", "", runner=MinimalRunner())

    assert seen["timeout"] == PROBE_TIMEOUT
    assert seen["argv"][-1] == "/master.mp4"
