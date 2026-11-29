"""Opening, saving and recovering a project, with no widget in sight.

The legacy controller does all three inline: it reads a ``.tvh.json`` file into a
``ProjectState``, keeps a copy in the system temporary directory while the operator has
unsaved work, offers to load that copy on the next start, and remembers when the
operator said "no, delete it". This module is that behaviour with the Tk taken out, so
the HTTP layer, the desktop shell and a test can all share one set of rules instead of
re-deriving them from a controller.

Three rules are load-bearing and each has a test that would fail if it were removed.

*Reading never writes.* ``load`` and ``accept_recovery`` only read, so opening a
project cannot lose a change the operator made in another window, and a recovery copy
survives being looked at: ``accept_recovery`` leaves the file exactly where it was, and
the next successful ``save`` is what clears it. Only ``save`` writes to a path a caller
supplied.

*A save is complete or it never happened.* A project file is rewritten constantly --
every autosave tick, every mark -- so a torn file is the failure mode that actually
costs somebody an evening. Every write goes through one temporary file in the target
directory, flushed and ``fsync``ed, then moved into place with ``os.replace``. A failure
at any step leaves the previous bytes in place and no stray temporary file behind.

*Nothing this module says repeats back where the user's files live.* The exceptions
carry a status, a stable code and fixed text, and the underlying error is chained
rather than quoted, so an error page or a log line can name the failure without naming
``C:\\Users\\kwtekken\\Videos``.

The recovery rules deliberately have no scheduler and no message box: whether the copy
is worth keeping is decided here, and when to ask is the caller's business. The
``dismissed`` flag is the only mutable state the repository keeps -- its paths and its
default roster are fixed at construction -- because in the desktop app "stop offering
me this" has to outlast every autosave tick until the next project is opened.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from tekken_vod_helper.models import ProjectState

#: Suffix the legacy app appends to the recovery file's name once the operator has
#: dismissed it, so the copy stops being offered but still leaves a trace.
DISMISSED_SUFFIX = ".deleted"

#: What ``save`` writes: ``json.dump``'s output with the legacy ``indent=2`` and the
#: default ``ensure_ascii``, as bytes.
_WRITE_INDENT = 2

#: Project fields that point at media, in the order ``missing_media`` reports them.
#: The two files first, then the directory; a field that is empty is not missing.
_MEDIA_FIELDS = (
    ("video_path", False),
    ("thumbnail_background_path", False),
    ("portrait_dir", True),
)

_NOT_FOUND = "There is no project file to load."
_INVALID = "The project file is not a readable Tekken VOD Helper project."
_EXISTS = "A project file already exists there."
_WRITE_FAILED = "The project file could not be written."
_RECOVERY_NOT_FOUND = "There is no recovery copy to load."


class ProjectError(Exception):
    """A project this repository will not open, save or recover, and why.

    ``code`` and ``status`` are what the API answers with; the message is fixed text
    naming no path, file name or JSON content, so an error can be shown or logged
    without disclosing where somebody's recordings live. The exception that actually
    happened is chained as the cause: it belongs in a traceback, not in a response.
    """

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LoadedProject:
    """A project as it was read, plus what a caller needs to know to save it again.

    ``source_path`` is ``None`` for a recovered copy, which is the difference that
    matters: a project loaded from disk may be saved back where it came from, and a
    recovery copy may not be silently promoted into the file the operator last saved.
    ``missing_media`` names the fields whose paths are set but no longer exist, so a
    caller can offer to relocate them instead of failing on first use -- the state
    itself is never edited to "fix" a path.
    """

    state: ProjectState
    source_path: Path | None
    missing_media: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecoveryStatus:
    """Whether a recovery copy is on offer, and whether it was already refused."""

    available: bool
    dismissed_copy: bool


def _project_bytes(state: ProjectState) -> bytes:
    """The project as bytes, exactly as the legacy writer produced them."""
    try:
        return json.dumps(state.to_dict(), indent=_WRITE_INDENT).encode("utf-8")
    except Exception as exc:
        # A project that cannot be serialised is a write that failed; what it was
        # holding stays on the caller's side of the boundary, unwritten.
        raise ProjectError(500, "project_write_failed", _WRITE_FAILED) from exc


def _atomic_write(path: Path, payload: bytes) -> None:
    """Put ``payload`` at ``path`` so a failure cannot leave a half-written project.

    The temporary file is created in the target directory, because ``os.replace`` is
    only atomic within one filesystem; it is fsynced before the replace, because the
    move is the point at which an interrupted machine would otherwise find a
    zero-length project where a finished one used to be.
    """
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
        )
        temporary = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except Exception as exc:
        raise ProjectError(500, "project_write_failed", _WRITE_FAILED) from exc
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()


def _removed(path: Path) -> bool:
    """Delete one path if it is there, reporting whether this call removed it.

    Recovery copies are cleanup, not data: a copy we cannot delete is not worth
    failing a save over, and it is still sitting there for the next attempt.
    """
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return True


def _path_is_readable(value: str, *, wants_directory: bool) -> bool:
    """Whether a project field's path still points at what the field means."""
    try:
        candidate = Path(value)
        return candidate.is_dir() if wants_directory else candidate.is_file()
    except (OSError, ValueError):
        # ValueError is a path with an embedded NUL byte: unpresentable, so missing.
        return False


def _missing_media(state: ProjectState) -> tuple[str, ...]:
    return tuple(
        name
        for name, wants_directory in _MEDIA_FIELDS
        if getattr(state, name) and not _path_is_readable(getattr(state, name), wants_directory=wants_directory)
    )


def _saved_copy_matches(path: Path, state: ProjectState) -> bool:
    """Whether the file at ``path`` already holds exactly ``state``.

    Anything that stops us reading the answer -- no file, a file being edited, a
    project we cannot parse -- means we do not know, and not knowing calls for a
    recovery copy rather than for confidence.
    """
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle) == state.to_dict()
    except Exception:
        return False


class ProjectRepository:
    """Loads, saves and recovers projects for one application instance.

    ``recovery_path`` is where the unsaved-work copy lives; the dismissed copy is that
    name with ``.deleted`` appended, which is how the legacy desktop app derived it and
    why an existing recovery file is still offered after this code takes over.
    ``default_characters`` is the roster a project with no characters starts from --
    the caller's business, since only the shell knows where the list came from.

    The only mutable state is ``dismissed``: the operator having said "stop offering
    me this recovery copy", reset by every load. The two paths and the default roster
    are set at construction. Two repositories share no state at all, so a second data
    directory is a second instance.
    """

    def __init__(self, recovery_path: Path, *, default_characters: Sequence[str] = ()) -> None:
        self._recovery_path = Path(recovery_path)
        self._dismissed_path = self._recovery_path.with_name(
            self._recovery_path.name + DISMISSED_SUFFIX
        )
        self._default_characters = tuple(default_characters)
        self.dismissed = False

    # ---------------------------------------------------------------- reading

    def load(self, path: Path) -> LoadedProject:
        """The project at ``path``, read-only, with what is missing named.

        An empty character list is filled from ``default_characters`` the way the
        desktop app filled it, and the dismissed flag is cleared: opening a project is
        a fresh start, including about a recovery copy the operator refused earlier.
        """
        target = Path(path)
        state = self._read(target, "project_not_found", _NOT_FOUND)
        self.dismissed = False
        return LoadedProject(state=state, source_path=target, missing_media=_missing_media(state))

    def accept_recovery(self) -> LoadedProject:
        """The recovery copy, without deleting it.

        The file stays put until a save proves the work is safe on disk, so a
        recovery that is accepted and then abandoned is still there to be offered
        again. There is no separate existence check: reading the file answers the
        question once, and a copy that vanished in between is still
        ``recovery_not_found`` rather than a TOCTOU race with an opinion about it.
        """
        state = self._read(self._recovery_path, "recovery_not_found", _RECOVERY_NOT_FOUND)
        self.dismissed = False
        return LoadedProject(state=state, source_path=None, missing_media=_missing_media(state))

    def _read(self, path: Path, missing_code: str, missing_message: str) -> ProjectState:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ProjectError(404, missing_code, missing_message) from exc
        except (UnicodeDecodeError, OSError) as exc:
            # Unreadable is not a project, whatever the operating system's reason.
            raise ProjectError(422, "project_invalid", _INVALID) from exc
        try:
            raw = json.loads(text)
        except ValueError as exc:
            raise ProjectError(422, "project_invalid", _INVALID) from exc
        if not isinstance(raw, dict):
            raise ProjectError(422, "project_invalid", _INVALID)
        try:
            state = ProjectState.from_dict(raw)
        except Exception as exc:
            raise ProjectError(422, "project_invalid", _INVALID) from exc
        if not state.characters:
            state.characters = list(self._default_characters)
        return state

    # ---------------------------------------------------------------- writing

    def save(self, state: ProjectState, path: Path, *, allow_replace: bool = True) -> None:
        """Write ``state`` to ``path`` atomically and retire the recovery copy.

        Refusing to replace is for a caller that is creating a project rather than
        editing one: with ``allow_replace=False`` an existing file is left untouched.
        Clearing the recovery files afterwards cannot fail the save -- the project is
        on disk and correct at that point, and a leftover copy is only ever an
        inconvenience the next start will offer to delete.
        """
        target = Path(path)
        if not allow_replace and target.exists():
            raise ProjectError(409, "project_exists", _EXISTS)
        _atomic_write(target, _project_bytes(state))
        self._retire_recovery()

    def write_recovery(self, state: ProjectState, saved_path: Path | None) -> bool:
        """Keep a copy of unsaved work, unless there is no reason to.

        This is the legacy autosave rule without the Tk scheduling: a dismissed
        repository writes nothing at all; a project whose saved file already matches
        the state needs no copy, so the copies go away; anything else -- an unsaved
        project, a file that cannot be read, a draft ahead of the last save -- is
        written. ``True`` means a recovery copy now exists.
        """
        if self.dismissed:
            return False
        if saved_path is not None and _saved_copy_matches(Path(saved_path), state):
            self._retire_recovery()
            return False
        _atomic_write(self._recovery_path, _project_bytes(state))
        return True

    def recovery_status(self) -> RecoveryStatus:
        """What recovery material is on disk right now."""
        return RecoveryStatus(
            available=self._recovery_path.exists(),
            dismissed_copy=self._dismissed_path.exists(),
        )

    def dismiss_recovery(self) -> bool:
        """Refuse the recovery copy, keeping it visible on disk as ``.deleted``.

        Returns whether there was a copy to dismiss. Moving rather than deleting is
        what the legacy app did: the operator said not to load it, not that it was
        worthless.
        """
        self.dismissed = True
        if not self._recovery_path.exists():
            return False
        try:
            with contextlib.suppress(FileNotFoundError):
                self._dismissed_path.unlink()
            self._recovery_path.replace(self._dismissed_path)
        except OSError as exc:
            raise ProjectError(500, "project_write_failed", _WRITE_FAILED) from exc
        return True

    def delete_recovery(self) -> int:
        """Remove both recovery copies, returning how many were there."""
        removed = sum(1 for path in (self._recovery_path, self._dismissed_path) if _removed(path))
        self.dismissed = False
        return removed

    def _retire_recovery(self) -> None:
        for path in (self._recovery_path, self._dismissed_path):
            _removed(path)
        self.dismissed = False
