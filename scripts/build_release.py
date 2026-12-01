#!/usr/bin/env python3
"""Builds the installable wheel (packet 23a): built UI inside, repository outside.

    python scripts/build_release.py --out dist [--skip-frontend] [--npm CMD]

The wheel is not built in place. ``pyproject.toml`` packages whatever sits at
``tekken_vod_helper/_web`` and ``tekken_vod_helper/cutting-policy.md``, and neither belongs
in the repository: one is frontend/dist, the other docs/cutting-policy.md. So the whole
build runs against a staging copy in a temporary directory, which is also what keeps the
working tree exactly as it was found — no ``build/``, no ``*.egg-info``, no ``_web``, and
no wheel left beside the sources. The contract is asserted by
``tests/distribution/test_build_release.py`` (a wheel built from a fake tree, and a
``git status`` that does not move) and by the release workflow running it and then
installing what it printed.

``--npm`` exists because the command is not always ``npm``: this repository carries an
offline runner (``frontend/.offline-npm/run.py``) that takes the same arguments, and a
sandbox with no network needs it.
"""

from __future__ import annotations

import argparse
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

#: The repository, inferred from this file's location rather than the working directory.
REPO_ROOT = Path(__file__).resolve().parents[1]

PACKAGE_NAME = "tekken_vod_helper"
DIST_NAME = "tekken-vod-helper"

#: The frontend's own directory, and the build output it writes.
FRONTEND_DIR = Path("frontend")
DIST_DIR = FRONTEND_DIR / "dist"
INDEX_FILENAME = "index.html"
BUILD_MANIFEST = "build.json"

#: Where those two land inside the package, which is what
#: :mod:`tekken_vod_helper.resources` looks for at runtime.
WEB_PACKAGE_DIRNAME = "_web"
CUTTING_POLICY_FILENAME = "cutting-policy.md"
CUTTING_POLICY_SOURCE = Path("docs") / CUTTING_POLICY_FILENAME

#: Files the sources carry that a wheel must not.
BUILD_IGNORE = shutil.ignore_patterns(
    "__pycache__", "*.py[cod]", ".pytest_cache", ".mypy_cache", WEB_PACKAGE_DIRNAME
)

#: The files beside the package that a build reads: metadata, and the text it embeds.
ROOT_FILES = ("pyproject.toml", "README.md", "MANIFEST.in")

#: ``npm ci`` then ``npm run build``, in that order, against ``frontend/``.
FRONTEND_STEPS: tuple[tuple[str, ...], ...] = (("ci",), ("run", "build"))

Runner = Callable[[list[str], Path], None]


class BuildError(Exception):
    """A build that cannot start or cannot finish; the message is the whole report."""


def package_version(repo: Path = REPO_ROOT) -> str:
    """``tekken_vod_helper.__version__``, read as text.

    Parsed rather than imported: this runs in the release job before the project's own
    dependencies are installed, and ``__init__.py`` is three lines of docstring and one
    assignment precisely so that reading it needs no interpreter state.
    """
    source = (repo / PACKAGE_NAME / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r"^__version__\s*=\s*[\"']([^\"']+)[\"']", source, re.M)
    if match is None:
        raise BuildError(
            f"{PACKAGE_NAME}/__init__.py declares no __version__; the wheel needs one"
        )
    return match.group(1)


def _run(command: Sequence[str], cwd: Path) -> None:
    """Runs one build step, inheriting the console so npm and build speak for themselves."""
    printable = " ".join(str(part) for part in command)
    print(f"+ {printable}", flush=True)
    try:
        subprocess.run([str(part) for part in command], cwd=str(cwd), check=True)
    except FileNotFoundError as exc:
        raise BuildError(f"{command[0]} could not be run: {exc}") from exc
    except subprocess.CalledProcessError as exc:
        raise BuildError(f"{printable} failed with exit status {exc.returncode}") from exc


def build_frontend(
    repo: Path, npm_command: Sequence[str], runner: Runner = _run
) -> None:
    """``npm ci`` and ``npm run build`` in ``frontend/``."""
    frontend = repo / FRONTEND_DIR
    if not frontend.is_dir():
        raise BuildError(f"there is no frontend directory to build at {frontend}")
    for step in FRONTEND_STEPS:
        runner([*npm_command, *step], frontend)


def check_frontend_build(repo: Path) -> Path:
    """The built UI, or a message saying how to get it.

    Checked before anything is staged, so a failed build says so rather than producing a
    wheel with no UI in it — which would install, start, and then 503 on every page.
    """
    dist = repo / DIST_DIR
    missing = [
        str(path)
        for path in (dist / INDEX_FILENAME, dist / BUILD_MANIFEST)
        if not path.is_file()
    ]
    if missing:
        raise BuildError(
            "the frontend build is incomplete; missing "
            + " and ".join(missing)
            + ". Build it with `npm ci` and `npm run build` in "
            + str(repo / FRONTEND_DIR)
            + " (or drop --skip-frontend and let this script do it)"
        )
    return dist


def stage(repo: Path, destination: Path, dist: Path) -> Path:
    """Copies what a wheel needs into ``destination`` and adds the staged runtime files."""
    package = repo / PACKAGE_NAME
    if not package.is_dir():
        raise BuildError(f"no package directory at {package}")
    shutil.copytree(package, destination / PACKAGE_NAME, ignore=BUILD_IGNORE, copy_function=shutil.copy2)
    for name in ROOT_FILES:
        source = repo / name
        if source.is_file():
            shutil.copy2(source, destination / name)
    shutil.copytree(dist, destination / PACKAGE_NAME / WEB_PACKAGE_DIRNAME, copy_function=shutil.copy2)
    policy = repo / CUTTING_POLICY_SOURCE
    if not policy.is_file():
        raise BuildError(f"the cutting policy is not where the build expects: {policy}")
    shutil.copy2(policy, destination / PACKAGE_NAME / CUTTING_POLICY_FILENAME)
    return destination


def build_wheel(
    repo: Path,
    out: Path,
    *,
    skip_frontend: bool = False,
    npm_command: Sequence[str] = ("npm",),
    runner: Runner = _run,
) -> Path:
    """Builds the wheel into ``out`` from a staging copy, and returns its path."""
    if not skip_frontend:
        build_frontend(repo, npm_command, runner)
    dist = check_frontend_build(repo)

    version = package_version(repo)
    with tempfile.TemporaryDirectory(prefix=f"{DIST_NAME}-release-") as scratch:
        source = stage(repo, Path(scratch), dist)
        runner(
            [
                sys.executable,
                "-m",
                "build",
                "--wheel",
                "--no-isolation",
                "--outdir",
                str(out),
            ],
            source,
        )

    wheels = sorted(out.glob(f"{PACKAGE_NAME}-*.whl"))
    if not wheels:
        raise BuildError(f"the build wrote no wheel into {out}")
    if len(wheels) != 1:
        raise BuildError(
            f"{out} holds {len(wheels)} wheels ({', '.join(w.name for w in wheels)}); "
            "point --out at a directory of this version's own"
        )
    wheel = wheels[0]
    expected = f"{PACKAGE_NAME}-{version}-py3-none-any.whl"
    if wheel.name != expected:
        raise BuildError(
            f"built {wheel.name} but tekken_vod_helper.__version__ says {expected}; "
            "the version is not single-sourced"
        )
    return wheel


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python scripts/build_release.py",
        description="Build the installable pure wheel, with the built web UI inside it.",
    )
    parser.add_argument("--out", type=Path, required=True, help="directory for the wheel")
    parser.add_argument(
        "--skip-frontend",
        action="store_true",
        help="use the frontend/dist that is already built instead of building it",
    )
    parser.add_argument(
        "--npm",
        default="npm",
        metavar="CMD",
        help="the npm command to run, quoted as one argument "
        "(default: npm; a sandbox with no network wants, e.g., "
        "'python3 frontend/.offline-npm/run.py')",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="the repository to build (default: the one this script is standing in)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo = REPO_ROOT if args.repo is None else args.repo.resolve()
    try:
        wheel = build_wheel(
            repo,
            args.out.resolve(),
            skip_frontend=args.skip_frontend,
            npm_command=shlex.split(args.npm),
        )
    except BuildError as exc:
        print(f"build_release: {exc}", file=sys.stderr)
        return 1
    print(wheel)
    return 0


if __name__ == "__main__":
    sys.exit(main())
