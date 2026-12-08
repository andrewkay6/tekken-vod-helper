"""Packet 23c — the desktop bundle builder, the licensing record and the CI jobs.

The bundle is staged here from fake trees in a temporary directory: a repository shaped
like this one, a wheel assembled by hand (a wheel is a zip), a venv and a standalone
runtime with a fake interpreter, and an FFmpeg directory with fake binaries. That is
enough to prove every decision the builder makes — the entrypoint's name per target,
where FFmpeg lands, what the manifest records, what verification refuses — without a
network, a real interpreter, or a single write into the real `desktop/`.

The one check that reaches outside the temporary directory is the resolution check:
`ffmpeg_tools._resolve_local_tool` is the real function, driven with `sys.executable`
and the module's `__file__` pointed at the staged layout, because "FFmpeg beside the
bundled executable" is only a promise until the app's own discovery code answers yes.

The workflow checks parse `.github/workflows/release.yml` with a strict subset parser
defined below rather than PyYAML (which this environment does not carry): the file is
kept in block-style YAML only, and anything outside the subset the parser accepts is a
failure, which is the point of the check.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tekken_vod_helper import ffmpeg_tools

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "build_desktop_bundle.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
LICENSING = REPO_ROOT / "docs" / "licensing.md"

#: The fake package's version and the fake UI's build id, deliberately nothing like the
#: real ones: a manifest naming them means the bundle read the tree it was pointed at.
FAKE_VERSION = "9.9.9"
FAKE_BUILD_ID = "web-fake00000000"

#: The package members every staged package must carry, as the builder itself defines
#: them — asserted here against the manifest's own vocabulary so the two cannot drift.
PACKAGE_MEMBERS = (
    "_web/index.html",
    "_web/build.json",
    "overlay_static",
    "characters.txt",
    "cutting-policy.md",
    "kwtekken-icon.png",
)


def load_bundle_script():
    spec = importlib.util.spec_from_file_location("tvh_build_desktop_bundle", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bundle = load_bundle_script()


def write(path: Path, text: str = "placeholder") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def package_members(with_web: bool = True) -> dict[str, bytes]:
    """The bytes of a complete ``tekken_vod_helper`` package, keyed by package path."""
    members = {
        "__init__.py": f'"""Fake."""\n\n__version__ = "{FAKE_VERSION}"\n'.encode(),
        "launcher.py": b"def main(argv=None):\n    return 0\n",
        "characters.txt": b"Jin\nKazuya\n",
        "kwtekken-icon.png": b"fake-kwtekken-icon",
        "overlay_static/index.html": b"<html>overlay</html>",
        "cutting-policy.md": b"# Cutting policy\n\ndefinite ends only\n",
    }
    if with_web:
        members["_web/index.html"] = b"<html><script src='/assets/app.js'></script></html>"
        members["_web/build.json"] = json.dumps({"build_id": FAKE_BUILD_ID}).encode()
        members["_web/assets/app.js"] = b"console.log('ui')\n"
    return members


def fake_repo(root: Path) -> Path:
    """A tree shaped like this repository and small enough to stage in a test."""
    repo = root / "repo"
    package = repo / "tekken_vod_helper"
    for name, data in package_members(with_web=False).items():
        write(package / name).write_bytes(data)
    (repo / "frontend" / "dist").mkdir(parents=True, exist_ok=True)
    write(repo / "frontend" / "dist" / "index.html", "<html>ui</html>")
    write(repo / "frontend" / "dist" / "build.json", json.dumps({"build_id": FAKE_BUILD_ID}))
    write(repo / "frontend" / "dist" / "assets" / "app.js", "console.log('ui')\n")
    write(repo / "docs" / "cutting-policy.md", "# Cutting policy\n\ndefinite ends only\n")
    return repo


def fake_wheel(root: Path, repo: Path, with_web: bool = True, filename: str | None = None) -> Path:
    """A wheel assembled by hand: a zip with the package and a dist-info, nothing else."""
    wheel = root / "dist" / (filename or f"tekken_vod_helper-{FAKE_VERSION}-py3-none-any.whl")
    wheel.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel, "w") as archive:
        for member, data in package_members(with_web=with_web).items():
            archive.writestr(f"tekken_vod_helper/{member}", data)
        archive.writestr(
            f"tekken_vod_helper-{FAKE_VERSION}.dist-info/METADATA",
            f"Name: tekken-vod-helper\nVersion: {FAKE_VERSION}\n",
        )
    return wheel


def fill_site_packages(site_packages: Path) -> Path:
    package = site_packages / "tekken_vod_helper"
    for name, data in package_members().items():
        write(package / name).write_bytes(data)
    return package


def fake_posix_runtime(root: Path) -> Path:
    """A standalone POSIX runtime: one fake interpreter under ``bin/``."""
    runtime = root / "runtime"
    interpreter = write(runtime / "bin" / "python3", "#!/bin/sh\nexit 0\n")
    interpreter.chmod(0o755)
    return runtime


def fake_posix_venv(root: Path) -> Path:
    """A POSIX venv with the wheel already installed into it."""
    venv = root / "venv"
    interpreter = write(venv / "bin" / "python", "#!/bin/sh\nexit 0\n")
    interpreter.chmod(0o755)
    write(venv / "bin" / "tvh", "#!/abs/build/machine/venv/bin/python\n")
    fill_site_packages(venv / "lib" / "python3.13" / "site-packages")
    write(venv / "pyvenv.cfg", "home = /abs/build/machine\n")
    return venv


def fake_windows_venv(root: Path) -> Path:
    """A Windows venv: ``Scripts`` carries the interpreter and the console executables."""
    venv = root / "wvenv"
    (venv / "Scripts").mkdir(parents=True, exist_ok=True)
    (venv / "Scripts" / "python.exe").write_bytes(b"MZfake-python")
    (venv / "Scripts" / "tvh.exe").write_bytes(b"MZfake-tvh-console-script")
    fill_site_packages(venv / "Lib" / "site-packages")
    write(venv / "pyvenv.cfg", "home = C:\\abs\\build\\machine\n")
    return venv


def fake_pip_launcher(stub_size: int, shebang: bytes) -> bytes:
    """A console-script launcher shaped like pip's real one.

    pip/distlib writes ``[PE stub][#!<interpreter> line][appended script zip]`` — the
    build machine's interpreter path recorded in the executable's bytes. The stub size
    is parameterised because the real ones are large (distlib's t64.exe is ~108 KB,
    t64-arm.exe ~180 KB), which is what put the `#!` line past round 3's 64 KiB scan
    window (round 4). ``shebang`` includes the ``#!`` and its line ending.
    """
    assert stub_size >= 2
    return (
        b"MZ" + b"\x90" * (stub_size - 2)
        + shebang
        + b"PK\x03\x04" + b"\x00" * 32
    )


def fake_windows_venv_with_pip_launcher(root: Path) -> Path:
    """A Windows venv whose console script is shaped like pip's real one."""
    venv = root / "wvenv-launcher"
    (venv / "Scripts").mkdir(parents=True, exist_ok=True)
    (venv / "Scripts" / "python.exe").write_bytes(b"MZfake-python")
    (venv / "Scripts" / "tvh.exe").write_bytes(
        fake_pip_launcher(64, b"#!D:\\a\\repo\\build-runtime\\python.exe\r\n")
    )
    fill_site_packages(venv / "Lib" / "site-packages")
    write(venv / "pyvenv.cfg", "home = C:\\abs\\build\\machine\n")
    return venv


def fake_windows_venv_big_stub_launcher(root: Path) -> Path:
    """A launcher whose stub is larger than any small scan window (round 4).

    The `#!` line sits at ~108 KB into the file — past a 64 KiB window — so a scan
    that stops early never sees the reference the manifest's `self_contained` claim
    rests on.
    """
    venv = root / "wvenv-bigstub"
    (venv / "Scripts").mkdir(parents=True, exist_ok=True)
    (venv / "Scripts" / "python.exe").write_bytes(b"MZ" + b"\x90" * 100)
    (venv / "Scripts" / "tvh.exe").write_bytes(
        fake_pip_launcher(108_000, b"#!D:\\a\\repo\\rt\\python.exe\r\n")
    )
    fill_site_packages(venv / "Lib" / "site-packages")
    write(venv / "pyvenv.cfg", "home = C:\\abs\\build\\machine\n")
    return venv


def fake_windows_venv_quoted_launcher(root: Path) -> Path:
    """A launcher whose interpreter path is quoted because it contains spaces (round 4).

    distlib writes ``#!"C:\\Program Files\\Py\\python.exe"``; a token extracted by
    whitespace split truncates mid-path, and a token that starts with a quote fails
    the absolute-path test — the reference slips through. No pyvenv.cfg here, so the
    quoted path is the only reference the scan can find.
    """
    venv = root / "wvenv-quoted"
    (venv / "Scripts").mkdir(parents=True, exist_ok=True)
    (venv / "Scripts" / "python.exe").write_bytes(b"MZ" + b"\x90" * 100)
    (venv / "Scripts" / "tvh.exe").write_bytes(
        fake_pip_launcher(64, b'#!"C:\\Program Files\\Py\\python.exe"\r\n')
    )
    fill_site_packages(venv / "Lib" / "site-packages")
    return venv


def fake_windows_runtime_without_cfg(root: Path) -> Path:
    """A standalone Windows runtime tree with the wheel pip-installed, no pyvenv.cfg.

    The reviewer's round-4 probe: ``--venv`` accepts *any* runtime tree, and only a
    pyvenv.cfg used to make the difference visible — a pip-installed
    python-build-standalone tree passed the gate with a clean verify. The
    unconditional Windows finding must catch this tree whatever its shape (round 4).
    """
    runtime = root / "pbs-runtime"
    (runtime / "Scripts").mkdir(parents=True, exist_ok=True)
    (runtime / "Scripts" / "python.exe").write_bytes(b"MZ" + b"\x90" * 100)
    (runtime / "Scripts" / "tvh.exe").write_bytes(
        fake_pip_launcher(108_000, b"#!D:\\a\\repo\\rt\\python.exe\r\n")
    )
    fill_site_packages(runtime / "Lib" / "site-packages")
    return runtime


def fake_ffmpeg_dir(root: Path, windows: bool = False) -> Path:
    directory = root / ("wffmpeg" if windows else "ffmpeg")
    directory.mkdir(parents=True, exist_ok=True)
    suffix = ".exe" if windows else ""
    for tool in ("ffmpeg", "ffprobe"):
        (directory / f"{tool}{suffix}").write_bytes(f"fake-{tool}".encode())
    return directory


@pytest.fixture(scope="module")
def tree(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("bundle-tree")
    repo = fake_repo(root)
    return SimpleNamespace(
        root=root,
        repo=repo,
        wheel=fake_wheel(root, repo),
        webless_wheel=fake_wheel(root, repo, with_web=False, filename="no-web.whl"),
        runtime=fake_posix_runtime(root),
        venv=fake_posix_venv(root),
        wvenv=fake_windows_venv(root),
        wvenv_launcher=fake_windows_venv_with_pip_launcher(root),
        wvenv_bigstub=fake_windows_venv_big_stub_launcher(root),
        wvenv_quoted=fake_windows_venv_quoted_launcher(root),
        pbs_runtime=fake_windows_runtime_without_cfg(root),
        ffmpeg=fake_ffmpeg_dir(root),
        wffmpeg=fake_ffmpeg_dir(root, windows=True),
    )


def stage(
    tmp_path: Path,
    tree: SimpleNamespace,
    name: str = "backend",
    **kwargs,
) -> Path:
    """One staged bundle in a fresh directory, icon always inside the temporary tree."""
    out = tmp_path / name
    bundle.build_bundle(
        out,
        icon_out=tmp_path / "desktop" / "icon.png",
        icon_repo=tree.repo,
        **kwargs,
    )
    return out


def manifest_of(out: Path) -> dict:
    return json.loads((out / "bundle-manifest.json").read_text(encoding="utf-8"))


# --- the staged bundle, POSIX -------------------------------------------------------


def test_a_posix_bundle_stages_entrypoint_package_runtime_and_manifest(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    out = stage(
        tmp_path,
        tree,
        wheel=tree.wheel,
        python_runtime=tree.runtime,
        ffmpeg_dir=tree.ffmpeg,
        target="posix",
    )
    entrypoint = out / "tvh"
    assert entrypoint.is_file(), "the entrypoint the shell spawns must be there"
    assert os.access(entrypoint, os.X_OK), "and it must be executable"
    text = entrypoint.read_text(encoding="utf-8")
    assert "python/bin/python3" in text, "the launcher must exec the staged interpreter"
    assert "tekken_vod_helper.launcher" in text, "and start the packaged entry point"

    package = out / "site-packages" / "tekken_vod_helper"
    for member in PACKAGE_MEMBERS:
        assert (package / member).exists(), member

    manifest = manifest_of(out)
    assert manifest["version"] == FAKE_VERSION
    assert manifest["build_id"] == FAKE_BUILD_ID
    assert manifest["target_os"] == "posix"
    assert manifest["entrypoint"] == "tvh"
    assert manifest["bundled_ffmpeg"] is True
    assert manifest["self_contained"] is True, (
        "a wheel plus a standalone runtime references nothing outside the bundle"
    )
    assert manifest["python_runtime"] == "python/bin/python3"
    assert manifest["package_dir"] == "site-packages/tekken_vod_helper"
    for relpath, digest in manifest["files"].items():
        path = out / relpath
        assert path.is_file(), relpath
        assert len(digest) == 64 and digest == digest.lower()
    assert "tvh" in manifest["files"]
    assert "python/bin/ffmpeg" in manifest["files"]
    assert "python/bin/ffprobe" in manifest["files"]
    assert "python/bin/python3" in manifest["files"]


def test_a_staged_posix_bundle_verifies(tmp_path: Path, tree: SimpleNamespace) -> None:
    out = stage(
        tmp_path,
        tree,
        wheel=tree.wheel,
        python_runtime=tree.runtime,
        ffmpeg_dir=tree.ffmpeg,
        target="posix",
    )
    assert bundle.verify_bundle(out, target_os="posix") == []


# --- the staged bundle, Windows -----------------------------------------------------


def test_a_windows_bundle_entrypoint_is_tvh_exe(tmp_path: Path, tree: SimpleNamespace) -> None:
    out = stage(
        tmp_path, tree, venv=tree.wvenv, ffmpeg_dir=tree.wffmpeg, target="windows",
        allow_non_self_contained=True,
    )
    entrypoint = out / "tvh.exe"
    assert entrypoint.is_file()
    assert entrypoint.read_bytes() == b"MZfake-tvh-console-script", (
        "the Windows entrypoint is the runtime's own console executable, copied"
    )
    assert not (out / "tvh").exists(), "POSIX names have no business in a Windows bundle"
    manifest = manifest_of(out)
    assert manifest["entrypoint"] == "tvh.exe"
    assert manifest["target_os"] == "windows"
    assert manifest["self_contained"] is False, (
        "a copied venv's pyvenv.cfg names the build machine's base install"
    )
    assert manifest["python_runtime"] == "python/Scripts/python.exe"
    # FFmpeg lands beside the interpreter — the directory _resolve_local_tool derives
    # from sys.executable — with the target's own .exe spelling.
    assert (out / "python" / "Scripts" / "ffmpeg.exe").is_file()
    assert (out / "python" / "Scripts" / "ffprobe.exe").is_file()
    # The preview verifies structurally; the outside references are recorded, not hidden.
    hard = bundle.verify_bundle(out, target_os="windows")
    assert any("pyvenv.cfg" in problem for problem in hard)
    assert bundle.verify_bundle(out, target_os="windows", require_self_contained=False) == []


def test_a_windows_bundle_without_an_entrypoint_executable_is_refused(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    """A generated batch file could not earn the name `tvh.exe`, and the contract names
    the executable; a Windows bundle whose runtime carries no console script is refused."""
    out = tmp_path / "backend"
    with pytest.raises(bundle.BundleError, match="tvh.exe"):
        bundle.build_bundle(
            out,
            venv=tree.venv,
            target="windows",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )
    assert not out.exists(), "a refused build leaves no half-staged directory behind"


def test_a_windows_bundle_requires_a_venv_runtime(tmp_path: Path, tree: SimpleNamespace) -> None:
    """Round 3, finding 2b: a copied console-script launcher runs the runtime's
    python.exe without a PYTHONPATH, so it cannot see the site-packages/ a --wheel
    staging leaves beside it; Windows is staged from a venv with the wheel installed."""
    out = tmp_path / "backend"
    with pytest.raises(bundle.BundleError, match="Scripts/tvh.exe"):
        bundle.build_bundle(
            out,
            wheel=tree.wheel,
            python_runtime=tree.runtime,
            target="windows",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )
    assert not out.exists(), "a refused build leaves no half-staged directory behind"


def test_a_copied_windows_launcher_is_flagged(tmp_path: Path, tree: SimpleNamespace) -> None:
    """Round 3, finding 2a: pip's console-script launcher records the build machine's
    interpreter path in its bytes — a ``#!D:\\a\\...\\python.exe`` line before the
    appended script zip — so a Windows bundle staged from a copied launcher can never
    claim ``self_contained``. The byte scan has to find it; the plain fake exe (no
    embedded shebang) is flagged only for its pyvenv.cfg."""
    out = stage(
        tmp_path, tree, venv=tree.wvenv_launcher, target="windows",
        allow_non_self_contained=True, name="win-launcher",
    )
    manifest = manifest_of(out)
    assert manifest["self_contained"] is False
    hard = bundle.verify_bundle(out, target_os="windows")
    assert any(
        "embedded interpreter path" in problem and "D:\\a\\repo" in problem
        for problem in hard
    ), hard

    plain = stage(
        tmp_path, tree, venv=tree.wvenv, target="windows",
        allow_non_self_contained=True, name="win-plain",
    )
    plain_hard = bundle.verify_bundle(plain, target_os="windows")
    assert not any("embedded" in problem for problem in plain_hard)
    assert any("pyvenv.cfg" in problem for problem in plain_hard)


def test_a_launcher_with_a_stub_larger_than_the_scan_window_is_flagged(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    """Round 4: pip's real launcher stubs (distlib's t64.exe is ~108 KB) put the
    embedded `#!` line past a 64 KiB window, so a scan that stops early never sees
    the reference. The scan reads the whole entrypoint — and the Windows rule flags
    the bundle regardless of what the scan finds."""
    out = stage(
        tmp_path, tree, venv=tree.wvenv_bigstub, target="windows",
        allow_non_self_contained=True, name="win-bigstub",
    )
    assert manifest_of(out)["self_contained"] is False
    hard = bundle.verify_bundle(out, target_os="windows")
    assert any(
        "embedded interpreter path" in problem and "D:\\a\\repo\\rt" in problem
        for problem in hard
    ), hard
    # The scan alone — without the unconditional Windows rule — finds it too.
    findings = bundle._outside_references(out, out / "tvh.exe")
    assert any("embedded interpreter path" in problem for problem in findings)


def test_a_quoted_launcher_path_is_flagged(tmp_path: Path, tree: SimpleNamespace) -> None:
    """Round 4: distlib quotes the interpreter path when it contains spaces
    (``#!"C:\\Program Files\\Py\\python.exe"``). A token extracted by whitespace
    split truncates mid-path, and one starting with a quote fails the absolute-path
    test — the quoted path is the only reference this tree carries (no pyvenv.cfg),
    so the scan has to survive the quotes to catch it at all."""
    out = stage(
        tmp_path, tree, venv=tree.wvenv_quoted, target="windows",
        allow_non_self_contained=True, name="win-quoted",
    )
    assert manifest_of(out)["self_contained"] is False
    findings = bundle._outside_references(out, out / "tvh.exe")
    assert any("C:\\Program Files\\Py\\python.exe" in problem for problem in findings), findings


def test_a_windows_runtime_without_pyvenv_cfg_is_never_self_contained(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    """Round 4: --venv accepts *any* runtime tree; a pip-installed standalone
    Windows runtime has no pyvenv.cfg to flag, and before this round its launcher
    passed the gate clean. The unconditional Windows finding makes the documented
    rule — Windows bundles are previews — true by construction."""
    refused = tmp_path / "refused"
    with pytest.raises(bundle.BundleError, match="not self-contained"):
        bundle.build_bundle(
            refused,
            venv=tree.pbs_runtime,
            target="windows",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )
    assert not refused.exists(), "a refused build leaves no half-staged directory behind"

    out = stage(
        tmp_path, tree, venv=tree.pbs_runtime, target="windows",
        allow_non_self_contained=True, name="win-pbs",
    )
    manifest = manifest_of(out)
    assert manifest["self_contained"] is False
    hard = bundle.verify_bundle(out, target_os="windows")
    assert any("copied console-script launcher" in problem for problem in hard), hard


def test_two_package_sources_are_refused(tmp_path: Path, tree: SimpleNamespace) -> None:
    """A wheel beside a venv would be shadowed on every start; one source, one bundle."""
    with pytest.raises(bundle.BundleError, match="exactly one package source"):
        bundle.build_bundle(
            tmp_path / "backend",
            wheel=tree.wheel,
            venv=tree.wvenv,
            target="windows",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )


# --- FFmpeg staging and the app's own discovery -------------------------------------


@pytest.mark.parametrize("windows", [False, True])
def test_bundled_ffmpeg_resolves_beside_the_interpreter(
    tmp_path: Path, tree: SimpleNamespace, windows: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real promise of the packet: `ffmpeg_tools._resolve_local_tool` — the app's
    own discovery — finds the staged tools when the process is the bundled one."""
    if windows:
        out = stage(
            tmp_path, tree, venv=tree.wvenv, ffmpeg_dir=tree.wffmpeg, target="windows",
            allow_non_self_contained=True,
        )
        interpreter = out / "python" / "Scripts" / "python.exe"
        package = out / "python" / "Lib" / "site-packages" / "tekken_vod_helper"
        suffix = ".exe"
    else:
        out = stage(
            tmp_path, tree, wheel=tree.wheel, python_runtime=tree.runtime,
            ffmpeg_dir=tree.ffmpeg, target="posix",
        )
        interpreter = out / "python" / "bin" / "python3"
        package = out / "site-packages" / "tekken_vod_helper"
        suffix = ""

    monkeypatch.setattr(sys, "executable", str(interpreter))
    monkeypatch.setattr(
        ffmpeg_tools, "__file__", str(package / "ffmpeg_tools.py")
    )
    for tool in ("ffmpeg", "ffprobe"):
        resolved = ffmpeg_tools._resolve_local_tool(tool)
        assert resolved is not None, f"{tool} was not resolved beside the interpreter"
        assert Path(resolved).resolve() == (out / "python" / ("Scripts" if windows else "bin") / f"{tool}{suffix}").resolve()


def test_without_staged_ffmpeg_nothing_resolves_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: the same discovery, pointed at trees with nothing staged, answers
    nothing — so the check above proves the staging, not the machine."""
    monkeypatch.setattr(sys, "executable", str(tmp_path / "nowhere" / "python"))
    monkeypatch.setattr(
        ffmpeg_tools, "__file__", str(tmp_path / "elsewhere" / "tekken_vod_helper" / "ffmpeg_tools.py")
    )
    assert ffmpeg_tools._resolve_local_tool("ffmpeg") is None
    assert ffmpeg_tools._resolve_local_tool("ffprobe") is None


def test_a_ffmpeg_directory_without_the_tools_is_refused(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    empty = tmp_path / "empty-ffmpeg"
    empty.mkdir()
    with pytest.raises(bundle.BundleError, match="ffmpeg"):
        bundle.build_bundle(
            tmp_path / "backend",
            wheel=tree.wheel,
            python_runtime=tree.runtime,
            ffmpeg_dir=empty,
            target="posix",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )


def test_ffmpeg_without_a_runtime_is_refused(tmp_path: Path, tree: SimpleNamespace) -> None:
    """FFmpeg lives beside the interpreter because that is where
    `ffmpeg_tools._resolve_local_tool` looks; a bundle with no interpreter has nowhere
    for the tools to be found, so the staging is refused rather than silently planted
    where nothing would ever resolve them."""
    out = tmp_path / "backend"
    with pytest.raises(bundle.BundleError, match="needs a staged interpreter"):
        bundle.build_bundle(
            out,
            wheel=tree.wheel,
            ffmpeg_dir=tree.ffmpeg,
            target="posix",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )
    assert not out.exists(), "a refused build leaves no half-staged directory behind"


# --- icon, version and build id ------------------------------------------------------


def test_the_icon_is_staged_from_the_packages_committed_artwork(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    out = stage(tmp_path, tree, wheel=tree.wheel, target="posix")
    icon = tmp_path / "desktop" / "icon.png"
    assert icon.is_file(), "electron-builder's files list names desktop/icon.png"
    assert icon.read_bytes() == (tree.repo / "tekken_vod_helper" / "kwtekken-icon.png").read_bytes()
    # The bundle also carries the package's own copy, digested in the manifest.
    assert (out / "site-packages" / "tekken_vod_helper" / "kwtekken-icon.png").is_file()


def test_manifest_version_and_build_id_are_single_sourced(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    out = stage(tmp_path, tree, wheel=tree.wheel, target="posix")
    manifest = manifest_of(out)
    package = out / "site-packages" / "tekken_vod_helper"
    assert manifest["version"] == FAKE_VERSION
    assert manifest["build_id"] == FAKE_BUILD_ID
    assert manifest["version"] == bundle.package_version(package)
    assert manifest["build_id"] == bundle.read_build_id(package)
    assert json.loads((package / "_web" / "build.json").read_text())["build_id"] == FAKE_BUILD_ID


# --- what verification refuses --------------------------------------------------------


def test_a_wheel_without_the_built_ui_is_refused(tmp_path: Path, tree: SimpleNamespace) -> None:
    with pytest.raises(bundle.BundleError, match="_web/index.html"):
        bundle.build_bundle(
            tmp_path / "backend",
            wheel=tree.webless_wheel,
            target="posix",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )
    # And a staged bundle that loses its UI afterwards does not verify either.
    out = stage(tmp_path, tree, wheel=tree.wheel, target="posix", name="second")
    (out / "site-packages" / "tekken_vod_helper" / "_web" / "index.html").unlink()
    problems = bundle.verify_bundle(out, target_os="posix")
    assert any("_web/index.html" in problem for problem in problems)


def test_a_missing_entrypoint_is_reported(tmp_path: Path, tree: SimpleNamespace) -> None:
    out = stage(tmp_path, tree, wheel=tree.wheel, target="posix")
    (out / "tvh").unlink()
    problems = bundle.verify_bundle(out, target_os="posix")
    assert any("tvh" in problem and "entrypoint" in problem for problem in problems)


def test_a_tampered_manifest_is_reported(tmp_path: Path, tree: SimpleNamespace) -> None:
    out = stage(
        tmp_path, tree, wheel=tree.wheel, python_runtime=tree.runtime,
        ffmpeg_dir=tree.ffmpeg, target="posix",
    )
    manifest_path = out / "bundle-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "1.2.3"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (out / "python" / "bin" / "python3").write_bytes(b"swapped after staging\n")
    problems = bundle.verify_bundle(out, target_os="posix")
    assert any("version" in problem and "1.2.3" in problem for problem in problems)
    assert any("python3" in problem and "digest" in problem for problem in problems)


def test_verifying_for_the_wrong_target_is_reported(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    out = stage(tmp_path, tree, wheel=tree.wheel, target="posix")
    problems = bundle.verify_bundle(out, target_os="windows")
    assert any("tvh.exe" in problem for problem in problems)


# --- the other staging modes ----------------------------------------------------------


def test_repo_mode_stages_a_checkout(tmp_path: Path, tree: SimpleNamespace) -> None:
    out = stage(tmp_path, tree, repo=tree.repo, target="posix")
    package = out / "site-packages" / "tekken_vod_helper"
    for member in PACKAGE_MEMBERS:
        assert (package / member).exists(), member
    assert bundle.verify_bundle(out, target_os="posix") == []


def test_venv_mode_carries_the_installed_package(tmp_path: Path, tree: SimpleNamespace) -> None:
    out = stage(tmp_path, tree, venv=tree.venv, target="posix", allow_non_self_contained=True)
    assert not (out / "site-packages").exists(), "the venv's install is the package"
    manifest = manifest_of(out)
    assert manifest["package_dir"] == "python/lib/python3.13/site-packages/tekken_vod_helper"
    assert manifest["python_runtime"] == "python/bin/python"
    # The copied venv reads its standard library from wherever pyvenv.cfg points, so
    # the manifest records it as a preview, hard verification says so, and the
    # structural checks still pass with the requirement lifted.
    assert manifest["self_contained"] is False
    hard = bundle.verify_bundle(out, target_os="posix")
    assert any("pyvenv.cfg" in problem and "outside the bundle" in problem for problem in hard)
    assert bundle.verify_bundle(out, target_os="posix", require_self_contained=False) == []


def test_a_venv_bundle_is_refused_unless_it_is_a_preview(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    """The round-2 lesson: a copied venv starts on the build machine and nowhere
    else, so staging one as *the* bundle is refused; it is only staged when the
    caller says it is a preview, and then the manifest says so too."""
    out = tmp_path / "backend"
    with pytest.raises(bundle.BundleError, match="not self-contained"):
        bundle.build_bundle(
            out,
            venv=tree.venv,
            target="posix",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )
    assert not out.exists(), "a refused build leaves no half-staged directory behind"


def test_an_absolute_entrypoint_shebang_is_flagged(tmp_path: Path, tree: SimpleNamespace) -> None:
    """Round 3, finding 1: the shebang branch used to be inverted — it flagged
    shebangs pointing *inside* the bundle and stayed silent on ones pointing
    outside. Any absolute interpreter is now flagged, including an in-bundle one: an
    absolute path names the build machine's copy of the bundle, which is exactly the
    location a redistributable must not depend on. Only /bin/sh and /usr/bin/env
    shebangs are relocatable by nature."""
    out = stage(tmp_path, tree, wheel=tree.wheel, python_runtime=tree.runtime, target="posix")
    entrypoint = out / "tvh"
    generated = entrypoint.read_text(encoding="utf-8")
    assert bundle._outside_references(out, entrypoint) == [], "the generated launcher is clean"

    for shebang in (
        "#!/opt/hostedtoolcache/Python/3.13.5/x64/bin/python3",
        f"#!{out / 'python' / 'bin' / 'python3'}",
        '#!"/opt/quoted/path/python"',
    ):
        entrypoint.write_text(
            shebang + "\n" + generated.split("\n", 1)[1], encoding="utf-8"
        )
        findings = bundle._outside_references(out, entrypoint)
        assert any("shebang" in finding for finding in findings), shebang

    # End to end through verification too (the digest mismatch rides along; the
    # shebang finding is what this test is about).
    problems = bundle.verify_bundle(out, target_os="posix")
    assert any("shebang" in problem for problem in problems)


def test_an_existing_bundle_is_not_merged_into(tmp_path: Path, tree: SimpleNamespace) -> None:
    out = stage(tmp_path, tree, wheel=tree.wheel, target="posix")
    with pytest.raises(bundle.BundleError, match="already holds a bundle"):
        bundle.build_bundle(
            out,
            wheel=tree.wheel,
            target="posix",
            icon_out=tmp_path / "desktop" / "icon.png",
            icon_repo=tree.repo,
        )


# --- the runner seam and the CLI ------------------------------------------------------


def test_the_smoke_runs_the_entrypoint_through_the_injected_runner(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    calls: list[tuple[list[str], Path]] = []
    out = stage(
        tmp_path, tree, wheel=tree.wheel, target="posix", smoke=True,
        runner=lambda command, cwd: calls.append(([str(part) for part in command], Path(cwd))),
    )
    assert calls == [([str(out / "tvh"), "--version"], out)]


def test_main_stages_and_verifies_from_the_command_line(
    tmp_path: Path, tree: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "cli-backend"
    status = bundle.main(
        [
            "--out", str(out),
            "--wheel", str(tree.wheel),
            "--python-runtime", str(tree.runtime),
            "--ffmpeg-dir", str(tree.ffmpeg),
            "--target", "posix",
            "--icon-out", str(tmp_path / "desktop" / "icon.png"),
        ]
    )
    assert status == 0
    assert "staged" in capsys.readouterr().out
    assert bundle.main(["--verify-only", str(out), "--target", "posix"]) == 0
    assert bundle.main(["--verify-only", str(tmp_path / "missing"), "--target", "posix"]) == 1

    # The venv preview: staged only with the flag, and hard verification then fails
    # on the outside references until the flag is repeated.
    preview = tmp_path / "cli-preview"
    assert (
        bundle.main(
            [
                "--out", str(preview),
                "--venv", str(tree.venv),
                "--target", "posix",
                "--icon-out", str(tmp_path / "desktop" / "icon.png"),
                "--allow-non-self-contained",
            ]
        )
        == 0
    )
    assert bundle.main(["--verify-only", str(preview), "--target", "posix"]) == 1
    assert (
        bundle.main(
            ["--verify-only", str(preview), "--target", "posix", "--allow-non-self-contained"]
        )
        == 0
    )


# --- the licensing record -------------------------------------------------------------


def test_the_licensing_record_covers_every_redistribution() -> None:
    text = LICENSING.read_text(encoding="utf-8")
    lowered = text.lower()
    # The project itself, stated honestly rather than assumed.
    assert "tekken vod helper" in lowered
    # Electron and Chromium: MIT for the shell, Chromium's own stack shipped with its
    # notices file, and the trademark line.
    for needed in ("electron", "chromium", "mit", "bsd", "lgpl", "licenses.chromium.html", "trademark"):
        assert needed in lowered, needed
    # The bundled Python runtime.
    assert "psf" in lowered
    # The Python dependencies the wheel installs into the runtime.
    for needed in ("fastapi", "uvicorn", "pillow", "websocket-client"):
        assert needed in lowered, needed
    # Redistributed FFmpeg: the LGPL/GPL distinction, the source offer, and the
    # recommendation this packet's builds follow — including what a bundled FFmpeg
    # must be (pinned, LGPL, static) and how it enters a build (checksum verified).
    for needed in (
        "ffmpeg",
        "ffprobe",
        "lgpl",
        "gpl",
        "x264",
        "source",
        "libre",
        "recommend",
        "checksum",
        "static",
    ):
        assert needed in lowered, needed
    # The CI default the workflow actually implements: no FFmpeg is staged, and the
    # app runs on the operator's system install.
    assert "stages no ffmpeg" in lowered
    # The third-party Tekken portraits are not redistributed.
    assert "portrait" in lowered
    assert "not redistributed" in lowered or "never ship" in lowered or "no third-party" in lowered


# --- the release workflow -------------------------------------------------------------


def _parse_workflow(text: str) -> dict:
    """Parses the YAML subset this repository's workflows stay in: block mappings and
    sequences, `key:`/`key: value`/`key: |`, plain and quoted scalars, comment lines.

    Anything else — flow collections, anchors, tabs, inline comments after values,
    duplicate keys — is a failure. That strictness is the check: the workflow stays in
    a shape a reviewer can read top to bottom, and this parser is the machine that
    reads it the same way.
    """
    raw = text.splitlines()
    entries: list[tuple[int, int, str]] = []
    for idx, line in enumerate(raw):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        entries.append((idx, len(line) - len(line.lstrip(" ")), stripped))

    def scalar(value: str) -> str:
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            return value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
            return value[1:-1]
        return value

    def block_scalar(key_idx: int, key_indent: int) -> tuple[str, int]:
        lines: list[str] = []
        i = key_idx + 1
        while i < len(raw):
            line = raw[i]
            if not line.strip():
                lines.append("")
                i += 1
                continue
            if len(line) - len(line.lstrip(" ")) <= key_indent:
                break
            lines.append(line)
            i += 1
        while lines and not lines[-1].strip():
            lines.pop()
        return "\n".join(lines), i

    def handle_value(key: str, rest: str, key_idx: int, key_indent: int, pos: int):
        if rest == "|":
            # block_scalar returns the raw index of the first line *after* the block,
            # so entries strictly below it were block content and are skipped.
            value, consumed = block_scalar(key_idx, key_indent)
            while pos < len(entries) and entries[pos][0] < consumed:
                pos += 1
            return value, pos
        if rest == "":
            child, pos = parse_node(pos, key_indent + 2)
            return child, pos
        return scalar(rest), pos

    def parse_map(pos: int, indent: int) -> tuple[dict, int]:
        out: dict = {}
        while pos < len(entries):
            idx, ind, content = entries[pos]
            if ind < indent:
                break
            if ind > indent:
                raise ValueError(f"line {idx + 1}: unexpected indentation")
            if content.startswith("- "):
                break
            key, sep, rest = content.partition(": ")
            if not sep:
                if content.endswith(":"):
                    key, rest = content[:-1], ""
                else:
                    raise ValueError(f"line {idx + 1}: not a mapping line: {content!r}")
            key = key.strip()
            if key in out:
                raise ValueError(f"line {idx + 1}: duplicate key {key!r}")
            pos += 1
            out[key], pos = handle_value(key, rest, idx, indent, pos)
        return out, pos

    def parse_seq(pos: int, indent: int) -> tuple[list, int]:
        items: list = []
        while pos < len(entries) and entries[pos][1] == indent and entries[pos][2].startswith("- "):
            idx, _, content = entries[pos]
            rest = content[2:].strip()
            item_indent = indent + 2
            if rest == "":
                child, pos = parse_node(pos + 1, item_indent)
                items.append(child)
            elif ": " in rest or rest.endswith(":"):
                # A mapping seeded by the text after the dash; the rest of the item
                # continues at the dash's own indent plus two.
                key, sep, value = rest.partition(": ")
                if not sep:
                    key, value = rest[:-1], ""
                item: dict = {}
                value, pos = handle_value(key.strip(), value, idx, item_indent, pos + 1)
                item[key.strip()] = value
                tail, pos = parse_map(pos, item_indent)
                item.update(tail)
                items.append(item)
            else:
                items.append(scalar(rest))
                pos += 1
        return items, pos

    def parse_node(pos: int, indent: int):
        if pos >= len(entries) or entries[pos][1] < indent:
            return None, pos
        if entries[pos][2].startswith("- "):
            return parse_seq(pos, indent)
        return parse_map(pos, indent)

    if not entries:
        raise ValueError("the workflow is empty")
    document, pos = parse_node(0, entries[0][1])
    if pos != len(entries):
        raise ValueError(f"line {entries[pos][0] + 1}: trailing content outside the document")
    return document


def _steps_of(job: dict) -> list[dict]:
    steps = job.get("steps")
    assert isinstance(steps, list), "every job carries a steps list"
    return [step for step in steps if isinstance(step, dict)]


def test_the_release_workflow_carries_the_desktop_jobs() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "\t" not in text, "YAML forbids tabs; the workflow stays readable"
    assert all(line == line.rstrip() for line in text.splitlines()), "no trailing whitespace"
    workflow = _parse_workflow(text)

    assert workflow["name"] == "Release"
    assert workflow["on"] == {"push": {"tags": ["v*"]}, "workflow_dispatch": None}
    assert workflow["permissions"] == {"contents": "read"}
    jobs = workflow["jobs"]
    assert set(jobs) == {"build", "smoke", "desktop-test", "desktop-build", "release"}

    # build: the wheel, with the tag checked against the package version.
    build_runs = "\n".join(step.get("run", "") for step in _steps_of(jobs["build"]))
    assert "build_release.py" in build_runs
    assert "__version__" in build_runs
    assert any(
        step.get("uses", "").startswith("actions/upload-artifact")
        and step.get("with", {}).get("name") == "wheel"
        for step in _steps_of(jobs["build"])
    )

    # smoke: three operating systems installing the wheel with uv.
    smoke = jobs["smoke"]
    assert smoke["needs"] == "build" or smoke["needs"] == ["build"]
    oses = smoke["strategy"]["matrix"]["os"]
    assert oses == ["ubuntu-latest", "macos-latest", "windows-latest"]
    smoke_runs = "\n".join(step.get("run", "") for step in _steps_of(smoke))
    for needed in ("uv tool install", "tvh --version", "api/v1/health", "build_id"):
        assert needed in smoke_runs, needed

    # desktop-test: the shell's headless checks and the bundle contract, no Electron.
    # Python is pinned through setup-python like every other job: the runner's system
    # Python must not be the one the bundle contract installs into (PEP 668 refuses
    # it on the 24.04 images, and the version would otherwise float).
    desktop_test_steps = _steps_of(jobs["desktop-test"])
    desktop_test_runs = "\n".join(step.get("run", "") for step in desktop_test_steps)
    assert 'node --test "test/*.test.js"' in desktop_test_runs
    assert "tests/distribution/test_bundle.py" in desktop_test_runs
    assert "electron" not in desktop_test_runs.lower()
    assert any(
        step.get("uses", "").startswith("actions/setup-python")
        and step.get("with", {}).get("python-version") == "3.13"
        for step in desktop_test_steps
    )

    # desktop-build: both platforms, staged and verified through the bundle script,
    # uploading installers only, and labelled the preview artifacts they are.
    desktop_build = jobs["desktop-build"]
    needs = desktop_build["needs"]
    assert set(needs if isinstance(needs, list) else [needs]) >= {"build", "desktop-test"}
    matrix = desktop_build["strategy"]["matrix"]["include"]
    assert [entry["os"] for entry in matrix] == ["ubuntu-latest", "windows-latest"]
    assert [entry["bundle-target"] for entry in matrix] == ["posix", "windows"]
    assert [entry["npm-script"] for entry in matrix] == ["dist:linux", "dist:win"]
    assert [entry["artifact"] for entry in matrix] == [
        "tvh-desktop-linux-preview",
        "tvh-desktop-windows-preview",
    ], "the artifacts say what they are: previews, not portable releases"
    # Per-platform upload globs cover the installers and nothing else: electron-
    # builder also leaves the unpacked app tree, builder-debug.yml and friends in
    # dist/, and a `find -type f` over them collides on names across the two OSes.
    linux_paths, windows_paths = (entry["artifact-paths"] for entry in matrix)
    assert "*.AppImage" in linux_paths
    assert "*.exe" in windows_paths and "*.zip" in windows_paths
    assert "unpacked" not in linux_paths + windows_paths
    desktop_build_steps = _steps_of(desktop_build)
    uploads = [
        step for step in desktop_build_steps
        if step.get("uses", "").startswith("actions/upload-artifact")
    ]
    assert len(uploads) == 1
    assert uploads[0].get("with", {}).get("path") == "${{ matrix.artifact-paths }}"
    desktop_build_runs = "\n".join(step.get("run", "") for step in desktop_build_steps)
    assert "build_desktop_bundle.py" in desktop_build_runs
    assert "--verify-only" in desktop_build_runs
    # The venv-based preview is staged as one, explicitly: the manifest records
    # self_contained=false and verification lifts the requirement for it.
    assert desktop_build_runs.count("--allow-non-self-contained") >= 2
    # No FFmpeg is staged: the app runs on the operator's system FFmpeg, and copying
    # whatever the build machine has (a package manager's GPL build, a shim that
    # points back into its package directory, a distro binary linked against shared
    # libraries that are not copied) is exactly what docs/licensing.md rules out.
    assert "--ffmpeg-dir" not in desktop_build_runs
    assert "choco" not in text
    assert "npm ci" in desktop_build_runs and "npm install" in desktop_build_runs
    assert "package-lock.json" in desktop_build_runs
    # The two targets the package's build block defines: AppImage on Linux, nsis+zip on
    # Windows — named here so a reader of the workflow knows what it produces.
    assert "AppImage" in text
    assert "nsis" in text

    # release: tags only, the only writer, attaching the wheel. The desktop artifacts
    # are previews and do not join it until they are portable.
    release = jobs["release"]
    assert "refs/tags/" in release["if"]
    release_needs = release["needs"]
    assert set(release_needs if isinstance(release_needs, list) else [release_needs]) == {
        "build",
        "smoke",
    }
    assert release["permissions"] == {"contents": "write"}
    assert release["env"]["GH_REPO"] == "${{ github.repository }}"
    release_steps = _steps_of(release)
    release_runs = "\n".join(step.get("run", "") for step in release_steps)
    assert "gh release create" in release_runs
    assert "dist/*.whl" in release_runs
    assert "find desktop-dist" not in release_runs
    downloads = [step for step in release_steps if step.get("uses", "").startswith("actions/download-artifact")]
    assert any(step.get("with", {}).get("name") == "wheel" for step in downloads)
    assert not any(
        "tvh-desktop" in str(step.get("with", {})) for step in downloads
    ), "the preview artifacts are not attached to tagged releases"

    # Token hygiene (round 3): gh does not pick the run token up on its own — it
    # reads GH_TOKEN from the environment — so the release job sets it from
    # github.token, the automatic run token, scoped to that job and nowhere else
    # (desktop-build must never see a publish-capable token). No secrets reference
    # exists, and nothing uses the token in a run block.
    assert release["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert text.count("GH_TOKEN") == 1, "the token is set once, in the release job's env"
    assert "secrets." not in text
    assert "GITHUB_TOKEN" not in text
    for job_name, job in jobs.items():
        for step in _steps_of(job):
            assert "GH_TOKEN" not in step.get("run", ""), f"{job_name} uses the token in a step"


def test_staging_leaves_the_repository_exactly_as_it_found_it(
    tmp_path: Path, tree: SimpleNamespace
) -> None:
    """The owner check's promise, held by this suite: nothing this packet stages lands
    in the real `desktop/`, and no build mutates the working tree."""

    def git_status() -> list[str]:
        return (
            subprocess.check_output(
                ["git", "status", "--porcelain", "--untracked-files=all"], cwd=str(REPO_ROOT)
            )
            .decode()
            .splitlines()
        )

    before = git_status()
    try:
        stage(tmp_path, tree, wheel=tree.wheel, python_runtime=tree.runtime, ffmpeg_dir=tree.ffmpeg)
        stage(
            tmp_path, tree, venv=tree.wvenv, ffmpeg_dir=tree.wffmpeg, target="windows",
            name="win", allow_non_self_contained=True,
        )
        assert not (REPO_ROOT / "desktop" / "backend").exists()
        assert not (REPO_ROOT / "desktop" / "node_modules").exists()
        assert not (REPO_ROOT / "desktop" / "icon.png").exists()
        assert git_status() == before
    finally:
        import shutil

        shutil.rmtree(tmp_path, ignore_errors=True)
    assert git_status() == before