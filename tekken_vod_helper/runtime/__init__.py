"""Runtime machinery the API schedules: the job lane and owned processes.

This package is below the HTTP layer and above the filesystem: it holds the state the
application keeps for itself rather than for a user, and it must keep working with Tk,
VLC, customtkinter, ``PIL.ImageTk`` and every web-framework module blocked. A service
in ``services/`` answers one call; what lives here outlives the call that started it,
which is why :mod:`tekken_vod_helper.runtime.jobs` persists everything it does and
:mod:`tekken_vod_helper.runtime.processes` stops the whole tree it started.

Nothing here is module-level state: :func:`tekken_vod_helper.server.app.create_app`
builds one store and one service per application, and a test or a second data
directory gets its own.
"""

from .jobs import (
    JobCancelled,
    JobContext,
    JobFailure,
    JobNotFound,
    JobService,
    JobStore,
)
from .playback import (
    MediaProbe,
    PlaybackCache,
    PlaybackDecision,
    PlaybackError,
    PlaybackService,
    PreparedPlayback,
    SourceIdentity,
    SourceTimeMapping,
    choose_playback_strategy,
    probe_media_with_runner,
)
from .processes import (
    ProcessCancelled,
    ProcessError,
    ProcessResult,
    ProcessRunner,
    ProcessStartError,
    ProcessTimeout,
)

__all__ = [
    "JobCancelled",
    "JobContext",
    "JobFailure",
    "JobNotFound",
    "JobService",
    "JobStore",
    "MediaProbe",
    "PlaybackCache",
    "PlaybackDecision",
    "PlaybackError",
    "PlaybackService",
    "PreparedPlayback",
    "ProcessCancelled",
    "ProcessError",
    "ProcessResult",
    "ProcessRunner",
    "ProcessStartError",
    "ProcessTimeout",
    "SourceIdentity",
    "SourceTimeMapping",
    "choose_playback_strategy",
    "probe_media_with_runner",
]
