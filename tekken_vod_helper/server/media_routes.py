"""Registered media delivery with byte ranges: ``GET``/``HEAD /api/v1/media/{grant_id}``.

A browser video element does two things a JSON API is not built for: it asks for the
end of a file before the start, and it asks for a slice instead of the whole thing.
Both are answered here, over a grant id and nothing else. There is deliberately no
path-addressed reader on this server: a client names a capability packet 03 granted,
never a file, and no answer this module produces repeats a filesystem location - a
404, a 416 and a 422 all carry the frozen ``ErrorBody`` with fixed text.

The bytes are streamed in bounded chunks from one handle, so a multi-hour recording
costs this process a file descriptor and ``CHUNK_BYTES`` of memory rather than a copy
of itself. ``HEAD`` answers with the exact header set of the equivalent ``GET`` and no
body, which is what lets a player probe a length and build a seek table.

Range handling follows RFC 9110 for a single byte range: an end past EOF is clamped, a
suffix range counts back from the end, and anything else the contract refuses -
malformed text, a unit other than ``bytes``, a multi-range request, a start at or after
EOF, an inverted pair, an empty suffix, any request against an empty file - is a 416
carrying ``Content-Range: bytes */<total>``.

Access is packet 03's ``require_session`` dependency, so the host/origin/session order
runs before a grant id is resolved and a stranger cannot use a 404 to learn which ids
this application issued. Like the job routes, this module keeps no state of its own:
the grants live on ``app.state``, so an application only ever serves what it registered.
"""

from __future__ import annotations

import errno
import mimetypes
import re
import stat
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import MappingProxyType

from fastapi import Depends, FastAPI, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from ..services.files import FileGrantError, FileGrants
from .schemas import ErrorBody
from .security import require_session

#: The one route this packet owns. A grant id, not a path, is the whole address.
MEDIA_PATH = "/api/v1/media/{grant_id}"

#: The largest read this module will issue, and so the largest chunk it will hold.
#: 64 KiB is what a player wants and small enough that the memory cost of a seek is
#: the same whether the source is a screenshot or a six-hour capture.
CHUNK_BYTES = 64 * 1024

#: The only range unit this server speaks, and the only value it advertises.
BYTE_UNIT = "bytes"
ACCEPT_RANGES = "bytes"

#: Media is a local recording the operator may cut and re-export: nothing between this
#: process and the browser may keep a stale copy of it.
CACHE_CONTROL = "no-store"

#: The extensions a player is actually pointed at, mapped by hand. ``mimetypes`` answers
#: ``video/mp4`` for a container it cannot inspect and nothing at all for some of the
#: ones below, and a type the browser does not load is a black player.
MEDIA_TYPES: Mapping[str, str] = MappingProxyType(
    {
        ".mp4": "video/mp4",
        ".mkv": "video/x-matroska",
        ".webm": "video/webm",
        ".mov": "video/quicktime",
        ".avi": "video/x-msvideo",
        ".m4v": "video/x-m4v",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
    }
)

#: The type of anything this table and ``mimetypes`` both fail to name. Byte ranges are
#: still served for it: an unknown container is not a reason to refuse a seek.
DEFAULT_MEDIA_TYPE = "application/octet-stream"

#: One bound of a byte-range spec: ASCII digits and nothing else. How long that run of
#: digits is has nothing to do with whether the range is valid - see :func:`_at_or_above`.
_DIGITS = re.compile(r"\A[0-9]+\Z")

_NOT_A_FILE_MESSAGE = "This grant is not a regular file."
_FILE_MISSING_MESSAGE = "The registered file is no longer on disk."
_RANGE_MESSAGE = "The requested byte range is not satisfiable."

#: The failures of ``stat`` that mean this grant has no bytes to serve. Anything else
#: (a permission the operator has to fix, a filesystem error) is a server fault and is
#: answered as one, because inventing a 404 for it would hide why playback is dead.
_UNAVAILABLE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP})


def _grants(request: Request) -> FileGrants:
    return request.app.state.file_grants


def _total_bytes(path: Path) -> int:
    """The size to serve now, refusing a grant that is not a readable regular file.

    The kind recorded when the grant was issued is not consulted: what matters is what
    is on disk today, which is also how a file the operator deleted after registering
    it is found out. Neither answer names the path.
    """
    try:
        info = path.stat()
    except OSError as exc:
        if exc.errno in _UNAVAILABLE:
            raise FileGrantError(404, "file_not_found", _FILE_MISSING_MESSAGE) from exc
        raise
    if not stat.S_ISREG(info.st_mode):
        raise FileGrantError(422, "media_not_a_file", _NOT_A_FILE_MESSAGE)
    return info.st_size


def media_type_for(path: Path) -> str:
    """The declared content type of one registered file: by extension, then by guess."""
    named = MEDIA_TYPES.get(path.suffix.lower())
    if named is not None:
        return named
    return mimetypes.guess_type(path.name)[0] or DEFAULT_MEDIA_TYPE


def _digits(text: str) -> str:
    """The number these decimal digits name, without the leading zeros that say nothing."""
    return text.lstrip("0") or "0"


def _at_or_above(text: str, value: int) -> bool:
    """Whether the decimal digits in ``text`` name a value of at least ``value``.

    Compared as digit strings rather than converted. A player asks for the end of a file
    by asking for an end past it - ``bytes=10-9999`` - and the contract's answer is to
    clamp, so the length of a bound must never be a reason to refuse it. Converting first
    is not an option either: CPython refuses to turn a run of more than 4300 digits into
    an int at all, and a client can send a Range header that long whatever the file is.
    Answering the question by length and then digit order needs no conversion, and the
    only numbers this module ever converts are ones already known to be below the size
    of the file in hand.
    """
    digits = _digits(text)
    bound = str(value)
    if len(digits) != len(bound):
        return len(digits) > len(bound)
    return digits >= bound


def _parse_range(header: str, total: int) -> tuple[int, int] | None:
    """The inclusive byte slice a valid single-range header asks for.

    ``None`` is the answer for every request the contract refuses, both the ones that
    were never well formed and the well formed ones that ask for bytes that are not
    there; the caller answers all of them with the same 416. What is *not* refused is a
    range whose end reaches past EOF: an end at or beyond the last byte is clamped to it,
    and so is a suffix longer than the file, per RFC 9110 and whatever the spelling's
    length. Only a start at or past EOF has no slice to begin, and an empty suffix has no
    bytes to name.
    """
    unit, separator, spec = header.partition("=")
    if not separator or unit.strip().lower() != BYTE_UNIT:
        return None
    if "," in spec:
        # A multi-range request wants a multipart/byteranges body with its own
        # boundaries. No player sends one, so it is refused rather than quietly served
        # as the first range it happened to mention.
        return None
    start_text, dash, end_text = spec.strip().partition("-")
    if not dash or not (start_text or end_text):
        return None
    if (start_text and not _DIGITS.match(start_text)) or (
        end_text and not _DIGITS.match(end_text)
    ):
        return None
    if total <= 0:
        return None
    if not start_text:
        if _at_or_above(end_text, total):
            return 0, total - 1
        suffix = int(_digits(end_text))
        if suffix <= 0:
            return None
        return total - suffix, total - 1
    if _at_or_above(start_text, total):
        return None
    start = int(_digits(start_text))
    if not end_text or _at_or_above(end_text, total):
        return start, total - 1
    end = int(_digits(end_text))
    if start > end:
        return None
    return start, end


def _headers(
    media_type: str, length: int, content_range: str | None = None
) -> dict[str, str]:
    """The frozen header set for one answer: what it is, how long it is, seekable."""
    headers = {
        "Accept-Ranges": ACCEPT_RANGES,
        "Content-Type": media_type,
        "Content-Length": str(length),
        "Cache-Control": CACHE_CONTROL,
    }
    if content_range is not None:
        headers["Content-Range"] = content_range
    return headers


def _unsatisfiable(total: int) -> Response:
    body = ErrorBody(
        code="range_not_satisfiable",
        message=_RANGE_MESSAGE,
        details={},
        retryable=False,
    )
    # The total is the whole point of this answer: it is what a player clamps a seek
    # table against, and the one byte-range header RFC 9110 asks a 416 to carry.
    return JSONResponse(
        status_code=416,
        content=body.model_dump(),
        headers={"Content-Range": f"bytes */{total}"},
    )


def _chunks(path: Path, start: int, length: int) -> Iterator[bytes]:
    """The requested slice, in reads of at most ``CHUNK_BYTES``, from one handle.

    Nothing here has ever held a whole file: the read starts at ``start`` and stops
    after ``length`` bytes. The handle belongs to this generator, so a client that goes
    away mid-stream leaves nothing open once the generator is collected.
    """
    remaining = length
    with open(path, "rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(CHUNK_BYTES, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


async def _read_media(grant_id: str, request: Request) -> Response:
    """Serves a whole grant, or one byte slice of it, to a GET or to a head of it.

    The ``Range`` header is read by hand for the same reason packet 03 reads a body by
    hand: a declared argument would make a malformed value someone else's 422, and this
    packet's answer is a 416 of its own. ``HEAD`` shares every branch and opens no
    handle, because a probe wants the headers and nothing else.
    """
    path = _grants(request).resolve(grant_id)
    total = _total_bytes(path)
    media_type = media_type_for(path)
    raw_range = request.headers.get("range")

    if raw_range is None:
        status_code, start, length = 200, 0, total
    else:
        parsed = _parse_range(raw_range, total)
        if parsed is None:
            return _unsatisfiable(total)
        start, end = parsed
        status_code, length = 206, end - start + 1
    headers = _headers(media_type, length)
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{start + length - 1}/{total}"

    if request.method == "HEAD":
        return Response(status_code=status_code, headers=headers)
    return StreamingResponse(
        _chunks(path, start, length), status_code=status_code, headers=headers
    )


def add_media_routes(app: FastAPI) -> None:
    """Attaches the media route, behind the same local session checks as every read.

    Registered on the application router the way packets 03 and 10 register theirs, so
    ``app.routes`` stays a flat, inspectable list. ``HEAD`` is named explicitly: a probe
    gets the answer a play would have got, header for header, with no body after it.
    """
    app.add_api_route(
        MEDIA_PATH,
        _read_media,
        methods=["GET", "HEAD"],
        dependencies=(Depends(require_session),),
    )


__all__ = ["MEDIA_PATH", "add_media_routes", "media_type_for"]
