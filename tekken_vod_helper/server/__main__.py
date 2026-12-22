"""``python -m tekken_vod_helper.server`` — run the API on loopback.

    python -m tekken_vod_helper.server --data-dir DIR [--static-dir DIR] [--port N]

This is the explicit server-only mode of the architecture plan: the operator owns
the process, and the browser is just another client. There is no host option in
this packet on purpose — a non-loopback bind must refuse to start until operator
authentication and allowed roots exist, so loopback is the only mode to offer.
``--port 0`` asks the operating system for a free port, which is what the desktop
launcher in packet 05 needs.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from .app import BOOTSTRAP_PATH, ServerSettings, StartupError, create_app
from .integration_routes import YOUTUBE_CALLBACK_PATH
from .security import REDACTED

#: Loopback only: see the module docstring.
HOST = "127.0.0.1"

#: One worker, no reload: the job runner that has to own child processes lands in
#: packet 10, and more than one worker would mean more than one of it.
WORKERS = 1
RELOAD = False

#: Port 0 means "whatever the operating system has free".
DEFAULT_PORT = 0

#: What a bootstrap credential is replaced with wherever the access log shows it. The
#: value is :data:`REDACTED`, the same marker the error bodies use, so one word hides a
#: secret everywhere this process writes one.
BOOTSTRAP_TOKEN_MASK = f"token={REDACTED}"

#: The ``token`` parameter of a query string, wherever it sits in it.
_TOKEN_QUERY = re.compile(r"([?&]token=)[^&]*")

#: The OAuth callback's one-time authorization ``code`` and the single-use ``state``
#: that guards the exchange, each wherever it sits in the query string. The values are
#: URL-encoded and matched as the opaque runs between ``&`` separators, exactly as the
#: token above is.
_OAUTH_QUERY = re.compile(r"([?&](?:code|state)=)[^&]*")


class BootstrapCredentialFilter(logging.Filter):
    """Blanks the credentials a query string carries out of uvicorn's access-log records.

    The bootstrap credential is handed over in a query string, so uvicorn's default
    access log - whose request line is ``GET /api/v1/session/bootstrap?token=...`` -
    would write it to the operator's log on the one request that carries it. The
    YouTube OAuth callback is the same shape: Google redirects the browser to
    ``/api/v1/integrations/youtube/callback`` with the single-use ``state`` and the
    one-time authorization ``code`` in the address, and the packet 20 ledger recorded
    that exposure as a real one (packet 20 contract gap 3). The contract freezes the
    ``uvicorn.run`` arguments, so the fix has to be a filter on the ``uvicorn.access``
    logger rather than a configuration flag: a filter rewrites the ``LogRecord`` before
    any handler formats it, and it is only invoked for records whose path is one of the
    two, so every other request line - including one that legitimately carries a
    ``token``, ``code`` or ``state`` parameter of its own - is logged exactly as it
    arrived, with parameter order and every non-sensitive parameter intact.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn emits '%s - "%s %s HTTP/%s" %d' with the path-and-query third; any
        # other shape (another emitter, a formatted message with no args) is left be.
        if isinstance(args, tuple) and len(args) > 2 and isinstance(args[2], str):
            path = args[2]
            route = path.partition("?")[0]
            if route == BOOTSTRAP_PATH:
                record.args = (
                    *args[:2],
                    _TOKEN_QUERY.sub(rf"\1{REDACTED}", path),
                    *args[3:],
                )
            elif route == YOUTUBE_CALLBACK_PATH:
                record.args = (
                    *args[:2],
                    _OAUTH_QUERY.sub(rf"\1{REDACTED}", path),
                    *args[3:],
                )
        return True


def install_access_log_filter() -> None:
    """Attach the credential filter to uvicorn's access logger, once per process.

    uvicorn configures logging with ``dictConfig`` when the server starts and that
    leaves filters already on a logger alone, so installing here - before
    ``uvicorn.run`` - survives into the running process. It is idempotent because a
    restarted server in one process (a test, or a future reload path) must not stack
    copies of the same filter.
    """
    access_logger = logging.getLogger("uvicorn.access")
    if not any(
        isinstance(existing, BootstrapCredentialFilter)
        for existing in access_logger.filters
    ):
        access_logger.addFilter(BootstrapCredentialFilter())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tekken_vod_helper.server",
        description="Serve the Tekken VOD Helper API and built frontend on loopback.",
    )
    parser.add_argument(
        "--data-dir",
        required=True,
        type=Path,
        help="existing writable directory for application data",
    )
    parser.add_argument(
        "--static-dir",
        type=Path,
        default=None,
        help="built frontend directory to serve; omit for an API-only process",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="loopback port to bind (0 chooses a free port, the default)",
    )
    parser.add_argument(
        "--allowed-root",
        dest="allowed_roots",
        action="append",
        default=None,
        metavar="DIR",
        help="an existing directory file registration may reach; repeatable",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = ServerSettings(
        data_dir=args.data_dir,
        static_dir=args.static_dir,
        allowed_roots=tuple(args.allowed_roots or ()),
    )
    try:
        app = create_app(settings)
    except StartupError as exc:
        print(f"server startup failed: {exc}", file=sys.stderr)
        return 2
    # Before the socket opens: uvicorn configures its logging during startup, and a
    # filter already on the logger survives that, so this is the last safe moment to
    # keep the credential out of the access log.
    install_access_log_filter()
    # Exactly one line, and before the socket opens: it is the only place this
    # credential is ever written down, and whoever started the process reads it to
    # bootstrap its own session. Flushed because a piped stdout would otherwise hold
    # it in a buffer while uvicorn blocks.
    print(f"bootstrap: {BOOTSTRAP_PATH}?token={app.state.bootstrap_token}", flush=True)
    uvicorn.run(app, host=HOST, port=args.port, workers=WORKERS, reload=RELOAD)
    return 0


if __name__ == "__main__":
    sys.exit(main())
