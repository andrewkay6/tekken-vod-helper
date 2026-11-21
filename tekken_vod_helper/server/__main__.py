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
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from .app import ServerSettings, StartupError, create_app

#: Loopback only: see the module docstring.
HOST = "127.0.0.1"

#: One worker, no reload: the job runner that has to own child processes lands in
#: packet 10, and more than one worker would mean more than one of it.
WORKERS = 1
RELOAD = False

#: Port 0 means "whatever the operating system has free".
DEFAULT_PORT = 0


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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = ServerSettings(data_dir=args.data_dir, static_dir=args.static_dir)
    try:
        app = create_app(settings)
    except StartupError as exc:
        print(f"server startup failed: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host=HOST, port=args.port, workers=WORKERS, reload=RELOAD)
    return 0


if __name__ == "__main__":
    sys.exit(main())
