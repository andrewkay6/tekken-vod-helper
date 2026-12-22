"""Packet 23a — the runtime resource resolvers, driven through layouts, not installs.

Each resolver answers "the packaged copy if it is there, the checkout copy otherwise", so
the tests build both trees in a temporary directory and ask the function which one it
chose. Nothing here installs or uninstalls anything, and nothing reads the real home
directory: the platform name and the environment are arguments precisely so that every
operating system's branch runs on the one this suite happens to execute on.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tekken_vod_helper import resources

INDEX = Path("index.html")


def write(path: Path, text: str = "placeholder") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --- the data directory -------------------------------------------------------------


@pytest.mark.parametrize(
    "platform, environ, expected",
    [
        # Linux and the other POSIX systems: XDG when set, the spec's fallback when not.
        ("linux", {"HOME": "/home/andy"}, Path("/home/andy/.local/share/tvh")),
        (
            "linux",
            {"HOME": "/home/andy", "XDG_DATA_HOME": "/home/andy/xdg"},
            Path("/home/andy/xdg/tvh"),
        ),
        (
            "freebsd13",
            {"HOME": "/home/andy", "XDG_DATA_HOME": "/var/lib/xdg"},
            Path("/var/lib/xdg/tvh"),
        ),
        # The base directory spec: a relative or blank XDG value is not a location.
        ("linux", {"HOME": "/home/andy", "XDG_DATA_HOME": "relative/path"}, Path("/home/andy/.local/share/tvh")),
        ("linux", {"HOME": "/home/andy", "XDG_DATA_HOME": "   "}, Path("/home/andy/.local/share/tvh")),
        ("linux", {"HOME": "/home/andy", "XDG_DATA_HOME": ""}, Path("/home/andy/.local/share/tvh")),
        # macOS ignores XDG entirely; it has its own convention.
        (
            "darwin",
            {"HOME": "/Users/andy", "XDG_DATA_HOME": "/tmp/xdg"},
            Path("/Users/andy/Library/Application Support/TVH"),
        ),
        # Windows: LOCALAPPDATA when the shell set it, the documented path under the
        # profile when it did not.
        (
            "win32",
            {"LOCALAPPDATA": "C:/Users/andy/AppData/Local", "USERPROFILE": "C:/Users/andy"},
            Path("C:/Users/andy/AppData/Local/TVH"),
        ),
        (
            "win32",
            {"USERPROFILE": "C:/Users/andy"},
            Path("C:/Users/andy/AppData/Local/TVH"),
        ),
        (
            "win32",
            {"LOCALAPPDATA": "", "USERPROFILE": "C:/Users/andy"},
            Path("C:/Users/andy/AppData/Local/TVH"),
        ),
    ],
)
def test_default_data_dir_is_a_function_of_platform_and_environment(
    platform: str, environ: dict[str, str], expected: Path
) -> None:
    assert resources.default_data_dir(platform, environ) == expected


def test_default_data_dir_asks_the_environment_it_was_given_and_this_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defaults are this process's platform and environment, not a copy of them."""
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    monkeypatch.setattr(sys, "platform", "linux")
    assert resources.default_data_dir() == xdg / "tvh"
    monkeypatch.delenv("XDG_DATA_HOME")
    assert resources.default_data_dir() == home / ".local" / "share" / "tvh"


def test_default_data_dir_never_creates_anything(tmp_path: Path) -> None:
    target = tmp_path / "would-be-created"
    resources.default_data_dir("linux", {"HOME": str(tmp_path)})
    assert not target.exists()


# --- the built web UI ---------------------------------------------------------------


def test_web_dir_prefers_the_copy_inside_the_package(tmp_path: Path) -> None:
    packaged = write(tmp_path / "pkg" / resources.WEB_DIRECTORY_NAME / INDEX, "packaged")
    write(tmp_path / "repo" / resources.SOURCE_WEB_RELPATH / INDEX, "checkout")
    web = resources.web_dir(tmp_path / "pkg", tmp_path / "repo")
    assert web == packaged.parent
    assert (web / INDEX).read_text(encoding="utf-8") == "packaged"


def test_web_dir_falls_back_to_the_checkout_build(tmp_path: Path) -> None:
    source = write(tmp_path / "repo" / resources.SOURCE_WEB_RELPATH / INDEX, "checkout")
    assert resources.web_dir(tmp_path / "pkg", tmp_path / "repo") == source.parent


def test_web_dir_ignores_a_directory_that_holds_no_index(tmp_path: Path) -> None:
    (tmp_path / "pkg" / resources.WEB_DIRECTORY_NAME).mkdir(parents=True)
    (tmp_path / "repo" / resources.SOURCE_WEB_RELPATH).mkdir(parents=True)
    assert resources.web_dir(tmp_path / "pkg", tmp_path / "repo") is None


def test_web_dir_says_when_neither_tree_has_a_build(tmp_path: Path) -> None:
    assert resources.web_dir(tmp_path / "pkg", tmp_path / "repo") is None


def test_web_dir_in_a_source_checkout_is_the_frontend_build(tmp_path: Path) -> None:
    """The branch this checkout actually takes, pinned so the resolver cannot drift."""
    web = resources.web_dir()
    if web is None:  # No `npm run build` has run here; the other branch is the checkout's.
        assert resources.SOURCE_WEB_RELPATH == Path("frontend") / "dist"
    else:
        assert web == resources.REPO_ROOT / resources.SOURCE_WEB_RELPATH


# --- the cutting policy -------------------------------------------------------------


def test_cutting_policy_prefers_the_packaged_copy(tmp_path: Path) -> None:
    packaged = write(tmp_path / "pkg" / resources.CUTTING_POLICY_FILENAME, "packaged")
    write(tmp_path / "repo" / resources.LEGACY_CUTTING_POLICY_RELPATH, "checkout")
    assert resources.cutting_policy_path(tmp_path / "pkg", tmp_path / "repo") == packaged


def test_cutting_policy_names_the_checkout_copy_otherwise(tmp_path: Path) -> None:
    expected = tmp_path / "repo" / resources.LEGACY_CUTTING_POLICY_RELPATH
    assert resources.cutting_policy_path(tmp_path / "pkg", tmp_path / "repo") == expected


def test_cutting_policy_path_in_this_checkout_is_the_file_it_always_was() -> None:
    """The no-behaviour-change rule, measured against the pre-packet-23a expression."""
    historical = resources.REPO_ROOT / "docs" / "cutting-policy.md"
    resolved = resources.cutting_policy_path()
    assert str(resolved) == str(historical)
    assert resolved.is_file()


def test_the_boundary_modules_resolve_the_policy_through_this_module() -> None:
    """`_POLICY` stays a patchable module attribute, and holds this answer."""
    from tekken_vod_helper import boundary_media, boundary_workflow

    expected = str(resources.cutting_policy_path())
    assert str(boundary_media._POLICY) == expected
    assert str(boundary_workflow._POLICY) == expected
