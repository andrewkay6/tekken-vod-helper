"""Packet 22a — the detection worker child: its protocol, and one real run of it.

``runtime/detection_worker.py`` is the half of packet 22a that lives in a second process,
so the interesting contracts are the ones a parent and a child have to agree on without
sharing memory: the argument file it reads, the result file it writes, the event line it
prints, and what it does when the pipeline raises. These checks cover each side of that
agreement in-process, then run the module as an actual child so the protocol is proven
against a real interpreter rather than against a mock of itself.

No test here needs a model, a video or a network. The pipeline is replaced by a stub
module the child imports by the dotted name in its own argument file - the same seam
``services.detection.BoundaryWorker`` uses, and the reason a cancellation test can be about
process ownership instead of about inference.

The last two checks are the headless contract: this module is imported by a process that
must be able to run a detection with no web layer and no display installed, so it may not
reach for either at import time.
"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tekken_vod_helper import boundary_workflow
from tekken_vod_helper.runtime import detection_worker

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The GUI and web dependencies a detection child must never need at import time.
BLOCKED = (
    "tkinter",
    "customtkinter",
    "vlc",
    "PIL.ImageTk",
    "fastapi",
    "starlette",
    "pydantic",
    "uvicorn",
)

_BLOCKER_SOURCE = """
import sys


class _Blocked:
    def __init__(self, blocked):
        self._blocked = frozenset(blocked)

    def find_spec(self, name, path=None, target=None):
        top = name.split(".")[0]
        if name in self._blocked or top in self._blocked:
            raise ImportError("blocked by tests/runtime/test_detection_worker.py: " + name)
        return None


sys.meta_path.insert(0, _Blocked(%r))
""" % (list(BLOCKED),)

#: A stub pipeline, imported by the child through its argument file.
STUB_MODULE = "stub_boundary_detect"
STUB_SOURCE = """
import json
import os
from pathlib import Path


def detect(source, output_dir, **kwargs):
    marker = Path(output_dir) / "saw.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"source": source, "kwargs": kwargs}), encoding="utf-8")
    if kwargs.get("boom"):
        raise RuntimeError("the stub pipeline refused")
    return {"status": "complete", "output_dir": str(output_dir)}


def not_a_function():
    return None
"""


@pytest.fixture
def stub_dir(tmp_path: Path) -> Path:
    (tmp_path / f"{STUB_MODULE}.py").write_text(STUB_SOURCE, encoding="utf-8")
    return tmp_path


def arguments(tmp_path: Path, **overrides) -> dict:
    document = {
        "source": str(tmp_path / "vod.mp4"),
        "output_dir": str(tmp_path / "run"),
        "detect_kwargs": {"interval": 5, "max_frames": 10},
        "detect_target": f"{STUB_MODULE}.detect",
        "result_path": str(tmp_path / "result.json"),
        "log_path": str(tmp_path / "progress.ndjson"),
    }
    document.update(overrides)
    return document


def events(captured: io.StringIO) -> list[dict]:
    """The structured lines the child wrote, decoded."""
    found = []
    for line in captured.getvalue().splitlines():
        if line.startswith("TVH1 "):
            found.append(json.loads(line[len("TVH1 ") :]))
    return found


# --------------------------------------------------------------------- the event channel


def test_an_event_is_one_prefixed_json_line(capsys):
    detection_worker.emit("progress", phase="sampling", fraction=0.5)
    line = capsys.readouterr().err.strip()
    assert line.startswith("TVH1 ")
    assert json.loads(line[len("TVH1 ") :]) == {
        "event": "progress",
        "phase": "sampling",
        "fraction": 0.5,
    }


def test_an_event_may_be_written_to_any_line_oriented_handle():
    buffer = io.StringIO()
    detection_worker.emit("log", buffer, line="hello")
    detection_worker.log("plain", buffer)
    assert decoded(buffer) == [
        {"event": "log", "line": "hello"},
        {"event": "log", "line": "plain"},
    ]


def decoded(buffer: io.StringIO) -> list[dict]:
    return [json.loads(line[len("TVH1 ") :]) for line in buffer.getvalue().splitlines()]


def test_a_broken_event_channel_never_stops_a_detection():
    """A parent that stopped reading must not take a two-hour run down with it."""

    class _Closed:
        def write(self, _text):
            raise OSError("pipe closed")

    detection_worker.emit("progress", _Closed(), phase="sampling")


# -------------------------------------------------------------------- the target seam


def test_the_default_target_is_the_real_pipeline():
    assert detection_worker.resolve_target(None) is boundary_workflow.detect
    assert detection_worker.resolve_target(
        "tekken_vod_helper.boundary_workflow.detect"
    ) is boundary_workflow.detect


def test_a_target_must_be_a_dotted_callable():
    with pytest.raises(ValueError):
        detection_worker.resolve_target("nodots")
    with pytest.raises(ValueError):
        detection_worker.resolve_target("os.path")
    with pytest.raises(ValueError):
        detection_worker.resolve_target("builtins:print")


def test_an_empty_or_non_string_target_falls_back_to_the_pipeline():
    for candidate in ("", None, 3):
        assert detection_worker.resolve_target(candidate) is boundary_workflow.detect


# ------------------------------------------------------------------------- running one


def test_a_successful_run_writes_the_result_and_both_phase_bounds(stub_dir, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(stub_dir))
    capture = io.StringIO()
    status = detection_worker.run(arguments(tmp_path), stream=capture)
    assert status == 0
    assert json.loads((tmp_path / "result.json").read_text()) == {"status": "ok"}
    reported = events(capture)
    assert [event["phase"] for event in reported if event["event"] == "progress"] == [
        "preparing",
        "finalizing",
    ]
    assert all(event["fraction"] is None for event in reported if "fraction" in event)


def test_the_stub_saw_exactly_the_source_and_kwargs_it_was_handed(stub_dir, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(stub_dir))
    document = arguments(tmp_path, detect_kwargs={"interval": 3, "batch_size": 9})
    detection_worker.run(document)
    saw = json.loads((Path(document["output_dir"]) / "saw.json").read_text())
    assert saw["source"] == document["source"]
    assert saw["kwargs"] == {"interval": 3, "batch_size": 9}


def a_failed_run(tmp_path, monkeypatch, stub_dir) -> dict:
    monkeypatch.syspath_prepend(str(stub_dir))
    capture = io.StringIO()
    status = detection_worker.run(
        arguments(tmp_path, detect_kwargs={"boom": True}), stream=capture
    )
    return {
        "status": status,
        "result": json.loads((tmp_path / "result.json").read_text()),
        "events": events(capture),
    }


def test_a_raising_pipeline_reports_error_and_exits_nonzero(tmp_path, monkeypatch, stub_dir):
    found = a_failed_run(tmp_path, monkeypatch, stub_dir)
    assert found["status"] == 1
    assert found["result"]["status"] == "error"
    assert "refused" in found["result"]["message"]
    assert any(event["event"] == "log" for event in found["events"])


def test_a_failure_still_reports_the_phase_it_reached(tmp_path, monkeypatch, stub_dir):
    """A parent polling progress needs a bound, not a spinner that never stops."""
    found = a_failed_run(tmp_path, monkeypatch, stub_dir)
    assert [e.get("phase") for e in found["events"] if e["event"] == "progress"] == [
        "preparing",
        "finalizing",
    ]


def test_options_must_be_a_document(stub_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(stub_dir))
    assert detection_worker.run(arguments(tmp_path, detect_kwargs="nope")) == 1
    assert json.loads((tmp_path / "result.json").read_text())["status"] == "error"


def test_an_unusable_target_is_reported_rather_than_raised(tmp_path, capsys):
    assert detection_worker.run(arguments(tmp_path, detect_target="nodots")) == 1
    assert json.loads((tmp_path / "result.json").read_text())["status"] == "error"


# ----------------------------------------------------------------------- argument file


def test_the_argument_file_must_be_a_json_object(tmp_path):
    missing = tmp_path / "missing.json"
    with pytest.raises(OSError):
        detection_worker.load_arguments(missing)
    wrong = tmp_path / "wrong.json"
    wrong.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError):
        detection_worker.load_arguments(wrong)
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        detection_worker.load_arguments(broken)


def test_main_without_an_argument_file_exits_two(tmp_path):
    assert detection_worker.main([str(tmp_path / "nope.json")]) == 2
    assert detection_worker.main([]) == 2


# ------------------------------------------------------------------ a real child process


def test_the_module_runs_as_a_real_child_with_only_an_argument_file(stub_dir, tmp_path):
    """The protocol, proven across a process boundary rather than inside one import."""
    document = arguments(tmp_path, detect_kwargs={"interval": 4})
    arguments_path = tmp_path / "arguments.json"
    arguments_path.write_text(json.dumps(document), encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(stub_dir)])
    started = subprocess.run(
        [sys.executable, "-m", detection_worker.__name__, str(arguments_path)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert started.returncode == 0, started.stderr
    assert json.loads(Path(document["result_path"]).read_text()) == {"status": "ok"}
    assert json.loads((Path(document["output_dir"]) / "saw.json").read_text())["kwargs"] == {
        "interval": 4
    }
    phases = [
        json.loads(line[len("TVH1 ") :])
        for line in started.stderr.splitlines()
        if line.startswith("TVH1 ")
    ]
    assert [event.get("phase") for event in phases if event["event"] == "progress"] == [
        "preparing",
        "finalizing",
    ]
    assert "--" not in started.stderr


def test_a_real_child_reports_a_failing_pipeline_and_survives_the_path(tmp_path, stub_dir):
    document = arguments(tmp_path, detect_kwargs={"boom": True})
    arguments_path = tmp_path / "arguments.json"
    arguments_path.write_text(json.dumps(document), encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(REPO_ROOT), str(stub_dir)])
    started = subprocess.run(
        [sys.executable, "-m", detection_worker.__name__, str(arguments_path)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert started.returncode == 1
    assert json.loads(Path(document["result_path"]).read_text())["status"] == "error"
    assert str(tmp_path) not in started.stderr


# --------------------------------------------------------------------- import hygiene


def _run_blocked(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _BLOCKER_SOURCE + body],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_the_worker_imports_with_no_web_layer_and_no_display():
    result = _run_blocked(
        "import tekken_vod_helper.runtime.detection_worker as w\n"
        "print(w.DEFAULT_DETECT_TARGET)\n"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "tekken_vod_helper.boundary_workflow.detect"


def test_the_worker_module_needs_nothing_outside_the_stdlib_at_import_time():
    """A child that imported FastAPI to print a progress line would be a design bug."""
    source = Path(detection_worker.__file__).read_text(encoding="utf-8")
    top_level = []
    for line in source.splitlines():
        if line.startswith("import "):
            top_level.append(line.split()[1])
        elif line.startswith("from ") and line.split()[1] != "__future__":
            top_level.append(line.split()[1].lstrip("."))
    assert set(top_level) <= {
        "argparse",
        "importlib",
        "json",
        "sys",
        "traceback",
        "pathlib",
        "typing",
    }, top_level
