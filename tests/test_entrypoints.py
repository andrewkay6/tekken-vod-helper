"""Packet 25 — the entrypoint contract: one command, three deliberate modes.

The subprocess checks run ``python -m tekken_vod_helper`` in a fresh
interpreter whose ``sitecustomize`` blocks ``tkinter``, ``_tkinter``,
``customtkinter``, ``vlc`` and ``PIL.ImageTk`` on the meta path — the same
boundary :mod:`tests.test_headless_imports` draws for module imports — so the
help, ``--version``, the default launch and ``serve`` are proved headless,
and ``desktop-legacy`` is proved to answer in one operator line (exit 2)
when the GUI dependencies are missing.

The dispatch checks monkeypatch the three targets — the web application's
``main``, :mod:`tekken_vod_helper.server.__main__`'s ``main`` and
:mod:`tekken_vod_helper.app`'s ``main`` — and assert the exact arguments each
mode hands on. None of them starts a GUI, a browser, a socket or a server.
"""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tekken_vod_helper import __version__

REPO_ROOT = Path(__file__).resolve().parent.parent

#: The GUI dependencies a headless entrypoint run must never need.
BLOCKED = ("tkinter", "_tkinter", "customtkinter", "vlc", "PIL.ImageTk")

_SITECUSTOMIZE_SOURCE = '''\
"""Refuse the GUI dependencies so an entrypoint that needs one fails here."""

import sys

_BLOCKED = frozenset(__BLOCKED__)
_PREFIXED = ("tkinter.", "customtkinter.")


class _GuiDependencyBlocker:
    def find_spec(self, name, path=None, target=None):
        if name in _BLOCKED or name.startswith(_PREFIXED):
            # ``name=`` matters: the entrypoint classifies a legacy import
            # failure by the module it names, exactly as CPython's own import
            # system would.
            raise ImportError(
                "blocked by tests/test_entrypoints.py: " + name, name=name
            )
        return None

    def load_module(self, name):  # pragma: no cover - legacy finder protocol
        raise ImportError(
            "blocked by tests/test_entrypoints.py: " + name, name=name
        )


sys.meta_path.insert(0, _GuiDependencyBlocker())
'''.replace("__BLOCKED__", repr(BLOCKED))


def _run_entrypoint(args: list[str], tmp_path: Path) -> subprocess.CompletedProcess:
    """``python -m tekken_vod_helper args`` with the GUI dependencies blocked."""
    site = tmp_path / "sitecustomize.py"
    site.write_text(_SITECUSTOMIZE_SOURCE, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path)
    return subprocess.run(
        [sys.executable, "-m", "tekken_vod_helper", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )


# --- the headless subprocess contract --------------------------------------------------


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_exits_zero_and_describes_every_mode(flag: str, tmp_path: Path) -> None:
    result = _run_entrypoint([flag], tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "serve" in result.stdout
    assert "desktop-legacy" in result.stdout
    # The help path starts nothing: no sign-in line, no server output.
    assert "open:" not in result.stdout
    assert "bootstrap:" not in result.stdout
    assert "Traceback" not in result.stderr


def test_version_prints_the_package_version(tmp_path: Path) -> None:
    result = _run_entrypoint(["--version"], tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.strip() == __version__
    assert "Traceback" not in result.stderr


def test_serve_help_lists_the_server_options_and_no_host(tmp_path: Path) -> None:
    result = _run_entrypoint(["serve", "--help"], tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    for option in ("--data-dir", "--port", "--allowed-root"):
        assert option in result.stdout, option
    # Loopback is the only mode: the server parser has no host option, and
    # the help must not imply one exists.
    assert "--host" not in result.stdout


def test_desktop_legacy_without_gui_exits_2_with_one_operator_line(
    tmp_path: Path,
) -> None:
    result = _run_entrypoint(["desktop-legacy"], tmp_path)
    assert result.returncode == 2, (result.stdout, result.stderr)
    # One clean operator line, not a traceback, and it says how to fix it.
    assert "Traceback" not in result.stderr
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 1, lines
    assert "requirements-desktop-legacy.txt" in lines[0]
    assert "[desktop]" in lines[0]


# --- the dispatch contract -------------------------------------------------------------


def test_default_invocation_dispatches_to_the_web_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tekken_vod_helper import __main__ as entrypoint
    from tekken_vod_helper import launcher

    calls: list[list[str]] = []
    monkeypatch.setattr(
        launcher, "main", lambda argv: calls.append(list(argv)) or 0
    )
    assert entrypoint.main([]) == 0
    assert entrypoint.main(["--no-browser", "--port", "0"]) == 0
    assert calls == [[], ["--no-browser", "--port", "0"]]


def test_serve_dispatches_its_arguments_to_the_server_entrypoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tekken_vod_helper import __main__ as entrypoint
    from tekken_vod_helper.server import __main__ as server_entrypoint

    calls: list[list[str]] = []
    monkeypatch.setattr(
        server_entrypoint, "main", lambda argv: calls.append(list(argv)) or 0
    )
    assert entrypoint.main(["serve", "--data-dir", "/tmp/x"]) == 0
    assert calls == [["--data-dir", "/tmp/x"]]


def test_desktop_legacy_dispatches_to_the_legacy_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tekken_vod_helper
    from tekken_vod_helper import __main__ as entrypoint

    calls: list[bool] = []
    stub = types.ModuleType("tekken_vod_helper.app")
    stub.main = lambda: calls.append(True)
    monkeypatch.setitem(sys.modules, "tekken_vod_helper.app", stub)
    monkeypatch.setattr(tekken_vod_helper, "app", stub, raising=False)

    assert entrypoint.main(["desktop-legacy"]) == 0
    assert calls == [True]

    # Further arguments are refused in one line instead of being dropped.
    assert entrypoint.main(["desktop-legacy", "extra"]) == 2
    assert calls == [True]


# --- the desktop-legacy import classification --------------------------------------------


def _fail_legacy_app_import(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """Fail ``import tekken_vod_helper.app`` naming ``missing``.

    The finder raises the way CPython's import system does — ``ModuleNotFoundError``
    with ``name`` set — so the entrypoint classifies by the module named.
    """

    class _MissingModuleFinder:
        def find_spec(self, name, path=None, target=None):
            if name == "tekken_vod_helper.app":
                raise ModuleNotFoundError("No module named " + repr(missing), name=missing)
            return None

    monkeypatch.delitem(sys.modules, "tekken_vod_helper.app", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_MissingModuleFinder(), *sys.meta_path])


@pytest.mark.parametrize("missing", ["tkinter", "customtkinter", "vlc", "PIL.ImageTk"])
def test_desktop_legacy_reports_each_missing_gui_dependency(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    from tekken_vod_helper import __main__ as entrypoint

    _fail_legacy_app_import(monkeypatch, missing)
    assert entrypoint.main(["desktop-legacy"]) == 2
    captured = capsys.readouterr()
    assert "requirements-desktop-legacy.txt" in captured.err
    assert "Traceback" not in captured.err


def test_desktop_legacy_reraises_an_import_error_that_is_not_a_missing_gui_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tekken_vod_helper import __main__ as entrypoint

    # A genuine fault inside a non-GUI internal module must reach the operator
    # as a traceback, never as a "missing GUI dependencies" message.
    _fail_legacy_app_import(
        monkeypatch, "tekken_vod_helper.services.some_internal_module"
    )
    with pytest.raises(ModuleNotFoundError):
        entrypoint.main(["desktop-legacy"])


# --- the Windows shortcut contract -------------------------------------------------------


def test_windows_setup_script_keeps_the_default_and_offers_the_rollback() -> None:
    script = (REPO_ROOT / "scripts" / "setup-windows-shortcut.ps1").read_text(
        encoding="utf-8"
    )
    assert "[switch]$Legacy" in script
    assert "$Legacy" in script
    # The default shortcut still targets the full-stack web application...
    assert '"-m tekken_vod_helper"' in script
    # ...and the rollback shortcut targets the legacy command.
    assert '"-m tekken_vod_helper desktop-legacy"' in script
    # The default path must work or fail visibly (round-2 review): a clone
    # carries no built UI, so the script builds one when missing and refuses
    # the default shortcut, with the alternatives spelled out, when the build
    # cannot complete.
    assert "Build-FrontendUi" in script
    assert r"frontend\dist\index.html" in script
    assert ".\\scripts\\setup-windows-shortcut.ps1 -Legacy" in script
    # The windowless interpreter is chosen only for the legacy rollback; the
    # web mode gets the console interpreter, so its signed-in address and any
    # one-line error are visible and Ctrl+C can stop the server.
    assert "if ($Legacy -and (Test-Path -LiteralPath $VenvPythonw))" in script