/** The export panel: the plan a reviewer reads, the one click that starts it, what it is doing.

  This is the screen packet 15a's three routes were built for, and it keeps the three rules the
  legacy Tk VOD mode has always kept around an export.

  **Nothing is written before the plan has been read.** `POST /api/v1/export/plan` answers what the
  export *would* leave on disk — the clips, the holds with their reasons, the rows that produced no
  clip, the stretches of recording no clip claims, and the service's own `held_report` — and creates
  nothing. The confirm button is the first click in this panel that may queue work, and when the plan
  holds a clip the button says so in its own name, because "3 of 15 clips are held" is the fact a
  reviewer has to be weighing at the moment they press it.

  **One click, one job.** The submission carries the same `expected_revision` the dry run was answered
  at and the same `metadata_only` flag the operator's click chose, so a confirmation and an export can
  never disagree about which clips exist. A second click cannot queue a second job: the guard is a ref
  that turns over synchronously with the first click, the controls are disabled while a request is in
  flight and while a job owns the lane, and packet 10's single-active lane is the backstop that answers
  `409 job_conflict` naming the job that got there first.

  **A stopped export is reported, not hidden.** Cancellation is not a rollback, so the outcome block
  lists the clips that exist, whether the manifest was reached, and how much of the plan never
  started — in the same shape for `complete`, `cancelled`, `failed` and `interrupted`, which is what
  lets **Retry** be "plan again from the project as it is now" rather than "send that again".

  Progress, log and cancellation are packet 10's three job routes over a job of kind `export`, read on
  the same one-status-plus-one-log-page cycle packet 22b established, with its helpers imported rather
  than restated. And nothing in this panel is ever a location: `output_name`, `upload_directory` and
  every clip name are base names packet 15a redacted before answering.
*/

import { useCallback, useEffect, useId, useRef, useState } from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { jobIsLive, type JobView } from "../detection/api";
import { pillClass, progressLine } from "../detection/BoundaryReview";
import type { ProjectEnvelope } from "../editor/api";
import {
  type ExportApi,
  type ExportPlanView,
  type ExportResultView,
} from "./api";
import "./export.css";

/** How often a running job is re-read, in the browser. A test seam, not a setting. */
const DEFAULT_POLL_MS = 1000;

/** The log lines this panel keeps in the DOM: an export of a long night may log thousands. */
const MAX_LOG_LINES = 200;

/** Which of the editor's two controls opened this panel. */
export type ExportMode = "clips" | "metadata";

export interface ExportProps {
  api: ExportApi;
  /** The active project: no project, or one never saved, and this panel asks for nothing. */
  project: ProjectEnvelope | null;
  /** `metadata` is the metadata-only run: same folders, same sidecars, no footage cut. */
  mode: ExportMode;
  /** Closes the panel. Kept away from a request in flight and from a live job. */
  onDismiss: () => void;
  /** Re-reads the project, which is what a `revision_conflict` asks the operator to do. */
  onProjectReload?: () => void;
  pollMs?: number;
}

/** The one sentence per refusal code that says what the operator does next.

  `ErrorNotice` already carries the server's own message and code, and these three families are the
  ones where the answer is not simply "that failed": a conflict has a revision to reload, a busy lane
  has a job that has to be stopped elsewhere, and the two folder refusals have a project field to fix.
*/
const NEXT_STEP: Record<string, string> = {
  save_path_required: "Save this project before exporting.",
  export_source_missing: "Open the recording this project was made from.",
  export_output_dir_missing: "Set an output folder on this project.",
  export_output_dir_invalid: "Choose a folder, not a file, to export into.",
  export_snapshot_too_large: "Nothing was queued; the job lane could not take this project.",
};

function asExportError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "export_failed",
    message: "The export could not finish that.",
    retryable: true,
  });
}

function isRevisionConflict(error: ApiError): boolean {
  return error.status === 409 && error.code === "revision_conflict";
}

function isJobConflict(error: ApiError): boolean {
  return error.status === 409 && error.code === "job_conflict";
}

/** The revision the server says is current, which is the one a re-plan has to be built at. */
function currentRevision(error: ApiError): number | null {
  const value = error.details.current_revision;
  return typeof value === "number" ? value : null;
}

/** The job packet 10 named in its refusal, so the operator knows what to stop. */
function activeJobId(error: ApiError): string | null {
  const value = error.details.active_job_id;
  return typeof value === "string" && value !== "" ? value : null;
}

/** The byte ceiling a refused snapshot was measured against, when the answer carried one. */
function snapshotLimitKib(error: ApiError): number | null {
  const value = error.details.limit_bytes;
  return typeof value === "number" && value > 0 ? Math.round(value / 1024) : null;
}

/** Elapsed media time as `M:SS` under an hour and `H:MM:SS` past one.

  A local copy of the editor's `formatElapsed` for the reason packet 22b states: the editor renders
  this panel, so importing back into it would put a cycle between the two screens.
*/
function formatElapsed(seconds: number): string {
  const total = Math.floor(Number.isFinite(seconds) && seconds > 0 ? seconds : 0);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = total % 60;
  const tail = rest < 10 ? `0${rest}` : String(rest);
  if (hours === 0) {
    return `${minutes}:${tail}`;
  }
  return `${hours}:${minutes < 10 ? `0${minutes}` : minutes}:${tail}`;
}

/** A stretch of footage, said the way an operator reads a gap: seconds under a minute. */
function formatSpan(seconds: number): string {
  const total = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  if (total < 60) {
    return `${total.toFixed(1)}s`;
  }
  return formatElapsed(total);
}

/** A bound the plan may honestly not have: an open row has an end of `None`. */
function boundOrDash(value: number | null): string {
  return value === null ? "—" : formatElapsed(value);
}

/** The confirm button's name, which is where the held count has to be visible. */
function confirmLabel(metadataOnly: boolean, plan: ExportPlanView): string {
  const action = metadataOnly
    ? `Generate metadata for ${plan.counts.clips_planned} clips`
    : `Export ${plan.counts.clips_planned} clips`;
  return plan.counts.held > 0 ? `${action} (${plan.counts.held} held)` : action;
}

/** One reason string per held row, in the order the plan gave them. */
function heldLine(index: number, reasons: string[], severity: string | null): string {
  const why = reasons.length > 0 ? reasons.join(", ") : "Held for review";
  return severity === null ? `Match ${index}: ${why}` : `Match ${index}: ${why} (${severity})`;
}

const INCOMPLETE_HEADLINE: Record<"cancelled" | "failed" | "interrupted", string> = {
  cancelled: "The export was stopped.",
  failed: "The export failed.",
  interrupted: "The app stopped while this export was running.",
};

export function Export({
  api,
  project,
  mode,
  onDismiss,
  onProjectReload,
  pollMs = DEFAULT_POLL_MS,
}: ExportProps) {
  const metadataOnly = mode === "metadata";
  const headingId = useId();

  const [plan, setPlan] = useState<ExportPlanView | null>(null);
  const [planning, setPlanning] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [job, setJob] = useState<JobView | null>(null);
  const [logLines, setLogLines] = useState<string[]>([]);
  const [result, setResult] = useState<ExportResultView | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  /** Bumped by the two ways back onto the dry run: Retry, and recovering from a conflict. */
  const [retryCount, setRetryCount] = useState(0);
  /** Bumped by Check status, which is how a stopped timer is started again. */
  const [attempt, setAttempt] = useState(0);

  /** The dry run this panel is standing on, as `{metadata_only}@{revision}@{retry}`. */
  const signatureRef = useRef<string | null>(null);
  /** Turns over with the first confirm, so a second click cannot reach the lane. */
  const submittingRef = useRef(false);
  const jobRef = useRef<JobView | null>(null);
  const terminalRef = useRef(false);
  const resultReadRef = useRef<string | null>(null);
  const cursorRef = useRef(0);

  const revision = project?.revision ?? null;
  /** Packet 15a answers a workspace holding no project file with `422 save_path_required`; a panel
    that can see that coming asks for nothing instead of spending the click on a refusal. */
  const saved = project !== null && project.has_source_path;
  const jobId = job?.job_id ?? null;
  const polling = job !== null && jobIsLive(job.state);
  /** Whether this panel is in the middle of something the lane would refuse twice. */
  const busy = submitting || polling;

  /** Adopts a job record, and remembers a terminal one for good. */
  const recordJob = useCallback((next: JobView) => {
    if (!jobIsLive(next.state)) {
      terminalRef.current = true;
    }
    jobRef.current = next;
    setJob(next);
  }, []);

  /**
   * The dry run, asked once per (mode, revision, retry).
   *
   * The signature is held in a ref rather than in a cleanup flag for packet 22b's reason: the dev
   * runtime's second mount has to be a no-op, and an answer that lands after a remount is still a
   * true answer about the project this panel is standing on. A project that moves under an open
   * panel re-plans, so the counts on screen are never the counts of some older view; a panel whose
   * job has been queued does not, because that job runs the snapshot it was given and the operator
   * is watching it rather than deciding about it.
   */
  useEffect(() => {
    if (revision === null || !saved) {
      setPlanning(false);
      setPlan(null);
      return;
    }
    if (jobRef.current !== null) {
      return;
    }
    const signature = `${String(metadataOnly)}@${revision}@${retryCount}`;
    if (signatureRef.current === signature) {
      return;
    }
    signatureRef.current = signature;
    setError(null);
    setPlan(null);
    setPlanning(true);
    void (async () => {
      try {
        const document = await api.plan(revision, metadataOnly);
        if (signatureRef.current !== signature) {
          return;
        }
        setPlan(document);
        setPlanning(false);
      } catch (caught) {
        if (signatureRef.current !== signature) {
          return;
        }
        setError(asExportError(caught));
        setPlanning(false);
      }
    })();
  }, [api, metadataOnly, revision, retryCount, saved]);

  /**
   * The timer: one status read and one page of log per cycle, until the job is terminal.
   *
   * The log cursor this panel holds is the server's `next_cursor`, so a line is asked for once; a
   * poll that fails stops the timer and says so with **Check status** rather than retrying behind the
   * operator's back. A terminal state reported by any route — including this panel's own Cancel —
   * owns the job's state: a read that left earlier and arrived later never moves it back.
   */
  useEffect(() => {
    if (jobId === null || !polling) {
      return;
    }
    let active = true;
    let timer = 0;

    const cycle = async () => {
      let next: JobView;
      let lines: string[];
      let cursor: number;
      try {
        const [view, page] = await Promise.all([
          api.job(jobId),
          api.log(jobId, cursorRef.current),
        ]);
        next = view;
        lines = page.lines;
        cursor = page.next_cursor;
      } catch (caught) {
        if (active) {
          setError(asExportError(caught));
        }
        return;
      }
      if (!active) {
        return;
      }
      cursorRef.current = cursor;
      if (lines.length > 0) {
        setLogLines((held) => [...held, ...lines].slice(-MAX_LOG_LINES));
      }
      if (terminalRef.current) {
        return;
      }
      recordJob(next);
      if (jobIsLive(next.state)) {
        timer = window.setTimeout(() => void cycle(), pollMs);
      }
    };

    timer = window.setTimeout(() => void cycle(), pollMs);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [api, attempt, jobId, polling, pollMs, recordJob]);

  /** The outcome read, by its own effect and exactly once per job: see packet 22b on the ordering. */
  const readResult = useCallback(
    async (id: string) => {
      try {
        const document = await api.result(id);
        if (jobRef.current?.job_id === id) {
          setResult(document);
        }
      } catch (caught) {
        resultReadRef.current = null;
        if (jobRef.current?.job_id === id) {
          setError(asExportError(caught));
        }
      }
    },
    [api],
  );

  useEffect(() => {
    if (jobId === null || polling || resultReadRef.current === jobId) {
      return;
    }
    resultReadRef.current = jobId;
    void readResult(jobId);
  }, [attempt, jobId, polling, readResult]);

  /**
   * The confirm button: the submission this whole panel exists to make safe.
   *
   * It sends the revision the dry run was answered at — the same number the operator read the counts
   * against — and it refuses to send anything at all while a job record is already held here, which
   * is the second guard behind the disabled control.
   */
  const confirmExport = useCallback(async () => {
    if (plan === null || submittingRef.current || jobRef.current !== null) {
      return;
    }
    submittingRef.current = true;
    setSubmitting(true);
    setError(null);
    setNotice(null);
    try {
      const queued = await api.submit(plan.revision, metadataOnly);
      cursorRef.current = 0;
      terminalRef.current = false;
      resultReadRef.current = null;
      setLogLines([]);
      setResult(null);
      recordJob(queued);
      setNotice(metadataOnly ? "Metadata generation queued." : "Export queued.");
    } catch (caught) {
      setError(asExportError(caught));
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  }, [api, metadataOnly, plan, recordJob]);

  const cancelJob = useCallback(async () => {
    if (jobId === null) {
      return;
    }
    setError(null);
    try {
      recordJob(await api.cancel(jobId));
      setNotice("Cancellation requested.");
    } catch (caught) {
      setError(asExportError(caught));
    }
  }, [api, jobId, recordJob]);

  /** Back onto the dry run at the revision the project is at now. */
  const replan = useCallback(() => {
    signatureRef.current = null;
    jobRef.current = null;
    terminalRef.current = false;
    resultReadRef.current = null;
    cursorRef.current = 0;
    setJob(null);
    setResult(null);
    setPlan(null);
    setLogLines([]);
    setError(null);
    setNotice(null);
    setPlanning(true);
    setRetryCount((value) => value + 1);
  }, []);

  /** A conflict is offered the way packet 09 solved it: re-read the project, then plan again. */
  const reloadAndReplan = useCallback(() => {
    onProjectReload?.();
    replan();
  }, [onProjectReload, replan]);

  const nextStep = error === null ? null : (NEXT_STEP[error.code] ?? null);
  const conflict = error !== null && isRevisionConflict(error) ? currentRevision(error) : null;
  const competing = error !== null && isJobConflict(error) ? activeJobId(error) : null;
  const snapshotCeiling =
    error !== null && error.code === "export_snapshot_too_large" ? snapshotLimitKib(error) : null;
  /** A plan whose rows all stayed put is a plan nobody can export. */
  const nothingToWrite = plan !== null && plan.counts.clips_planned === 0;
  const canConfirm = plan !== null && !planning && !busy && !nothingToWrite;

  return (
    <section className="card export" aria-labelledby={headingId}>
      <h3 className="card__heading" id={headingId}>
        {metadataOnly ? "Generate metadata only" : "Export clips"}
      </h3>

      {error !== null ? (
        <div className="export__alerts">
          <ErrorNotice error={error} />
          {nextStep !== null ? <p className="export__step">{nextStep}</p> : null}
          {conflict !== null ? (
            <div className="row">
              <span className="muted">
                The project is at revision {conflict}. Nothing was exported.
              </span>
              {onProjectReload !== undefined ? (
                <button type="button" className="btn" onClick={reloadAndReplan}>
                  Reload project
                </button>
              ) : (
                <button type="button" className="btn" onClick={replan}>
                  Plan again
                </button>
              )}
            </div>
          ) : null}
          {competing !== null ? (
            <p className="export__step">
              The job that owns the worker lane is <code>{competing}</code>. Stop it, or wait for it.
            </p>
          ) : null}
          {snapshotCeiling !== null ? (
            <p className="export__step">
              The lane takes a project snapshot of at most {snapshotCeiling} KiB.
            </p>
          ) : null}
        </div>
      ) : null}
      {notice !== null ? (
        <p className="status" role="status">
          {notice}
        </p>
      ) : null}

      {project === null ? (
        <p className="status" role="status">
          <span className="dot off" />
          Open a project before exporting.
        </p>
      ) : !project.has_source_path ? (
        <p className="status" role="status">
          <span className="dot off" />
          Save this project before exporting.
        </p>
      ) : null}

      {project !== null && project.has_source_path && planning && revision !== null ? (
        <p className="status" role="status">
          <span className="dot" />
          Reading the export plan…
        </p>
      ) : null}

      {plan !== null && job === null ? (
        <>
          <p className="status" role="status">
            <span className={plan.counts.held > 0 ? "dot warn" : "dot"} />
            {plan.counts.clips_planned} clips planned · {plan.counts.held} held ·{" "}
            {plan.counts.skipped} skipped
          </p>
          <p className="status">
            {formatSpan(plan.counts.clip_seconds)} of footage · {plan.counts.unplaced_intervals}{" "}
            unplaced gaps ({formatSpan(plan.counts.unplaced_seconds)})
          </p>
          <p className="status">
            {plan.output.has_output_dir ? (
              <>
                Writes into <code>{plan.output.output_name}</code> /{" "}
                <code>{plan.output.upload_directory}</code> at revision {plan.revision}
              </>
            ) : (
              <>
                <span className="dot warn" />
                This project has no output folder to write into.
              </>
            )}
          </p>

          <div className="export__block">
            <h4 className="card__heading">Planned clips</h4>
            {plan.planned.length > 0 ? (
              <div className="tablewrap export__table">
                <table aria-label="Clips this export would write">
                  <thead>
                    <tr>
                      <th scope="col">#</th>
                      <th scope="col">Start</th>
                      <th scope="col">End</th>
                      <th scope="col">Length</th>
                      <th scope="col">Clip</th>
                      <th scope="col">Folder</th>
                    </tr>
                  </thead>
                  <tbody>
                    {plan.planned.map((clip) => (
                      <tr key={`${clip.match_index}-${clip.clip_name}`}>
                        <td>{clip.match_index}</td>
                        <td className="mono">{formatElapsed(clip.start)}</td>
                        <td className="mono">{formatElapsed(clip.end)}</td>
                        <td className="mono">{formatSpan(clip.duration)}</td>
                        <td className="mono">{clip.clip_name}</td>
                        <td>{clip.folder_name}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="muted">No clip would be written from this project.</p>
            )}
          </div>

          {plan.held.length > 0 || plan.held_report !== "" ? (
            <div className="export__block">
              <h4 className="card__heading">Held</h4>
              {plan.held.length > 0 ? (
                <ul className="export__report">
                  {plan.held.map((clip, index) => (
                    <li key={`${clip.match_index}-${index}`}>
                      {heldLine(clip.match_index, clip.reasons, clip.severity)}{" "}
                      <span className="mono dim">
                        {boundOrDash(clip.start)}–{boundOrDash(clip.end)}
                      </span>
                    </li>
                  ))}
                </ul>
              ) : null}
              {plan.held_report !== "" ? (
                <pre className="export__text mono">{plan.held_report}</pre>
              ) : null}
            </div>
          ) : null}

          {plan.skipped.length > 0 ? (
            <div className="export__block">
              <h4 className="card__heading">Skipped</h4>
              <ul className="export__report">
                {plan.skipped.map((clip, index) => (
                  <li key={`${clip.match_index}-${index}`}>
                    {`Match ${clip.match_index}: ${clip.reason}`}{" "}
                    <span className="mono dim">
                      {boundOrDash(clip.start)}–{boundOrDash(clip.end)}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {plan.unplaced_play.length > 0 ? (
            <div className="export__block">
              <h4 className="card__heading">Unplaced play</h4>
              <ul className="export__report">
                {plan.unplaced_play.map((gap, index) => (
                  <li key={`${gap.start}-${gap.end}-${index}`}>
                    <span className="mono dim">
                      {formatElapsed(gap.start)}–{formatElapsed(gap.end)}
                    </span>
                    {` ${formatSpan(gap.seconds)}`}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </>
      ) : null}

      {job !== null ? (
        <div className="export__block">
          <h4 className="card__heading">Job</h4>
          <div className="row">
            <span className={pillClass(job.state)}>{job.state}</span>
            <span className="status grow" role="status">
              {progressLine(job)}
            </span>
          </div>
          {polling ? (
            <div
              className="export__bar"
              role="progressbar"
              aria-label="Export progress"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={percentOf(job)}
              aria-valuetext={progressLine(job)}
            >
              <span className="export__fill" style={{ width: `${percentOf(job)}%` }} />
            </div>
          ) : null}
          {logLines.length > 0 ? (
            <ul className="export__log mono" aria-label="Job log">
              {logLines.map((line, index) => (
                <li key={`${index}-${line}`}>{line}</li>
              ))}
            </ul>
          ) : null}
          {logLines.length > 0 && job.log_truncated ? (
            <p className="dim">The oldest lines were dropped from the server&rsquo;s log.</p>
          ) : null}
          <div className="row">
            {polling ? (
              <button
                type="button"
                className="btn danger"
                onClick={() => void cancelJob()}
                disabled={job.cancel_requested}
              >
                {job.cancel_requested ? "Cancel requested" : "Cancel"}
              </button>
            ) : null}
            {error !== null && job !== null ? (
              <button
                type="button"
                className="btn ghost"
                // Offered while a live job's timer has just been killed by a failed read, not only
                // after the job stopped: the cycle that fails does not schedule another, so without
                // this control a lost read mid-export would leave the operator watching a stale
                // progress bar with no way back to the lane.
                onClick={() => {
                  setError(null);
                  setAttempt((value) => value + 1);
                }}
              >
                Check status
              </button>
            ) : null}
          </div>
        </div>
      ) : null}

      {result !== null ? (
        <div className="export__block">
          <h4 className="card__heading">Result</h4>
          <div className="row">
            <span className={result.status === "complete" ? "pill ok" : "pill"}>
              {result.status}
            </span>
            <span className="status grow" role="status">
              {result.metadata_only
                ? `${result.counts.metadata_written} of ${result.counts.clips_planned} sidecar sets written`
                : `${result.counts.clips_written} of ${result.counts.clips_planned} clips cut`}
              {` · ${result.counts.held} held · ${result.counts.skipped} skipped`}
            </span>
          </div>
          <p className="status">
            {result.manifest.written
              ? `${result.manifest.name} written · ${result.manifest.entries} entries · ${result.manifest.held} held · ${result.manifest.unplaced_intervals} unplaced gaps`
              : `${result.manifest.name} was not written`}
          </p>
          {result.clips.length > 0 ? (
            <div className="tablewrap export__table">
              <table aria-label="What this export wrote">
                <thead>
                  <tr>
                    <th scope="col">#</th>
                    <th scope="col">Clip</th>
                    <th scope="col">Footage</th>
                    <th scope="col">Metadata</th>
                  </tr>
                </thead>
                <tbody>
                  {result.clips.map((clip) => (
                    <tr key={`${clip.match_index}-${clip.clip_name}`}>
                      <td>{clip.match_index}</td>
                      <td className="mono">{clip.clip_name}</td>
                      <td>{clip.cut ? "cut" : "not cut"}</td>
                      <td>{clip.metadata_written ? "written" : "not written"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : null}
          {result.incomplete.incomplete ? (
            <div className="export__incomplete" role="alert">
              <p>
                {result.incomplete.reason === null
                  ? "The export did not finish."
                  : INCOMPLETE_HEADLINE[result.incomplete.reason]}
              </p>
              {result.incomplete.detail !== null ? (
                <p className="export__failure mono">{result.incomplete.detail}</p>
              ) : null}
              <p>
                {result.incomplete.clips_not_started === 0
                  ? "Every clip had been started."
                  : `${result.incomplete.clips_not_started} clips were never started.`}
              </p>
              {result.error !== null ? (
                <p className="export__failure mono">{`${result.error.code}: ${result.error.message}`}</p>
              ) : null}
              <button type="button" className="btn primary" onClick={replan}>
                {metadataOnly ? "Retry metadata" : "Retry export"}
              </button>
            </div>
          ) : null}
        </div>
      ) : null}

      <div className="row">
        {job === null ? (
          <>
            <button
              type="button"
              className="btn primary grow"
              onClick={() => void confirmExport()}
              disabled={!canConfirm}
            >
              {plan === null
                ? metadataOnly
                  ? "Generate metadata"
                  : "Export clips"
                : confirmLabel(metadataOnly, plan)}
            </button>
            <button
              type="button"
              className="btn ghost"
              onClick={onDismiss}
              disabled={submitting}
            >
              Cancel
            </button>
          </>
        ) : (
          <button
            type="button"
            className="btn grow"
            onClick={onDismiss}
            disabled={busy}
            title={busy ? "The export is still running." : undefined}
          >
            Close
          </button>
        )}
      </div>
    </section>
  );
}

/** The job record's own fraction, as a whole percentage. Unmeasured work shows an empty bar. */
function percentOf(job: JobView): number {
  const fraction = job.progress.fraction;
  if (fraction === null || !Number.isFinite(fraction)) {
    return 0;
  }
  return Math.round(Math.min(1, Math.max(0, fraction)) * 100);
}
