"""Every secret this application holds, behind one provider and three named slots.

The legacy desktop app writes its secrets into the Windows Credential Manager and,
off Windows, into one mode-600 JSON file (``windows_credentials`` owns both). This
module is the server's way into that same storage: the same four target names, the
same file, no second copy of either. A token saved by the legacy app is read here,
and a token saved here is read by the legacy app.

Three rules hold the design.

*Only the store names a target.* A caller asks for the start.gg token, the YouTube
client or the YouTube refresh token; it cannot ask for a target. That is what keeps
the four legacy names the whole vocabulary of what this application can hold, and it
is why ``status()`` answers booleans: a response that carried a value, a length, a
prefix or a path would be a credential leak on every settings screen that only needed
to know whether something was configured.

*The provider is the only storage decision.* ``LegacyCredentialProvider`` is the real
one. ``MemoryCredentialProvider`` is what a test or an operator injecting a token for
one process uses, and it is what lets the server be driven headless with no credential
file at all. ``UnavailableCredentialProvider`` says plainly that nothing can be stored
here, so a caller gets ``credentials_unavailable`` rather than a write that quietly
pretended to succeed.

*No error repeats anything.* Every message in this module is fixed text written here.
The provider's own exceptions are chained as the cause and never quoted, because
``windows_credentials`` names a file path in its ``CredentialError`` text and the
Windows branch names a target - neither belongs in a response, and a path in an error
body is exactly what the rest of this API refuses to answer with anywhere else.
"""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from typing import Optional, Protocol, runtime_checkable

from .. import windows_credentials
from ..windows_credentials import (
    TARGET_STARTGG_TOKEN,
    TARGET_YOUTUBE_CLIENT_ID,
    TARGET_YOUTUBE_CLIENT_SECRET,
    TARGET_YOUTUBE_REFRESH_TOKEN,
)

#: Fixed error text. None of it names a target, a value or a location.
_UNAVAILABLE_MESSAGE = "This server cannot store credentials on this machine."
_STORE_FAILED_MESSAGE = "The credential store refused that change."

#: The ``kind`` of each provider, as ``status()`` answers it.
KIND_INJECTED = "injected"
KIND_UNAVAILABLE = "unavailable"
KIND_WINDOWS = "windows"
KIND_FILE = "file"


class CredentialStoreError(Exception):
    """A credential operation failed; the message is fixed text that quotes nothing."""

    def __init__(self, message: str = _STORE_FAILED_MESSAGE) -> None:
        super().__init__(message)
        self.message = message


class CredentialsUnavailable(CredentialStoreError):
    """Nothing on this machine can hold a secret, so no write can be honoured."""

    def __init__(self, message: str = _UNAVAILABLE_MESSAGE) -> None:
        super().__init__(message)


def _on_windows() -> bool:
    """The one platform test, matching the one ``windows_credentials`` itself makes."""
    return sys.platform.startswith("win")


@runtime_checkable
class CredentialProvider(Protocol):
    """Where a target's value lives, and nothing about what the targets mean."""

    kind: str

    def read(self, target: str) -> Optional[str]:
        """The stored value, or ``None`` when this provider holds nothing for it."""

    def write(self, target: str, value: str) -> None: ...

    def delete(self, target: str) -> None: ...


class LegacyCredentialProvider:
    """The real store: ``windows_credentials``, which is the legacy app's own module.

    Every call is the legacy function for that operation, so the target names, the
    Windows Credential Manager entries, the off-Windows file and its mode-600 rule are
    exactly the ones the desktop app has always used. Nothing is cached here: an
    operator who runs ``scripts/youtube_auth.py`` while this server is up is seen on
    the next read.
    """

    def __init__(self) -> None:
        self._kind = KIND_WINDOWS if _on_windows() else KIND_FILE

    @property
    def kind(self) -> str:
        return self._kind

    def read(self, target: str) -> Optional[str]:
        return windows_credentials.read_credential(target)

    def write(self, target: str, value: str) -> None:
        windows_credentials.write_credential(target, value)

    def delete(self, target: str) -> None:
        windows_credentials.delete_credential(target)


class MemoryCredentialProvider:
    """An in-process provider for tests and for a token injected for one run."""

    kind = KIND_INJECTED

    def __init__(self, values: Optional[dict[str, str]] = None) -> None:
        self._values: dict[str, str] = dict(values or {})

    def read(self, target: str) -> Optional[str]:
        return self._values.get(target)

    def write(self, target: str, value: str) -> None:
        self._values[target] = value

    def delete(self, target: str) -> None:
        self._values.pop(target, None)


class UnavailableCredentialProvider:
    """The honest "no storage here": reads see nothing, writes refuse."""

    kind = KIND_UNAVAILABLE

    def read(self, target: str) -> Optional[str]:
        return None

    def write(self, target: str, value: str) -> None:
        raise CredentialsUnavailable()

    def delete(self, target: str) -> None:
        return None


@dataclass(frozen=True)
class YouTubeClient:
    """The installed-app OAuth client, in the two halves Google's token endpoint wants.

    Deliberately not hashable-revealing: ``repr`` is pydantic-free and shows the values,
    so this object is never logged, never put in a response, and never stored anywhere a
    caller could serialise it. It exists so one read returns both halves together, since
    a client id without its secret authorizes nothing.
    """

    client_id: str
    client_secret: str


@dataclass(frozen=True)
class CredentialStatus:
    """What is configured, as booleans, plus which provider answered."""

    provider_kind: str
    startgg_token: bool
    youtube_client: bool
    youtube_authorized: bool


def _present(value: Optional[str]) -> bool:
    """A stored blank is not a credential.

    ``windows_credentials`` writes what it is handed, and an operator who saved an empty
    field once would otherwise be told forever that a token is configured.
    """
    return bool(value and value.strip())


class CredentialStore:
    """The three slots this application can hold, and no way to reach anything else.

    A lock covers the whole of every operation, because off Windows each write rewrites
    one JSON file: the YouTube client is two targets, and a store that let another
    thread's write interleave between them could publish a client id paired with some
    other client's secret.
    """

    def __init__(self, provider: Optional[CredentialProvider] = None) -> None:
        self._provider: CredentialProvider = (
            provider if provider is not None else LegacyCredentialProvider()
        )
        self._lock = threading.RLock()

    @property
    def provider(self) -> CredentialProvider:
        return self._provider

    def _read(self, target: str) -> Optional[str]:
        try:
            with self._lock:
                value = self._provider.read(target)
        except CredentialStoreError:
            raise
        except Exception:
            # Chaining would keep the provider's text - and off Windows that text is a
            # file path - in every traceback that names this failure.
            raise CredentialStoreError() from None
        return None if value is None else str(value)

    def _write(self, target: str, value: str) -> None:
        try:
            with self._lock:
                self._provider.write(target, value)
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError() from None

    def _delete(self, target: str) -> None:
        try:
            with self._lock:
                self._provider.delete(target)
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError() from None

    # --- start.gg ------------------------------------------------------------------

    def read_startgg_token(self) -> Optional[str]:
        value = self._read(TARGET_STARTGG_TOKEN)
        return value if _present(value) else None

    def write_startgg_token(self, token: str) -> None:
        self._write(TARGET_STARTGG_TOKEN, token)

    def delete_startgg_token(self) -> None:
        self._delete(TARGET_STARTGG_TOKEN)

    # --- YouTube OAuth client --------------------------------------------------------

    def read_youtube_client(self) -> Optional[YouTubeClient]:
        """The client, or ``None`` unless both halves are stored.

        A half-stored client is what a partially completed legacy write looks like; it
        cannot exchange a code, so reporting it as absent is the truth a caller acts on.
        """
        client_id = self._read(TARGET_YOUTUBE_CLIENT_ID)
        client_secret = self._read(TARGET_YOUTUBE_CLIENT_SECRET)
        if not _present(client_id) or not _present(client_secret):
            return None
        return YouTubeClient(client_id=client_id, client_secret=client_secret)

    def write_youtube_client(self, client_id: str, client_secret: str) -> None:
        """Both targets under one lock, so no reader can see half a client."""
        try:
            with self._lock:
                self._provider.write(TARGET_YOUTUBE_CLIENT_ID, client_id)
                self._provider.write(TARGET_YOUTUBE_CLIENT_SECRET, client_secret)
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError() from None

    def delete_youtube_client(self) -> None:
        try:
            with self._lock:
                self._provider.delete(TARGET_YOUTUBE_CLIENT_ID)
                self._provider.delete(TARGET_YOUTUBE_CLIENT_SECRET)
        except CredentialStoreError:
            raise
        except Exception:
            raise CredentialStoreError() from None

    # --- YouTube authorization ------------------------------------------------------

    def read_youtube_refresh_token(self) -> Optional[str]:
        value = self._read(TARGET_YOUTUBE_REFRESH_TOKEN)
        return value if _present(value) else None

    def write_youtube_refresh_token(self, refresh_token: str) -> None:
        self._write(TARGET_YOUTUBE_REFRESH_TOKEN, refresh_token)

    def delete_youtube_refresh_token(self) -> None:
        self._delete(TARGET_YOUTUBE_REFRESH_TOKEN)

    # --- what a settings screen is allowed to know ----------------------------------

    def status(self) -> CredentialStatus:
        """Three booleans and the provider kind. Never a value, a length or a path."""
        return CredentialStatus(
            provider_kind=self._provider.kind,
            startgg_token=_present(self._read(TARGET_STARTGG_TOKEN)),
            youtube_client=self.read_youtube_client() is not None,
            youtube_authorized=_present(self._read(TARGET_YOUTUBE_REFRESH_TOKEN)),
        )


__all__ = [
    "CredentialProvider",
    "CredentialStore",
    "CredentialStoreError",
    "CredentialsUnavailable",
    "CredentialStatus",
    "KIND_FILE",
    "KIND_INJECTED",
    "KIND_UNAVAILABLE",
    "KIND_WINDOWS",
    "LegacyCredentialProvider",
    "MemoryCredentialProvider",
    "UnavailableCredentialProvider",
    "YouTubeClient",
]
