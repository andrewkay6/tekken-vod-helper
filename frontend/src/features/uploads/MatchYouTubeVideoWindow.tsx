/** The Match YouTube Video window: one channel video, and the export row it really belongs to.

  The mockup (`mockups.html#ytmatch`, 760 x 520) is a card naming the video being matched, a
  search box over a table of export rows, and the two buttons. It is the window the Upload
  Manager's "Match Selected Video…" opens, and the only thing it can do is confirm a pairing:
  `POST /api/v1/uploads/rows/{upload_id}/match` (packet 21a), which is a fact about this review
  session and not a write against the channel.

  One constraint shapes the whole file. **No route gives a browser the channel's video list** —
  `UploadReviewView` answers rows, counts and a video *count*, and the only video identities a
  client ever holds are the ones its rows carry (`matched_video_id`, `candidates`) and the ones
  the opener names in the query. So this window matches the video it was handed to one of the
  *export rows it can see*, which is also exactly the question the mockup asks: "this uploaded
  video is which export?"

  The row identity arrives in the query because `openWindow` is the only bridge between the two
  windows and a pairing is meaningless without it. When there is no video to pair — an unmatched
  row on a session whose channel has never been read — the window says so and refuses to submit
  an empty match, rather than offering a table it cannot answer with.

  A confirmed pairing is reported to whoever opened the window (`postMessage`) and then closes
  it; in a plain browser tab, where `window.close()` is ignored, the screen keeps its result
  line so the operator is never left staring at a dialog that silently did nothing.

  The desktop shell is the case where the message cannot arrive at all: its windows are separate
  `BrowserWindow`s with no `window.opener`, so `postMessage` has nobody to reach. That is why the
  Upload Manager also re-reads the queue when it is focused rather than trusting this call — a
  result line here and a refresh there are two halves of one rule, and either alone would leave a
  stale table behind a closed window.
*/

import { useCallback, useEffect, useMemo, useState, type KeyboardEvent } from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { UPLOAD_CODES, type UploadReview, type UploadRow, type UploadsApi } from "./api";
import { MATCHED_MESSAGE } from "./Uploads";
import "./uploads.css";

/** What the opener names in the query: the row it was looking at, and that row's video. */
interface Target {
  uploadId: string;
  videoId: string;
}

/** Reads the window's own query, which `openWindow` built and a typed URL may not have. */
export function readTarget(search: string): Target {
  const query = new URLSearchParams(search);
  return {
    uploadId: query.get("upload_id") ?? "",
    videoId: query.get("video_id") ?? "",
  };
}

/**
 * Which channel video this window is pairing.
 *
 * The query wins because the operator clicked on a specific row; failing that, the row the query
 * names is the next honest answer, and the video an ambiguous row could not decide between is
 * better than no video at all — that ambiguity is the reason the row was sent here.
 */
export function resolveVideo(target: Target, row: UploadRow | null): string {
  if (target.videoId !== "") {
    return target.videoId;
  }
  if (row === null) {
    return "";
  }
  if (row.matched_video_id !== "") {
    return row.matched_video_id;
  }
  return row.candidates[0] ?? "";
}

/** The table's Status column: what this export row currently is, in the mockup's words. */
function exportStatus(row: UploadRow): { text: string; className: string } {
  if (row.dirty) {
    return { text: "Pending edit", className: "pill warn" };
  }
  if (row.match_status === "ambiguous") {
    return { text: "Ambiguous", className: "pill warn" };
  }
  if (row.match_status === "unmatched" || row.match_status === "unassigned") {
    return { text: "Unmatched", className: "pill" };
  }
  return { text: row.saved_locally ? "Saved" : "Matched", className: "pill ok" };
}

/** The three fields the search box filters on, joined for a case-insensitive `includes`. */
function searchable(row: UploadRow): string {
  return [row.upload_id, row.clip_name ?? "", row.live?.title ?? "", row.effective.title]
    .join(" ")
    .toLowerCase();
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "upload_match_failed",
    message: "The upload rows could not be read.",
    retryable: true,
  });
}

export interface MatchYouTubeVideoWindowProps {
  api: UploadsApi;
  /** The search this window was opened with, injected so a test needs no address bar. */
  search?: string;
}

export function MatchYouTubeVideoWindow({
  api,
  search = window.location.search,
}: MatchYouTubeVideoWindowProps) {
  const [target] = useState<Target>(() => readTarget(search));
  const [review, setReview] = useState<UploadReview | null>(null);
  const [filter, setFilter] = useState("");
  const [chosenId, setChosenId] = useState<string | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [conflict, setConflict] = useState<number | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const read = useCallback(async () => {
    setError(null);
    setConflict(null);
    try {
      const next = await api.review();
      setReview(next);
      // The row the operator came from is the sensible pre-selection when it can be kept.
      setChosenId((held) =>
        held !== null && next.rows.some((row) => row.upload_id === held) ? held : next.rows.length === 0 ? null : held,
      );
    } catch (caught) {
      setError(asApiError(caught));
    }
  }, [api]);

  useEffect(() => {
    void read();
  }, [read]);

  const rows = review?.rows ?? [];
  // A row with no export ID cannot be addressed in the match route's path, so it is not offered.
  const exports = useMemo(
    () => rows.filter((row) => row.addressable && row.upload_id !== ""),
    [rows],
  );
  const shown = useMemo(() => {
    const needle = filter.trim().toLowerCase();
    if (needle === "") {
      return exports;
    }
    return exports.filter((row) => searchable(row).includes(needle));
  }, [exports, filter]);

  const sourceRow = rows.find((row) => row.upload_id === target.uploadId) ?? null;
  const videoId = resolveVideo(target, sourceRow);
  const videoRow = videoId === "" ? null : (rows.find((row) => row.matched_video_id === videoId) ?? null);
  const videoTitle =
    videoRow?.live?.title ?? videoRow?.effective.title ?? sourceRow?.clip_name ?? "This channel video";
  const uploaded = videoRow?.video?.published_at ?? "";
  const chosen = exports.find((row) => row.upload_id === chosenId) ?? null;
  const canMatch = videoId !== "" && chosen !== null && !busy && (review?.loaded ?? false);

  /** Tells the window that opened this one, then closes; a plain tab keeps its notice. */
  const reportAndClose = useCallback((uploadId: string) => {
    const opener = window.opener as { postMessage?: (message: unknown, target: string) => void } | null;
    if (opener !== null && opener !== undefined && typeof opener.postMessage === "function") {
      opener.postMessage(
        { type: MATCHED_MESSAGE, upload_id: uploadId, video_id: videoId },
        window.location.origin,
      );
    }
    window.close();
    setNotice(`Matched ${uploadId} to ${videoId}. Nothing was sent to YouTube.`);
  }, [videoId]);

  const useThisMatch = useCallback(async () => {
    if (!canMatch || review === null) {
      return;
    }
    setBusy(true);
    setError(null);
    setConflict(null);
    try {
      await api.match((chosen as UploadRow).upload_id, review.revision, videoId);
      reportAndClose((chosen as UploadRow).upload_id);
    } catch (caught) {
      const failure = asApiError(caught);
      if (failure.status === 409 && failure.code === UPLOAD_CODES.revisionConflict) {
        setConflict(typeof failure.details.current_revision === "number" ? failure.details.current_revision : null);
      } else {
        setError(failure);
      }
    } finally {
      setBusy(false);
    }
  }, [api, canMatch, chosen, reportAndClose, review, videoId]);

  const onRowKey = useCallback(
    (event: KeyboardEvent<HTMLTableRowElement>, uploadId: string) => {
      if (event.target !== event.currentTarget) {
        return;
      }
      if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
        event.preventDefault();
        setChosenId(uploadId);
      }
    },
    [],
  );

  const cancel = useCallback(() => {
    window.close();
    setNotice("Cancelled. No pairing was changed.");
  }, []);

  return (
    <div className="col ytmatch">
      <div className="card row ytmatch__video">
        <div className="ytmatch__thumb" aria-hidden="true" />
        <div className="col ytmatch__titles">
          <p className="ytmatch__videotitle">{videoTitle}</p>
          <p className="muted mono ytmatch__videoId">
            {videoId === "" ? "No channel video to match yet" : videoId}
            {uploaded === "" ? "" : ` · uploaded ${uploaded}`}
          </p>
        </div>
      </div>

      {error !== null ? <ErrorNotice error={error} heading="Match YouTube Video" onRetry={() => void read()} /> : null}
      {conflict !== null ? (
        <div className="card ytmatch__conflict" role="alert">
          <p className="window__body">
            The upload queue moved to revision {conflict} while this window was open, so the
            pairing was not made. Reloading brings the rows up to date.
          </p>
          <div className="row">
            <button
              type="button"
              className="btn primary"
              onClick={() => {
                setConflict(null);
                void read();
              }}
            >
              Reload the rows
            </button>
          </div>
        </div>
      ) : null}
      {notice !== null ? (
        <p className="uploads__notice" role="status">
          {notice}
        </p>
      ) : null}
      {review !== null && !review.loaded ? (
        <p className="window__body">
          No upload manifest is loaded, so there are no export rows to pair this video with. Load
          the export&rsquo;s metadata folder in the Upload Manager first.
        </p>
      ) : null}
      {review !== null && review.loaded && videoId === "" ? (
        <p className="window__body">
          This row has no channel video to pair yet. Read the channel with Load Videos in the
          Upload Manager, then open this window again.
        </p>
      ) : null}

      <div className="row ytmatch__filter">
        <label className="sr-only" htmlFor="ytmatch-search">
          Search exports
        </label>
        <input
          className="input grow"
          id="ytmatch-search"
          type="search"
          autoComplete="off"
          placeholder="Search exports"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
        />
        <span className="muted ytmatch__count" role="status">
          {shown.length} of {exports.length} exports
        </span>
      </div>

      <div className="tablewrap ytmatch__table">
        <table aria-label="Export rows">
          <thead>
            <tr>
              <th scope="col">Upload ID</th>
              <th scope="col">Title</th>
              <th scope="col">Status</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((row) => (
              <tr
                key={row.upload_id}
                tabIndex={0}
                aria-selected={row.upload_id === chosenId ? "true" : "false"}
                className={row.upload_id === chosenId ? "ytmatch__row sel" : "ytmatch__row"}
                onClick={() => setChosenId(row.upload_id)}
                onKeyDown={(event) => onRowKey(event, row.upload_id)}
              >
                <td className="mono">{row.upload_id}</td>
                <td>{row.live?.title === "" || row.live === null ? row.effective.title : row.live.title}</td>
                <td>
                  <span className={exportStatus(row).className}>{exportStatus(row).text}</span>
                </td>
              </tr>
            ))}
            {shown.length === 0 ? (
              <tr>
                <td colSpan={3}>
                  {exports.length === 0
                    ? "No export rows to match."
                    : `No export matches "${filter.trim()}".`}
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>

      <div className="row ytmatch__actions">
        <span className="grow" />
        <button type="button" className="btn" onClick={cancel} disabled={busy}>
          Cancel
        </button>
        <button
          type="button"
          className="btn primary"
          onClick={() => void useThisMatch()}
          disabled={!canMatch}
        >
          Use This Match
        </button>
      </div>
    </div>
  );
}
