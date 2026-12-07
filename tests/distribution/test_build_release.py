"""Packet 23a — the release build script, run against a fake repository.

The wheel is built for real here, from a repository this module assembles in a temporary
directory: small enough to build in a second, and shaped like the real one in every way the
script cares about — a package, a built frontend, the cutting policy under `docs/`, and a
cloud of things a release must not carry (`tests/`, `frontend/src/`, a stale `_web` left in
the sources, a `__pycache__` from the last run). A wheel built from that proves the
staging rules; a wheel built from the real tree would prove the same thing more slowly and
make this file fail for reasons that belong to whichever packet last added a directory.

The second thing proved here is the one the owner check cares most about: a build leaves
the working tree exactly as it found it.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "build_release.py"

#: The fake package's version, deliberately nothing like the real one: a wheel named
#: after it means the build read the tree it was pointed at.
FAKE_VERSION = "9.9.9"
FAKE_BUILD_ID = "web-fake00000000"

#: The release must not carry these, wherever they came from.
FORBIDDEN = re.compile(
    r"(tests|docs|backtests|prototypes|frontend|scripts|portraits|portraits_full"
    r"|_sandbox_checks|_sandbox_review)/.*|.*\.pyc|.*__pycache__.*|.*node_modules.*|.*\.tsx?"
)


def load_build_release():
    spec = importlib.util.spec_from_file_location("tvh_build_release", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_release = load_build_release()


def write(path: Path, text: str = "placeholder") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def fake_repo(root: Path) -> Path:
    """A tree shaped like this repository and small enough to build in a test."""
    repo = root / "repo"
    package = repo / build_release.PACKAGE_NAME

    write(
        package / "__init__.py",
        '"""Fake."""\n\n__version__ = "%s"\n' % FAKE_VERSION,
    )
    write(package / "launcher.py", "def main(argv=None):\n    return 0\n")
    write(package / "resources.py", "def web_dir():\n    return None\n")
    write(package / "server" / "__init__.py", '"""Fake."""\n')
    write(package / "server" / "app.py", "def create_app(settings):\n    raise None\n")
    write(package / "characters.txt", "Jin\nKazuya\n")
    write(package / "kwtekken-icon.png", "not really a png")
    write(package / "overlay_static" / "index.html", "<html>overlay</html>")
    write(package / "overlay_static" / "assets" / "scoreboard.svg", "<svg/>")

    (repo / "pyproject.toml").write_bytes((REPO_ROOT / "pyproject.toml").read_bytes())
    (repo / "README.md").write_text("# Fake\n", encoding="utf-8")
    if (REPO_ROOT / "MANIFEST.in").is_file():
        (repo / "MANIFEST.in").write_bytes((REPO_ROOT / "MANIFEST.in").read_bytes())
    write(repo / "docs" / "cutting-policy.md", "# Cutting policy\n\ndefinite ends only\n")

    dist = repo / build_release.DIST_DIR
    write(dist / "index.html", '<html><script src="/assets/app.js"></script></html>')
    write(dist / "build.json", json.dumps({"build_id": FAKE_BUILD_ID}))
    write(dist / "assets" / "app.js", "console.log('ui')\n")
    write(dist / "assets" / "app.css", ":root{}\n")

    # A previous build left inside the sources: the staged UI comes from frontend/dist,
    # and this must not survive into the wheel beside it.
    write(package / "_web" / "stale.txt", "from a previous build\n")

    # Everything a release must never carry.
    write(repo / "tests" / "distribution" / "test_fake.py", "def test_x():\n    assert 1\n")
    write(repo / "tests" / "fixtures" / "fake.json", "{}\n")
    write(repo / "docs" / "full-stack-progress.md", "notes\n")
    write(repo / "scripts" / "another.py", "print(1)\n")
    write(repo / "frontend" / "src" / "main.tsx", "export const x = 1\n")
    write(repo / "frontend" / "node_modules" / "left-pad" / "index.js", "module.exports={}\n")
    write(repo / "backtests" / "run-1.json", "{}\n")
    write(repo / "prototypes" / "idea.py", "print(1)\n")
    write(repo / "portraits" / "Jin.png", "third-party art\n")
    write(repo / "_sandbox_checks" / "owner_check.py", "assert 1\n")
    cache = package / "__pycache__"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "__init__.cpython-313.pyc").write_bytes(b"\x00\x00\x00\x00")
    return repo


def git_status() -> list[str]:
    return (
        subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=all"], cwd=str(REPO_ROOT)
        )
        .decode()
        .splitlines()
    )


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[str]]:
    """One real build of one fake repository, shared by the checks that read it."""
    repo = fake_repo(tmp_path_factory.mktemp("release-repo"))
    out = repo.parent / "out"
    wheel = build_release.build_wheel(repo, out, skip_frontend=True)
    return wheel, sorted(zipfile.ZipFile(wheel).namelist())


def test_the_wheel_is_named_after_the_package_version(built: tuple[Path, list[str]]) -> None:
    wheel, _names = built
    assert wheel.name == f"tekken_vod_helper-{FAKE_VERSION}-py3-none-any.whl"
    assert list(wheel.parent.glob("*.whl")) == [wheel]


def test_the_wheel_carries_the_runtime_package_and_the_built_ui(
    built: tuple[Path, list[str]]
) -> None:
    _wheel, names = built
    for needed in (
        "tekken_vod_helper/__init__.py",
        "tekken_vod_helper/launcher.py",
        "tekken_vod_helper/resources.py",
        "tekken_vod_helper/server/app.py",
        "tekken_vod_helper/characters.txt",
        "tekken_vod_helper/kwtekken-icon.png",
        "tekken_vod_helper/overlay_static/index.html",
        "tekken_vod_helper/overlay_static/assets/scoreboard.svg",
        "tekken_vod_helper/_web/index.html",
        "tekken_vod_helper/_web/build.json",
        "tekken_vod_helper/_web/assets/app.js",
    ):
        assert needed in names, needed
    assert any(
        name == "tekken_vod_helper/cutting-policy.md" for name in names
    ), "the wheel must carry the policy the boundary code reads"
    assert json.loads(
        zipfile.ZipFile(built[0]).read("tekken_vod_helper/_web/build.json")
    ) == {"build_id": FAKE_BUILD_ID}


def test_the_wheel_carries_nothing_it_was_not_given(
    built: tuple[Path, list[str]]
) -> None:
    _wheel, names = built
    assert [name for name in names if FORBIDDEN.fullmatch(name)] == []
    assert not any(name.startswith("tekken_vod_helper/_web/stale") for name in names)
    assert not any("stale.txt" in name for name in names)


def test_the_metadata_is_the_installed_contract(built: tuple[Path, list[str]]) -> None:
    wheel, names = built
    dist_info = next(name for name in names if name.endswith(".dist-info/METADATA"))
    metadata = zipfile.ZipFile(wheel).read(dist_info).decode()
    assert re.search(r"^Name: tekken-vod-helper$", metadata, re.M)
    assert re.search(rf"^Version: {re.escape(FAKE_VERSION)}$", metadata, re.M)
    assert re.search(r"^Requires-Python: >=3\.13$", metadata, re.M)
    required = {
        line.split(":", 1)[1].strip().lower()
        for line in metadata.splitlines()
        if line.startswith("Requires-Dist:") and "extra ==" not in line
    }
    assert sorted(required) == sorted(
        [
            "fastapi<0.166,>=0.165",
            "opentelemetry-api<1.46",
            "pillow<13,>=12",
            "uvicorn<0.55,>=0.54",
            "websocket-client<2,>=1.8",
        ]
    )
    entry_points = zipfile.ZipFile(wheel).read(
        dist_info.replace("METADATA", "entry_points.txt")
    ).decode()
    assert "tvh = tekken_vod_helper.launcher:main" in entry_points


def test_a_build_leaves_the_working_tree_exactly_as_it_found_it(
    tmp_path: Path,
) -> None:
    repo = fake_repo(tmp_path / "tree")
    before = git_status()
    try:
        build_release.build_wheel(repo, tmp_path / "out", skip_frontend=True)
        assert git_status() == before
        assert not (REPO_ROOT / "build").exists()
        assert not list(REPO_ROOT.glob("*.egg-info"))
        assert not (REPO_ROOT / "tekken_vod_helper" / "_web").exists()
        assert not (REPO_ROOT / build_release.DIST_DIR / "assets").is_symlink()
    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)
    assert git_status() == before


def test_the_output_directory_holds_one_wheel(tmp_path: Path) -> None:
    """A directory with two wheels in it has no answer to "which one do I install"."""
    repo = fake_repo(tmp_path / "twice")
    out = tmp_path / "out"
    wheel = build_release.build_wheel(repo, out, skip_frontend=True)
    shutil.copy2(wheel, out / f"tekken_vod_helper-0.0.1-py3-none-any.whl")
    with pytest.raises(build_release.BuildError, match="holds 2 wheels"):
        build_release.build_wheel(repo, out, skip_frontend=True)


def test_the_version_comes_from_the_package_being_built(tmp_path: Path) -> None:
    repo = fake_repo(tmp_path / "versions")
    assert build_release.package_version(repo) == FAKE_VERSION
    (repo / "tekken_vod_helper" / "__init__.py").write_text('"""No version."""\n', encoding="utf-8")
    with pytest.raises(build_release.BuildError, match="no __version__"):
        build_release.package_version(repo)


# --- the frontend half --------------------------------------------------------------


class RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], Path]] = []

    def __call__(self, command: list[str], cwd: Path) -> None:
        self.calls.append(([str(part) for part in command], Path(cwd)))


def test_the_frontend_is_installed_and_built_in_that_order(tmp_path: Path) -> None:
    repo = fake_repo(tmp_path / "npm")
    recorder = RecordingRunner()
    build_release.build_frontend(repo, ("npm",), recorder)
    assert recorder.calls == [
        (["npm", "ci"], repo / "frontend"),
        (["npm", "run", "build"], repo / "frontend"),
    ]


def test_the_npm_command_is_the_one_that_was_given(tmp_path: Path) -> None:
    """`--npm` is a quoted command, not a program name: a sandbox's npm is a script plus
    an argument, and both halves have to survive into the call."""
    repo = fake_repo(tmp_path / "offline")
    recorder = RecordingRunner()
    npm = ["python3", "frontend/.offline-npm/run.py"]
    build_release.build_frontend(repo, npm, recorder)
    assert recorder.calls == [
        (npm + ["ci"], repo / "frontend"),
        (npm + ["run", "build"], repo / "frontend"),
    ]


def test_an_incomplete_build_is_refused_before_anything_is_copied(tmp_path: Path) -> None:
    repo = fake_repo(tmp_path / "half-built")
    (repo / build_release.DIST_DIR / "build.json").unlink()
    out = tmp_path / "out"
    with pytest.raises(build_release.BuildError) as failure:
        build_release.build_wheel(repo, out, skip_frontend=True)
    message = str(failure.value)
    assert "build.json" in message and "npm run build" in message
    assert not out.exists(), "a refused build writes no output directory"


def test_a_missing_frontend_directory_says_so(tmp_path: Path) -> None:
    repo = tmp_path / "bare"
    (repo / "tekken_vod_helper").mkdir(parents=True)
    with pytest.raises(build_release.BuildError, match="incomplete"):
        build_release.build_wheel(repo, tmp_path / "out", skip_frontend=True)


# --- how a step failing is reported -------------------------------------------------


def test_a_failing_step_is_reported_as_a_build_error(tmp_path: Path) -> None:
    with pytest.raises(build_release.BuildError, match="exit status 3"):
        build_release._run([sys.executable, "-c", "raise SystemExit(3)"], tmp_path)


def test_a_command_that_is_not_there_is_reported_as_a_build_error(tmp_path: Path) -> None:
    with pytest.raises(build_release.BuildError, match="could not be run"):
        build_release._run(["tvh-definitely-not-a-command"], tmp_path)


def test_the_command_main_runs_is_the_one_the_operator_typed(tmp_path: Path) -> None:
    """`--npm` is a quoted command, not a single program name."""
    import shlex

    assert shlex.split("python3 frontend/.offline-npm/run.py") == [
        "python3",
        "frontend/.offline-npm/run.py",
    ]
    recorded = RecordingRunner()
    build_release.build_frontend(
        fake_repo(tmp_path / "quoted"), shlex.split("npm --no-audit"), recorded
    )
    assert recorded.calls[0][0] == ["npm", "--no-audit", "ci"]
