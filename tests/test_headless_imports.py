"""Packet 01 — the headless code paths import without Tk, VLC or customtkinter.

Every check runs in a fresh interpreter with a meta-path finder that refuses
``tkinter``, ``customtkinter``, ``vlc`` and ``PIL.ImageTk``, so a module that
reaches for a GUI dependency at import time fails here instead of on a machine
with no display. ``PIL`` itself stays importable: drawing a thumbnail without a
display is exactly what packet 01 has to guarantee, so
:func:`tekken_vod_helper.thumbnails.make_thumbnail` is exercised for real.

``tekken_vod_helper.desktop.images`` is the deliberate opposite case. It is the
desktop shell's Tk bridge, so it must fail loudly when Tk is not there instead
of leaving a running app with silently blank previews.
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "tekken_vod_helper"

#: The GUI dependencies a headless import must never need.
BLOCKED = ("tkinter", "customtkinter", "vlc", "PIL.ImageTk")

_BLOCKER_TEMPLATE = '''
import sys


class _GuiDependencyBlocker:
    """Refuse the GUI dependencies so an import that needs one fails here."""

    _blocked = __BLOCKED__
    _prefixed = ("tkinter.",)

    def find_spec(self, name, path=None, target=None):
        if name in self._blocked or name.startswith(self._prefixed):
            raise ImportError("blocked by tests/test_headless_imports.py: " + name)
        return None

    def load_module(self, name):  # pragma: no cover - legacy finder protocol
        raise ImportError("blocked by tests/test_headless_imports.py: " + name)


sys.meta_path.insert(0, _GuiDependencyBlocker())
'''

_BLOCKER_SOURCE = _BLOCKER_TEMPLATE.replace("__BLOCKED__", repr(frozenset(BLOCKED)))

# The modules packet 01 promises are importable headless. The boundary_* set is
# discovered from the package directory, so a new detection module cannot join
# the package without passing this contract.
HEADLESS_MODULES = [
    "tekken_vod_helper.models",
    "tekken_vod_helper.util",
    "tekken_vod_helper.ffmpeg_tools",
    "tekken_vod_helper.thumbnails",
    "tekken_vod_helper.overlay_server",
    "tekken_vod_helper.obs_client",
    "tekken_vod_helper.startgg_client",
    "tekken_vod_helper.youtube_client",
] + sorted(
    "tekken_vod_helper." + path.stem for path in PACKAGE_DIR.glob("boundary_*.py")
)


def _run_blocked(body: str) -> subprocess.CompletedProcess:
    """Run ``body`` in a fresh interpreter with the GUI dependencies blocked."""
    return _run(_BLOCKER_SOURCE + "\n" + body)


def _run(source: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", source],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _assert_imported(result: subprocess.CompletedProcess) -> None:
    assert result.returncode == 0, (
        "subprocess failed with %s\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    assert result.stdout.strip().splitlines()[-1] == "OK", result.stdout


def test_headless_package_subpackages_exist():
    # The contract names the desktop split explicitly, so a missing package has
    # to fail here rather than as an import error inside another test.
    assert (PACKAGE_DIR / "desktop" / "__init__.py").is_file()
    assert (PACKAGE_DIR / "desktop" / "images.py").is_file()


@pytest.mark.parametrize("module_name", HEADLESS_MODULES)
def test_headless_modules_import_with_gui_dependencies_blocked(module_name):
    _assert_imported(
        _run_blocked(
            "import importlib\n"
            "importlib.import_module({!r})\n"
            "print('OK')\n".format(module_name)
        )
    )


def test_blocked_dependencies_stay_unimported():
    # Guards the contract itself: if the finder stopped working the import
    # tests above would pass while proving nothing.
    _assert_imported(
        _run_blocked(
            "import sys\n"
            "for name in {!r}:\n"
            "    assert name not in sys.modules, name\n"
            "try:\n"
            "    import tkinter\n"
            "except ImportError as exc:\n"
            "    assert 'blocked by tests/test_headless_imports.py' in str(exc), exc\n"
            "else:\n"
            "    raise AssertionError('tkinter imported despite the blocker')\n"
            "print('OK')\n".format(list(BLOCKED))
        )
    )


def test_desktop_package_imports_without_gui_dependencies():
    _assert_imported(
        _run_blocked("import tekken_vod_helper.desktop\nprint('OK')\n")
    )


def test_thumbnails_module_never_imports_the_tk_bridge():
    # Run with the real GUI dependencies available: the guarantee is that
    # importing thumbnails does not pull in PIL.ImageTk by itself.
    _assert_imported(
        _run(
            "import sys\n"
            "import tekken_vod_helper.thumbnails\n"
            "assert 'PIL.ImageTk' not in sys.modules, sys.modules['PIL.ImageTk']\n"
            "assert not hasattr(tekken_vod_helper.thumbnails, 'ImageTk')\n"
            "print('OK')\n"
        )
    )


def test_thumbnail_generation_still_produces_an_image_without_tk(tmp_path):
    output = tmp_path / "thumbnail.jpg"
    output_path = str(output)
    _assert_imported(
        _run_blocked(
            "import sys\n"
            "from tekken_vod_helper.models import MatchSegment\n"
            "from tekken_vod_helper.thumbnails import make_thumbnail\n"
            "match = MatchSegment(start=1.0, end=2.0, player1='Matt', player2='Spit',\n"
            "                      character1='Reina', character2='Nina',\n"
            "                      round_name='Grand Final')\n"
            "make_thumbnail('', match, 1.0, 2.0, %a, '', '',\n"
            "               event_name='Basement Brawl #7', background_path='')\n"
            "from PIL import Image\n"
            "with Image.open(%a) as image:\n"
            "    image.load()\n"
            "    assert image.size == (1280, 720), image.size\n"
            "    assert image.format == 'JPEG', image.format\n"
            "assert 'PIL.ImageTk' not in sys.modules\n"
            "print('OK')\n" % (output_path, output_path)
        )
    )
    assert output.is_file() and output.stat().st_size > 0


def test_desktop_images_import_fails_clearly_without_tk():
    # The desktop image adapters are the Tk bridge: without it they must raise
    # an ImportError that says what is missing, not import and fail later.
    result = _run_blocked(
        "import tekken_vod_helper.desktop.images\nprint('OK')\n"
    )
    assert result.returncode != 0, (
        "desktop.images imported without Tk; it must fail clearly instead\n"
        + result.stdout
    )
    assert "ImportError" in result.stderr, result.stderr
    assert "tekken_vod_helper.desktop.images" in result.stderr, result.stderr
    assert "PIL.ImageTk" in result.stderr or "ImageTk" in result.stderr, result.stderr


def test_desktop_images_imports_when_tk_is_available():
    result = _run("import tekken_vod_helper.desktop.images\nprint('OK')\n")
    if result.returncode != 0 and "PIL.ImageTk" in result.stderr:
        pytest.skip("PIL.ImageTk is not installed on this host")
    _assert_imported(result)
