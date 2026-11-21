"""Runtime machinery the API schedules: jobs now, the media cache and owned processes next.

This package is below the HTTP layer and above the filesystem: it holds the state the
application keeps for itself rather than for a user, and it must keep working with Tk,
VLC, customtkinter, ``PIL.ImageTk`` and every web-framework module blocked. A service
in ``services/`` answers one call; what lives here outlives the call that started it,
which is why :mod:`tekken_vod_helper.runtime.jobs` persists everything it does.

Nothing here is module-level state: :func:`tekken_vod_helper.server.app.create_app`
builds one store and one service per application, and a test or a second data
directory gets its own.
"""
