"""Packet 23a — what ``pyproject.toml`` promises, checked against the requirements files.

The distribution declares its dependencies a second time: `pyproject.toml` cannot read
`requirements-server.txt`, because a build backend that resolved a requirements file would
need the network and a parser of its own. That duplication is the risk this module
exists to remove — if a range is bumped in one place and not the other, an installed
`tvh` gets a different FastAPI than the checkout it was tested from, and nothing but
these assertions says so.

Everything is compared as `packaging` parses it, so the spelling of a specifier cannot
matter, and the expected set is resolved for Python 3.13 with the marker environment, so
the Pillow line that a 3.9 checkout picks is not mistaken for a contradiction.
"""

from __future__ import annotations

import importlib
import tomllib
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement

from tekken_vod_helper import __version__

REPO_ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = REPO_ROOT / "pyproject.toml"

#: The interpreter the distribution supports, and the one the markers are resolved for.
BACKEND_PYTHON = "3.13"

#: Packages the headless server must not require: the legacy GUI shell and the test
#: tooling. They belong to the requirements files, or to an extra, or to neither.
NEVER_REQUIRED = ("customtkinter", "python-vlc", "pytest", "httpx2")


def resolve_requirements(path: Path, python_version: str = BACKEND_PYTHON) -> dict[str, Requirement]:
    """The named requirement files, `-r` includes followed, markers applied."""
    environment = {**default_environment(), "python_version": python_version, "extra": ""}
    resolved: dict[str, Requirement] = {}

    def walk(current: Path, seen: set[Path]) -> None:
        if current in seen:
            return
        seen.add(current)
        for raw_line in current.read_text(encoding="utf-8").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.startswith("-r") or line.startswith("--requirement"):
                included = line.split(None, 1)[1].strip()
                walk((current.parent / included).resolve(), seen)
                continue
            requirement = Requirement(line)
            if requirement.marker is None or requirement.marker.evaluate(environment):
                resolved[requirement.name.lower()] = requirement

    walk(path.resolve(), set())
    return resolved


def project() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]


def setuptools_section() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["setuptools"]


def by_name(requirements: list[str]) -> dict[str, Requirement]:
    return {Requirement(entry).name.lower(): Requirement(entry) for entry in requirements}


def test_the_distribution_is_named_and_requires_python_3_13_or_newer() -> None:
    assert project()["name"] == "tekken-vod-helper"
    assert project()["requires-python"] == ">=3.13"


def test_the_version_is_single_sourced_from_the_package() -> None:
    """Declared dynamically, and the named attribute is what an install reports."""
    declared = project()
    assert declared.get("version") is None, "a second copy of the version would drift"
    assert declared["dynamic"] == ["version"]
    attribute = setuptools_section()["dynamic"]["version"]["attr"]
    module_name, _, field = attribute.rpartition(".")
    assert module_name == "tekken_vod_helper"
    assert getattr(importlib.import_module(module_name), field) == __version__


def test_the_server_dependencies_are_exactly_the_headless_server_set() -> None:
    declared = by_name(project()["dependencies"])
    expected = resolve_requirements(REPO_ROOT / "requirements-server.txt")
    assert set(declared) == set(expected), (
        f"declared {sorted(declared)} vs {sorted(expected)}"
    )
    for name, requirement in expected.items():
        assert str(declared[name].specifier) == str(requirement.specifier), name
        # The requirements files carry `python_version` markers because the desktop app
        # still installs on old interpreters. This distribution has one floor, so a
        # conditional here would be a second answer to a question requires-python
        # already answered.
        assert declared[name].marker is None, name


def test_the_base_requirements_are_carried_into_the_server_set() -> None:
    """requirements-server.txt only adds `-r requirements-base.txt`, so the split has to
    survive the move into pyproject: Pillow and websocket-client from the base file, the
    API pair from the server one."""
    declared = by_name(project()["dependencies"])
    for name in ("pillow", "websocket-client", "fastapi", "uvicorn"):
        assert name in declared, name


def test_no_gui_or_test_package_is_required() -> None:
    declared = by_name(project()["dependencies"])
    for name in NEVER_REQUIRED:
        assert name not in declared, f"{name} belongs in an extra, not in the install"


def test_the_legacy_desktop_shell_is_an_optional_extra() -> None:
    extra = by_name(project()["optional-dependencies"]["desktop"])
    expected = resolve_requirements(REPO_ROOT / "requirements-desktop-legacy.txt")
    assert set(extra) == {name for name in expected if name not in {"pillow", "websocket-client"}}
    for name, requirement in expected.items():
        if name in extra:
            assert str(extra[name].specifier) == str(requirement.specifier), name


def test_the_console_script_is_the_launcher() -> None:
    assert project()["scripts"] == {"tvh": "tekken_vod_helper.launcher:main"}


def test_the_build_backend_is_setuptools_at_the_pinned_version_range() -> None:
    build_system = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["build-system"]
    assert build_system["build-backend"] == "setuptools.build_meta"
    declared = by_name(build_system["requires"])
    expected = resolve_requirements(REPO_ROOT / "requirements-build.txt")
    # `build` is in requirements-build.txt as the front-end scripts/build_release.py
    # invokes, not as something the backend needs; a wheel whose backend asked for it
    # would be asking for a CLI in the place of a build dependency.
    assert set(declared) == {"setuptools"}
    assert str(declared["setuptools"].specifier) == str(expected["setuptools"].specifier)


def test_only_the_package_is_discovered() -> None:
    find = setuptools_section()["packages"]["find"]
    assert find["include"] == ["tekken_vod_helper*"]
    assert find["namespaces"] is True


def test_the_runtime_data_the_launcher_reads_is_packaged() -> None:
    """Every path here is one the built UI or the runtime needs; a wheel that loses one
    installs and starts and then fails somewhere the tests never looked."""
    patterns = setuptools_section()["package-data"]["tekken_vod_helper"]
    for needed in (
        "characters.txt",
        "cutting-policy.md",
        "*.png",
        "*.ico",
        "overlay_static/*",
        "overlay_static/assets/*",
        "_web/*",
        "_web/assets/*",
    ):
        assert needed in patterns, needed
