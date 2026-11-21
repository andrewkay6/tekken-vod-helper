"""The Tk image bridge for the desktop shell.

``PIL.ImageTk`` needs a Tk runtime, which a headless host does not have, so this
module is the only place it is imported. Drawing a thumbnail is a separate
concern and lives in :mod:`tekken_vod_helper.thumbnails`, which stays importable
without a display.

Importing this module without ``PIL.ImageTk`` fails instead of defining adapters
that would return ``None``: the desktop shell reports a missing Tk bridge when it
starts, and it must not discover it later as a window of blank previews.
"""

from pathlib import Path
from typing import Optional, Tuple, Union

try:
    from PIL import Image, ImageTk
except ImportError as exc:
    raise ImportError(
        "tekken_vod_helper.desktop.images needs Pillow's Tk bridge (PIL.ImageTk). "
        "Install the desktop dependencies (requirements-desktop-legacy.txt) with a Tk "
        "runtime, or draw thumbnails with tekken_vod_helper.thumbnails, which needs "
        "Pillow alone."
    ) from exc


def photo_from_file(path: Union[str, Path], size: Tuple[int, int], mode: str = "RGB"):
    """Open ``path``, scale it into ``size`` and return the Tk photo for a widget.

    Raises whatever the image or the Tk bridge raises; callers that show an error
    in place keep their own handling.
    """
    image = Image.open(str(path)).convert(mode)
    image.thumbnail(size)
    return ImageTk.PhotoImage(image)


def try_photo_from_file(path: Union[str, Path], size: Tuple[int, int], mode: str = "RGB"
                        ) -> Optional["ImageTk.PhotoImage"]:
    """Like :func:`photo_from_file`, but ``None`` when the image cannot be shown."""
    try:
        return photo_from_file(path, size, mode)
    except Exception:
        return None
