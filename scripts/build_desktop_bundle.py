#!/usr/bin/env python3
"""Stages the self-contained backend the desktop shell ships (packets 23c and 23d).

    python scripts/build_desktop_bundle.py --out desktop/backend \
        --python-runtime path/to/extracted-install-only-python \
        --ffmpeg-dir /usr/bin

Packet 23d's production mode: `--python-runtime` alone, pointing at an extracted
python-build-standalone `install_only` tree **with the wheel already pip-installed into
it** (`<runtime python> -m pip install dist/*.whl`). The tree is staged as the bundle's
`python/`, the manifest records a `launch` block — `python/bin/python3` on POSIX,
`python/python.exe` on Windows, each with `["-m", "tekken_vod_helper"]` — and the shell
spawns that interpreter directly, so no `PYTHONPATH` and no separate `site-packages/`
are needed and the bundle carries no reference that does not move with it. A Windows
bundle in this mode has no `tvh.exe` (the owner's decision: the shell runs the bundled
interpreter, and no launcher `.exe` is produced or patched); its manifest records
`entrypoint: null` and the `launch` block.

The Electron shell (`desktop/src/backend.js`) looks for the backend as candidate two,
`<resources>/backend/` — the manifest's `launch` when it carries one, else `tvh` on
POSIX, `tvh.exe` on Windows — and `package.json`'s `extraResources` copies
`desktop/backend/` into the installed app. This script fills that directory: the packet
23a wheel's contents (or a checkout's package, with `--repo`; packet 23c's modes, kept
for compatibility), an optional interpreter staged under `python/`, optional
FFmpeg/ffprobe staged beside that interpreter, and a `bundle-manifest.json` recording
what was staged and what it hashes to.

The layout is chosen so the staged bundle needs nothing from the machine it runs on:

* the entrypoint is a generated launcher (POSIX) or the runtime's own console executable
  (Windows, where the wheel's `tvh` console script is a real `.exe` the shell can spawn);
* `ffmpeg_tools._resolve_local_tool` searches the directory of `sys.executable` first, so
  FFmpeg goes beside the staged interpreter — the same directory the entrypoint execs —
  and `--ffmpeg-dir` without a runtime is refused rather than staged where nothing would
  ever resolve it;
* the manifest records `self_contained`, and `verify_bundle` scans the tree for
  references that do not move with it (a copied venv's `pyvenv.cfg` and
  `orig-prefix.txt`, an entrypoint shebang or a copied Windows console script's
  embedded interpreter path naming an absolute location): a bundle that reads the
  build machine starts on the build machine and nowhere else, so such a bundle is
  refused unless explicitly staged as a preview (`--allow-non-self-contained`,
  manifest `self_contained: false`), and Windows is staged only from a `--venv`
  runtime whose console script can actually import the package;
* the manifest's SHA-256 digests are re-checked by `verify_bundle`, which the release
  workflow runs after staging and before `electron-builder` ever sees the directory.

Stdlib only, no network: the wheel is unzipped, trees are copied, digests are hashed.
The one command the script can run is the optional `--smoke` (the staged entrypoint with
`--version`), and it goes through the same injectable runner seam
`scripts/build_release.py` uses, so a test records the command instead of executing it.
Like its sibling, this script refuses to leave a half-built bundle behind and asserts its
contract in `tests/distribution/test_bundle.py`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

#: The repository, inferred from this file's location rather than the working directory.
REPO_ROOT = Path(__file__).resolve().parents[1]

PACKAGE_NAME = "tekken_vod_helper"
DIST_NAME = "tekken-vod-helper"

#: The staged directory's own names.
MANIFEST_NAME = "bundle-manifest.json"
RUNTIME_DIRNAME = "python"
SITE_PACKAGES_DIRNAME = "site-packages"

#: What `desktop/src/backend.js` spawns, per target: `tvh` on POSIX, `tvh.exe` on
#: Windows. The shell also accepts `tvh.cmd` on Windows, but the manifest and the
#: contract name the executable, and only a real console-script `.exe` earns that name.
#: Packet 23d's launch-based bundles do not spawn an entrypoint at all on Windows —
#: they spawn the manifest's `launch.command` — so `entrypoint` may be null there.
ENTRYPOINT_NAMES = {"posix": "tvh", "windows": "tvh.exe"}
TARGETS = tuple(ENTRYPOINT_NAMES)

#: What a launch-based bundle records in its manifest's `launch` block, besides the
#: command (the staged interpreter, relative to the bundle dir, forward slashes): the
#: arguments that start the app. `python -m tekken_vod_helper` is the package's own
#: default entrypoint (`tekken_vod_helper/__main__.py`), headless-capable.
LAUNCH_ARGS = ["-m", PACKAGE_NAME]

#: What the launch-based bundle's import probe runs through the staged interpreter:
#: the app package and the two server dependencies the bundle exists to serve. The
#: runner is injectable (the tests record the command instead of running it).
IMPORT_PROBE = "import tekken_vod_helper, fastapi, uvicorn"

#: The two tools the app shells out to, and the name the package ships its artwork under.
FFMPEG_TOOLS = ("ffmpeg", "ffprobe")
ICON_RELPATH = PurePosixPath(PACKAGE_NAME) / "kwtekken-icon.png"
DEFAULT_ICON_RELPATH = Path("desktop") / "icon.png"

#: What a staged package must carry for the app to start: the built UI (with the build id
#: the server reports) and the three committed assets the boundary and export code read.
#: `overlay_static` is a directory, the rest are files.
PACKAGE_REQUIRED_FILES = (
    "_web/index.html",
    "_web/build.json",
    "characters.txt",
    "cutting-policy.md",
    "kwtekken-icon.png",
)
PACKAGE_REQUIRED_DIRS = ("overlay_static",)

#: Where a staged runtime keeps its interpreter, as ``(directory under python/, name)``,
#: in the order this script looks. A venv has `bin/` (POSIX) or `Scripts/` (Windows);
#: python-build-standalone has `bin/` or a `python.exe` at the runtime root on Windows.
_INTERPRETER_SPOTS = (
    ("bin", "python"),
    ("bin", "python3"),
    ("Scripts", "python.exe"),
    ("", "python.exe"),
    ("bin", "pythonw"),
    ("Scripts", "pythonw.exe"),
)

#: The conventional interpreter path a generated launcher names when no runtime was
#: staged — the bundle then expects a runtime to be dropped under `python/` later.
_CONVENTIONAL_INTERPRETER = {"posix": "python/bin/python", "windows": "python/Scripts/python.exe"}

#: The `pyvenv.cfg` keys that name paths on the machine that built the venv, and the
#: file a Debian-style venv carries for the same fact. A copied venv reads its standard
#: library (and, on Windows, redirects `python.exe` itself) from wherever these point,
#: which is why a venv-based bundle is only ever a preview.
_VENV_CFG_KEYS = ("home", "base-prefix", "base-exec-prefix", "base-executable")
_ORIG_PREFIX_FILENAME = "orig-prefix.txt"

#: A `C:\...` or `C:/...` value, absolute on Windows and opaque to a POSIX `Path`.
_WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")

#: A `#!` line inside a launcher's bytes, up to the first newline or NUL. A false hit
#: on binary noise is possible and acceptable: the consequence of flagging a real
#: binary wrongly is a conservative refusal, and the direction of the error that lost
#: round 2 was silence on a real reference. The scan reads the *whole* entrypoint:
#: pip's real launcher stubs (distlib's t64.exe is ~108 KB, t64-arm.exe ~180 KB) put
#: the `#!` line past any small window (round 4), and launchers are hundreds of KB at
#: most, so reading all of them is cheap.
_EMBEDDED_SHEBANG_RE = re.compile(rb"#![^\r\n\x00]{1,1024}")

#: Files the sources carry that a staged bundle must not: the same cloud `build_release.py`
#: keeps out of the wheel, plus anything a previous run left behind.
_STAGE_IGNORE = shutil.ignore_patterns(
    "__pycache__", "*.py[cod]", ".pytest_cache", ".mypy_cache", "_web"
)

#: Where a checkout keeps the built UI and the cutting policy until they are staged.
FRONTEND_DIST = Path("frontend") / "dist"
CUTTING_POLICY_SOURCE = Path("docs") / "cutting-policy.md"
CUTTING_POLICY_FILENAME = "cutting-policy.md"
INDEX_FILENAME = "index.html"
BUILD_MANIFEST = "build.json"

Runner = Callable[[list[str], Path], None]

_VERSION_RE = re.compile(r"^__version__\s*=\s*[\"']([^\"']+)[\"']", re.M)


class BundleError(Exception):
    """A bundle that cannot be staged or does not verify; the message is the whole report."""


def _run(command: Sequence[str], cwd: Path) -> None:
    """Runs one step, inheriting the console — the same shape `build_release._run` has."""
    printable = " ".join(str(part) for part in command)
    print(f"+ {printable}", flush=True)
    try:
        subprocess.run([str(part) for part in command], cwd=str(cwd), check=True)
    except FileNotFoundError as exc:
        raise BundleError(f"{command[0]} could not be run: {exc}") from exc
    except subprocess.CalledProcessError as exc:
        raise BundleError(f"{printable} failed with exit status {exc.returncode}") from exc


def target_for_platform(platform: str | None = None) -> str:
    """`windows` on Windows hosts, `posix` everywhere else — the default target."""
    value = sys.platform if platform is None else platform
    return "windows" if value.startswith("win") else "posix"


def package_version(package_dir: Path) -> str:
    """``tekken_vod_helper.__version__`` of a staged package, read as text.

    Parsed rather than imported, exactly as `build_release.package_version` does it: the
    bundle must name the version of the code it carries, and reading one assignment of
    docstring and version needs no interpreter state.
    """
    source = (package_dir / "__init__.py").read_text(encoding="utf-8")
    match = _VERSION_RE.search(source)
    if match is None:
        raise BundleError(
            f"{package_dir}/__init__.py declares no __version__; the bundle needs one"
        )
    return match.group(1)


def read_build_id(package_dir: Path) -> str:
    """The `build_id` of the UI staged inside the package, from its `_web/build.json`.

    The same id the server answers with at `/api/v1/health`, so the manifest's record and
    the running app's report can be compared against each other.
    """
    path = package_dir / "_web" / BUILD_MANIFEST
    if not path.is_file():
        raise BundleError(f"the staged UI has no {BUILD_MANIFEST} at {path}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        build_id = manifest["build_id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise BundleError(f"{path} does not carry a build_id: {exc}") from exc
    if not isinstance(build_id, str) or not build_id:
        raise BundleError(f"{path} carries an empty build_id")
    return build_id


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_unpacked_package(package_dir: Path) -> None:
    """The UI the launcher would 503 without, checked before anything else is staged."""
    missing = [
        name
        for name in (*PACKAGE_REQUIRED_FILES, *PACKAGE_REQUIRED_DIRS)
        if not (package_dir / name).exists()
    ]
    if missing:
        raise BundleError(
            "the staged package is incomplete; missing "
            + " and ".join(missing)
            + f" under {package_dir}"
        )


def stage_package_from_wheel(wheel: Path, out: Path) -> Path:
    """Unzips the wheel's package and dist-info into ``out/site-packages``."""
    wheel = Path(wheel)
    if not wheel.is_file():
        raise BundleError(f"there is no wheel at {wheel}")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if not any(name.startswith(PACKAGE_NAME + "/") for name in names):
            raise BundleError(f"{wheel} carries no {PACKAGE_NAME}/ package")
        for name in names:
            parts = PurePosixPath(name).parts
            if name.startswith("/") or ".." in parts:
                raise BundleError(f"{wheel} carries an unsafe path: {name}")
        destination = out / SITE_PACKAGES_DIRNAME
        archive.extractall(destination)
    package = destination / PACKAGE_NAME
    if not package.is_dir():
        raise BundleError(f"{wheel} unpacked without a {PACKAGE_NAME}/ directory")
    _check_unpacked_package(package)
    return package


def stage_package_from_repo(repo: Path, out: Path) -> Path:
    """Stages a checkout's package the way `build_release.py` stages it for the wheel.

    The package plus the built UI from `frontend/dist` (placed at `_web`, which is what
    `resources.web_dir()` finds) and the cutting policy from `docs/`. A checkout with no
    built UI is refused here, for the same reason the wheel build refuses it: it would
    install, start, and then have no page to serve.
    """
    repo = Path(repo)
    package = repo / PACKAGE_NAME
    if not package.is_dir():
        raise BundleError(f"no package directory at {package}")
    dist = repo / FRONTEND_DIST
    missing = [
        str(dist / name)
        for name in (INDEX_FILENAME, BUILD_MANIFEST)
        if not (dist / name).is_file()
    ]
    if missing:
        raise BundleError(
            "the frontend build is incomplete; missing "
            + " and ".join(missing)
            + ". Build it with `npm ci` and `npm run build` in "
            + str(repo / FRONTEND_DIST.parent)
        )
    policy = repo / CUTTING_POLICY_SOURCE
    if not policy.is_file():
        raise BundleError(f"the cutting policy is not where the build expects: {policy}")

    destination = out / SITE_PACKAGES_DIRNAME / PACKAGE_NAME
    shutil.copytree(package, destination, ignore=_STAGE_IGNORE, copy_function=shutil.copy2)
    shutil.copytree(dist, destination / "_web", copy_function=shutil.copy2)
    shutil.copy2(policy, destination / CUTTING_POLICY_FILENAME)
    _check_unpacked_package(destination)
    return destination


def stage_runtime(source: Path, out: Path) -> Path:
    """Copies an interpreter tree (venv or standalone runtime) to ``out/python/``."""
    source = Path(source)
    if not source.is_dir():
        raise BundleError(f"there is no runtime directory at {source}")
    destination = out / RUNTIME_DIRNAME
    shutil.copytree(source, destination, copy_function=shutil.copy2)
    return destination


def find_runtime(out: Path) -> tuple[Path, Path] | None:
    """The staged runtime's ``(bin directory, interpreter)``, or ``None``.

    The entrypoint execs this interpreter, and FFmpeg is staged beside it: that directory
    is what `ffmpeg_tools._resolve_local_tool` derives from `sys.executable`, so "beside
    the interpreter" and "where tool discovery looks" are the same place by construction.
    """
    runtime = out / RUNTIME_DIRNAME
    if not runtime.is_dir():
        return None
    for spot, name in _INTERPRETER_SPOTS:
        candidate = runtime / spot / name if spot else runtime / name
        if candidate.is_file():
            return candidate.parent, candidate
    for spot in ("bin", "Scripts", ""):
        directory = runtime / spot if spot else runtime
        if not directory.is_dir():
            continue
        for candidate in sorted(directory.glob("python3*")):
            if candidate.is_file() and candidate.suffix != ".py":
                return candidate.parent, candidate
    raise BundleError(
        f"the runtime staged at {runtime} holds no python interpreter "
        "(looked for python, python3, python.exe, python3.* in bin/, Scripts/ and its root)"
    )


#: The interpreter the owner fixed for launch-based bundles, relative to the staged
#: runtime: `python/bin/python3` on POSIX, `python/python.exe` on Windows. The launch
#: contract is a name, not a lookup result: the generic `find_runtime` preference
#: order (which tries `bin/python` first) serves the compatibility modes, but a
#: launch bundle must record exactly these paths, so a tree carrying several
#: interpreters still records the one the shell contract speaks.
LAUNCH_INTERPRETER = {"posix": "bin/python3", "windows": "python.exe"}


def launch_interpreter(out: Path, target: str) -> Path:
    """The owner-mandated interpreter of a launch-based bundle, validated.

    Review round 3's finding: deriving `launch.command` from `find_runtime` recorded
    `python/bin/python` for a tree carrying both `bin/python` and `bin/python3` — a
    name the launch contract does not use, which verification then accepted. The
    target's own interpreter is therefore chosen by name and refused when the staged
    tree does not carry it, rather than approximated by a preference order.
    """
    relative = LAUNCH_INTERPRETER[target]
    interpreter = out / RUNTIME_DIRNAME / relative
    if not interpreter.is_file():
        raise BundleError(
            f"a {target} launch-based bundle needs {RUNTIME_DIRNAME}/{relative} — the "
            "interpreter the owner fixed for the launch contract — and the staged "
            f"runtime at {out / RUNTIME_DIRNAME} does not carry it (a "
            "python-build-standalone install_only tree does: bin/python3 on POSIX, "
            "python.exe at its root on Windows)"
        )
    return interpreter


def stage_ffmpeg(ffmpeg_dir: Path, out: Path, bin_dir: Path, target: str) -> list[Path]:
    """Copies ffmpeg and ffprobe beside the staged interpreter.

    A directory carries either the plain names or the `.exe` ones; the target's own
    spelling is preferred and the other is accepted as a fallback, because an
    operator's FFmpeg directory is not always named for the machine it will run on.

    ``bin_dir`` is the staged interpreter's directory and is required: that is the
    only place `ffmpeg_tools._resolve_local_tool` looks for them (it derives the
    search root from `sys.executable`), so a bundle without an interpreter has
    nowhere for the tools to live where discovery would find them. The caller
    refuses `--ffmpeg-dir` without a runtime rather than staging tools nobody can
    resolve until an interpreter is dropped in later.
    """
    ffmpeg_dir = Path(ffmpeg_dir)
    if not ffmpeg_dir.is_dir():
        raise BundleError(f"there is no FFmpeg directory at {ffmpeg_dir}")
    destination = bin_dir
    staged: list[Path] = []
    for tool in FFMPEG_TOOLS:
        ordered = (f"{tool}.exe", tool) if target == "windows" else (tool, f"{tool}.exe")
        found = next((ffmpeg_dir / name for name in ordered if (ffmpeg_dir / name).is_file()), None)
        if found is None:
            raise BundleError(f"{ffmpeg_dir} holds no {tool} (or {tool}.exe)")
        copied = destination / found.name
        shutil.copy2(found, copied)
        if target == "posix":
            copied.chmod(0o755)
        staged.append(copied)
    return staged


def stage_entrypoint(
    out: Path, target: str, runtime_source: Path | None, interpreter: Path | None = None
) -> Path:
    """The file `desktop/src/backend.js` spawns: a generated launcher or a copied `.exe`.

    On POSIX the launcher is generated, because it has to exec the interpreter *this*
    bundle staged rather than one recorded at build time — it references nothing that
    does not move with it. On Windows a generated batch file could not earn the name
    `tvh.exe` (the shell spawns it without a shell, which modern Node refuses for
    `.cmd`), and the contract names the executable, so the runtime's own console
    script — the `.exe` `pip install` created next to its `python.exe` — is what gets
    staged. That executable hard-codes the build machine's absolute path to the venv's
    `python.exe`, twice over: in the `#!` line it records before its appended script
    zip (which the self-containment scan reads out of the bytes), and in the redirector
    `python.exe` itself relies on the venv's `pyvenv.cfg`. A Windows bundle staged
    this way is therefore always preview-grade, and a redistributable Windows
    entrypoint needs a relocatable launcher the builder cannot compile (see
    `docs/full-stack-progress.md`, packet 23c follow-ups). `build_bundle` refuses
    `--wheel`/`--repo` with a Windows target before staging anything, because the
    copied launcher runs `python.exe` without a `PYTHONPATH` and could not see a
    staged `site-packages/`; and a Windows bundle without a source executable is
    refused rather than quietly downgraded to `tvh.cmd`.
    """
    name = ENTRYPOINT_NAMES[target]
    entrypoint = out / name
    if target == "windows":
        if runtime_source is None:
            raise BundleError(
                "a Windows bundle needs an entrypoint executable: stage from a venv whose "
                "`pip install` created Scripts/tvh.exe, or pass --python-runtime a runtime "
                "that provides one; this script cannot compile a relocatable .exe itself"
            )
        runtime_source = Path(runtime_source)
        for candidate in (runtime_source / "Scripts" / name, runtime_source / name):
            if candidate.is_file():
                shutil.copy2(candidate, entrypoint)
                return entrypoint
        raise BundleError(
            f"{runtime_source} carries no {name}: a Windows bundle needs the runtime's "
            "own console executable (what `pip install` writes under Scripts/)"
        )

    if interpreter is not None:
        # Launch mode: the generated launcher execs the very interpreter the
        # manifest's launch block names (the owner-mandated path), not a
        # find_runtime preference result.
        exec_path = interpreter.relative_to(out).as_posix()
    else:
        found = find_runtime(out)
        exec_path = found[1].relative_to(out).as_posix() if found else _CONVENTIONAL_INTERPRETER[target]
    entrypoint.write_text(
        f"""#!/bin/sh
# Generated by scripts/build_desktop_bundle.py — do not edit.
#
# The desktop shell (desktop/src/backend.js) starts this as the bundled backend and
# reads the one `open:` line it prints. It execs the interpreter staged under python/
# beside this file; when the bundle was staged from a wheel, the package it imports is
# the one under site-packages/, which this script puts on PYTHONPATH.
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if [ -d "$here/{SITE_PACKAGES_DIRNAME}" ]; then
  PYTHONPATH="$here/{SITE_PACKAGES_DIRNAME}"${{PYTHONPATH:+:$PYTHONPATH}}
  export PYTHONPATH
fi

exec "$here/{exec_path}" -c 'import sys; from {PACKAGE_NAME}.launcher import main; sys.exit(main())' "$@"
""",
        encoding="utf-8",
        newline="\n",
    )
    entrypoint.chmod(0o755)
    return entrypoint


def stage_icon(repo: Path, icon_out: Path) -> Path:
    """The desktop icon, from the checkout's committed artwork.

    `electron-builder`'s `files` list names `desktop/icon.png`, and the artwork is
    committed once at `tekken_vod_helper/kwtekken-icon.png`; staging it here keeps the
    binary copy out of the repository while the build still finds its icon.
    """
    source = Path(repo) / ICON_RELPATH
    if not source.is_file():
        raise BundleError(f"there is no icon to stage at {source}")
    icon_out = Path(icon_out)
    icon_out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, icon_out)
    return icon_out


def find_package(out: Path) -> Path | None:
    """The staged ``tekken_vod_helper`` package, wherever this staging mode put it.

    A wheel or repo staging leaves it under `site-packages/`; a venv carries its own
    install under the runtime's `lib/python*/site-packages` or `Lib/site-packages`.
    """
    staged = out / SITE_PACKAGES_DIRNAME / PACKAGE_NAME
    if (staged / "__init__.py").is_file():
        return staged
    runtime = out / RUNTIME_DIRNAME
    if runtime.is_dir():
        for candidate in sorted(runtime.glob("lib/python*/site-packages")) + sorted(
            runtime.glob("Lib/site-packages")
        ):
            package = candidate / PACKAGE_NAME
            if (package / "__init__.py").is_file():
                return package
    return None


def _rel(bundle_dir: Path, path: Path) -> str:
    try:
        return path.relative_to(bundle_dir).as_posix()
    except ValueError:
        return str(path)


def _points_outside(bundle_root: Path, value: str, base: Path) -> bool:
    """Whether a cfg value names a path the staged tree cannot carry with it.

    Absolute values (POSIX ``/...`` or Windows ``C:\\...``) were recorded on the build
    machine and resolve to wherever that machine put them; relative values are resolved
    where they sit. Either way the test is the same: does the answer land inside the
    bundle?
    """
    value = value.strip().strip('"').strip("'")
    if not value:
        return False
    candidate = Path(value)
    if not candidate.is_absolute() and not _WINDOWS_ABSOLUTE_RE.match(value):
        candidate = base / candidate
    return not candidate.resolve().is_relative_to(bundle_root)


def _is_absolute_reference(token: str) -> bool:
    """Whether a `#!` token names an absolute path: POSIX ``/...`` or Windows ``C:\\...``."""
    return token.startswith("/") or bool(_WINDOWS_ABSOLUTE_RE.match(token))


def _shebang_token(tail: str) -> str:
    """The interpreter token of a shebang line, with distlib's quoting handled.

    pip/distlib quotes the whole interpreter path when it contains spaces
    (``#!"C:\\Program Files\\...\\python.exe"``), so a whitespace split would
    truncate the token mid-path (round 4); a quoted token is taken up to its
    closing quote, and surrounding quotes are stripped either way before the
    absolute-path test.
    """
    tail = tail.strip()
    if tail.startswith('"'):
        end = tail.find('"', 1)
        token = tail[1:end] if end != -1 else tail[1:]
    else:
        token = tail.split()[0] if tail else ""
    return token.strip().strip('"').strip("'")


def _outside_references(
    bundle_dir: Path, entrypoint: Path | None, target_os: str | None = None,
    launch_based: bool = False,
) -> list[str]:
    """Every reference the staged tree carries that does not move with it.

    A copied venv is the usual offender: its `pyvenv.cfg` names the base interpreter
    (`home`, `base-prefix`, `base-exec-prefix`, `base-executable`) by a path on the
    build machine, a Debian-style venv's `orig-prefix.txt` records the same fact, and
    a Windows venv's `python.exe` is a redirector to it — so the bundle starts on the
    machine that built it and nowhere else.

    The entrypoint carries the same kind of reference in a different place: a text
    launcher's shebang, or — the case round 2 missed — a copied Windows console script,
    whose PE stub records `#!<absolute interpreter path>` (quoted when it contains
    spaces) before the script zip pip appends to it, so scanning a binary entrypoint
    for a readable line-one shebang finds nothing where a reference really is. Any
    absolute interpreter is flagged, *including one inside the bundle*: it names the
    build machine's copy of the bundle, which is exactly the location a
    redistributable must not depend on. Only `/bin/sh` and `/usr/bin/env` shebangs
    are relocatable by nature. The generated POSIX launcher is clean by construction
    (`#!/bin/sh` plus paths under ``$here``).

    A bundle that stages a copied launcher executable carries one more finding that
    needs no scan at all: the only Windows entrypoint the builder can stage there is a
    copied console-script launcher, and **none of them is relocatable**. That rule is
    about launcher executables only: a launch-based runtime bundle (packet 23d) stages
    no launcher at all — the shell spawns the manifest's `launch.command`, the bundled
    interpreter itself — so `launch_based` lifts the unconditional finding, and with no
    entrypoint file there is nothing to scan for shebangs.
    """
    bundle_dir = Path(bundle_dir)
    root = bundle_dir.resolve()
    findings: list[str] = []

    if target_os == "windows" and not launch_based:
        findings.append(
            f"{_rel(bundle_dir, entrypoint)} is a copied console-script launcher: "
            "no relocatable Windows entrypoint exists yet "
            "(docs/full-stack-progress.md, packet 23c follow-up 1)"
        )

    for cfg in sorted(bundle_dir.rglob("pyvenv.cfg")):
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            key, sep, value = line.partition("=")
            if not sep or key.strip() not in _VENV_CFG_KEYS:
                continue
            if _points_outside(root, value, cfg.parent):
                findings.append(
                    f"{_rel(bundle_dir, cfg)}: {key.strip()} = {value.strip()!r} "
                    "points outside the bundle"
                )

    for marker in sorted(bundle_dir.rglob(_ORIG_PREFIX_FILENAME)):
        value = marker.read_text(encoding="utf-8", errors="replace").strip()
        if value and _points_outside(root, value, marker.parent):
            findings.append(
                f"{_rel(bundle_dir, marker)}: names {value!r}, outside the bundle"
            )

    if entrypoint is None:
        return findings
    try:
        data = entrypoint.read_bytes()
    except OSError:
        data = b""
    if data.startswith(b"#!"):
        tail = data.split(b"\n", 1)[0][2:].decode("utf-8", "replace").strip()
        interpreter = _shebang_token(tail)
        if (
            _is_absolute_reference(interpreter)
            and interpreter != "/bin/sh"
            and interpreter != "/usr/bin/env"
        ):
            findings.append(
                f"{_rel(bundle_dir, entrypoint)}: its shebang names {interpreter}, "
                "an absolute path that does not move with the bundle"
            )
    else:
        # A binary entrypoint: a copied pip/distlib console script records the
        # interpreter it was built against as a `#!` line before its appended zip.
        # The whole file is read: the real stubs are ~108 KB and more (round 4).
        for match in _EMBEDDED_SHEBANG_RE.finditer(data):
            tail = match.group(0)[2:].decode("utf-8", "replace").strip()
            token = _shebang_token(tail)
            if _is_absolute_reference(token):
                findings.append(
                    f"{_rel(bundle_dir, entrypoint)}: its embedded interpreter path names "
                    f"{token}, the build machine's — a copied console-script launcher "
                    "does not move with the bundle"
                )
    return findings


def build_bundle(
    out: Path,
    *,
    wheel: Path | None = None,
    repo: Path | None = None,
    venv: Path | None = None,
    python_runtime: Path | None = None,
    ffmpeg_dir: Path | None = None,
    target: str | None = None,
    icon_out: Path | None = None,
    icon_repo: Path | None = None,
    allow_non_self_contained: bool = False,
    runner: Runner = _run,
    smoke: bool = False,
) -> dict:
    """Stages the bundle into ``out`` and returns its manifest.

    Exactly one package source — `--wheel`, `--repo`, or `--venv`, whose install is
    already inside — **or none at all when `--python-runtime` points at an
    `install_only` tree with the wheel already pip-installed into it** (packet 23d's
    production mode: the runtime *is* the package source, staged as the bundle's
    `python/`, no `PYTHONPATH` and no separate `site-packages/` needed, and the
    manifest records the `launch` block the shell spawns). A wheel plus a venv is
    refused on purpose: the launcher puts the staged
    `site-packages` on `PYTHONPATH`, so the venv's own copy of the package would be
    dead weight shadowed on every start.

    The staged bundle must be **self-contained**: nothing inside it may carry a
    reference that does not move with it, because a bundle that reads the build
    machine's venv base (a copied `--venv` does, through `pyvenv.cfg`) or records the
    build machine's interpreter path (a copied Windows console script does, in its
    bytes) starts on the build machine and nowhere else. Such a bundle is refused
    unless `allow_non_self_contained` says it is a preview: the manifest then records
    `self_contained: false` and the bundle is not redistributable. A launch-based
    runtime bundle with a clean tree verifies with the requirement in place.

    A Windows bundle must come from a `--venv` runtime **or** be a launch-based
    runtime bundle: the launcher modes stage the runtime's own console script, and
    that launcher runs the runtime's `python.exe` without a `PYTHONPATH`, so it cannot
    see the `site-packages/` a `--wheel` or `--repo` staging leaves beside it — the
    wheel has to be pip-installed into the runtime instead. The launch-based mode
    stages no launcher at all (the owner's decision: the shell runs the bundled
    interpreter directly), so Windows needs no relocatable `.exe` there.

    The desktop icon is staged wherever the package came from — `electron-builder`'s
    `files` list names `desktop/icon.png`, and the artwork is committed once at
    `tekken_vod_helper/kwtekken-icon.png`. It is read from `icon_repo`, else the
    `--repo` tree, else this repository.
    """
    sources = [name for name, value in (("wheel", wheel), ("repo", repo), ("venv", venv)) if value]
    launch_mode = python_runtime is not None and not sources
    if len(sources) != 1 and not launch_mode:
        raise BundleError(
            "exactly one package source is required: --wheel, --repo or --venv — or "
            "--python-runtime alone, an install_only tree with the wheel already "
            f"pip-installed into it (got {len(sources)}: {', '.join(sources) or 'none'})"
        )
    if venv and python_runtime:
        raise BundleError("--venv is itself the runtime; --python-runtime and --venv are one choice")
    if target is None:
        target = target_for_platform()
    if target not in TARGETS:
        raise BundleError(f"unknown target {target!r}; expected one of {', '.join(TARGETS)}")
    if target == "windows" and venv is None and not launch_mode:
        raise BundleError(
            "a Windows bundle is staged from a --venv runtime: its pip install created "
            "the Scripts/tvh.exe console script the bundle stages, and that launcher runs "
            "the runtime's python.exe without a PYTHONPATH, so it cannot see the "
            "site-packages/ a --wheel or --repo staging leaves beside it; install the "
            "wheel into the venv first — or pass --python-runtime alone, an install_only "
            "tree with the wheel pip-installed into it, and the shell launches the "
            "bundled interpreter directly (no launcher .exe)"
        )
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise BundleError(
            f"{out} already holds a bundle; remove it or point --out somewhere else "
            "(this script never merges into an existing directory)"
        )
    created = not out.exists()
    out.mkdir(parents=True, exist_ok=True)

    try:
        return _stage(
            out, target, wheel, repo, venv, python_runtime, ffmpeg_dir, icon_out,
            icon_repo or repo or REPO_ROOT, allow_non_self_contained, runner, smoke,
        )
    except BundleError:
        # A refused build leaves nothing behind: the directory it started is one the
        # caller may point at again, and a half-staged bundle is worse than no bundle.
        if created:
            shutil.rmtree(out, ignore_errors=True)
        raise


def _stage(
    out: Path,
    target: str,
    wheel: Path | None,
    repo: Path | None,
    venv: Path | None,
    python_runtime: Path | None,
    ffmpeg_dir: Path | None,
    icon_out: Path | None,
    icon_repo: Path,
    allow_non_self_contained: bool,
    runner: Runner,
    smoke: bool,
) -> dict:
    """The staging itself, split out so ``build_bundle`` can undo a refusal."""
    launch_mode = python_runtime is not None and wheel is None and repo is None and venv is None
    if wheel:
        package = stage_package_from_wheel(Path(wheel), out)
    elif repo:
        package = stage_package_from_repo(Path(repo), out)
    else:
        package = None  # the runtime carries its own install; located after the copy

    runtime_source = venv or python_runtime
    if runtime_source:
        stage_runtime(Path(runtime_source), out)
    if launch_mode:
        # The owner fixed the launch contract to names: python/bin/python3 on POSIX,
        # python/python.exe on Windows. The generic find_runtime preference order
        # (bin/python first) would record a name the shell contract does not speak
        # (review round 3, P2), so launch mode selects and validates the target's
        # own interpreter; the compatibility modes keep find_runtime's lookup.
        interpreter = launch_interpreter(out, target)
        runtime = (interpreter.parent, interpreter)
    else:
        runtime = find_runtime(out)

    if package is None:
        package = find_package(out)
        if package is None:
            if launch_mode:
                raise BundleError(
                    f"the --python-runtime tree staged at {out / RUNTIME_DIRNAME} holds no "
                    f"installed {PACKAGE_NAME}; install the wheel into it first "
                    "(<runtime python> -m pip install dist/*.whl) — the launch-based mode "
                    "takes the package from inside the runtime"
                )
            raise BundleError(
                f"the venv staged at {out / RUNTIME_DIRNAME} holds no installed "
                f"{PACKAGE_NAME}; install the wheel into it first"
            )
    version = package_version(package)
    build_id = read_build_id(package)

    ffmpeg_staged: list[Path] = []
    if ffmpeg_dir:
        if runtime is None:
            raise BundleError(
                "--ffmpeg-dir needs a staged interpreter: ffmpeg and ffprobe are staged "
                "beside python/'s interpreter, the directory ffmpeg_tools."
                "_resolve_local_tool derives from sys.executable, and a bundle with no "
                "interpreter has nowhere for them to live where discovery finds them; "
                "pass --python-runtime or --venv"
            )
        ffmpeg_staged = stage_ffmpeg(Path(ffmpeg_dir), out, runtime[0], target)
    if launch_mode and target == "windows":
        # The owner's decision: the shell runs the bundled interpreter, recorded in the
        # manifest's launch block. No launcher .exe is produced or patched, so there is
        # no entrypoint file to stage — and the unconditional "Windows is a preview"
        # finding, which is about copied launcher executables, does not apply.
        entrypoint = None
    else:
        entrypoint = stage_entrypoint(
            out,
            target,
            Path(runtime_source) if runtime_source else None,
            interpreter=runtime[1] if launch_mode else None,
        )

    icon_out = Path(icon_out) if icon_out else icon_repo / DEFAULT_ICON_RELPATH
    stage_icon(icon_repo, icon_out)

    package_rel = package.relative_to(out).as_posix()
    files = {}
    if entrypoint is not None:
        files[entrypoint.relative_to(out).as_posix()] = sha256_file(entrypoint)
    if runtime is not None:
        files[runtime[1].relative_to(out).as_posix()] = sha256_file(runtime[1])
    for tool in ffmpeg_staged:
        files[tool.relative_to(out).as_posix()] = sha256_file(tool)
    icon_in_package = package / ICON_RELPATH.name
    if icon_in_package.is_file():
        files[f"{package_rel}/{ICON_RELPATH.name}"] = sha256_file(icon_in_package)

    findings = _outside_references(out, entrypoint, target, launch_based=launch_mode)
    self_contained = not findings
    manifest = {
        "schema": 1,
        "version": version,
        "build_id": build_id,
        "target_os": target,
        "entrypoint": entrypoint.name if entrypoint is not None else None,
    }
    if launch_mode:
        # Forward slashes on every target: the shell joins this onto the backend
        # directory itself, on both platforms (packet 23d's owner decision).
        manifest["launch"] = {
            "command": runtime[1].relative_to(out).as_posix(),
            "args": list(LAUNCH_ARGS),
        }
    manifest.update({
        "bundled_ffmpeg": bool(ffmpeg_staged),
        "self_contained": self_contained,
        "python_runtime": runtime[1].relative_to(out).as_posix() if runtime else None,
        "package_dir": package_rel,
        "files": dict(sorted(files.items())),
    })
    (out / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    if not self_contained and not allow_non_self_contained:
        raise BundleError(
            "the staged bundle is not self-contained: "
            + "; ".join(findings)
            + ". A copied venv (or a copied Windows console script) is not a "
            "redistributable runtime: stage --python-runtime with a self-contained tree "
            "(python-build-standalone or equivalent), or pass --allow-non-self-contained "
            "to stage a preview bundle whose manifest records self_contained=false"
        )
    if findings:
        print(
            "build_desktop_bundle: preview bundle — it carries references that do not "
            "move with it: " + "; ".join(findings),
            file=sys.stderr,
        )

    # A preview bundle (allowed above) verifies structurally only: the outside
    # references are known and recorded in the manifest, not a defect to re-litigate.
    problems = verify_bundle(
        out, target_os=target, require_self_contained=self_contained, runner=runner
    )
    if problems:
        raise BundleError("the staged bundle did not verify: " + "; ".join(problems))

    if smoke:
        if entrypoint is not None:
            runner([str(entrypoint.resolve()), "--version"], out)
        else:
            # A launch-based Windows bundle has no entrypoint file; the smoke runs the
            # same command the manifest tells the shell to spawn. The executable is
            # resolved for the same reason the import probe resolves its own: the
            # runner starts it with `out` as its cwd, so a relative --out would make
            # a relative executable unfindable.
            runner(
                [
                    str((out / manifest["launch"]["command"]).resolve()),
                    *manifest["launch"]["args"],
                    "--version",
                ],
                out,
            )
    return manifest


def _launch_problems(bundle_dir: Path, launch: dict, runner: Runner) -> list[str]:
    """What is wrong with a manifest's `launch` block, as sentences (empty: it is sound).

    The command must name a file inside the bundle: relative (an absolute path was
    recorded on the build machine and does not move with it), no `..` (it would escape
    the bundle directory), and present. The import probe then runs the bundled
    interpreter itself — `tekken_vod_helper`, `fastapi` and `uvicorn` — through the
    injectable runner, so a bundle whose runtime cannot import the app the shell is
    about to launch fails verification here instead of on the user's machine. The
    probe runs **only** when the path validation passed: a rejected command is never
    handed to the runner, and the executable is resolved against the original working
    directory first — the runner starts it with the bundle directory as its cwd, so a
    relative executable would be looked for *inside* the bundle and fail with ENOENT
    whenever `--out`/`--verify-only` is itself relative (as the workflow's
    `desktop/backend` is).
    """
    problems: list[str] = []
    command = launch.get("command")
    args = launch.get("args")
    if not isinstance(command, str) or not command:
        problems.append(f"{MANIFEST_NAME}'s launch carries no usable command")
        command = None
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        problems.append(f"{MANIFEST_NAME}'s launch args are not a list of strings")
        args = None
    path_ok = True
    if command is not None:
        candidate = Path(command)
        if candidate.is_absolute() or _WINDOWS_ABSOLUTE_RE.match(command):
            problems.append(
                f"{MANIFEST_NAME}'s launch.command {command!r} is an absolute path; it "
                "must be relative to the bundle directory"
            )
            path_ok = False
        elif ".." in candidate.parts:
            problems.append(
                f"{MANIFEST_NAME}'s launch.command {command!r} escapes the bundle directory"
            )
            path_ok = False
        elif not (bundle_dir / command).is_file():
            problems.append(
                f"{MANIFEST_NAME}'s launch.command {command!r} is not a file in {bundle_dir}"
            )
            path_ok = False
    if path_ok and command is not None and args is not None:
        try:
            runner([str((bundle_dir / command).resolve()), "-c", IMPORT_PROBE], bundle_dir)
        except (BundleError, OSError, subprocess.SubprocessError) as exc:
            problems.append(
                "the bundled runtime cannot import tekken_vod_helper, fastapi and uvicorn: "
                f"{exc}"
            )
    return problems


def verify_bundle(
    bundle_dir: Path,
    target_os: str = "posix",
    require_self_contained: bool = True,
    runner: Runner = _run,
) -> list[str]:
    """Everything wrong with a staged bundle, as a list of sentences (empty: it verifies).

    Checks the manifest against the target and against the bytes it describes: the
    entrypoint's name and existence (or, for a launch-based bundle, the `launch`
    block — a command that exists inside the bundle, is not absolute and does not
    escape it, plus an import probe that runs `tekken_vod_helper`, `fastapi` and
    `uvicorn` through the staged interpreter via the injectable `runner`), the
    package's required members, the version and build id single-sourced from the
    staged code, every recorded digest, and — unless `require_self_contained` is
    lifted for a deliberately-staged preview — every reference that does not move
    with the bundle (a copied venv's `pyvenv.cfg`, a Debian-style `orig-prefix.txt`,
    an entrypoint shebang or a copied console script's embedded interpreter path
    naming an absolute location). A manifest that *claims* `self_contained` while
    carrying any of those is a contradiction and fails under either setting. It
    reads the tree it is given and writes nothing, so the release workflow can run
    it between staging and `electron-builder`.
    """
    bundle_dir = Path(bundle_dir)
    if target_os not in TARGETS:
        return [f"unknown target_os {target_os!r}; expected one of {', '.join(TARGETS)}"]
    problems: list[str] = []

    manifest_path = bundle_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return [f"{manifest_path} is missing"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"{manifest_path} is not valid JSON: {exc}"]
    if not isinstance(manifest, dict):
        return [f"{manifest_path} does not hold a JSON object"]

    for key in (
        "version",
        "build_id",
        "target_os",
        "entrypoint",
        "bundled_ffmpeg",
        "self_contained",
        "files",
    ):
        if key not in manifest:
            problems.append(f"{MANIFEST_NAME} carries no {key!r}")
    if problems:
        return problems

    if manifest["target_os"] != target_os:
        problems.append(
            f"{MANIFEST_NAME} targets {manifest['target_os']!r} but the bundle is being "
            f"verified for {target_os!r}"
        )

    launch = manifest.get("launch")
    if launch is not None and not isinstance(launch, dict):
        problems.append(f"{MANIFEST_NAME}'s launch is not an object")
        launch = None
    entrypoint = manifest["entrypoint"]
    if launch is None and entrypoint is None:
        problems.append(
            f"{MANIFEST_NAME} carries no entrypoint and no launch: the shell would have "
            "nothing to spawn"
        )
    if entrypoint is not None:
        expected_entrypoint = ENTRYPOINT_NAMES[target_os]
        if entrypoint != expected_entrypoint:
            problems.append(
                f"{MANIFEST_NAME} names entrypoint {entrypoint!r}; a {target_os} "
                f"bundle's entrypoint is {expected_entrypoint!r}"
            )
        if not (bundle_dir / expected_entrypoint).is_file():
            problems.append(f"the entrypoint {expected_entrypoint} is not in {bundle_dir}")
    if launch is not None:
        problems.extend(_launch_problems(bundle_dir, launch, runner))

    package_dir = bundle_dir / str(manifest.get("package_dir", ""))
    if not (package_dir / "__init__.py").is_file():
        package_dir = find_package(bundle_dir) or package_dir
    if not (package_dir / "__init__.py").is_file():
        problems.append(f"no {PACKAGE_NAME} package staged under {bundle_dir}")
    else:
        for name in PACKAGE_REQUIRED_FILES:
            if not (package_dir / name).is_file():
                problems.append(f"the staged package is missing {name}")
        for name in PACKAGE_REQUIRED_DIRS:
            if not (package_dir / name).is_dir():
                problems.append(f"the staged package is missing {name}/")
        try:
            staged_version = package_version(package_dir)
        except BundleError as exc:
            problems.append(str(exc))
        else:
            if staged_version != manifest["version"]:
                problems.append(
                    f"{MANIFEST_NAME} says version {manifest['version']!r} but the staged "
                    f"package says {staged_version!r}"
                )
        build_json = package_dir / "_web" / BUILD_MANIFEST
        if build_json.is_file():
            try:
                staged_build_id = json.loads(build_json.read_text(encoding="utf-8"))["build_id"]
            except (ValueError, KeyError, TypeError) as exc:
                problems.append(f"{build_json} carries no usable build_id: {exc}")
            else:
                if staged_build_id != manifest["build_id"]:
                    problems.append(
                        f"{MANIFEST_NAME} says build_id {manifest['build_id']!r} but "
                        f"{build_json} says {staged_build_id!r}"
                    )

    runtime_rel = manifest.get("python_runtime")
    if runtime_rel and not (bundle_dir / str(runtime_rel)).is_file():
        problems.append(f"{MANIFEST_NAME} names a missing interpreter {runtime_rel}")

    files = manifest["files"]
    if not isinstance(files, dict) or not files:
        problems.append(f"{MANIFEST_NAME} carries no file digests")
        return problems
    for relpath, digest in files.items():
        path = bundle_dir / str(relpath)
        if not path.is_file():
            problems.append(f"{MANIFEST_NAME} digests a missing file: {relpath}")
            continue
        actual = sha256_file(path)
        if actual != digest:
            problems.append(f"{relpath} does not match its digest ({actual} != {digest})")
    if manifest["bundled_ffmpeg"]:
        for tool in FFMPEG_TOOLS:
            if not any(Path(str(relpath)).name.startswith(tool) for relpath in files):
                problems.append(f"the manifest bundles FFmpeg but records no {tool}")

    entrypoint_rel = manifest["entrypoint"]
    entrypoint_path = bundle_dir / str(entrypoint_rel) if entrypoint_rel else None
    findings = _outside_references(
        bundle_dir, entrypoint_path, target_os, launch_based=launch is not None
    )
    if manifest["self_contained"] and findings:
        problems.append(
            f"{MANIFEST_NAME} claims the bundle is self-contained, but it carries "
            "references that do not move with it: " + "; ".join(findings)
        )
    elif require_self_contained:
        problems.extend(findings)
    return problems


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python scripts/build_desktop_bundle.py",
        description=(
            "Stage the self-contained backend directory desktop/backend/: the wheel's "
            "contents, an optional interpreter and FFmpeg, the desktop icon, and a "
            "bundle-manifest.json."
        ),
    )
    parser.add_argument("--out", type=Path, default=None, help="the bundle directory to stage")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--wheel", type=Path, default=None, help="the packet 23a wheel to stage")
    source.add_argument("--repo", type=Path, default=None, help="stage a checkout's package instead")
    source.add_argument(
        "--venv",
        type=Path,
        default=None,
        help="stage this venv (with the wheel already installed into it) as runtime and package",
    )
    parser.add_argument(
        "--python-runtime",
        type=Path,
        default=None,
        help=(
            "a standalone interpreter tree (python-build-standalone install_only, extracted) "
            "to stage under python/. Alone — with no --wheel/--repo/--venv — it is packet "
            "23d's production mode: the tree must already carry the wheel pip-installed "
            "into it, and the manifest records the launch block the shell spawns"
        ),
    )
    parser.add_argument(
        "--ffmpeg-dir",
        type=Path,
        default=None,
        help=(
            "a directory holding ffmpeg and ffprobe (or their .exe variants); staged "
            "beside the interpreter, so a runtime is required (see docs/licensing.md "
            "for which FFmpeg builds may be shipped)"
        ),
    )
    parser.add_argument(
        "--allow-non-self-contained",
        action="store_true",
        help=(
            "stage a bundle that references paths outside itself (a copied venv does) as "
            "a preview: the manifest records self_contained=false and the bundle is not "
            "redistributable"
        ),
    )
    parser.add_argument(
        "--target",
        choices=TARGETS,
        default=None,
        help="the platform the bundle runs on (default: this machine's)",
    )
    parser.add_argument(
        "--icon-out",
        type=Path,
        default=None,
        help=f"where to stage desktop/icon.png (default: the repo's {DEFAULT_ICON_RELPATH})",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="run the staged entrypoint with --version once staged",
    )
    parser.add_argument(
        "--verify-only",
        type=Path,
        default=None,
        metavar="DIR",
        help="verify an already staged bundle instead of building one",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target = args.target or target_for_platform()

    if args.verify_only is not None:
        if args.out or args.wheel or args.repo or args.venv or args.python_runtime:
            print("build_desktop_bundle: --verify-only takes no build arguments", file=sys.stderr)
            return 2
        problems = verify_bundle(
            args.verify_only,
            target_os=target,
            require_self_contained=not args.allow_non_self_contained,
        )
        for problem in problems:
            print(f"build_desktop_bundle: {problem}", file=sys.stderr)
        if problems:
            return 1
        print(f"{args.verify_only}: bundle verified ({target})")
        return 0

    if args.out is None:
        parser.error("--out is required (or pass --verify-only)")
    try:
        manifest = build_bundle(
            args.out,
            wheel=args.wheel,
            repo=args.repo,
            venv=args.venv,
            python_runtime=args.python_runtime,
            ffmpeg_dir=args.ffmpeg_dir,
            target=target,
            icon_out=args.icon_out,
            allow_non_self_contained=args.allow_non_self_contained,
            smoke=args.smoke,
        )
    except BundleError as exc:
        print(f"build_desktop_bundle: {exc}", file=sys.stderr)
        return 1
    spawned = manifest["entrypoint"] or " ".join(
        [str(manifest["launch"]["command"]), *manifest["launch"]["args"]]
    )
    print(
        f"staged {args.out}: {spawned} {manifest['version']} "
        f"(build {manifest['build_id']}, {manifest['target_os']}, "
        f"ffmpeg={'yes' if manifest['bundled_ffmpeg'] else 'no'}, "
        f"self-contained={'yes' if manifest['self_contained'] else 'no — preview only'})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())