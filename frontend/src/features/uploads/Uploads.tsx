/** The Upload Manager: review one export's upload queue locally, and submit it exactly once.

  This is packet 21a's ten routes given the shape of `mockups.html#upload`: the header actions,
  the state chips, the selected row's thumbnail and Pending Changes form, and the queue table
  showing what is staged against what the channel says.

  Five rules carry over from the frozen contract and decide most of the code below.

  **Only the submit job may write to YouTube.** Loading, refreshing the channel, matching,
  staging an edit, saving, reverting and previewing touch local files at most, so every one of
  them is an ordinary button. Submission is not: it happens on the confirm button of the preview
  this screen is showing, with that preview's id and revision, and nowhere else.

  **A confirmation is an answer about one payload.** `POST /uploads/preview` mints it and 21a
  spends it, and it refuses — `preview_stale`, `revision_conflict`, `preview_expired`,
  `preview_consumed`, `preview_not_found` — the moment the rows or the revision have moved. Each
  of those refusals is met here with the same offer: preview the payload again. Nothing in this
  screen re-sends a handle that was refused, because a second attempt at a stale confirmation
  would be asking YouTube about a payload nobody read.

  **Saved, pending and unmatched are three different facts.** A staged edit is *pending*;
  `save` is what writes it to the manifest's own files and makes a row *saved*; the channel's
  answer is what `live` holds and what the table's title column shows. `save` on a row answers
  per row, so the rows that wrote are reported beside the one that would not.

  **`uncertain` is not `failed`.** A write that left this process without an answer may have
  landed, and a retry of it can double-apply a description or a playlist entry. A result row
  therefore keeps its own word, says what a retry means, and retries through a fresh preview.

  **A refusal that is not a dead end stays inline.** A `409 revision_conflict` offers the reload,
  a `409 job_conflict` offers the running job by id, an unauthorized channel says to connect it
  in Settings, and none of them empties the screen: the queue stays on page.
*/

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
  type KeyboardEvent,
} from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { progressLine } from "../detection/BoundaryReview";
import { jobIsLive } from "../detection/api";
import type { Grant, Root } from "../editor/api";
import { openWindow } from "../../windows";
import {
  UPLOAD_CODES,
  VISIBILITIES,
  type JobView,
  type UploadCounts,
  type UploadPreview,
  type UploadReview,
  type UploadRow,
  type UploadSaveRowResult,
  type UploadSubmissionResult,
  type UploadSubmissionRow,
  type UploadVisibility,
  type UploadsApi,
} from "./api";
import "./uploads.css";

/** How often a running submission is re-read, in the browser. A test seam, not a setting. */
const DEFAULT_POLL_MS = 1000;

/** YouTube's own limit on a video title, which the form counts against as it is typed. */
const TITLE_LIMIT = 100;

/** What the folder and thumbnail dialogs ask for: a shared folder and a path inside it. */
type PickerKind = "folder" | "thumbnail";

interface Picker {
  kind: PickerKind;
  roots: Root[];
  rootId: string;
  path: string;
  loading: boolean;
}

/** The four fields the Pending Changes form edits, as typed text. */
interface RowForm {
  title: string;
  tags: string;
  visibility: string;
  description: string;
}

const EMPTY_FORM: RowForm = { title: "", tags: "", visibility: "private", description: "" };

/** The message the window posts the opener when a match is confirmed in it. */
export const MATCHED_MESSAGE = "tvh:upload-matched";

export interface UploadsProps {
  api: UploadsApi;
  /** The name `openWindow` asks the desktop shell for; a browser opens the same route. */
  pollMs?: number;
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "upload_failed",
    message: "The upload queue could not be read.",
    retryable: true,
  });
}

function isSessionProblem(error: ApiError): boolean {
  return error.status === 401 || error.status === 403;
}

/** The revision a `409 revision_conflict` says the session really moved to. */
function conflictRevision(error: ApiError): number | null {
  const value = error.details.current_revision;
  return typeof value === "number" ? value : null;
}

/** The job id a `409 job_conflict` says is already holding the lane. */
function activeJobId(error: ApiError): string | null {
  const value = error.details.active_job_id;
  return typeof value === "string" && value !== "" ? value : null;
}

/** Tags travel as a list and are typed as one line. */
function tagsToText(tags: string[]): string {
  return tags.join(", ");
}

function textToTags(text: string): string[] {
  return text
    .split(",")
    .map((entry) => entry.trim())
    .filter((entry) => entry !== "");
}

/** The privacy value as the table's pill shows it: the server's word, first letter up. */
function pillText(value: string): string {
  if (value === "") {
    return "Unknown";
  }
  return value.charAt(0).toUpperCase() + value.slice(1);
}

/** The match pill of the selected row, in the mockup's own words. */
export function matchLabel(row: UploadRow): { text: string; className: string } {
  if (row.match_status === "ambiguous") {
    return { text: "Ambiguous", className: "pill warn" };
  }
  if (row.match_status === "matched") {
    return {
      text: row.match_method === "" ? "Matched" : `Matched (${row.match_method})`,
      className: "pill ok",
    };
  }
  if (row.match_status === "unassigned") {
    return { text: "No export ID", className: "pill" };
  }
  return { text: "Unmatched", className: "pill" };
}

/** The Status column: what happened to this row most recently. */
export function statusLabel(
  row: UploadRow,
  submitted: UploadSubmissionRow | null,
): { text: string; className: string } {
  if (submitted !== null) {
    if (submitted.status === "succeeded") {
      return { text: "Succeeded", className: "pill ok" };
    }
    if (submitted.status === "uncertain") {
      return { text: "Uncertain", className: "pill warn" };
    }
    if (submitted.status === "not_started") {
      return { text: "Not started", className: "pill" };
    }
    return { text: "Failed", className: "pill" };
  }
  if (row.dirty) {
    return { text: "Pending edit", className: "pill warn" };
  }
  if (row.match_status === "unmatched" || row.match_status === "unassigned") {
    return { text: "Unmatched", className: "pill" };
  }
  return { text: "Saved", className: "pill ok" };
}

/** The row's current title: what the channel says, and what the local file says if the channel
  has never been read for it. What is staged is the form's business, not this column's. */
function currentTitle(row: UploadRow): string {
  if (row.live !== null && row.live.title !== "") {
    return row.live.title;
  }
  return row.saved.title;
}

function privacyState(row: UploadRow): string {
  if (row.video !== null && row.video.privacy_status !== "") {
    return row.video.privacy_status;
  }
  return row.effective.visibility;
}

/** The submit refusal that means "read the payload again" rather than "something is wrong". */
export function needsNewPreview(error: ApiError): boolean {
  return (
    error.code === UPLOAD_CODES.previewStale ||
    error.code === UPLOAD_CODES.previewExpired ||
    error.code === UPLOAD_CODES.previewConsumed ||
    error.code === UPLOAD_CODES.previewNotFound ||
    (error.code === UPLOAD_CODES.revisionConflict && error.status === 409)
  );
}

/** Which of the six fields a confirmation row changes against the channel's own copy. */
export function changedFields(
  previewed: UploadPreview["rows"][number],
  row: UploadRow | null,
): string[] {
  const live = row?.live ?? null;
  if (live === null) {
    return [];
  }
  const changed: string[] = [];
  if (previewed.title !== live.title) {
    changed.push("title");
  }
  if (previewed.description !== live.description) {
    changed.push("description");
  }
  if (previewed.tags.join(",") !== live.tags.join(",")) {
    changed.push("tags");
  }
  if (previewed.visibility !== live.visibility) {
    changed.push("visibility");
  }
  if ((previewed.thumbnail_name ?? "") !== (live.thumbnail_name ?? "")) {
    changed.push("thumbnail");
  }
  if ((previewed.playlist_id ?? "") !== (live.playlist_id ?? "")) {
    changed.push("playlist");
  }
  return changed;
}

export function Uploads({ api, pollMs = DEFAULT_POLL_MS }: UploadsProps) {
  const [review, setReview] = useState<UploadReview | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [form, setForm] = useState<RowForm>(EMPTY_FORM);
  const [touched, setTouched] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [conflict, setConflict] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [picker, setPicker] = useState<Picker | null>(null);
  const [preview, setPreview] = useState<UploadPreview | null>(null);
  const [previewProblem, setPreviewProblem] = useState<ApiError | null>(null);
  const [job, setJob] = useState<JobView | null>(null);
  const [result, setResult] = useState<UploadSubmissionResult | null>(null);
  const [failedRows, setFailedRows] = useState<UploadSaveRowResult[]>([]);
  /** A job read that failed once. It does not end the run, so it is shown beside the progress. */
  const [pollFailure, setPollFailure] = useState<ApiError | null>(null);
  const revisionRef = useRef<number | null>(null);
  /** Guards the submit button: a double click queues one job, not two. */
  const submittingRef = useRef(false);
  /** Set when a refusal says this screen's revision is the stale one, so the next preview has to
    re-read the queue first: one "Preview again" click owes the operator a confirmation, not a
    second conflict, and the refused preview id is never sent again either way. */
  const reloadBeforePreviewRef = useRef(false);
  const jobRef = useRef<JobView | null>(null);
  const terminalRef = useRef(false);

  const rows = review?.rows ?? [];
  const counts: UploadCounts | null = review?.counts ?? null;
  const youtube = review?.youtube ?? null;
  const selectedRow = rows.find((row) => row.upload_id === selectedId) ?? null;
  const jobId = job?.job_id ?? null;
  const polling = job !== null && jobIsLive(job.state);
  const connected = youtube?.authorized ?? false;

  /** Replaces the queue with an answer that carried its own rows, counts and revision.
    The three shapes that answer a mutation all carry those three fields, which is what this
    screen takes from any of them; the review's remaining halves stay as they were read. */
  const adopt = useCallback(
    (next: { revision: number; counts: UploadCounts; rows: UploadRow[] }) => {
    revisionRef.current = next.revision;
    setReview((held) =>
      held === null
        ? null
        : { ...held, revision: next.revision, counts: next.counts, rows: next.rows },
    );
  }, []);

  /** Reads the whole session, which is the only way this screen has of knowing anything. */
  const readReview = useCallback(
    async (): Promise<UploadReview | null> => {
      setError(null);
      setConflict(null);
      try {
        const next = await api.review();
        revisionRef.current = next.revision;
        setReview(next);
        setSelectedId((held) =>
          held !== null && next.rows.some((row) => row.upload_id === held) ? held : null,
        );
        return next;
      } catch (caught) {
        setError(asApiError(caught));
        return null;
      }
    },
    [api],
  );

  useEffect(() => {
    void readReview();
  }, [readReview]);

  /**
   * Puts the selected row's payload-defaults into the form.
   *
   * `effective` is what a submission would send, which is the one answer the operator is about to
   * edit; the staged map and the channel's copy stay where the table and the chips can show them.
   */
  useEffect(() => {
    setTouched(false);
    if (selectedRow === null) {
      setForm(EMPTY_FORM);
      return;
    }
    setForm({
      title: selectedRow.effective.title,
      tags: tagsToText(selectedRow.effective.tags),
      visibility: selectedRow.effective.visibility,
      description: selectedRow.effective.description,
    });
    // The row's identity is the only thing that should reset a form the operator is typing into.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId]);

  /** One place every failure lands, so a refusal never leaves the screen blank. */
  const handleFailure = useCallback((caught: unknown): void => {
    const failure = asApiError(caught);
    if (failure.status === 409 && failure.code === UPLOAD_CODES.revisionConflict) {
      setConflict(conflictRevision(failure));
      return;
    }
    if (failure.status === 409 && failure.code === UPLOAD_CODES.jobConflict) {
      setError(failure);
      setNotice(null);
      return;
    }
    setError(failure);
  }, []);

  /** One place every failure lands, so a refusal never leaves the screen blank.
    `onFailure` answers first and returns true when it owned the refusal, which is how a preview
    refusal is told apart from an ordinary conflict without a second copy of this logic. */
  const mutate = useCallback(
    async (
      action: () => Promise<void>,
      onFailure?: (failure: ApiError) => boolean,
    ): Promise<void> => {
      setBusy(true);
      setError(null);
      setConflict(null);
      setFailedRows([]);
      try {
        await action();
      } catch (caught) {
        const failure = asApiError(caught);
        if (onFailure === undefined || !onFailure(failure)) {
          handleFailure(failure);
        }
      } finally {
        setBusy(false);
      }
    },
    [handleFailure],
  );

  /** Load Videos: read the channel again and let automatic matching re-run over the rows. */
  const loadVideos = useCallback(async () => {
    await mutate(async () => {
      const next = await api.loadVideos();
      revisionRef.current = next.revision;
      setReview(next);
      setNotice(`Channel read again · ${next.counts.rows} rows, ${next.youtube.video_count} videos.`);
    });
  }, [api, mutate]);

  /** Opens the grant dialog, which is the app's one way of naming a folder. */
  const openPicker = useCallback(
    async (kind: PickerKind) => {
      setPicker({ kind, roots: [], rootId: "", path: "", loading: true });
      setError(null);
      try {
        const roots = await api.roots();
        setPicker({ kind, roots, rootId: roots[0]?.root_id ?? "", path: "", loading: false });
      } catch (caught) {
        setPicker(null);
        handleFailure(caught);
      }
    },
    [api, handleFailure],
  );

  const closePicker = useCallback(() => setPicker(null), []);

  /** A granted directory becomes the queue; a granted file becomes the selected row's thumbnail. */
  const submitPicker = useCallback(
    async (event: FormEvent) => {
      event.preventDefault();
      if (picker === null || picker.rootId === "" || picker.path === "" || busy) {
        return;
      }
      const { kind, rootId, path } = picker;
      const target = selectedRow;
      await mutate(async () => {
        const granted: Grant = await api.grant(rootId, path);
        if (kind === "folder") {
          const next = await api.load(granted.grant_id);
          revisionRef.current = next.revision;
          setReview(next);
          setSelectedId(null);
          setPreview(null);
          setResult(null);
          setNotice(`Loaded ${next.counts.rows} upload rows from ${next.manifest?.name ?? "the folder"}.`);
          return;
        }
        if (target === null) {
          return;
        }
        adopt(
          await api.editRow(target.upload_id, {
            expectedRevision: revisionRef.current ?? 0,
            thumbnailGrantId: granted.grant_id,
          }),
        );
        setNotice(`Staged ${granted.name} as this entry's thumbnail.`);
      });
      closePicker();
    },
    [api, busy, closePicker, mutate, picker, selectedRow],
  );

  /** Match Selected Video… hands the row's identity to the window that pairs it. */
  const openMatchWindow = useCallback(() => {
    if (selectedRow === null) {
      return;
    }
    const query: Record<string, string> = {};
    if (selectedRow.upload_id !== "") {
      query.upload_id = selectedRow.upload_id;
    }
    if (selectedRow.matched_video_id !== "") {
      query.video_id = selectedRow.matched_video_id;
    }
    openWindow("match-youtube-video", query);
  }, [selectedRow]);

  /** Confirms one ambiguous candidate, which is the manual match route answering a picker. */
  const confirmCandidate = useCallback(
    async (row: UploadRow, videoId: string) => {
      await mutate(async () => {
        const next = await api.match(row.upload_id, revisionRef.current ?? 0, videoId);
        adopt(next);
        setNotice(`${row.upload_id} is now ${videoId}. Clearing the video it was paired with may be needed first.`);
      });
    },
    [api, adopt, mutate],
  );

  /** Save This Entry stages what the form holds and then writes that one row locally. */
  const saveEntry = useCallback(async () => {
    const row = selectedRow;
    if (row === null) {
      return;
    }
    await mutate(async () => {
      const staged = await api.editRow(row.upload_id, {
        expectedRevision: revisionRef.current ?? 0,
        title: form.title,
        description: form.description,
        tags: textToTags(form.tags),
        visibility: form.visibility as UploadVisibility,
      });
      adopt(staged);
      const saved = await api.save({
        expectedRevision: staged.revision,
        uploadIds: [row.upload_id],
      });
      adopt(saved);
      const refused = saved.results.filter((entry) => !entry.saved);
      setFailedRows(refused);
      setTouched(false);
      if (refused.length === 0) {
        setNotice(`Saved ${row.upload_id} to its local metadata file.`);
      }
    });
  }, [api, adopt, form, mutate, selectedRow]);

  /** Revert This Entry throws the staged edits away without touching a file. */
  const revertEntry = useCallback(async () => {
    const row = selectedRow;
    if (row === null) {
      return;
    }
    await mutate(async () => {
      const next = await api.revert({
        expectedRevision: revisionRef.current ?? 0,
        uploadIds: [row.upload_id],
      });
      adopt(next);
      setNotice(`Reverted ${next.reverted.length} entry. Nothing was written.`);
    });
  }, [api, adopt, mutate, selectedRow]);

  /** Save All Pending Changes writes every staged row, one file at a time. */
  const saveAll = useCallback(async () => {
    await mutate(async () => {
      const next = await api.save({ expectedRevision: revisionRef.current ?? 0 });
      adopt(next);
      const refused = next.results.filter((entry) => !entry.saved);
      setFailedRows(refused);
      if (refused.length === 0) {
        setNotice(`Saved ${next.results.length} entries locally. Nothing was sent to YouTube.`);
      }
    });
  }, [api, adopt, mutate]);

  /** Preview builds the confirmation this screen then shows, row by row.
    *
    * When the previous refusal said the session had moved, the revision held here is by
    * definition the stale one — another tab, or a match window with no opener, changed the queue.
    * So the queue is re-read first and the preview asks against the revision that came back: one
    * "Preview again" click produces a confirmation rather than a second conflict. 21a checks
    * `expected_revision` before it interprets anything else, so previewing with the old number
    * would fail exactly like the refusal it is answering. */
  const buildPreview = useCallback(
    async (uploadIds?: string[]) => {
      await mutate(
        async () => {
          if (reloadBeforePreviewRef.current) {
            reloadBeforePreviewRef.current = false;
            const fresh = await api.review();
            revisionRef.current = fresh.revision;
            setReview(fresh);
          }
          const next = await api.preview({
            expectedRevision: revisionRef.current ?? 0,
            uploadIds,
          });
          setPreview(next);
          setPreviewProblem(null);
          setError(null);
          if (uploadIds === undefined) {
            setResult(null);
          }
        },
        (failure) => {
          if (!needsNewPreview(failure)) {
            return false;
          }
          reloadBeforePreviewRef.current = failure.code === UPLOAD_CODES.revisionConflict;
          setPreviewProblem(failure);
          setPreview(null);
          return true;
        },
      );
    },
    [api, mutate],
  );

  const retryRow = useCallback(
    async (uploadId: string) => {
      await buildPreview([uploadId]);
      setNotice(`Previewing ${uploadId} again. Nothing goes out until it is confirmed below.`);
    },
    [buildPreview],
  );

  /** The only call in this file that can put a job on the lane. */
  const confirmSubmit = useCallback(async () => {
    const held = preview;
    if (held === null || submittingRef.current) {
      return;
    }
    submittingRef.current = true;
    setBusy(true);
    setError(null);
    try {
      const queued = await api.submit(held.preview_id, held.revision);
      jobRef.current = queued;
      terminalRef.current = !jobIsLive(queued.state);
      setJob(queued);
      setResult(null);
      setPreview(null);
      setNotice(`Submission queued · ${held.row_count} rows. YouTube writes start now.`);
    } catch (caught) {
      const failure = asApiError(caught);
      if (needsNewPreview(failure)) {
        // The confirmation is spent or bound to a payload that is gone. Either way the refused
        // id is dropped here and never sent again; a revision refusal additionally means the
        // number this screen would preview with is stale, so the queue gets re-read first.
        reloadBeforePreviewRef.current = failure.code === UPLOAD_CODES.revisionConflict;
        setPreviewProblem(failure);
        setPreview(null);
      } else if (
        failure.status === 409 &&
        failure.code === UPLOAD_CODES.jobConflict
      ) {
        setError(failure);
      } else {
        setError(failure);
      }
    } finally {
      submittingRef.current = false;
      setBusy(false);
    }
  }, [api, preview]);

  /** Follows a job the lane said was already running, offered by a `job_conflict`. */
  const followJob = useCallback(
    async (id: string) => {
      setError(null);
      try {
        const next = await api.job(id);
        jobRef.current = next;
        terminalRef.current = !jobIsLive(next.state);
        setJob(next);
        setResult(await api.submissionResult(id));
      } catch (caught) {
        setError(asApiError(caught));
      }
    },
    [api],
  );

  /** The timer: one job record and one result read per cycle, until the job is terminal.
    *
    * A failed read is not the end of the run. One hiccup on `GET /jobs/{id}` used to stop the
    * cycle and leave a queued submission with no way back to the operator, so a failure is shown
    * beside the progress and the next read is still scheduled. When the job does reach a terminal
    * state the queue is re-read as well: the whole point of the run was that the channel now says
    * something different, and the table's Current Title and State columns should be the answer
    * rather than the value they held before it was submitted. */
  useEffect(() => {
    if (jobId === null || !polling) {
      return;
    }
    let active = true;
    let timer = 0;

    const cycle = async () => {
      let next: JobView;
      let outcome: UploadSubmissionResult;
      try {
        [next, outcome] = await Promise.all([api.job(jobId), api.submissionResult(jobId)]);
      } catch (caught) {
        if (!active) {
          return;
        }
        setPollFailure(asApiError(caught));
        timer = window.setTimeout(() => void cycle(), pollMs);
        return;
      }
      if (!active) {
        return;
      }
      setPollFailure(null);
      setResult(outcome);
      jobRef.current = next;
      setJob(next);
      if (jobIsLive(next.state)) {
        timer = window.setTimeout(() => void cycle(), pollMs);
      } else {
        terminalRef.current = true;
        void readReview();
      }
    };

    timer = window.setTimeout(() => void cycle(), pollMs);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [api, jobId, pollMs, polling, readReview]);

  /** The desktop shell has no `window.opener`, so a match made in a window cannot message home.
    The shell brings its own window forward when the operator closes one, and a browser tab fires
    the same pair, so either way the queue is re-read from the server rather than trusted to a
    message that may never have been posted. */
  useEffect(() => {
    const reread = () => {
      if (document.visibilityState !== "hidden") {
        void readReview();
      }
    };
    window.addEventListener("focus", reread);
    document.addEventListener("visibilitychange", reread);
    return () => {
      window.removeEventListener("focus", reread);
      document.removeEventListener("visibilitychange", reread);
    };
  }, [readReview]);

  /** A window that paired a row tells this one, and the queue is re-read rather than guessed. */
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin || event.data?.type !== MATCHED_MESSAGE) {
        return;
      }
      void readReview();
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [readReview]);

  const selectRow = useCallback((row: UploadRow) => {
    if (row.addressable || row.matched_video_id !== "") {
      setSelectedId(row.upload_id);
    }
  }, []);

  const onRowKey = useCallback(
    (event: KeyboardEvent<HTMLTableRowElement>, row: UploadRow) => {
      if (event.target !== event.currentTarget) {
        return;
      }
      if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
        event.preventDefault();
        selectRow(row);
      }
    },
    [selectRow],
  );

  const editForm = useCallback((key: keyof RowForm, value: string) => {
    setTouched(true);
    setForm((held) => ({ ...held, [key]: value }));
  }, []);

  const dismissed = useCallback(() => {
    setPreview(null);
    setPreviewProblem(null);
  }, []);

  const submittedByUploadId = new Map<string, UploadSubmissionRow>(
    (result?.rows ?? []).map((row) => [row.upload_id, row]),
  );

  const titleTooLong = form.title.length > TITLE_LIMIT;
  const canMatch = selectedRow !== null;
  const canPreview = connected && (counts?.submittable ?? 0) > 0 && !busy;
  const jobConflict =
    error !== null && error.status === 409 && error.code === UPLOAD_CODES.jobConflict
      ? activeJobId(error)
      : null;

  return (
    <div className="col uploads">
      <div className="uploads__toolbar row">
        <button
          type="button"
          className="btn"
          onClick={() => void loadVideos()}
          disabled={busy || review === null || !review.loaded || !connected}
        >
          Load Videos
        </button>
        <button type="button" className="btn" onClick={() => void openPicker("folder")} disabled={busy}>
          Load Metadata Folder…
        </button>
        <button
          type="button"
          className="btn"
          onClick={openMatchWindow}
          disabled={!canMatch || busy}
        >
          Match Selected Video…
        </button>
        <button
          type="button"
          className="btn"
          onClick={() => void saveAll()}
          disabled={busy || (counts?.dirty ?? 0) === 0}
        >
          Save All Pending Changes
        </button>
        <span className="grow" />
        <button
          type="button"
          className="btn danger"
          onClick={() => void buildPreview()}
          disabled={!canPreview}
        >
          Submit to YouTube…
        </button>
      </div>

      <div className="uploads__chips row">
        <span className="status">
          <span className={connected ? "dot" : "dot off"} />
          {connected
            ? `Signed in · ${youtube?.video_count ?? 0} videos loaded`
            : "Not signed in to YouTube"}
        </span>
        <span className="status">
          <span className={(counts?.dirty ?? 0) > 0 ? "dot warn" : "dot off"} />
          {counts === null
            ? "No queue loaded"
            : `${counts.dirty} pending changes saved locally`}
        </span>
        <span className="status">
          <span className={(counts?.unmatched ?? 0) > 0 ? "dot warn" : "dot off"} />
          {counts === null ? "Nothing to match" : `${counts.unmatched} unmatched`}
        </span>
        {counts !== null && counts.ambiguous > 0 ? (
          <span className="status">
            <span className="dot warn" />
            {counts.ambiguous} ambiguous
          </span>
        ) : null}
      </div>

      {!connected ? (
        <div className="card uploads__notice" role="status">
          <p className="uploads__body">
            {youtube?.client_configured
              ? "This server has a YouTube client but no authorized channel, so nothing here can be submitted. The queue can still be reviewed and saved locally."
              : "No YouTube client is configured on this server, so nothing here can be submitted. The queue can still be reviewed and saved locally."}
          </p>
          <div className="row">
            <button type="button" className="btn" onClick={() => openWindow("settings")}>
              Open Settings
            </button>
          </div>
        </div>
      ) : null}

      {error !== null ? (
        <div className="uploads__alerts">
          <ErrorNotice error={error} heading="Upload queue" onRetry={() => void readReview()} />
          {isSessionProblem(error) ? (
            <p className="uploads__body">
              This browser&rsquo;s session is not current for the upload routes. Reopen the app
              from the address the server printed at startup.
            </p>
          ) : null}
          {/* A route can refuse with `youtube_not_connected` while the queue was read while the
              channel still was connected — a revocation in Settings, or another tab. The way on
              is the same Settings screen the idle card points at, so the refusal says it too. */}
          {error.code === UPLOAD_CODES.notConnected ? (
            <div className="row">
              <span className="uploads__body">
                The channel is not connected any more, so nothing can be read from it or sent to
                it. Reconnect it in Settings; the queue and any staged edits stay as they are.
              </span>
              <button type="button" className="btn" onClick={() => openWindow("settings")}>
                Open Settings
              </button>
            </div>
          ) : null}
          {jobConflict !== null ? (
            <div className="row">
              <span className="uploads__body">A job already owns the worker lane.</span>
              <button type="button" className="btn" onClick={() => void followJob(jobConflict)}>
                Watch that job
              </button>
            </div>
          ) : null}
        </div>
      ) : null}

      {conflict !== null ? (
        <div className="card uploads__conflict" role="alert">
          <h3 className="card__heading">The queue moved</h3>
          <p className="uploads__body">
            The upload session is at revision {conflict}, so nothing in that action was applied.
            Reloading brings the rows up to date and leaves this browser&rsquo;s form as it is.
          </p>
          <div className="row">
            <button
              type="button"
              className="btn primary"
              onClick={() => {
                setConflict(null);
                void readReview();
              }}
            >
              Reload the queue
            </button>
          </div>
        </div>
      ) : null}

      {notice !== null ? (
        <p className="uploads__notice" role="status">
          {notice}
        </p>
      ) : null}

      {failedRows.length > 0 ? (
        <div className="uploads__failed" role="alert">
          {failedRows.map((entry) => (
            <p className="uploads__failure mono" key={entry.upload_id}>
              {entry.upload_id}: {entry.code === "" ? "not saved" : entry.code}
              {entry.message === "" ? "" : ` — ${entry.message}`}
            </p>
          ))}
        </div>
      ) : null}

      <div className="uploads__split row">
        <div className="card col uploads__side">
          <div className="uploads__thumb">
            {selectedRow?.effective.thumbnail_name ?? "No thumbnail"}
          </div>
          {selectedRow === null ? (
            <p className="uploads__body">Select a row to edit its upload metadata.</p>
          ) : (
            <>
              <div className="row">
                <span className={matchLabel(selectedRow).className}>
                  {matchLabel(selectedRow).text}
                </span>
                <span className="pill mono">
                  {selectedRow.upload_id === "" ? "—" : selectedRow.upload_id}
                </span>
              </div>
              <button
                type="button"
                className="btn"
                onClick={() => void openPicker("thumbnail")}
                disabled={busy || !selectedRow.addressable}
              >
                Choose Thumbnail…
              </button>
              {selectedRow.video !== null && selectedRow.video.upload_status === "processing" ? (
                <p className="uploads__body">
                  YouTube is still processing this video; a metadata change may not stick.
                </p>
              ) : null}
              {selectedRow.ambiguous ? (
                <div className="col uploads__ambiguous">
                  <p className="uploads__body">
                    {selectedRow.ambiguity_reason === ""
                      ? "More than one channel video could be this row."
                      : selectedRow.ambiguity_reason}
                  </p>
                  <div className="row uploads__candidates">
                    {selectedRow.candidates.map((candidate) => (
                      <button
                        type="button"
                        className="btn"
                        key={candidate}
                        disabled={busy || !selectedRow.addressable}
                        onClick={() => void confirmCandidate(selectedRow, candidate)}
                      >
                        {candidate}
                      </button>
                    ))}
                  </div>
                </div>
              ) : null}
            </>
          )}
        </div>

        <div className="card col grow uploads__form">
          <div className="row">
            <h3 className="card__heading">Pending Changes</h3>
            <span className="grow" />
            <button
              type="button"
              className="btn"
              onClick={() => void revertEntry()}
              disabled={busy || selectedRow === null || !selectedRow.addressable}
            >
              Revert This Entry
            </button>
            <button
              type="button"
              className="btn"
              onClick={() => void saveEntry()}
              disabled={
                busy || selectedRow === null || !selectedRow.addressable || !touched
              }
            >
              Save This Entry
            </button>
          </div>
          <div className="uploads__grid">
            <label className="l" htmlFor="uploads-title">
              Title
            </label>
            <div className="uploads__field">
              <input
                className="input grow"
                id="uploads-title"
                type="text"
                value={form.title}
                disabled={selectedRow === null || !selectedRow.addressable}
                onChange={(event: ChangeEvent<HTMLInputElement>) =>
                  editForm("title", event.target.value)
                }
              />
              <span className={form.title.length > TITLE_LIMIT ? "uploads__count warn" : "uploads__count"}>
                {form.title.length}/{TITLE_LIMIT}
              </span>
            </div>
            <label className="l" htmlFor="uploads-tags">
              Tags
            </label>
            <input
              className="input grow"
              id="uploads-tags"
              type="text"
              value={form.tags}
              disabled={selectedRow === null || !selectedRow.addressable}
              onChange={(event: ChangeEvent<HTMLInputElement>) =>
                editForm("tags", event.target.value)
              }
            />
            <label className="l" htmlFor="uploads-visibility">
              Visibility
            </label>
            <select
              className="input uploads__visibility"
              id="uploads-visibility"
              value={form.visibility}
              disabled={selectedRow === null || !selectedRow.addressable}
              onChange={(event: ChangeEvent<HTMLSelectElement>) =>
                editForm("visibility", event.target.value)
              }
            >
              {(VISIBILITIES as readonly string[]).includes(form.visibility)
                ? null
                : [
                    <option value={form.visibility} key="current">
                      {pillText(form.visibility)}
                    </option>,
                  ]}
              {VISIBILITIES.map((entry) => (
                <option value={entry} key={entry}>
                  {pillText(entry)}
                </option>
              ))}
            </select>
            <label className="l" htmlFor="uploads-description">
              Description
            </label>
            <textarea
              className="input grow uploads__description"
              id="uploads-description"
              value={form.description}
              disabled={selectedRow === null || !selectedRow.addressable}
              onChange={(event: ChangeEvent<HTMLTextAreaElement>) =>
                editForm("description", event.target.value)
              }
            />
          </div>
          {titleTooLong ? (
            <p className="uploads__failure" role="alert">
              YouTube allows at most {TITLE_LIMIT} characters in a title; this one is{" "}
              {form.title.length}. It saves and stages as it stands, so shorten it before this row
              goes out.
            </p>
          ) : null}
        </div>
      </div>

      {preview !== null ? (
        <PreviewCard
          preview={preview}
          rows={rows}
          busy={busy}
          onCancel={dismissed}
          onConfirm={() => void confirmSubmit()}
        />
      ) : null}

      {previewProblem !== null ? (
        <div className="card uploads__conflict" role="alert">
          <h3 className="card__heading">That preview is no longer the payload</h3>
          <ErrorNotice error={previewProblem} />
          <div className="row">
            <button
              type="button"
              className="btn primary"
              onClick={() => void buildPreview()}
              disabled={busy || !canPreview}
            >
              Preview again
            </button>
          </div>
        </div>
      ) : null}

      {job !== null ? (
        <div className="card col uploads__job" aria-label="Submission job">
          <div className="row">
            <span className={job.state === "succeeded" ? "pill ok" : "pill"}>{job.state}</span>
            <span className="status grow" role="status">
              {progressLine(job)}
            </span>
          </div>
          {/* The read failed, not the submission: the next one is already scheduled. */}
          {pollFailure !== null ? (
            <p className="uploads__failure" role="alert">
              {`The job could not be read (${pollFailure.code}). `}
              {jobIsLive(job.state)
                ? "This screen keeps reading it; the submission on YouTube is unaffected."
                : "The job is no longer live, so reload the queue to see where it ended."}
            </p>
          ) : null}
          {result === null ? null : <SubmissionResults result={result} busy={busy} onRetry={(id) => void retryRow(id)} />}
        </div>
      ) : null}

      <div className="tablewrap uploads__table">
        <table aria-label="Upload queue">
          <thead>
            <tr>
              <th scope="col">Thumb</th>
              <th scope="col">State</th>
              <th scope="col">Status</th>
              <th scope="col">YouTube ID</th>
              <th scope="col">Upload ID</th>
              <th scope="col">Current Title</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr
                key={`${row.upload_id}-${row.matched_video_id}`}
                tabIndex={0}
                aria-selected={row.upload_id === selectedId ? "true" : "false"}
                className={row.upload_id === selectedId ? "uploads__row sel" : "uploads__row"}
                onClick={() => selectRow(row)}
                onKeyDown={(event) => onRowKey(event, row)}
              >
                <td>
                  <span className="uploads__cellthumb" aria-hidden="true">
                    {row.effective.has_thumbnail ? row.effective.thumbnail_name : ""}
                  </span>
                </td>
                <td>
                  <span className="pill">{pillText(privacyState(row))}</span>
                </td>
                <td>
                  <span className={statusLabel(row, submittedByUploadId.get(row.upload_id) ?? null).className}>
                    {statusLabel(row, submittedByUploadId.get(row.upload_id) ?? null).text}
                  </span>
                </td>
                <td className="mono">{row.matched_video_id === "" ? "—" : row.matched_video_id}</td>
                <td className="mono">{row.upload_id === "" ? "—" : row.upload_id}</td>
                <td>{currentTitle(row)}</td>
              </tr>
            ))}
            {rows.length === 0 ? (
              <tr>
                <td colSpan={6}>
                  {review === null
                    ? "Reading the upload queue…"
                    : "No upload manifest is loaded. Load the export's metadata folder to fill this table."}
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>

      {picker !== null ? (
        <form className="card col uploads__picker" onSubmit={(event) => void submitPicker(event)}>
          <h3 className="card__heading">
            {picker.kind === "folder" ? "The export's upload folder" : "A thumbnail file"}
          </h3>
          {picker.roots.length === 0 && !picker.loading ? (
            <p className="uploads__body">
              No folders are shared with the app. Start the server with --allowed-root DIR.
            </p>
          ) : (
            <>
              <div className="row">
                <label className="l" htmlFor="uploads-picker-root">
                  Shared folder
                </label>
                <select
                  className="input grow"
                  id="uploads-picker-root"
                  value={picker.rootId}
                  onChange={(event) =>
                    setPicker({ ...picker, rootId: event.target.value })
                  }
                >
                  {picker.roots.map((root) => (
                    <option key={root.root_id} value={root.root_id}>
                      {root.label}
                    </option>
                  ))}
                </select>
              </div>
              <div className="row">
                <label className="l" htmlFor="uploads-picker-path">
                  {picker.kind === "folder" ? "Path to the folder" : "Path to the image"}
                </label>
                <input
                  className="input grow"
                  id="uploads-picker-path"
                  type="text"
                  autoComplete="off"
                  value={picker.path}
                  onChange={(event) => setPicker({ ...picker, path: event.target.value })}
                />
              </div>
              <div className="row">
                <button type="submit" className="btn" disabled={picker.loading || picker.path === ""}>
                  {picker.kind === "folder" ? "Load folder" : "Use this image"}
                </button>
                <button type="button" className="btn ghost" onClick={closePicker}>
                  Cancel
                </button>
              </div>
            </>
          )}
        </form>
      ) : null}
    </div>
  );
}

/** The confirmation: one payload, one revision, one button that submits it. */
function PreviewCard({
  preview,
  rows,
  busy,
  onCancel,
  onConfirm,
}: {
  preview: UploadPreview;
  rows: UploadRow[];
  busy: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  const byId = new Map(rows.map((row) => [row.upload_id, row]));
  return (
    <div className="card col uploads__preview" aria-label="Submission preview">
      <h3 className="card__heading">Submit {preview.row_count} rows to YouTube</h3>
      <p className="status">
        <span className="dot warn" />
        Payload {preview.payload_sha256.slice(0, 12)} · revision {preview.revision}
      </p>
      {preview.warnings.length > 0 ? (
        <ul className="uploads__warnings">
          {preview.warnings.map((entry) => (
            <li key={entry}>{entry}</li>
          ))}
        </ul>
      ) : null}
      <ul className="uploads__payload">
        {preview.rows.map((entry) => {
          const changed = changedFields(entry, byId.get(entry.upload_id) ?? null);
          return (
            <li className="uploads__payloadrow" key={`${entry.upload_id}-${entry.video_id}`}>
              <div className="row">
                <span className="mono">{entry.upload_id === "" ? "—" : entry.upload_id}</span>
                <span className="mono dim">{entry.video_id}</span>
                <span className="pill">{pillText(entry.visibility)}</span>
              </div>
              <p className="uploads__title">{entry.title}</p>
              {entry.description !== "" ? (
                <p className="uploads__body uploads__description-text">{entry.description}</p>
              ) : null}
              {entry.tags.length > 0 ? <p className="dim">Tags: {entry.tags.join(", ")}</p> : null}
              <p className="dim">
                Thumbnail: {entry.thumbnail_name ?? "none"} · Playlist:{" "}
                {entry.playlist_name ?? entry.playlist_id ?? "none"}
              </p>
              <p className="dim">
                Changes on YouTube: {changed.length === 0 ? "nothing" : changed.join(", ")}
              </p>
            </li>
          );
        })}
      </ul>
      <div className="row">
        <span className="grow" />
        <button type="button" className="btn ghost" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
        <button type="button" className="btn danger" onClick={onConfirm} disabled={busy}>
          Submit to YouTube
        </button>
      </div>
    </div>
  );
}

/** What became of each row, and the retry that insists on a fresh preview first. */
function SubmissionResults({
  result,
  busy,
  onRetry,
}: {
  result: UploadSubmissionResult;
  busy: boolean;
  onRetry: (uploadId: string) => void;
}) {
  const { counts } = result;
  return (
    <div className="col uploads__results">
      <p className="status" role="status">
        <span className={result.status === "complete" ? "dot" : "dot warn"} />
        {result.status === "complete"
          ? `All ${counts.rows} rows applied.`
          : result.status === "running"
            ? `${counts.succeeded} of ${counts.rows} rows applied so far.`
            : `${counts.succeeded} of ${counts.rows} rows applied · ${counts.failed} failed · ${counts.uncertain} uncertain · ${counts.not_started} not started.`}
      </p>
      {counts.uncertain > 0 ? (
        <p className="uploads__body">
          An uncertain row left this process without an answer, so it may already be applied on
          YouTube. A retry is previewed again before anything goes out.
        </p>
      ) : null}
      {result.error !== null ? (
        <p className="uploads__failure mono">{`${result.error.code}: ${result.error.message}`}</p>
      ) : null}
      <ul className="uploads__resultrows">
        {result.rows.map((row) => (
          <li className="row" key={`${row.upload_id}-${row.video_id}`}>
            <span
              className={
                row.status === "succeeded"
                  ? "pill ok"
                  : row.status === "uncertain"
                    ? "pill warn"
                    : row.status === "not_started"
                      ? "pill"
                      : "pill"
              }
            >
              {row.status}
            </span>
            <span className="mono">{row.upload_id === "" ? "—" : row.upload_id}</span>
            <span className="grow uploads__title">{row.title}</span>
            {row.detail !== "" ? <span className="dim uploads__detail">{row.detail}</span> : null}
            {row.code !== "" ? <span className="dim mono">{row.code}</span> : null}
            <span className="dim">
              {row.steps.map((step) => `${step.kind} ${step.status}`).join(" · ")}
            </span>
            {row.retryable && (row.status === "failed" || row.status === "uncertain") ? (
              <button type="button" className="btn" disabled={busy} onClick={() => onRetry(row.upload_id)}>
                Retry this row
              </button>
            ) : null}
          </li>
        ))}
      </ul>
    </div>
  );
}
