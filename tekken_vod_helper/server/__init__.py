"""The local HTTP API and the frontend build it serves (packet 02 onward).

Importing this package must keep working with Tk, VLC, customtkinter and
``PIL.ImageTk`` blocked, and must never import the legacy
``tekken_vod_helper.app`` controller. There is no module-level application object:
call :func:`tekken_vod_helper.server.app.create_app` with the runtime paths instead.
"""

from .app import ServerSettings, StartupError, create_app

__all__ = ["ServerSettings", "StartupError", "create_app"]
