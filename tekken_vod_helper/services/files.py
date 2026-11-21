"""Which paths the application may use at all: configured roots, grants, and the policy.

A browser-side file name is not a path the server can open, so nothing downstream ever
receives a path from a client. It receives a grant id. A grant is minted here, from a
configured root plus a relative path, or from a native picker result handed over
in-process, and it remembers the canonical absolute path it was made from. Later packets
resolve a grant to a real file; this module is the only place that decides whether a
path was usable in the first place.

The policy is deliberately boring and deliberately first: a rejected shape (empty,
absolute, drive-qualified, backslash, NUL byte, any ``.`` or ``..`` component) never
reaches the filesystem, and only then does the resolver get asked, with ``strict=True``,
so a symlink is followed to its real destination and tested against the resolved root
instead of against the text the client typed. Everything a caller learns about a grant
is an opaque id, a base name, a kind and a size; the absolute path stays here, because
one of these days a root will be ``/home/andy/Videos`` and no error page should say so.

Errors carry a status and a stable code so the HTTP layer stays a translator. No
message, details or path here is allowed to quote a filesystem location back.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Sequence

#: Opaque id length. Long enough that a grant id is never guessable, short enough to
#: live comfortably in a URL.
ID_BYTES = 16

FILE = "file"
DIRECTORY = "directory"

_INVALID_PATH = "The path is not a relative path inside one approved root."
_NATIVE_PATH = "A native pick has to be an absolute path."
_OUTSIDE_ROOT = "The path leaves the approved root it was registered under."
_NOT_FOUND = "There is no readable file at this path."
_NO_ROOT = "No approved root has this id."
_NO_GRANT = "No grant has this id."


class FileGrantError(Exception):
    """A path or id this policy will not turn into a grant, and why.

    ``code`` and ``status_code`` are what the API answers with; the message is fixed
    text naming no path, so an error can be logged or shown without leaking a
    location.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = dict(details or {})


@dataclass(frozen=True)
class Root:
    """One configured directory, as a caller is allowed to see it."""

    root_id: str
    label: str


@dataclass(frozen=True)
class Grant:
    """A path this application agreed it can open, minus the path itself."""

    grant_id: str
    name: str
    kind: str
    size: int | None


def _reject_path() -> FileGrantError:
    return FileGrantError(422, "invalid_path", _INVALID_PATH)


def _check_relative(path: str) -> None:
    """Reject every shape that is not one plain relative path. Cheap and total."""
    if not path:
        raise _reject_path()
    if "\x00" in path or "\\" in path:
        # A NUL byte cannot reach the filesystem at all, and a backslash is a
        # separator somewhere else: neither is a file name here.
        raise _reject_path()
    windows = PureWindowsPath(path)
    if PurePosixPath(path).is_absolute() or windows.is_absolute() or windows.drive:
        # Covers "/etc/passwd", "\\\\server\\share" and the drive-qualified
        # "C:notes.txt", which is relative to a drive rather than to a root.
        raise _reject_path()
    if any(part in (".", "..") for part in path.split("/")):
        raise _reject_path()


def _resolve_existing(target: Path) -> Path:
    """The canonical path, following every symlink, or nothing."""
    try:
        return target.resolve(strict=True)
    except (OSError, ValueError) as exc:
        # Includes a symlink whose target is missing and a loop: in both cases there
        # is no file to grant, which is not a server fault worth a 500.
        raise FileGrantError(404, "file_not_found", _NOT_FOUND) from exc


def _describe(resolved: Path) -> tuple[str, int | None]:
    if resolved.is_dir():
        return DIRECTORY, None
    return FILE, resolved.stat().st_size


class FileGrants:
    """The approved roots and issued grants of one application instance."""

    def __init__(self, roots: Sequence[Path] = ()) -> None:
        # Resolved on the way in: containment has to be tested against the directory
        # the operating system will actually walk, not against the spelling the
        # operator typed.
        self._roots: dict[str, Path] = {
            secrets.token_urlsafe(ID_BYTES): Path(root).resolve() for root in roots
        }
        self._grants: dict[str, tuple[Grant, Path]] = {}

    def roots(self) -> list[Root]:
        """Every configured root, in the order they were given, without its path."""
        return [
            Root(root_id=root_id, label=path.name)
            for root_id, path in self._roots.items()
        ]

    def register(self, root_id: str, path: str) -> Grant:
        """Grant ``path`` relative to the root named ``root_id``."""
        _check_relative(path)
        root = self._roots.get(root_id)
        if root is None:
            raise FileGrantError(404, "root_not_found", _NO_ROOT)
        resolved = _resolve_existing(root / PurePosixPath(path))
        if not resolved.is_relative_to(root):
            # Reachable only by a symlink (or a component that escaped the root): the
            # shape was clean, the destination was not.
            raise FileGrantError(403, "path_outside_root", _OUTSIDE_ROOT)
        return self._issue(resolved)

    def register_native(self, path: Path) -> Grant:
        """Grant the result of a native file picker, which needs no root check.

        Python API only for now: the desktop shell hands this over an authenticated
        local channel in packet 05, and there is deliberately no HTTP route for it.
        """
        candidate = Path(path)
        if not str(candidate) or not candidate.is_absolute():
            raise FileGrantError(422, "invalid_path", _NATIVE_PATH)
        return self._issue(_resolve_existing(candidate))

    def resolve(self, grant_id: str) -> Path:
        """The absolute path behind a grant, for code in this process, never a response."""
        issued = self._grants.get(grant_id)
        if issued is None:
            raise FileGrantError(404, "grant_not_found", _NO_GRANT)
        return issued[1]

    def grant(self, grant_id: str) -> Grant:
        """A previously issued grant, exactly as it was answered when it was created."""
        issued = self._grants.get(grant_id)
        if issued is None:
            raise FileGrantError(404, "grant_not_found", _NO_GRANT)
        return issued[0]

    def _issue(self, resolved: Path) -> Grant:
        kind, size = _describe(resolved)
        grant_id = secrets.token_urlsafe(ID_BYTES)
        grant = Grant(grant_id=grant_id, name=resolved.name, kind=kind, size=size)
        self._grants[grant_id] = (grant, resolved)
        return grant
