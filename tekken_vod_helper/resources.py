"""Where the running application finds the files it was installed with.

An installed wheel and a source checkout are two different trees, and every file this
module resolves exists in one, the other, or (during a development run) the source tree
while the code itself is imported from a wheel. Each resolver answers the same question
twice - "the packaged copy, if it is there; the checkout copy otherwise" - and knows
nothing about which of the two it is in, so no caller has to.

Two rules keep this honest:

* Resolution never consults the current working directory. `tvh` is started from
  wherever the operator happens to be, and a relative path would make the answer depend
  on that. Everything is anchored on this file's own location.
* Every branch is a pure function of the arguments, so a test can hand it a layout built
  in a temporary directory and drive the packaged case, the checkout case and the
  "neither" case without installing or uninstalling anything.

The web UI is allowed to be missing (the launcher says so in one line and exits); the
cutting policy is not, because it is committed at `docs/cutting-policy.md` and a wheel
that lost it is a build bug, so :func:`cutting_policy_path` returns the checkout path
regardless and lets the reader find nothing.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Mapping

#: The package directory: the installed `tekken_vod_helper/`, or the source tree's.
PACKAGE_DIR = Path(__file__).resolve().parent

#: The repository root when running from a checkout; the install prefix's parent when
#: installed, which nothing below uses as anything but a fallback of a fallback.
REPO_ROOT = PACKAGE_DIR.parent

#: Where the built web UI lives inside the package (packet 23a's staging step).
WEB_DIRECTORY_NAME = "_web"

#: Where the checkout keeps it until it is built.
SOURCE_WEB_RELPATH = Path("frontend") / "dist"

INDEX_FILENAME = "index.html"

#: The packaged name of the cutting policy; `docs/cutting-policy.md` is the only
#: committed copy and scripts/build_release.py places it here.
CUTTING_POLICY_FILENAME = "cutting-policy.md"
LEGACY_CUTTING_POLICY_RELPATH = Path("docs") / CUTTING_POLICY_FILENAME

#: The application data directory's name under the platform's data location.
DATA_DIR_NAME = "tvh"

#: The user-visible name on the two platforms with a convention of capitalising one.
MACOS_DATA_DIR_NAME = "TVH"
WINDOWS_DATA_DIR_NAME = "TVH"

MACOS_DATA_RELPATH = ("Library", "Application Support")
WINDOWS_DATA_RELPATH = ("AppData", "Local")
POSIX_DATA_RELPATH = (".local", "share")

#: `XDG_DATA_HOME` is only honoured when it is absolute; the base directory
#: specification says a relative value is invalid and must be ignored, and falling back
#: to `~/.local/share` is what every other freedesktop consumer does.
_XDG_DATA_HOME_ENV = "XDG_DATA_HOME"


def _roots(
    package_dir: Path | str | None, repo_root: Path | str | None
) -> tuple[Path, Path]:
    """The two candidate trees, defaulting to the ones this file is standing in."""
    package = PACKAGE_DIR if package_dir is None else Path(package_dir)
    root = REPO_ROOT if repo_root is None else Path(repo_root)
    return package, root


def web_dir(
    package_dir: Path | str | None = None, repo_root: Path | str | None = None
) -> Path | None:
    """The built web UI to serve, or ``None`` when this tree has never been built.

    Packaged first: an install that carries `_web` must not be shadowed by a stale
    `frontend/dist` from some checkout that happens to share the interpreter.
    """
    package, root = _roots(package_dir, repo_root)
    packaged = package / WEB_DIRECTORY_NAME
    if (packaged / INDEX_FILENAME).is_file():
        return packaged
    source = root / SOURCE_WEB_RELPATH
    if (source / INDEX_FILENAME).is_file():
        return source
    return None


def cutting_policy_path(
    package_dir: Path | str | None = None, repo_root: Path | str | None = None
) -> Path:
    """The cutting policy the boundary code adjudicates with.

    In a source checkout this is exactly `<repo>/docs/cutting-policy.md`, the path the
    boundary modules have always used, byte for byte; the packaged copy only exists in a
    wheel, where there is no docs directory.
    """
    package, root = _roots(package_dir, repo_root)
    packaged = package / CUTTING_POLICY_FILENAME
    if packaged.is_file():
        return packaged
    return root / LEGACY_CUTTING_POLICY_RELPATH


def _home(environ: Mapping[str, str]) -> Path:
    """The user's home as the platform names it, without ever asking the process.

    `HOME` first because that is what a POSIX shell sets and what a test monkeypatches;
    `USERPROFILE` because that is Windows' own, where `HOME` is frequently absent.
    """
    value = environ.get("HOME") or environ.get("USERPROFILE")
    if value and value.strip():
        return Path(value)
    return Path.home()


def default_data_dir(
    sys_platform: str | None = None, environ: Mapping[str, str] | None = None
) -> Path:
    """Where this application keeps its data on this platform, by convention.

    A pure function of the platform name and the environment - never of `sys.platform`
    read directly, never of an expanded path - so every branch is testable from any host.
    The answer is not created here; the launcher makes the directory.

    * Linux and the other POSIX systems: `$XDG_DATA_HOME/tvh`, else `~/.local/share/tvh`.
    * macOS: `~/Library/Application Support/TVH`.
    * Windows: `%LOCALAPPDATA%\\TVH`, else `~\\AppData\\Local\\TVH`.

    The per-OS spelling is the user-visible one and `docs/install.md` repeats it, so a
    change here is a documentation change too.
    """
    platform = (sys.platform if sys_platform is None else sys_platform).lower()
    env = os.environ if environ is None else environ

    if platform.startswith("win"):
        local = env.get("LOCALAPPDATA")
        if local and local.strip():
            return Path(local) / WINDOWS_DATA_DIR_NAME
        return _home(env).joinpath(*WINDOWS_DATA_RELPATH) / WINDOWS_DATA_DIR_NAME

    if platform.startswith("darwin"):
        return _home(env).joinpath(*MACOS_DATA_RELPATH) / MACOS_DATA_DIR_NAME

    xdg = env.get(_XDG_DATA_HOME_ENV)
    if xdg and xdg.strip() and Path(xdg).is_absolute():
        return Path(xdg) / DATA_DIR_NAME
    return _home(env).joinpath(*POSIX_DATA_RELPATH) / DATA_DIR_NAME


__all__ = [
    "PACKAGE_DIR",
    "REPO_ROOT",
    "cutting_policy_path",
    "default_data_dir",
    "web_dir",
]
