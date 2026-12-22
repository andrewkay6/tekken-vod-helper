"""The upload review API: read an export's upload queue, review it locally, submit it once.

Ten routes over one in-memory review workspace. ``GET /api/v1/uploads`` answers the queue,
``POST .../load`` opens a manifest by grant, ``POST .../videos`` reads the channel's recent
videos and re-runs automatic matching, and the row routes assign or clear a match and stage
metadata edits. ``POST .../save`` and ``POST .../revert`` settle what those edits mean for the
files on disk. ``POST .../preview`` mints the confirmation a submission needs, ``POST
.../submit`` queues the confirmed payload on packet 10's lane, and ``GET .../jobs/{job_id}/result``
answers what each row of that submission became.

Everything the review *means* already lives in :mod:`tekken_vod_helper.services.upload_review`
(packet 19) and everything authorization-related in :mod:`.credentials` and :mod:`.youtube_auth`
(packet 20). This module translates those into HTTP in the shape packets 09, 10, 15a and 22a
froze: the four access checks as route dependencies, bodies read by hand after them, a revision
check before any work of its own, and the frozen ``ErrorBody`` for every refusal.

Five rules are this packet, and each has a test that would fail if it were removed.

*Nothing reaches YouTube except through ``submit``.* Loading, matching, editing, saving,
reverting and previewing touch local files at most. So the write side of the provider is not
reachable from a route handler at all: it is reached only by the job executor, and the two seams
below are separate objects whose calls a test counts independently, which is what makes "zero
YouTube writes" evidence rather than a statement of intent.

*A submission is confirmed against one payload at one revision.* ``preview_id`` is minted here,
held only in this process, single use, time-bounded, and bound to the SHA-256 of the exact rows
that would go out. ``submit`` carries no payload: it refuses with 409 when the revision or the
payload has moved since the confirmation, and with 404/422 when the handle is unknown, spent or
expired. A confirmation that travelled with the rows inside its own request body would be a
confirmation of nothing.

*Partial failure is the expected case, not the error case.* One channel video can be refused
while nine of its neighbours were updated, and a transport can fail after a write landed. Each
row therefore ends ``succeeded``, ``failed`` or ``uncertain`` with a per-step breakdown, and
``uncertain`` is never folded into ``failed``: retrying an update whose outcome is unknown can
double-apply a description, so the result route says the word instead of offering a quiet
"try again". The run does not abort because a row was refused.

*Playlist additions are deduplicated.* One playlist across ten rows is ten videos added to it,
but one video entering the same playlist twice -- through two rows, or through a retry whose
first attempt was uncertain -- is one call. The provider's own "already there" answer is recorded
as ``deduplicated``, which is a success and not a failure.

*No response is a location or a secret.* Manifests, clips and thumbnails travel as base names;
the granted directory travels as its base name and its grant id; provider and filesystem errors
are reduced to fixed text. Titles and descriptions are the operator's own text and are answered
as typed, because a confirmation screen that edited them would not be confirming anything.

``UploadReviewError`` (the review service's refusals, which already carry a code and a status)
and ``FileGrantError`` (a grant that is not one) are answered here and by the handler
``create_app`` already installed; this module adds handlers only for the error types it
introduces.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Sequence

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from .. import youtube_client
from ..runtime.jobs import (
    CANCELLED,
    FAILED,
    INTERRUPTED,
    JOB_ID_PATTERN,
    MAX_SNAPSHOT_BYTES,
    SUCCEEDED,
    JobCancelled,
    JobConflict,
    JobContext,
    JobFailure,
    JobNotFound,
    JobService,
)
from ..services.credentials import CredentialStore
from ..services.detection import redact_text
from ..services.exports import YOUTUBE_MANIFEST_FILENAME, YOUTUBE_UPLOAD_DIRNAME
from ..services.files import FileGrants
from ..services.upload_review import (
    UploadReviewError,
    UploadReviewSession,
    canonical_upload_id,
    load_export_entries,
)
from .job_routes import job_view
from .schemas import (
    ErrorBody,
    JobError,
    UploadCountsView,
    UploadDefaultsView,
    UploadLoadRequest,
    UploadManifestView,
    UploadMatchRequest,
    UploadMetadataView,
    UploadMutationView,
    UploadPlaylistView,
    UploadPreviewRequest,
    UploadPreviewRow,
    UploadPreviewView,
    UploadRevertRequest,
    UploadRevertView,
    UploadReviewView,
    UploadRowEditRequest,
    UploadRowView,
    UploadSaveRequest,
    UploadSaveRowResult,
    UploadSubmitRequest,
    UploadSubmissionBasedOn,
    UploadSubmissionCountsView,
    UploadSubmissionResultView,
    UploadSubmissionRowView,
    UploadVideosRequest,
    UploadYouTubeStatusView,
    UploadYouTubeView,
)
from .security import redact, require_session

# --------------------------------------------------------------------- the frozen surface

#: The paths this packet owns.
UPLOADS_PATH = "/api/v1/uploads"
UPLOAD_LOAD_PATH = UPLOADS_PATH + "/load"
UPLOAD_VIDEOS_PATH = UPLOADS_PATH + "/videos"
UPLOAD_MATCH_PATH = UPLOADS_PATH + "/rows/{upload_id}/match"
UPLOAD_ROW_PATH = UPLOADS_PATH + "/rows/{upload_id}"
UPLOAD_SAVE_PATH = UPLOADS_PATH + "/save"
UPLOAD_REVERT_PATH = UPLOADS_PATH + "/revert"
UPLOAD_PREVIEW_PATH = UPLOADS_PATH + "/preview"
UPLOAD_SUBMIT_PATH = UPLOADS_PATH + "/submit"
UPLOAD_RESULT_PATH = UPLOADS_PATH + "/jobs/{job_id}/result"

#: Every path this packet registers, in registration order. The two route inventories and
#: ``tests/server/test_upload_routes.py`` both read this tuple, so an inventory cannot drift
#: from the router without a test noticing.
UPLOAD_PATHS = (
    UPLOADS_PATH,
    UPLOAD_LOAD_PATH,
    UPLOAD_VIDEOS_PATH,
    UPLOAD_MATCH_PATH,
    UPLOAD_ROW_PATH,
    UPLOAD_SAVE_PATH,
    UPLOAD_REVERT_PATH,
    UPLOAD_PREVIEW_PATH,
    UPLOAD_SUBMIT_PATH,
    UPLOAD_RESULT_PATH,
)

#: The workspace address that carries no row: a PUT to it changes only the defaults, and row
#: edits sent there are refused rather than silently dropped.
DEFAULTS_ADDRESS = "_defaults"

#: The lane kind. Validated by the store's own name pattern and filtered by every screen that
#: reads the job list by what it was for, so it is a wire value and not a display string.
JOB_KIND = "youtube_submit"

#: Where one submission's outcome record lives under the application data directory, beside
#: ``export/`` and ``detection/``, and the handle packet 10's record carries for it.
DIRECTORY_NAME = "upload_submit"
RESULT_FILENAME = "result.json"
ARTIFACT_RESULT = "upload:result.json"

SNAPSHOT_VERSION = 1
RECORD_VERSION = 1

#: How long a confirmation stays spendable. Long enough to read a page of titles carefully,
#: short enough that a preview left open in a browser tab is not a standing permission.
PREVIEW_TTL_SECONDS = 900.0

#: Previews are in-memory capabilities, so the store is bounded: expired handles go first and
#: the newest ``MAX_PREVIEWS`` are kept.
MAX_PREVIEWS = 50

#: The phases this packet reports on the lane.
PHASE_PREPARING = "preparing"
PHASE_SUBMITTING = "submitting"
PHASE_DONE = "done"

#: The per-row outcomes. ``uncertain`` is a first-class answer rather than a flavour of
#: ``failed``, and ``not_started`` is what a stopped run says about rows it never reached.
ROW_SUCCEEDED = "succeeded"
ROW_FAILED = "failed"
ROW_UNCERTAIN = "uncertain"
ROW_NOT_STARTED = "not_started"

#: The per-step outcomes. ``deduplicated`` means the call was correctly not made, and
#: ``skipped`` that a later step of the same row never ran because an earlier one stopped.
STEP_SUCCEEDED = "succeeded"
STEP_FAILED = "failed"
STEP_UNCERTAIN = "uncertain"
STEP_SKIPPED = "skipped"
STEP_DEDUPLICATED = "deduplicated"

#: The result route's status vocabulary, over the lane's six states. ``partial`` is this
#: packet's own reading: nine rows applied and one refused is neither complete nor failed.
STATUS_RUNNING = "running"
STATUS_COMPLETE = "complete"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"

#: The provider codes a submission ends on. ``youtube_not_connected`` stops a run, because no
#: further row could go out either; the rest are per-row.
CODE_NOT_CONNECTED = "youtube_not_connected"
CODE_REQUEST_FAILED = "youtube_request_failed"
CODE_REQUEST_REFUSED = "youtube_request_refused"
CODE_UNCONFIRMED = "youtube_write_unconfirmed"

#: Why a row cannot go out, in the one vocabulary ``UploadRowView.blockers`` and the refusals
#: share, so a screen never translates between the two.
BLOCKER_NO_UPLOAD_ID = "no_upload_id"
BLOCKER_NO_MATCH = "no_matched_video"
BLOCKER_AMBIGUOUS = "ambiguous_match"
BLOCKER_NO_TITLE = "no_title"

#: A per-row detail string is bounded: it is stored in a record and answered in a body, and a
#: provider error can be arbitrarily long.
MAX_DETAIL_CHARACTERS = 300

# ---------------------------------------------------------------------------- messages

#: Fixed text. None of it names a path, a value the caller sent, a token or a provider message.
GRANT_NOT_DIRECTORY_MESSAGE = "That upload grant is not a directory."
THUMBNAIL_NOT_FILE_MESSAGE = "That thumbnail grant is not a file."
PREVIEW_NOT_FOUND_MESSAGE = "No submission preview has that id."
PREVIEW_EXPIRED_MESSAGE = "That submission preview has expired. Preview the payload again."
PREVIEW_CONSUMED_MESSAGE = "That submission preview has already been submitted."
PREVIEW_STALE_MESSAGE = "The upload payload changed after that preview was made."
PREVIEW_EMPTY_MESSAGE = "No reviewed upload row can be submitted to YouTube."
ROW_NOT_SUBMITTABLE_MESSAGE = "That upload row cannot be submitted to YouTube."
ROW_NOT_FOUND_MESSAGE = "No upload review row matches that export ID."
NOT_LOADED_MESSAGE = "Load an export upload manifest first."
NOT_CONNECTED_MESSAGE = "Authorize this server with YouTube before submitting metadata."
UNREACHABLE_MESSAGE = "YouTube did not answer that request."
VIDEO_SOURCE_MESSAGE = "Provide a video list or fetch the channel's own, not both."
DEFAULTS_ADDRESS_MESSAGE = "That address changes the submission defaults and no row."
THUMBNAIL_SOURCE_MESSAGE = "Choose the export thumbnail or a granted file, not both."
JOB_NOT_FOUND_MESSAGE = "No job has this id."
JOB_CONFLICT_MESSAGE = "Another job already owns the worker lane."
SNAPSHOT_TOO_LARGE_MESSAGE = "This upload submission is too large to snapshot."
_REVISION_CONFLICT = "The upload review session changed after that revision was read."

#: The log line a cancelled submission leaves behind, beside the rows it did reach.
CANCELLED_LINE = "Submission stopped; the rows already applied on YouTube are left applied."


# --------------------------------------------------------------------------- refusals


class UploadApiError(Exception):
    """A refusal this packet makes itself, in the three parts an answer needs.

    The shape is packet 15a's ``ExportApiError`` for the reason that matters: the message is
    fixed text naming no path, no id and no value the caller sent, and the details carry only
    what a client can act on -- a revision, a blocker, a limit.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = dict(details or {})
        self.retryable = retryable


class UploadWriteError(Exception):
    """One provider call's failure, as the write seam reports it.

    ``uncertain`` says the request left this process and its outcome is unknown; ``retryable``
    says whether asking again is a plausible answer. The default write client sets both by
    classifying the transport, and a test sets them directly, which is what makes an
    ``uncertain`` row reachable without inventing a fake network.
    """

    def __init__(
        self,
        code: str,
        message: str = UNREACHABLE_MESSAGE,
        *,
        uncertain: bool = False,
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.uncertain = uncertain
        self.retryable = retryable


# ----------------------------------------------------------------------- the answer kit


def _answer(model: BaseModel, status_code: int = 200) -> JSONResponse:
    """A validated model, serialized once, with no help from the response machinery.

    The status is carried here rather than left to ``add_api_route``: a handler that returns a
    response object is answering for itself, and a declared ``status_code`` on the route would
    silently do nothing to it.
    """
    return JSONResponse(status_code=status_code, content=model.model_dump())


def _error(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    retryable: bool = False,
) -> JSONResponse:
    """The frozen ``ErrorBody``, with every detail run through redaction first."""
    body = ErrorBody(
        code=code,
        message=message,
        details=redact(dict(details or {})),
        retryable=retryable,
    )
    return JSONResponse(status_code=status_code, content=body.model_dump())


def _job_not_found() -> JSONResponse:
    return _error(404, "job_not_found", JOB_NOT_FOUND_MESSAGE)


async def _refusal_handler(request: Request, exc: UploadApiError) -> Response:
    return _error(exc.status_code, exc.code, exc.message, exc.details, exc.retryable)


async def _review_error_handler(request: Request, exc: UploadReviewError) -> Response:
    """The review service's refusal, in its own code and status.

    Packet 19's messages are fixed text that quotes no path by construction, so they are
    answerable as they stand; every row-not-found and ambiguous-match refusal in this family is
    the same sentence the desktop app showed, not a second one invented here.
    """
    return _error(exc.status, exc.code, exc.message)


def _json_decode_error(exc: Exception) -> dict[str, Any]:
    return {
        "type": "json_invalid",
        "loc": ("body", getattr(exc, "pos", 0)),
        "msg": "JSON decode error",
        "input": {},
        "ctx": {"error": str(exc)},
    }


def _body_field_error(error: dict[str, Any]) -> dict[str, Any]:
    """One pydantic error, re-based onto ``body`` the way a declared model would be."""
    return {**error, "loc": ("body", *error.get("loc", ()))}


async def _body(request: Request, model: type[BaseModel], *, allow_empty: bool = False) -> Any:
    """The request's JSON, validated by ``model``, after the access checks have run.

    Read by hand for the reason packets 03, 09, 15a and 22a state: a declared body argument is
    parsed while the route is being solved, which would let an unauthenticated caller trade a
    malformed document for a validation report about a body it was never entitled to send.
    ``allow_empty`` is for the route whose every field is optional: refreshing the channel with
    the defaults is a real request, not a missing body.
    """
    try:
        raw = await request.body()
    except (ValueError, UnicodeDecodeError) as exc:
        raise RequestValidationError([_json_decode_error(exc)]) from exc
    if allow_empty and not raw.strip():
        payload: Any = {}
    else:
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise RequestValidationError([_json_decode_error(exc)]) from exc
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(
            [_body_field_error(error) for error in exc.errors()]
        ) from exc


def _service(request: Request) -> "UploadService":
    return request.app.state.upload


def _shaped(job_id: str) -> bool:
    return bool(JOB_ID_PATTERN.match(job_id))


def _base_name(value: Any) -> str | None:
    """The last component of a host path, or ``None`` when there is no path to speak of.

    Both separator spellings are tried because a manifest written on the export machine names
    ``C:\\exports\\...`` paths and the review service resolves them on whichever host reads it.
    """
    text = str(value or "").strip()
    if not text:
        return None
    for candidate in (PureWindowsPath(text), PurePosixPath(text)):
        with contextlib.suppress(ValueError, IndexError):
            if candidate.name:
                return redact_text(candidate.name) or None
    return None


def _tags(values: Any) -> list[str]:
    """A tag list in the one shape this API answers with, however the row holds it."""
    if isinstance(values, str):
        return [tag.strip() for tag in values.split(",") if tag.strip()]
    if isinstance(values, Sequence) and not isinstance(values, (bytes, bytearray)):
        return [str(tag).strip() for tag in values if str(tag).strip()]
    return []


def _canonical(document: Any) -> str:
    """The one JSON spelling a payload ever gets: sorted, tight, real characters."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _payload_sha256(rows: Sequence[dict[str, Any]], revision: int) -> str:
    """The digest a confirmation is bound to: the rows that go out, at the revision read."""
    document = {"version": SNAPSHOT_VERSION, "revision": revision, "rows": list(rows)}
    return hashlib.sha256(_canonical(document).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ the provider seams


class YouTubeReadClient:
    """The two channel reads this packet makes, and nothing else.

    A named seam rather than a call into :mod:`tekken_vod_helper.youtube_client` from a handler:
    the review workspace has to be drivable with no network at all, and one object for the reads
    is what lets a test prove that loading, editing, saving and previewing asked nothing of
    YouTube.
    """

    def list_videos(self, max_results: int = 50) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_playlists(self) -> list[dict[str, str]]:
        raise NotImplementedError


class YouTubeWriteClient:
    """The three channel writes a submission makes, one method each.

    One method per step is what lets the result route say which part of a row landed: legacy
    folded the thumbnail into the metadata call, and a row whose playlist add timed out would
    otherwise be reported as one undifferentiated failure.
    """

    def update_metadata(
        self,
        *,
        video_id: str,
        title: str,
        description: str,
        tags: list[str],
        privacy_status: str,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def set_thumbnail(self, *, video_id: str, path: str) -> dict[str, Any]:
        raise NotImplementedError

    def add_to_playlist(self, *, video_id: str, playlist_id: str) -> dict[str, Any]:
        raise NotImplementedError


ReadClientFactory = Callable[[CredentialStore], YouTubeReadClient]
WriteClientFactory = Callable[[CredentialStore], YouTubeWriteClient]


def _classify(exc: BaseException) -> UploadWriteError:
    """A provider exception, as this packet's code pair.

    A transport failure is ``uncertain`` because the request may have been served on its way
    out; a ``YouTubeApiError`` naming an HTTP 4xx is a refusal whose outcome we know. Nothing
    here repeats the provider's own text: a token-endpoint or API error body quotes back the
    redirect URI, the client id, and for a thumbnail upload the file it choked on.
    """
    if isinstance(exc, UploadWriteError):
        return exc
    if isinstance(exc, UploadApiError):
        if exc.code == CODE_NOT_CONNECTED:
            return UploadWriteError(CODE_NOT_CONNECTED, NOT_CONNECTED_MESSAGE, retryable=False)
        return UploadWriteError(exc.code, UNREACHABLE_MESSAGE, retryable=exc.retryable)
    if isinstance(exc, youtube_client.YouTubeAuthError):
        return UploadWriteError(CODE_NOT_CONNECTED, NOT_CONNECTED_MESSAGE, retryable=False)
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return UploadWriteError(CODE_UNCONFIRMED, retryable=True, uncertain=True)
    if isinstance(exc, youtube_client.YouTubeApiError):
        if "HTTP 4" in str(exc):
            return UploadWriteError(CODE_REQUEST_REFUSED, retryable=False)
        return UploadWriteError(CODE_REQUEST_FAILED, retryable=True)
    return UploadWriteError(CODE_REQUEST_FAILED, retryable=True)


class ProviderYouTubeReadClient(YouTubeReadClient):
    """The real channel reads, over packet 20's stored credentials.

    The token is asked for at the moment a call needs it, which is what lets a refresh token the
    desktop app saved be used here without a restart -- and why no token ever lives on this
    object, a response, or a log line.
    """

    def __init__(self, store: CredentialStore) -> None:
        self.store = store

    def list_videos(self, max_results: int = 50) -> list[dict[str, Any]]:
        token = self._token()
        try:
            videos = youtube_client.list_channel_videos(
                max_results=max_results, access_token=token
            )
        except Exception as exc:
            raise _classify(exc) from None
        return youtube_client.videos_as_rows(videos)

    def list_playlists(self) -> list[dict[str, str]]:
        token = self._token()
        try:
            return list(youtube_client.list_playlists(access_token=token))
        except Exception as exc:
            raise _classify(exc) from None

    def _token(self) -> str:
        credentials = stored_credentials(self.store)
        try:
            return youtube_client.refresh_access_token(credentials)
        except Exception as exc:
            raise _classify(exc) from None


class ProviderYouTubeWriteClient(YouTubeWriteClient):
    """The real channel writes, over the same stored credentials.

    Reached only from the submission job. Nothing in the review half of this module holds one,
    which is the structural form of the rule this packet exists to enforce.
    """

    def __init__(self, store: CredentialStore) -> None:
        self.store = store

    def update_metadata(
        self,
        *,
        video_id: str,
        title: str,
        description: str,
        tags: list[str],
        privacy_status: str,
    ) -> dict[str, Any]:
        return self._call(
            lambda token: youtube_client.update_video_metadata(
                video_id,
                title,
                description,
                tags=list(tags),
                privacy_status=privacy_status,
                self_declared_made_for_kids=False,
                thumbnail_path="",
                access_token=token,
            )
        )

    def set_thumbnail(self, *, video_id: str, path: str) -> dict[str, Any]:
        return self._call(
            lambda token: youtube_client.set_video_thumbnail(
                video_id, path, access_token=token
            )
        )

    def add_to_playlist(self, *, video_id: str, playlist_id: str) -> dict[str, Any]:
        return self._call(
            lambda token: youtube_client.add_video_to_playlist(
                video_id, playlist_id, access_token=token
            )
        )

    def _call(self, call: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
        credentials = stored_credentials(self.store)
        try:
            token = youtube_client.refresh_access_token(credentials)
        except Exception as exc:
            raise _classify(exc) from None
        try:
            return call(token)
        except Exception as exc:
            raise _classify(exc) from None


def stored_credentials(store: CredentialStore) -> youtube_client.YouTubeCredentials:
    """The stored client and refresh token, as the legacy module wants them.

    Refused before anything is called when either half is missing: a blank token would be a
    network attempt that Google answers by naming the client id.
    """
    client = store.read_youtube_client()
    refresh_token = store.read_youtube_refresh_token()
    if client is None or not refresh_token:
        raise UploadApiError(409, CODE_NOT_CONNECTED, NOT_CONNECTED_MESSAGE)
    return youtube_client.YouTubeCredentials(
        client_id=client.client_id,
        client_secret=client.client_secret,
        refresh_token=refresh_token,
    )


# ------------------------------------------------------------------------- the views


def _metadata_view(
    metadata: Any,
    *,
    playlist_id: str | None = None,
    playlist_name: str | None = None,
) -> UploadMetadataView:
    """One row's metadata as this API may describe it: text verbatim, path reduced."""
    source = metadata if isinstance(metadata, dict) else {}
    thumbnail = str(source.get("thumbnail_path", "") or "")
    return UploadMetadataView(
        title=str(source.get("title", "") or ""),
        description=str(source.get("description", "") or ""),
        tags=_tags(source.get("tags")),
        visibility=str(source.get("privacy_status", "") or "private"),
        thumbnail_name=_base_name(thumbnail),
        has_thumbnail=bool(thumbnail.strip()),
        playlist_id=playlist_id,
        playlist_name=playlist_name,
    )


def _pending_view(pending: Any) -> dict[str, Any]:
    """The staged edits, with a staged thumbnail shown as a name and never a path."""
    source = pending if isinstance(pending, dict) else {}
    view: dict[str, Any] = {str(key): value for key, value in source.items()}
    if "thumbnail_path" in view:
        view["thumbnail_name"] = _base_name(view.pop("thumbnail_path"))
    return view


def _video_view(video: Any) -> UploadYouTubeStatusView | None:
    if not isinstance(video, dict):
        return None
    return UploadYouTubeStatusView(
        upload_status=str(video.get("upload_status", "") or ""),
        processing_status=str(video.get("processing_status", "") or ""),
        privacy_status=str(video.get("privacy_status", "") or ""),
        published_at=str(video.get("published_at", "") or ""),
        channel_title=str(video.get("channel_title", "") or ""),
        thumbnail_url=str(video.get("thumbnail_url", "") or ""),
    )


def _match_status(raw: dict[str, Any]) -> str:
    if raw.get("ambiguous"):
        return "ambiguous"
    if str(raw.get("matched_video_id", "") or ""):
        return "matched"
    return "unmatched" if str(raw.get("upload_id", "") or "") else "unassigned"


def _counts(rows: Sequence[UploadRowView]) -> UploadCountsView:
    return UploadCountsView(
        rows=len(rows),
        matched=sum(1 for row in rows if row.match_status == "matched"),
        ambiguous=sum(1 for row in rows if row.match_status == "ambiguous"),
        unmatched=sum(1 for row in rows if row.match_status in ("unmatched", "unassigned")),
        dirty=sum(1 for row in rows if row.dirty),
        submittable=sum(1 for row in rows if row.submittable),
    )


@dataclass(frozen=True)
class _Snapshot:
    """One row at one instant: the service's row, the response's view, and the two paths.

    ``thumbnail_path`` and ``payload`` exist only inside this process. The payload is what a
    submission would send, thumbnail path included, because the confirmation has to bind the
    file that would go up and a base name would not tell two same-named images apart.
    """

    raw: dict[str, Any]
    view: UploadRowView
    thumbnail_path: str
    playlist_id: str | None


# ---------------------------------------------------------------------- the previews


@dataclass
class SubmissionPreview:
    """One confirmation: the exact rows, the revision they were read at, and its deadline."""

    preview_id: str
    revision: int
    payload_sha256: str
    rows: tuple[dict[str, Any], ...]
    manifest_name: str | None
    issued_at: float
    expires_at: float
    consumed: bool = False
    job_id: str | None = None

    @property
    def upload_ids(self) -> list[str]:
        return [str(row.get("upload_id", "") or "") for row in self.rows]


class PreviewStore:
    """The minted confirmations of one application, and the only way to spend one.

    Entries are keyed by an unguessable id and hold the payload itself, so ``submit`` can compare
    what the workspace would send *now* against what was confirmed rather than trusting a client
    to still be looking at the same screen. Nothing is persisted: a restart costs an operator a
    re-confirmation, which is the right price for a handle that can change a public channel.
    """

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        # Public for the reason packet 20's authorizer states its collaborators: the
        # application builds this with the real clock and a test drives the deadline it was
        # built with by swapping one attribute, rather than by building a second store.
        self.clock: Callable[[], float] = clock
        self._lock = threading.Lock()
        self._entries: dict[str, SubmissionPreview] = {}

    def __len__(self) -> int:
        """How many handles this store is holding, expired ones included."""
        with self._lock:
            return len(self._entries)

    def mint(
        self,
        *,
        revision: int,
        payload_sha256: str,
        rows: Sequence[dict[str, Any]],
        manifest_name: str | None,
    ) -> SubmissionPreview:
        preview = SubmissionPreview(
            preview_id=secrets.token_urlsafe(24),
            revision=revision,
            payload_sha256=payload_sha256,
            rows=tuple(dict(row) for row in rows),
            manifest_name=manifest_name,
            issued_at=float(self.clock()),
            expires_at=float(self.clock()) + PREVIEW_TTL_SECONDS,
        )
        with self._lock:
            self._entries[preview.preview_id] = preview
            self._prune(float(self.clock()))
        return preview

    def get(self, preview_id: str) -> SubmissionPreview:
        """The live confirmation a handle names, or the refusal that says why it is not."""
        with self._lock:
            preview = self._entries.get(preview_id)
            if preview is None:
                raise UploadApiError(404, "preview_not_found", PREVIEW_NOT_FOUND_MESSAGE)
            if preview.consumed:
                raise UploadApiError(422, "preview_consumed", PREVIEW_CONSUMED_MESSAGE)
            if float(self.clock()) >= preview.expires_at:
                del self._entries[preview_id]
                raise UploadApiError(422, "preview_expired", PREVIEW_EXPIRED_MESSAGE)
            return preview

    def spend(self, preview: SubmissionPreview) -> None:
        """Marks one confirmation spent before the lane is asked for anything.

        The state is re-read inside the lock because two submissions naming the same handle race
        each other; the second must be refused, not queued behind the first.
        """
        with self._lock:
            current = self._entries.get(preview.preview_id)
            if current is None:
                raise UploadApiError(404, "preview_not_found", PREVIEW_NOT_FOUND_MESSAGE)
            if current.consumed:
                raise UploadApiError(422, "preview_consumed", PREVIEW_CONSUMED_MESSAGE)
            current.consumed = True

    def hand_back(self, preview: SubmissionPreview) -> None:
        """Returns a confirmation after a refusal that queued nothing.

        Only a busy lane does this: the workspace has not changed and neither has the operator's
        answer, so making them re-read a payload because a detection is running would be a
        refusal with nothing behind it.
        """
        with self._lock:
            current = self._entries.get(preview.preview_id)
            if current is not None and current.consumed and current.job_id is None:
                current.consumed = False

    def record_job(self, preview: SubmissionPreview, job_id: str) -> None:
        with self._lock:
            current = self._entries.get(preview.preview_id)
            if current is not None:
                current.job_id = job_id

    def _prune(self, now: float) -> None:
        """Drops what has expired, then keeps only the newest ``MAX_PREVIEWS`` handles."""
        for preview_id in [
            key for key, preview in self._entries.items() if preview.expires_at <= now
        ]:
            del self._entries[preview_id]
        overflow = len(self._entries) - MAX_PREVIEWS
        if overflow <= 0:
            return
        for preview in sorted(self._entries.values(), key=lambda item: item.issued_at)[
            :overflow
        ]:
            self._entries.pop(preview.preview_id, None)


# --------------------------------------------------------------------- the workspace


class UploadWorkspace:
    """The one upload review session this application holds, with the revision it is at.

    Three things move together here: the :class:`~services.upload_review.UploadReviewSession`
    (the rows, the video snapshots, the staged edits), the operator's submission-wide choices the
    service knows nothing about (the default visibility and the playlist selections), and the
    revision every mutation has to name.

    The session is rebuilt from its own loaded entries whenever the video list changes or a
    confirmed pairing is cleared, because packet 19 freezes no "replace the videos" call and
    reaching into a session's privates would fork its matching rules. A rebuild replays the
    staged edits and the reverts through the public API, so what the operator typed survives a
    refresh of the channel list.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._revision = 0
        self._session: UploadReviewSession | None = None
        self._grant_id = ""
        self._export_name: str | None = None
        self._entries: tuple[dict[str, object], ...] = ()
        self._videos: tuple[dict[str, object], ...] = ()
        self._saved: dict[str, str] = {}
        self._playlists: tuple[dict[str, str], ...] = ()
        self._staged: dict[str, dict[str, Any]] = {}
        self._reverted: set[str] = set()
        self._saved_ids: set[str] = set()
        self._default_visibility: str | None = None
        self._default_playlist_id: str | None = None
        self._row_playlist: dict[str, str] = {}

    # ------------------------------------------------------------------ the session

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    @property
    def loaded(self) -> bool:
        with self._lock:
            return self._session is not None

    def check(self, expected_revision: int) -> None:
        """Refuse a write built on a revision this workspace is no longer at."""
        with self._lock:
            if expected_revision != self._revision:
                raise UploadApiError(
                    409, "revision_conflict", _REVISION_CONFLICT, {"current_revision": self._revision}
                )

    def require(self) -> UploadReviewSession:
        with self._lock:
            if self._session is None:
                raise UploadApiError(409, "upload_not_loaded", NOT_LOADED_MESSAGE)
            return self._session

    def _remember(self, session: UploadReviewSession) -> None:
        """Keeps the three inputs a rebuild needs, so a refresh can reproduce a session."""
        self._session = session
        self._entries = session.entries
        self._videos = tuple(session.videos)
        self._saved = dict(session.saved_matches)

    def _reconstructed(self) -> UploadReviewSession:
        """Rebuild the session from what the workspace holds and replay every staged intent."""
        assert self._session is not None  # callers hold a session already
        session = UploadReviewSession(
            self._entries, self._videos, saved_matches=dict(self._saved)
        )
        for upload_id in sorted(self._reverted):
            with contextlib.suppress(UploadReviewError):
                session.revert_row_to_live(upload_id)
        for upload_id in sorted(self._staged):
            staged = self._staged[upload_id]
            if not staged:
                continue
            with contextlib.suppress(UploadReviewError):
                session.edit_row(upload_id, **staged)
        self._remember(session)
        return session

    def _playlist_for(self, upload_id: str) -> str | None:
        value = self._row_playlist.get(upload_id, self._default_playlist_id)
        return value or None

    def _playlist_name(self, playlist_id: str | None) -> str | None:
        if not playlist_id:
            return None
        for playlist in self._playlists:
            if str(playlist.get("id", "")) == playlist_id or str(
                playlist.get("playlist_id", "")
            ) == playlist_id:
                return redact_text(str(playlist.get("title", "") or "")) or None
        return None

    def _view_of(self, raw: dict[str, Any]) -> tuple[UploadRowView, str, str | None]:
        """One service row as this API describes it, plus its two out-of-band choices.

        The thumbnail path is resolved here and nowhere else, and the answer distinguishes "the
        row names an image" (``has_thumbnail``) from "that image is readable" (the path this
        snapshot carries). A row whose export thumbnail has gone missing still submits its
        metadata, and the preview says so before the operator confirms rather than after the
        provider refused.
        """
        upload_id = str(raw.get("upload_id", "") or "")
        entry = raw.get("entry") if isinstance(raw.get("entry"), dict) else {}
        effective = raw.get("effective_metadata") if isinstance(raw.get("effective_metadata"), dict) else {}
        pending = raw.get("pending") if isinstance(raw.get("pending"), dict) else {}
        matched = str(raw.get("matched_video_id", "") or "")

        blockers: list[str] = []
        if not upload_id:
            blockers.append(BLOCKER_NO_UPLOAD_ID)
        if raw.get("ambiguous"):
            # Ambiguity is the specific answer and an empty pairing its consequence: naming both
            # would make a screen choose which of two blockers to show for one row.
            blockers.append(BLOCKER_AMBIGUOUS)
        elif not matched:
            blockers.append(BLOCKER_NO_MATCH)
        if not str(effective.get("title", "") or "").strip():
            blockers.append(BLOCKER_NO_TITLE)

        thumbnail = str(
            pending.get("thumbnail_path", effective.get("thumbnail_path", "")) or ""
        ).strip()
        readable = thumbnail if thumbnail and Path(thumbnail).is_file() else ""
        playlist_id = self._playlist_for(upload_id)
        visibility = str(effective.get("privacy_status", "") or "private")
        if "privacy_status" not in pending and self._default_visibility:
            visibility = self._default_visibility
        view = UploadRowView(
            upload_id=upload_id,
            addressable=bool(upload_id),
            clip_name=_base_name(entry.get("video_file") or entry.get("video_path")),
            folder_name=_base_name(entry.get("match_folder")),
            match_status=_match_status(raw),
            matched_video_id=matched,
            saved_video_id=str(raw.get("saved_video_id", "") or ""),
            match_method=str(raw.get("match_method", "") or ""),
            ambiguous=bool(raw.get("ambiguous")),
            ambiguity_reason=str(raw.get("ambiguity_reason", "") or ""),
            ambiguity_detail=redact_text(str(raw.get("ambiguity_detail", "") or "")),
            candidates=[str(value) for value in (raw.get("candidates") or [])],
            dirty=bool(raw.get("dirty")),
            saved_locally=bool(raw.get("saved_locally")) or upload_id in self._saved_ids,
            reverted=bool(raw.get("reverted")),
            pending=_pending_view(pending),
            saved=_metadata_view(raw.get("metadata")),
            live=_metadata_view(raw.get("live_metadata"))
            if isinstance(raw.get("live_metadata"), dict) and raw.get("live_metadata")
            else None,
            effective=_metadata_view(
                {
                    **effective,
                    "privacy_status": visibility,
                    "thumbnail_path": readable,
                },
                playlist_id=playlist_id,
                playlist_name=self._playlist_name(playlist_id),
            ),
            video=_video_view(raw.get("video")),
            submittable=not blockers,
            blockers=blockers,
        )
        return view, readable, playlist_id

    def snapshots(self) -> list[_Snapshot]:
        """Every row, its view, and the two values a response never carries."""
        with self._lock:
            session = self.require()
            snapshots = []
            for raw in session.list_rows():
                view, thumbnail, playlist_id = self._view_of(raw)
                snapshots.append(
                    _Snapshot(
                        raw=dict(raw),
                        view=view,
                        thumbnail_path=thumbnail,
                        playlist_id=playlist_id,
                    )
                )
            return snapshots

    def rows(self) -> list[UploadRowView]:
        return [snapshot.view for snapshot in self.snapshots()]

    # ----------------------------------------------------------------- the answers

    def state_view(self) -> UploadReviewView:
        """The workspace as one body, with the credential half left for the service to add.

        The workspace does not know what is stored and must not; the service folds in the two
        booleans, which is the only reason they are defaulted out of existence here.
        """
        with self._lock:
            rows = self.rows() if self._session is not None else []
            return UploadReviewView(
                revision=self._revision,
                loaded=self._session is not None,
                manifest=self._manifest_view(len(rows)),
                youtube=UploadYouTubeView(
                    client_configured=False,
                    authorized=False,
                    provider_kind="",
                    videos_loaded=bool(self._videos),
                    video_count=len(self._videos),
                    playlists=self.playlist_views(),
                ),
                defaults=UploadDefaultsView(
                    visibility=self._default_visibility,
                    playlist_id=self._default_playlist_id,
                    playlist_name=self._playlist_name(self._default_playlist_id),
                ),
                counts=_counts(rows),
                rows=rows,
            )

    def playlist_views(self) -> list[UploadPlaylistView]:
        return [
            UploadPlaylistView(
                playlist_id=str(playlist.get("playlist_id") or playlist.get("id", "") or ""),
                title=redact_text(str(playlist.get("title", "") or "")),
            )
            for playlist in self._playlists
        ]

    def _manifest_view(self, entries: int) -> UploadManifestView | None:
        if self._session is None:
            return None
        return UploadManifestView(
            grant_id=self._grant_id,
            name=YOUTUBE_MANIFEST_FILENAME,
            export_name=self._export_name,
            upload_directory=YOUTUBE_UPLOAD_DIRNAME,
            entries=entries,
            videos_provided=len(self._videos),
        )

    def mutation_view(self, results: Sequence[UploadSaveRowResult] = ()) -> UploadMutationView:
        rows = self.rows()
        return UploadMutationView(
            revision=self.revision,
            counts=_counts(rows),
            rows=rows,
            results=list(results),
        )

    def revert_view(self, reverted: Sequence[str]) -> UploadRevertView:
        rows = self.rows()
        return UploadRevertView(
            revision=self.revision,
            reverted=list(reverted),
            counts=_counts(rows),
            rows=rows,
        )

    # -------------------------------------------------------------------- mutations

    def load(self, grant_id: str, directory: Path, videos: Sequence[dict[str, Any]]) -> None:
        """Open one export's manifest as a new session at revision 1.

        Everything staged, reverted, saved-by-this-server and paired goes with the session it
        belonged to: those were decisions about another export's rows, and carrying them across a
        reload is how one clip's title lands on another channel video.
        """
        entries = load_export_entries(directory)
        with self._lock:
            session = UploadReviewSession(entries, list(videos))
            self._remember(session)
            self._grant_id = grant_id
            self._export_name = redact_text(Path(directory).name) or None
            self._revision = 1
            self._staged = {}
            self._reverted = set()
            self._saved_ids = set()
            self._row_playlist = {}

    def set_videos(
        self, videos: Sequence[dict[str, Any]], playlists: Sequence[dict[str, str]] | None
    ) -> None:
        """Adopt a freshly read channel list and re-run automatic matching over it.

        The entries stay as loaded and every staged edit is replayed, which is the point: reading
        the channel again is a question about the videos, not about what the operator typed.
        """
        with self._lock:
            self.require()
            self._videos = tuple(dict(video) for video in videos)
            if playlists is not None:
                self._playlists = tuple(dict(row) for row in playlists)
            self._reconstructed()
            self._revision += 1

    def set_match(self, upload_id: str, video_id: str | None) -> None:
        """Confirms or clears one row's pairing with one channel video.

        Clearing removes the saved pairing and rebuilds, which returns the row to automatic
        matching: that is the honest answer to "no, not that one" through a service whose manual
        match call takes a video id and refuses a blank one. Both directions discard that row's
        staged edits and its saved mark, exactly as packet 19 does for a reassignment -- the
        edits were written against the video being replaced.
        """
        with self._lock:
            session = self.require()
            canonical = canonical_upload_id(upload_id)
            wanted = str(video_id or "").strip()
            self._staged.pop(canonical, None)
            self._reverted.discard(canonical)
            self._saved_ids.discard(canonical)
            self._row_playlist.pop(canonical, None)
            if wanted:
                session.set_manual_match(upload_id, wanted)
                self._remember(session)
            else:
                self._saved.pop(canonical, None)
                self._reconstructed()
            self._revision += 1

    def apply_row_edit(
        self,
        upload_id: str,
        *,
        staged: dict[str, Any],
        playlist_id: str | None,
        defaults: tuple[str | None, str | None] | None,
    ) -> bool:
        """One row's edits, its playlist choice and the submission defaults, in one revision.

        Returns whether anything moved. All three land inside a single revision bump because they
        arrive on one request: three bumps for one edit would make every confirmation the
        operator minted immediately after it wrong three times over.

        The service answers an edit with the row it produced, and a value equal to what the row
        already says is dropped there rather than remembered here. So the workspace records the
        row's pending map verbatim -- it is the operator's staged state, and this is the only copy
        that survives a rebuild of the session -- and an edit that changed nothing spends no
        revision. An edit nobody asked for and an edit that restated the row are the same event to
        a confirmation, which is the difference between 409 and "your change is in".
        """
        with self._lock:
            session = self.require()
            canonical = canonical_upload_id(upload_id)
            changed = False
            if staged:
                before = dict(self._staged.get(canonical, {}))
                row = session.edit_row(upload_id, **staged)
                after = dict(row.get("pending") or {}) if isinstance(row.get("pending"), dict) else {}
                if after != before:
                    if after:
                        self._staged[canonical] = after
                    else:
                        self._staged.pop(canonical, None)
                    changed = True
            if playlist_id is not None:
                current = self._row_playlist.get(canonical)
                if (playlist_id or None) != current:
                    if playlist_id:
                        self._row_playlist[canonical] = playlist_id
                    else:
                        self._row_playlist.pop(canonical, None)
                    changed = True
            if defaults is not None:
                changed = self._apply_defaults(*defaults) or changed
            if changed:
                self._revision += 1
            return changed

    def apply_defaults(self, visibility: str | None, playlist_id: str | None) -> bool:
        """Changes the submission-wide choices of a session that has been loaded."""
        with self._lock:
            self.require()
            changed = self._apply_defaults(visibility, playlist_id)
            if changed:
                self._revision += 1
            return changed

    def _apply_defaults(self, visibility: str | None, playlist_id: str | None) -> bool:
        """Changes the submission-wide choices; an empty playlist clears the choice.

        ``None`` means "not supplied" for visibility, and clearing it back to unset is the
        operator asking for the per-row default again -- which for a matched row means public,
        not private, so "unset" and "private" are different answers and stay different values.
        """
        changed = False
        if visibility is not None and visibility != self._default_visibility:
            self._default_visibility = visibility
            changed = True
        if playlist_id is not None:
            wanted = playlist_id or None
            if wanted != self._default_playlist_id:
                self._default_playlist_id = wanted
                changed = True
        return changed

    def save(self, upload_ids: Sequence[str] | None) -> list[UploadSaveRowResult]:
        """Writes staged rows to their own local files, one row at a time.

        Per row rather than :meth:`UploadReviewSession.save_all_locally`, which stops at the
        first unwritable row: an export folder is as likely to sit on a network drive as a local
        one, and the rows that did write are worth reporting beside the one that would not. No
        provider call exists on this path and none is added by it.
        """
        with self._lock:
            session = self.require()
            rows = {
                str(row.get("upload_id", "") or ""): row for row in session.list_rows()
            }
            if upload_ids is None:
                wanted = [
                    key
                    for key, row in rows.items()
                    if isinstance(row.get("pending"), dict) and row.get("pending")
                ]
            else:
                wanted = [canonical_upload_id(value) for value in upload_ids]
            results: list[UploadSaveRowResult] = []
            wrote = False
            for upload_id in wanted:
                row = rows.get(upload_id)
                if row is None:
                    results.append(
                        UploadSaveRowResult(
                            upload_id=upload_id,
                            saved=False,
                            code="row_not_found",
                            message=ROW_NOT_FOUND_MESSAGE,
                        )
                    )
                    continue
                pending = row.get("pending")
                if not (isinstance(pending, dict) and pending):
                    continue
                try:
                    session.save_row_locally(upload_id)
                except UploadReviewError as exc:
                    results.append(
                        UploadSaveRowResult(
                            upload_id=upload_id, saved=False, code=exc.code, message=exc.message
                        )
                    )
                    continue
                results.append(
                    UploadSaveRowResult(upload_id=upload_id, saved=True, code="saved", message="")
                )
                self._saved_ids.add(upload_id)
                self._staged.pop(upload_id, None)
                self._reverted.discard(upload_id)
                self._entries = session.entries
                wrote = True
            if wrote:
                self._revision += 1
            return results

    def revert(self, upload_ids: Sequence[str] | None) -> list[str]:
        """Discards staged edits, per row or everywhere. Touches no file and no provider."""
        with self._lock:
            session = self.require()
            if upload_ids is None:
                wanted = [
                    str(row.get("upload_id", "") or "")
                    for row in session.list_rows()
                    if (isinstance(row.get("pending"), dict) and row.get("pending"))
                    or row.get("reverted")
                ]
            else:
                wanted = [canonical_upload_id(value) for value in upload_ids]
            reverted: list[str] = []
            for upload_id in wanted:
                if not upload_id:
                    continue
                try:
                    session.revert_row_to_live(upload_id)
                except UploadReviewError as exc:
                    # An id this workspace has never heard of is the caller's mistake and says
                    # so; anything the review service refuses about the row itself (a duplicate
                    # export ID, say) is reported by leaving that row out of the answer.
                    if exc.code == "row_not_found":
                        raise
                    continue
                self._staged.pop(upload_id, None)
                self._reverted.add(upload_id)
                reverted.append(upload_id)
            if reverted:
                self._revision += 1
            return reverted

    # --------------------------------------------------------------------- payload

    def selected(self, upload_ids: Sequence[str] | None) -> list[_Snapshot]:
        """The snapshots a submission would be built from, refusing what cannot go out.

        Selection is explicit when the caller names rows: an unknown id is ``row_not_found`` and
        a named-but-unsubmittable row is refused, because a payload the operator is asked to
        confirm must contain what its name says it does. With no ids it is "everything ready",
        which is the queue-wide answer the Upload Manager's one button means.
        """
        with self._lock:
            snapshots = self.snapshots()
            if upload_ids is None:
                return [item for item in snapshots if item.view.submittable]
            by_id = {item.view.upload_id: item for item in snapshots if item.view.upload_id}
            selected = []
            for value in upload_ids:
                canonical = canonical_upload_id(value)
                item = by_id.get(canonical)
                if item is None:
                    raise UploadApiError(404, "row_not_found", ROW_NOT_FOUND_MESSAGE)
                if not item.view.submittable:
                    raise UploadApiError(
                        422,
                        "upload_row_not_submittable",
                        ROW_NOT_SUBMITTABLE_MESSAGE,
                        {"upload_id": canonical, "blockers": item.view.blockers},
                    )
                selected.append(item)
            return selected

    def payload_of(self, snapshots: Sequence[_Snapshot]) -> list[dict[str, Any]]:
        """The exact documents a submission sends, one per row.

        This is the only place a thumbnail path exists on the submission path, and it never
        leaves the process: the job snapshot carries it (the lane digests snapshots and this
        package's routes answer names) and every response is built from the row view instead.
        """
        return [
            {
                "upload_id": item.view.upload_id,
                "video_id": item.view.matched_video_id,
                "title": item.view.effective.title,
                "description": item.view.effective.description,
                "tags": list(item.view.effective.tags),
                "privacy_status": item.view.effective.visibility,
                "thumbnail_path": item.thumbnail_path,
                "playlist_id": item.playlist_id or "",
            }
            for item in snapshots
        ]

    def warnings_for(self, snapshots: Sequence[_Snapshot]) -> list[str]:
        """What the operator should know before confirming, in fixed sentences.

        A row whose export thumbnail has gone missing is the case that matters: the submission
        still updates that row's metadata, and saying so *before* the confirmation beats a failed
        thumbnail step in a result nobody reads until after.
        """
        warnings: list[str] = []
        for item in snapshots:
            named = item.view.effective.thumbnail_name
            if not named or item.thumbnail_path:
                continue
            raw = item.raw.get("effective_metadata")
            listed = str((raw or {}).get("thumbnail_path", "") or "") if isinstance(raw, dict) else ""
            if listed.strip():
                warnings.append(
                    "{}: thumbnail {} is not readable and will not be sent.".format(
                        redact_text(item.view.upload_id), named
                    )
                )
        return warnings


# ------------------------------------------------------------------ the submission lane


class _RunRecord:
    """The submission's outcome document: the payload it was given, and what each row became.

    Rewritten before the first row and after every one, so a poll during a long submission shows
    the rows that are settled rather than an empty shape, and a run killed between rows leaves a
    record that stops where the run stopped. Rows carry titles and base names only.
    """

    def __init__(
        self,
        *,
        revision: int,
        payload_sha256: str,
        manifest_name: str | None,
        rows: Sequence[dict[str, Any]],
    ) -> None:
        self.revision = revision
        self.payload_sha256 = payload_sha256
        self.manifest_name = manifest_name
        self.connection_lost = False
        self.rows: list[dict[str, Any]] = [
            {
                "upload_id": str(row.get("upload_id", "") or ""),
                "video_id": str(row.get("video_id", "") or ""),
                "title": str(row.get("title", "") or ""),
                "thumbnail_name": _base_name(row.get("thumbnail_path")),
                "playlist_id": str(row.get("playlist_id", "") or "") or None,
                "status": ROW_NOT_STARTED,
                "retryable": True,
                "code": "",
                "detail": "",
                "steps": [],
            }
            for row in rows
        ]

    def counts(self) -> dict[str, int]:
        """The row arithmetic, counted off the rows rather than off a running total.

        ``retryable`` counts rows an operator may sensibly ask for again, which is every row that
        did not succeed -- including one this run never reached, whose metadata is still sitting
        in the confirmation that queued it.
        """
        return {
            "rows": len(self.rows),
            "succeeded": sum(1 for row in self.rows if row.get("status") == ROW_SUCCEEDED),
            "failed": sum(1 for row in self.rows if row.get("status") == ROW_FAILED),
            "uncertain": sum(1 for row in self.rows if row.get("status") == ROW_UNCERTAIN),
            "not_started": sum(1 for row in self.rows if row.get("status") == ROW_NOT_STARTED),
            "retryable": sum(1 for row in self.rows if row.get("retryable")),
        }

    def document(self) -> dict[str, Any]:
        return {
            "version": RECORD_VERSION,
            "revision": self.revision,
            "payload_sha256": self.payload_sha256,
            "manifest_name": self.manifest_name or "",
            "counts": self.counts(),
            "rows": [dict(row) for row in self.rows],
        }


_STATUS_BY_STATE = {
    CANCELLED: STATUS_CANCELLED,
    INTERRUPTED: STATUS_INTERRUPTED,
    FAILED: STATUS_FAILED,
}


def _submission_status(job: Any, counts: dict[str, int]) -> str:
    """The lane's state and the row arithmetic, as one word.

    ``partial`` is this packet's reading of a run that applied some rows: those rows are on
    YouTube whatever the lane calls the job, and an operator choosing what to retry has to be
    able to tell the applied ones from the refused ones.
    """
    if job.state != SUCCEEDED:
        return _STATUS_BY_STATE.get(job.state, STATUS_RUNNING)
    rows = int(counts.get("rows") or 0)
    succeeded = int(counts.get("succeeded") or 0)
    if rows and succeeded == rows:
        return STATUS_COMPLETE
    if succeeded:
        return STATUS_PARTIAL
    return STATUS_FAILED


def _result_view(job: Any, document: dict[str, Any]) -> UploadSubmissionResultView:
    """The lane's record and this submission's outcome document, as one validated body."""
    counts = UploadSubmissionCountsView.model_validate(document.get("counts") or {})
    rows = [
        UploadSubmissionRowView.model_validate(row) for row in document.get("rows") or []
    ]
    return UploadSubmissionResultView(
        job_id=job.job_id,
        state=job.state,
        status=_submission_status(job, counts.model_dump()),
        based_on=UploadSubmissionBasedOn(
            revision=int(document.get("revision") or 0),
            payload_sha256=str(document.get("payload_sha256") or ""),
            manifest_name=str(document.get("manifest_name") or "") or None,
        ),
        counts=counts,
        rows=rows,
        error=(
            None
            if job.error is None
            else JobError(code=job.error.code, message=redact_text(job.error.message))
        ),
    )


def _empty_document() -> dict[str, Any]:
    """The record of a submission that never reached a row."""
    return {
        "version": RECORD_VERSION,
        "revision": 0,
        "payload_sha256": "",
        "manifest_name": "",
        "counts": {
            "rows": 0,
            "succeeded": 0,
            "failed": 0,
            "uncertain": 0,
            "not_started": 0,
            "retryable": 0,
        },
        "rows": [],
    }


class UploadSubmissionService:
    """The submission lane: the queueing, the per-row run, and the record the route answers.

    One job per confirmation on packet 10's single lane, so a submission cannot run beside an
    export or a detection and the operator's own cancellation is the lane's usual
    ``POST /api/v1/jobs/{job_id}/cancel``. The run raises only the lane's own vocabulary:
    ``JobCancelled`` when asked to stop, ``JobFailure`` only when no row could possibly have gone
    out. A refused row is data in the record, never an exception.
    """

    def __init__(
        self,
        jobs: JobService,
        data_dir: Path | str,
        store: CredentialStore,
        *,
        write_client_factory: WriteClientFactory | None = None,
    ) -> None:
        self.jobs = jobs
        self.store = store
        self.data_dir = Path(data_dir)
        self.directory = self.data_dir / DIRECTORY_NAME
        self.write_client_factory: WriteClientFactory = (
            write_client_factory or ProviderYouTubeWriteClient
        )

    def register(self) -> None:
        """Binds :data:`JOB_KIND` on the lane, once per application."""
        self.jobs.register_executor(JOB_KIND, self.run)

    # -------------------------------------------------------------------- submission

    def submit(
        self,
        rows: Sequence[dict[str, Any]],
        *,
        revision: int,
        payload_sha256: str,
        manifest_name: str | None,
    ) -> Any:
        """Queues one confirmed submission, without touching the lane's own rules.

        The snapshot is the payload the preview held, verbatim, and is never answered: the lane
        digests it and this package's routes describe it by name. The size check is the lane's own
        cap applied before the lane is asked for anything, so the answer for a queue too large to
        snapshot is a refusal that queued nothing rather than a 500 out of a store.
        """
        snapshot = {
            "version": SNAPSHOT_VERSION,
            "revision": revision,
            "payload_sha256": payload_sha256,
            "manifest_name": manifest_name or "",
            "rows": [dict(row) for row in rows],
        }
        size = len(_canonical(snapshot).encode("utf-8"))
        if size > MAX_SNAPSHOT_BYTES:
            raise UploadApiError(
                413,
                "upload_snapshot_too_large",
                SNAPSHOT_TOO_LARGE_MESSAGE,
                {"snapshot_bytes": size, "limit_bytes": MAX_SNAPSHOT_BYTES},
            )
        return self.jobs.submit(JOB_KIND, snapshot, revision)

    # --------------------------------------------------------------------- execution

    def run(self, context: JobContext) -> None:
        snapshot = context.snapshot
        rows = [dict(row) for row in snapshot.get("rows") or []]
        record = _RunRecord(
            revision=int(snapshot.get("revision") or 0),
            payload_sha256=str(snapshot.get("payload_sha256") or ""),
            manifest_name=str(snapshot.get("manifest_name") or "") or None,
            rows=rows,
        )
        client = self.write_client_factory(self.store)
        self._write(context, record)
        context.report_progress(PHASE_PREPARING, 0.0)
        total = len(rows)
        added: set[tuple[str, str]] = set()

        for index, row in enumerate(rows):
            if context.cancel_requested():
                context.log(CANCELLED_LINE)
                self._write(context, record)
                raise JobCancelled
            outcome = self._submit_row(client, row, added)
            record.rows[index].update(outcome)
            self._write(context, record)
            context.log(
                "Row {}: {} on YouTube.".format(
                    redact_text(str(row.get("upload_id", "") or "")), outcome["status"]
                )
            )
            if outcome.get("abort_run"):
                record.connection_lost = True
                context.log(CANCELLED_LINE)
                self._write(context, record)
                raise JobFailure(CODE_NOT_CONNECTED, NOT_CONNECTED_MESSAGE)
            context.report_progress(PHASE_SUBMITTING, min(1.0, (index + 1) / total) if total else 1.0)

        context.report_progress(PHASE_DONE, 1.0)
        self._write(context, record)

    def _submit_row(
        self,
        client: YouTubeWriteClient,
        row: dict[str, Any],
        added: set[tuple[str, str]],
    ) -> dict[str, Any]:
        """Applies one row, step by step, and reports what each step became.

        Nothing here is retried: an uncertain write may already be applied, and a playlist add
        that timed out is exactly the case the dedup check exists to catch on a *later*
        submission rather than this one. A row whose metadata was refused records the steps it
        never reached as ``skipped`` rather than leaving a hole a client reads as success, and a
        row that stopped on the account itself reports ``abort_run`` because its neighbours would
        be refused the same way.
        """
        video_id = str(row.get("video_id", "") or "")
        steps: list[dict[str, Any]] = []
        result: dict[str, Any] = {
            "status": ROW_SUCCEEDED,
            "retryable": False,
            "code": "",
            "detail": "",
            "steps": steps,
        }

        def record_step(name: str, status: str, failure: UploadWriteError | None = None) -> None:
            steps.append(
                {
                    "kind": name,
                    "status": status,
                    "retryable": bool(failure.retryable) if failure else False,
                    "code": failure.code if failure else "",
                    "detail": redact_text(failure.message if failure else "")[:MAX_DETAIL_CHARACTERS],
                }
            )
            if status == STEP_UNCERTAIN:
                result.update(
                    status=ROW_UNCERTAIN,
                    retryable=bool(failure.retryable) if failure else True,
                    code=failure.code if failure else "",
                    detail=failure.message if failure else "",
                )
            elif status == STEP_FAILED and result["status"] != ROW_UNCERTAIN:
                result.update(
                    status=ROW_FAILED,
                    retryable=bool(failure.retryable) if failure else False,
                    code=failure.code if failure else "",
                    detail=failure.message if failure else "",
                )

        def skip_remaining(names: Sequence[str]) -> None:
            for name in names:
                steps.append(
                    {
                        "kind": name,
                        "status": STEP_SKIPPED,
                        "retryable": False,
                        "code": "",
                        "detail": "",
                    }
                )

        if not video_id:
            record_step(
                "metadata",
                STEP_FAILED,
                UploadWriteError("invalid_metadata", PREVIEW_EMPTY_MESSAGE, retryable=False),
            )
            skip_remaining(("thumbnail", "playlist"))
            return result

        try:
            client.update_metadata(
                video_id=video_id,
                title=str(row.get("title", "") or ""),
                description=str(row.get("description", "") or ""),
                tags=[str(tag) for tag in (row.get("tags") or [])],
                privacy_status=str(row.get("privacy_status", "") or "private"),
            )
            record_step("metadata", STEP_SUCCEEDED)
        except Exception as exc:  # noqa: BLE001 - the row reports, the run continues
            failure = _classify(exc)
            record_step(
                "metadata",
                STEP_UNCERTAIN if failure.uncertain else STEP_FAILED,
                failure,
            )
            skip_remaining(("thumbnail", "playlist"))
            if failure.code == CODE_NOT_CONNECTED:
                result["abort_run"] = True
            return result

        thumbnail = str(row.get("thumbnail_path", "") or "")
        if thumbnail:
            try:
                client.set_thumbnail(video_id=video_id, path=thumbnail)
                record_step("thumbnail", STEP_SUCCEEDED)
            except Exception as exc:  # noqa: BLE001
                failure = _classify(exc)
                record_step(
                    "thumbnail",
                    STEP_UNCERTAIN if failure.uncertain else STEP_FAILED,
                    failure,
                )
                skip_remaining(("playlist",))
                return result
        else:
            steps.append(
                {
                    "kind": "thumbnail",
                    "status": STEP_SKIPPED,
                    "retryable": False,
                    "code": "",
                    "detail": "",
                }
            )

        playlist_id = str(row.get("playlist_id", "") or "")
        if not playlist_id:
            steps.append(
                {
                    "kind": "playlist",
                    "status": STEP_SKIPPED,
                    "retryable": False,
                    "code": "",
                    "detail": "",
                }
            )
            return result

        key = (video_id, playlist_id)
        if key in added:
            steps.append(
                {
                    "kind": "playlist",
                    "status": STEP_DEDUPLICATED,
                    "retryable": False,
                    "code": "deduplicated",
                    "detail": "That video was already added to the playlist by this submission.",
                }
            )
            return result
        try:
            answer = client.add_to_playlist(video_id=video_id, playlist_id=playlist_id)
        except Exception as exc:  # noqa: BLE001
            failure = _classify(exc)
            record_step(
                "playlist",
                STEP_UNCERTAIN if failure.uncertain else STEP_FAILED,
                failure,
            )
            return result
        added.add(key)
        if isinstance(answer, dict) and answer.get("already_present"):
            steps.append(
                {
                    "kind": "playlist",
                    "status": STEP_DEDUPLICATED,
                    "retryable": False,
                    "code": "already_present",
                    "detail": "That video was already in the playlist.",
                }
            )
        else:
            steps.append(
                {
                    "kind": "playlist",
                    "status": STEP_SUCCEEDED,
                    "retryable": False,
                    "code": "",
                    "detail": "",
                }
            )
        return result

    # ----------------------------------------------------------------------- record

    def record_path(self, job_id: str) -> Path:
        return self.directory / job_id / RESULT_FILENAME

    def _write(self, context: JobContext, record: _RunRecord) -> None:
        """Puts the outcome document where the result route will find it.

        A record this job cannot write is not the submission's failure: the metadata the operator
        asked for is already on YouTube, and a run should not be reported as refused because a
        progress file could not be created.
        """
        path = self.record_path(context.job_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(record.document(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            context.add_artifact(ARTIFACT_RESULT)
        except (OSError, ValueError):
            return

    def read_record(self, job_id: str) -> dict[str, Any] | None:
        """The stored outcome document, or ``None`` when this job wrote none."""
        try:
            document = json.loads(self.record_path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return document if isinstance(document, dict) else None

    def result_view(self, job_id: str) -> UploadSubmissionResultView:
        """One submission's per-row outcome, answered the same way at every stage.

        A job of another kind is this resource's ``job_not_found`` rather than a new code: the
        lane has the job, and this family has no business describing it. A job that never wrote a
        record -- cancelled in the queue, or claimed and stopped before its first row -- answers
        from the payload it was built from, so every row is ``not_started`` and the shape a client
        polls never changes mid-run.
        """
        job = self.jobs.get(job_id)
        if job.kind != JOB_KIND:
            raise JobNotFound(job_id)
        document = self.read_record(job_id) or self._document_from_snapshot(job_id)
        return _result_view(job, document)

    def _document_from_snapshot(self, job_id: str) -> dict[str, Any]:
        """The outcome of a run that never got as far as writing one.

        The rows come back because the snapshot holds them: an operator who cancels a queued
        submission still has to be told which rows were abandoned, and an empty answer would read
        as if the confirmation had named none.
        """
        try:
            snapshot = self.jobs.snapshot(job_id)
        except JobNotFound:
            return _empty_document()
        return _RunRecord(
            revision=int(snapshot.get("revision") or 0),
            payload_sha256=str(snapshot.get("payload_sha256") or ""),
            manifest_name=str(snapshot.get("manifest_name") or "") or None,
            rows=[dict(row) for row in snapshot.get("rows") or []],
        ).document()


# --------------------------------------------------------------------- the service front


class UploadService:
    """The workspace, the preview store and the submission lane, as one attachable object.

    Built by ``create_app`` over the same data directory, grant policy, credential store and job
    lane as every other feature packet, and holding the two provider seams: reads happen on the
    request path, so a screen can be driven without a network, and writes happen only inside the
    job.
    """

    def __init__(
        self,
        jobs: JobService,
        grants: FileGrants,
        data_dir: Path | str,
        store: CredentialStore,
        *,
        read_client_factory: ReadClientFactory | None = None,
        write_client_factory: WriteClientFactory | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.grants = grants
        self.store = store
        self.workspace = UploadWorkspace()
        self.previews = PreviewStore(clock)
        self.submissions = UploadSubmissionService(
            jobs, data_dir, store, write_client_factory=write_client_factory
        )
        self.read_client_factory: ReadClientFactory = (
            read_client_factory or ProviderYouTubeReadClient
        )
        self.submissions.register()

    def read_client(self) -> YouTubeReadClient:
        return self.read_client_factory(self.store)

    # -------------------------------------------------------------------------- state

    def review_view(self) -> UploadReviewView:
        """The workspace, plus the two credential booleans and the provider kind.

        Read from the store at the moment the answer is built, which is what lets a token the
        desktop app saved show up here without a restart -- and what keeps the token itself out of
        every response, since ``status()`` answers booleans.
        """
        base = self.workspace.state_view()
        status = self.store.status()
        return base.model_copy(
            update={
                "youtube": base.youtube.model_copy(
                    update={
                        "client_configured": bool(status.youtube_client),
                        "authorized": bool(status.youtube_authorized),
                        "provider_kind": status.provider_kind,
                    }
                )
            }
        )

    def mutation_view(self, results: Sequence[UploadSaveRowResult] = ()) -> UploadMutationView:
        return self.workspace.mutation_view(results)

    def revert_view(self, reverted: Sequence[str]) -> UploadRevertView:
        return self.workspace.revert_view(reverted)

    # ---------------------------------------------------------------------- loading

    def load(self, grant_id: str, videos: Sequence[dict[str, Any]]) -> None:
        """Opens one granted export folder as this application's review session."""
        self.workspace.load(grant_id, self.directory_for(grant_id), videos)

    def directory_for(self, grant_id: str) -> Path:
        """The granted directory a manifest lives in, never a caller's path.

        A grant that names ``_youtube_uploads`` directly is as good as one that names the export
        root, because those are the two shapes the folder picker has always accepted; the review
        service looks in both.
        """
        target = self.grants.resolve(grant_id)
        if not target.is_dir():
            raise UploadApiError(422, "upload_grant_not_directory", GRANT_NOT_DIRECTORY_MESSAGE)
        return target

    def adopt_videos(self, videos: Sequence[dict[str, Any]], playlists: Sequence[dict[str, str]] | None) -> None:
        self.workspace.set_videos(videos, playlists)

    def thumbnail_for_choice(self, upload_id: str, choice: str) -> str:
        """The row's own export thumbnail, or the empty string for "no thumbnail".

        A choice rather than a path because a path in a request body is how a server ends up
        reading a file it was never given permission to open; the row's thumbnail is already
        known to this process from the manifest.
        """
        if choice == "clear":
            return ""
        for snapshot in self.workspace.snapshots():
            if snapshot.view.upload_id != canonical_upload_id(upload_id):
                continue
            entry = snapshot.raw.get("entry") if isinstance(snapshot.raw.get("entry"), dict) else {}
            return str(entry.get("thumbnail_path", "") or "")
        return ""

    # ------------------------------------------------------------------- confirmation

    def preview(self, expected_revision: int, upload_ids: Sequence[str] | None) -> tuple[SubmissionPreview, list[_Snapshot]]:
        """Mints the confirmation one submission needs, and answers the payload it binds.

        Zero external writes: what happens here is a digest, a random handle and the rows the
        workspace already holds. A payload with nothing submittable in it is refused rather than
        confirmed, because a confirmation of nothing is how a no-op button looks like it worked.
        """
        workspace = self.workspace
        workspace.check(expected_revision)
        snapshots = workspace.selected(upload_ids)
        payload = workspace.payload_of(snapshots)
        if not payload:
            raise UploadApiError(422, "upload_preview_empty", PREVIEW_EMPTY_MESSAGE)
        revision = workspace.revision
        preview = self.previews.mint(
            revision=revision,
            payload_sha256=_payload_sha256(payload, revision),
            rows=payload,
            manifest_name=YOUTUBE_MANIFEST_FILENAME,
        )
        return preview, snapshots

    def authorized(self) -> bool:
        """Whether this server may ask YouTube for anything at all.

        One read of the store, and two booleans out of it. A store that cannot answer is not an
        unauthorized store either: the provider's own error is what the route answers, because
        "authorize YouTube" would be bad advice about a token that is configured.
        """
        status = self.store.status()
        return bool(status.youtube_authorized and status.youtube_client)

    def fetch_videos(self, max_results: int, *, include_playlists: bool) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """The channel reads, off the event loop's thread.

        Refused before the client is built when this server holds no YouTube authorization: the
        account question is settled by packet 20 and a route that reached a client to be refused
        by it would be a second answer to the same question. Nothing is staged and nothing is
        written: a failed refresh leaves the workspace exactly as it was, which is why the pair is
        returned for the caller to adopt rather than applied here.
        """
        if not self.authorized():
            raise UploadApiError(409, CODE_NOT_CONNECTED, NOT_CONNECTED_MESSAGE)
        client = self.read_client()
        try:
            videos = list(client.list_videos(max_results=max_results))
        except Exception as exc:
            raise self._read_failure(exc) from None
        playlists: list[dict[str, str]] = []
        if include_playlists:
            try:
                playlists = list(client.list_playlists())
            except Exception as exc:
                raise self._read_failure(exc) from None
        return videos, playlists

    @staticmethod
    def _read_failure(exc: BaseException) -> UploadApiError:
        """A failed channel read, in the frozen pair the caller acts on."""
        if isinstance(exc, UploadApiError):
            return exc
        classified = _classify(exc)
        if classified.code == CODE_NOT_CONNECTED:
            return UploadApiError(409, CODE_NOT_CONNECTED, NOT_CONNECTED_MESSAGE)
        if classified.uncertain:
            return UploadApiError(502, "youtube_unreachable", UNREACHABLE_MESSAGE, retryable=True)
        return UploadApiError(502, CODE_REQUEST_FAILED, UNREACHABLE_MESSAGE, retryable=True)

    def submit(self, preview: SubmissionPreview) -> Any:
        """Queues the confirmed payload, after proving the confirmation still means this.

        The order is the contract: the handle, then the revision, then the payload, then the lane.
        Every refusal before the lane leaves the confirmation spendable, and the one refusal after
        it -- a busy lane -- hands it back, because neither the workspace nor the operator's
        answer has changed.
        """
        workspace = self.workspace
        revision = workspace.revision
        if revision != preview.revision:
            raise UploadApiError(
                409,
                "revision_conflict",
                _REVISION_CONFLICT,
                {"current_revision": revision, "preview_revision": preview.revision},
            )
        snapshots = workspace.selected(preview.upload_ids)
        payload = workspace.payload_of(snapshots)
        if _payload_sha256(payload, preview.revision) != preview.payload_sha256:
            raise UploadApiError(409, "preview_stale", PREVIEW_STALE_MESSAGE)
        self.previews.spend(preview)
        try:
            job = self.submissions.submit(
                payload,
                revision=preview.revision,
                payload_sha256=preview.payload_sha256,
                manifest_name=preview.manifest_name,
            )
        except UploadApiError:
            self.previews.hand_back(preview)
            raise
        self.previews.record_job(preview, str(getattr(job, "job_id", "") or ""))
        return job


# --------------------------------------------------------------------- the view builders


def preview_view(preview: SubmissionPreview, snapshots: Sequence[_Snapshot]) -> UploadPreviewView:
    """The confirmation body: the payload in the shape a submission sends it.

    Built from the preview's own rows rather than from the workspace's, so what this answer shows
    is the document the handle is bound to -- which is the only reason the two can be compared at
    all.
    """
    names = {str(row.get("upload_id", "") or ""): row for row in preview.rows}
    by_id = {item.view.upload_id: item for item in snapshots}
    rows = [
        UploadPreviewRow(
            upload_id=str(entry.get("upload_id", "") or ""),
            video_id=str(entry.get("video_id", "") or ""),
            clip_name=(
                by_id[str(entry.get("upload_id", ""))].view.clip_name
                if str(entry.get("upload_id", "")) in by_id
                else None
            ),
            title=str(entry.get("title", "") or ""),
            description=str(entry.get("description", "") or ""),
            tags=_tags(entry.get("tags")),
            visibility=str(entry.get("privacy_status", "") or "private"),
            thumbnail_name=_base_name(entry.get("thumbnail_path")),
            has_thumbnail=bool(str(entry.get("thumbnail_path", "") or "").strip()),
            playlist_id=str(entry.get("playlist_id", "") or "") or None,
            playlist_name=by_id[str(entry.get("upload_id", ""))].view.effective.playlist_name
            if str(entry.get("upload_id", "")) in by_id
            else None,
        )
        for entry in preview.rows
    ]
    return UploadPreviewView(
        preview_id=preview.preview_id,
        revision=preview.revision,
        expires_at=preview.expires_at,
        payload_sha256=preview.payload_sha256,
        row_count=len(rows),
        warnings=[
            redact_text(value)
            for value in _preview_warnings(preview, by_id, names)
        ],
        rows=rows,
    )


def _preview_warnings(
    preview: SubmissionPreview,
    by_id: dict[str, _Snapshot],
    names: dict[str, dict[str, Any]],
) -> list[str]:
    """The thumbnail warnings for exactly the rows a confirmation covers.

    The name comes from the row's own metadata rather than from its view, because the view has
    already had the unreadable path taken out of it: comparing "what the row names" with "what
    the payload carries" is the only way to notice the two differ, and that difference is the
    warning.
    """
    warnings: list[str] = []
    for upload_id, entry in names.items():
        item = by_id.get(upload_id)
        if item is None or str(entry.get("thumbnail_path", "") or "").strip():
            continue
        raw = item.raw.get("effective_metadata")
        listed = str((raw or {}).get("thumbnail_path", "") or "") if isinstance(raw, dict) else ""
        named = _base_name(listed)
        if named:
            warnings.append(
                "{}: thumbnail {} is not readable and will not be sent.".format(
                    redact_text(upload_id), named
                )
            )
    return warnings


# ------------------------------------------------------------------------- the routes


async def _read_uploads(request: Request) -> Response:
    """The current upload review session: rows, defaults, and whether YouTube can be reached."""
    service = _service(request)
    view = await run_in_threadpool(service.review_view)
    return _answer(view)


async def _load_manifest(request: Request) -> Response:
    """Opens one export's upload manifest, by grant, and matches it against a video list.

    Either the list the caller already holds or the channel's own -- never both, because two
    answers to "which videos are there?" is a disagreement this server does not settle by
    precedence. Loading reads local files and nothing else: a server with no YouTube credentials
    reviews a queue perfectly well, which is the whole point of splitting review from submission.
    """
    body = await _body(request, UploadLoadRequest)
    if body.videos is not None and body.fetch_videos:
        raise UploadApiError(422, "upload_video_source_conflict", VIDEO_SOURCE_MESSAGE)
    service = _service(request)
    videos = [row.model_dump() for row in (body.videos or [])]
    if body.fetch_videos:
        fetched, _playlists = await run_in_threadpool(
            service.fetch_videos, 50, include_playlists=False
        )
        videos = fetched
    await run_in_threadpool(service.load, body.grant_id, videos)
    return _answer(await run_in_threadpool(service.review_view))


async def _refresh_videos(request: Request) -> Response:
    """Reads the channel again and re-runs automatic matching over what is already loaded."""
    body = await _body(request, UploadVideosRequest, allow_empty=True)
    service = _service(request)
    await run_in_threadpool(service.workspace.require)
    videos, playlists = await run_in_threadpool(
        service.fetch_videos, body.max_results, include_playlists=body.include_playlists
    )
    await run_in_threadpool(service.adopt_videos, videos, playlists or None)
    return _answer(await run_in_threadpool(service.review_view))


async def _match_row(upload_id: str, request: Request) -> Response:
    """Confirms or clears one row's pairing with one channel video."""
    body = await _body(request, UploadMatchRequest)
    workspace = _service(request).workspace
    workspace.check(body.expected_revision)
    await run_in_threadpool(workspace.set_match, upload_id, body.video_id)
    return _answer(await run_in_threadpool(workspace.mutation_view))


def _staged_arguments(body: UploadRowEditRequest) -> dict[str, Any]:
    """The review service's keyword arguments, from the request's optional fields.

    An omitted field is left alone, which is what makes one route able to answer a form that
    submits one field at a time; a cleared thumbnail is the empty string and not an omission.
    """
    staged: dict[str, Any] = {}
    if body.title is not None:
        staged["title"] = body.title
    if body.description is not None:
        staged["description"] = body.description
    if body.tags is not None:
        staged["tags"] = body.tags
    if body.visibility is not None:
        staged["privacy_status"] = body.visibility
    return staged


async def _edit_row(upload_id: str, request: Request) -> Response:
    """Stages one row's edits, or the submission-wide defaults. In memory only.

    The two thumbnail shapes are resolved to a path here and never accepted as one: an
    ``export`` choice is the row's own sidecar image, and a granted file is packet 03's answer to
    "the operator picked something".
    """
    body = await _body(request, UploadRowEditRequest)
    service = _service(request)
    workspace = service.workspace
    workspace.check(body.expected_revision)

    row_edit = (
        body.title is not None
        or body.description is not None
        or body.tags is not None
        or body.visibility is not None
        or body.playlist_id is not None
        or body.thumbnail_choice is not None
        or body.thumbnail_grant_id is not None
    )
    if upload_id == DEFAULTS_ADDRESS:
        if row_edit:
            raise UploadApiError(422, "upload_defaults_address", DEFAULTS_ADDRESS_MESSAGE)
        if body.defaults is None:
            raise UploadApiError(422, "upload_edit_empty", DEFAULTS_ADDRESS_MESSAGE)
        await run_in_threadpool(
            workspace.apply_defaults,
            body.defaults.visibility,
            body.defaults.playlist_id,
        )
        return _answer(await run_in_threadpool(workspace.mutation_view))

    staged = _staged_arguments(body)
    if body.thumbnail_choice is not None and body.thumbnail_grant_id is not None:
        raise UploadApiError(422, "upload_thumbnail_conflict", THUMBNAIL_SOURCE_MESSAGE)
    if body.thumbnail_choice is not None:
        staged["thumbnail_path"] = await run_in_threadpool(
            service.thumbnail_for_choice, upload_id, body.thumbnail_choice
        )
    elif body.thumbnail_grant_id is not None:
        target = await run_in_threadpool(
            _service(request).grants.resolve, body.thumbnail_grant_id
        )
        if not target.is_file():
            raise UploadApiError(422, "upload_thumbnail_not_file", THUMBNAIL_NOT_FILE_MESSAGE)
        staged["thumbnail_path"] = str(target)

    changed = await run_in_threadpool(
        workspace.apply_row_edit,
        upload_id,
        staged=staged,
        playlist_id=body.playlist_id,
        defaults=(
            (body.defaults.visibility, body.defaults.playlist_id) if body.defaults else None
        ),
    )
    if not changed and not row_edit and body.defaults is None:
        raise UploadApiError(
            422,
            "upload_edit_empty",
            "Stage a field, a playlist, or the submission defaults.",
        )
    # An edit that equalled the row's current value is not a change and takes no revision: the
    # answer is the workspace exactly as it stands, so the client still learns the value stuck.
    return _answer(await run_in_threadpool(workspace.mutation_view))


async def _save_uploads(request: Request) -> Response:
    """Writes the staged edits to the manifest's own files. Zero provider calls, ever."""
    body = await _body(request, UploadSaveRequest)
    workspace = _service(request).workspace
    workspace.check(body.expected_revision)
    results = await run_in_threadpool(workspace.save, body.upload_ids)
    return _answer(await run_in_threadpool(workspace.mutation_view, results))


async def _revert_uploads(request: Request) -> Response:
    """Discards staged edits. Writes no file and asks nothing of the provider."""
    body = await _body(request, UploadRevertRequest)
    workspace = _service(request).workspace
    workspace.check(body.expected_revision)
    reverted = await run_in_threadpool(workspace.revert, body.upload_ids)
    return _answer(await run_in_threadpool(workspace.revert_view, reverted))


async def _preview_submission(request: Request) -> Response:
    """Mints the confirmation a submission needs, and returns the payload it binds to."""
    body = await _body(request, UploadPreviewRequest)
    service = _service(request)
    preview, snapshots = await run_in_threadpool(
        service.preview, body.expected_revision, body.upload_ids
    )
    return _answer(preview_view(preview, snapshots))


async def _submit_upload(request: Request) -> Response:
    """Queues the confirmed payload on the lane, and answers with the job rather than a result."""
    body = await _body(request, UploadSubmitRequest)
    service = _service(request)
    preview = service.previews.get(body.preview_id)
    service.workspace.check(body.expected_revision)
    if not await run_in_threadpool(service.authorized):
        raise UploadApiError(409, CODE_NOT_CONNECTED, NOT_CONNECTED_MESSAGE)
    try:
        job = await run_in_threadpool(service.submit, preview)
    except JobConflict as conflict:
        service.previews.hand_back(preview)
        return _error(
            409, "job_conflict", JOB_CONFLICT_MESSAGE, {"active_job_id": conflict.active_job_id}
        )
    return _answer(job_view(job), 202)


async def _submission_result(job_id: str, request: Request) -> Response:
    """What became of each row of one submission."""
    if not _shaped(job_id):
        return _job_not_found()
    try:
        view = _service(request).submissions.result_view(job_id)
    except JobNotFound:
        return _job_not_found()
    return _answer(view)


def add_upload_routes(app: FastAPI) -> None:
    """Attaches the upload review routes behind the local session checks.

    Registered the way packets 03, 09, 10, 15a and 22a register theirs, so ``app.routes`` stays a
    flat, inspectable list. Every route carries ``require_session``: the two reads need it for
    themselves, and the eight unsafe methods need it for the CSRF demand it enforces. A submission
    is an accepted request rather than a created resource, so it answers 202 like every other
    job-backed route here.
    """
    access = (Depends(require_session),)
    app.add_api_route(UPLOADS_PATH, _read_uploads, methods=["GET"], dependencies=access)
    app.add_api_route(UPLOAD_LOAD_PATH, _load_manifest, methods=["POST"], dependencies=access)
    app.add_api_route(UPLOAD_VIDEOS_PATH, _refresh_videos, methods=["POST"], dependencies=access)
    app.add_api_route(UPLOAD_MATCH_PATH, _match_row, methods=["POST"], dependencies=access)
    app.add_api_route(UPLOAD_ROW_PATH, _edit_row, methods=["PUT"], dependencies=access)
    app.add_api_route(UPLOAD_SAVE_PATH, _save_uploads, methods=["POST"], dependencies=access)
    app.add_api_route(UPLOAD_REVERT_PATH, _revert_uploads, methods=["POST"], dependencies=access)
    app.add_api_route(UPLOAD_PREVIEW_PATH, _preview_submission, methods=["POST"], dependencies=access)
    app.add_api_route(UPLOAD_SUBMIT_PATH, _submit_upload, methods=["POST"], dependencies=access)
    app.add_api_route(UPLOAD_RESULT_PATH, _submission_result, methods=["GET"], dependencies=access)
    app.add_exception_handler(UploadApiError, _refusal_handler)
    app.add_exception_handler(UploadReviewError, _review_error_handler)


__all__ = [
    "ARTIFACT_RESULT",
    "BLOCKER_AMBIGUOUS",
    "BLOCKER_NO_MATCH",
    "BLOCKER_NO_TITLE",
    "BLOCKER_NO_UPLOAD_ID",
    "DEFAULTS_ADDRESS",
    "DIRECTORY_NAME",
    "JOB_KIND",
    "PREVIEW_TTL_SECONDS",
    "RESULT_FILENAME",
    "ROW_FAILED",
    "ROW_NOT_STARTED",
    "ROW_SUCCEEDED",
    "ROW_UNCERTAIN",
    "STATUS_CANCELLED",
    "STATUS_COMPLETE",
    "STATUS_FAILED",
    "STATUS_INTERRUPTED",
    "STATUS_PARTIAL",
    "STATUS_RUNNING",
    "STEP_DEDUPLICATED",
    "STEP_FAILED",
    "STEP_SKIPPED",
    "STEP_SUCCEEDED",
    "STEP_UNCERTAIN",
    "UPLOAD_LOAD_PATH",
    "UPLOAD_MATCH_PATH",
    "UPLOAD_PATHS",
    "UPLOAD_PREVIEW_PATH",
    "UPLOAD_RESULT_PATH",
    "UPLOAD_REVERT_PATH",
    "UPLOAD_ROW_PATH",
    "UPLOAD_SAVE_PATH",
    "UPLOAD_SUBMIT_PATH",
    "UPLOAD_VIDEOS_PATH",
    "UPLOADS_PATH",
    "PreviewStore",
    "ProviderYouTubeReadClient",
    "ProviderYouTubeWriteClient",
    "SubmissionPreview",
    "UploadApiError",
    "UploadService",
    "UploadSubmissionService",
    "UploadWorkspace",
    "UploadWriteError",
    "YouTubeReadClient",
    "YouTubeWriteClient",
    "add_upload_routes",
]
