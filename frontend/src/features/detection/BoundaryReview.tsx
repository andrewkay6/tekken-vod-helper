/** The Boundary review tab: start a detection, watch it, decide what it proposed.

  This is the screen packet 22a's four routes were built for. It reads packet 10's job lane and
  packet 22a's proposal document and it writes to the project through exactly one click, which
  is the whole reason the packet exists: between the proposal arriving and the operator pressing
  **Apply Proposals** nothing here touches a match, a revision or a roster. The screen has no
  reference to the project API at all — an accepted proposal is handed to `onProjectChange` as
  the envelope the server answered with, so the editor that owns the project state is the only
  thing that can change it.

  Three rules shape the file.

  **A job is polled, never guessed at.** `GET /jobs/{id}` and `GET /jobs/{id}/log?cursor=` run on
  a timer while the state is `queued` or `running`, and the log cursor this component holds is
  the server's `next_cursor`, so a line is asked for once. When the job turns terminal the
  proposal is read once from the same route that answers a running job. A poll that fails stops
  the timer and says so with a **Check status** button rather than a silent retry loop.

  **Only what the schema carries is drawn.** A proposed row has no confidence and no id, so it
  shows its timestamps, its players, its characters and its `review_flags`; a run's held reasons
  are `review_items`, whose keys differ per type, so each is read field by field rather than
  assumed.

  **A refusal is answered with the server's own words.** `ErrorNotice` carries the message and
  the code; on top of it this screen reads the one detail a client can act on — the
  `current_revision` of a `revision_conflict`, the `fields` of a refused option set — because
  those are the two answers that change what the operator does next.
*/

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import type { Grant, ProjectEnvelope } from "../editor/api";
import {
  type DetectionApi,
  type DetectionOptions,
  type DetectionProposal,
  type JobState,
  type JobView,
  type ProposalMatch,
  jobIsLive,
} from "./api";
import "./boundary-review.css";

/** How often a running job is re-read, in the browser. A test seam, not a setting. */
const DEFAULT_POLL_MS = 1000;

/** The log lines this screen keeps in the DOM: a job may log thousands. */
const MAX_LOG_LINES = 200;

/** The four numeric options this form offers, in the order it shows them. */
const NUMBER_OPTIONS = [
  { key: "interval", label: "Interval" },
  { key: "max_frames", label: "Max frames" },
  { key: "max_requests", label: "Max requests" },
  { key: "max_cache_frames", label: "Max cache frames" },
] as const;

type NumberOption = (typeof NUMBER_OPTIONS)[number]["key"];

/** The option fields as typed text, where an empty box means "not offered". */
type OptionForm = Record<NumberOption, string> & { cache_fine: boolean; temporal: boolean };

const EMPTY_FORM: OptionForm = {
  interval: "",
  max_frames: "",
  max_requests: "",
  max_cache_frames: "",
  cache_fine: false,
  temporal: false,
};

export interface BoundaryReviewProps {
  api: DetectionApi;
  /** The active project, whose revision an Apply has to be built on. */
  project: ProjectEnvelope | null;
  /** The granted recording a run reads, or null when this window has no video open. */
  source: Grant | null;
  /** Moves the editor's playhead, when this screen is embedded in one that can seek. */
  onSeek?: (seconds: number) => void;
  /** Adopts the envelope an accepted Apply answered with. */
  onProjectChange?: (envelope: ProjectEnvelope) => void;
  /** Re-reads the project after a revision conflict refused an Apply. */
  onProjectReload?: () => void;
  pollMs?: number;
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "review_failed",
    message: "Boundary review could not finish that.",
    retryable: true,
  });
}

/** The options this form offers, with every untouched field dropped rather than sent empty. */
function optionsOf(form: OptionForm): DetectionOptions {
  const options: Record<string, unknown> = {};
  for (const { key } of NUMBER_OPTIONS) {
    const text = form[key].trim();
    if (text === "") {
      continue;
    }
    // A value that is not plain digits is still sent: packet 22a owns what an option means and
    // answers a bad one by name, which is a better report than this screen refusing first.
    options[key] = /^\d+$/.test(text) ? Number(text) : text;
  }
  if (form.cache_fine) {
    options.cache_fine = true;
  }
  if (form.temporal) {
    options.temporal = true;
  }
  return options as DetectionOptions;
}

function hasOptions(options: DetectionOptions): boolean {
  return Object.keys(options).length > 0;
}

/** The option names a 422 refused, as the form's own words beside the server's message. */
function refusedFields(error: ApiError): string[] {
  const fields = error.details.fields;
  if (!Array.isArray(fields)) {
    return [];
  }
  return fields
    .map((entry) => {
      if (typeof entry !== "object" || entry === null) {
        return "";
      }
      const { field, type } = entry as Record<string, unknown>;
      if (typeof field !== "string") {
        return "";
      }
      return typeof type === "string" ? `${field} (${type})` : field;
    })
    .filter((entry) => entry !== "");
}

function conflictRevision(error: ApiError): number | null {
  const value = error.details.current_revision;
  return typeof value === "number" ? value : null;
}

/** What a job that has stopped says about itself, next to its own state pill. */
const TERMINAL_LINE: Record<"succeeded" | "failed" | "interrupted" | "cancelled", string> = {
  succeeded: "Finished.",
  failed: "Stopped.",
  interrupted: "Stopped.",
  cancelled: "Cancelled.",
};

/** The job's own line: its phase, and the fraction when anyone measured one.

  A terminal job never claims to be waiting: it has no worker to wait for, and the state beside
  this line already says the run is over.

  Exported for packet 15b: packet 10's record says the same thing about an export as it does about
  a detection, and a second copy of this reading is how two job screens end up disagreeing about
  what `queued` means.
*/
export function progressLine(job: JobView): string {
  if (!jobIsLive(job.state)) {
    return TERMINAL_LINE[job.state];
  }
  const { phase, fraction } = job.progress;
  const measured =
    fraction !== null && Number.isFinite(fraction)
      ? ` ${Math.round(Math.min(1, Math.max(0, fraction)) * 100)}%`
      : "";
  if (phase === null || phase === "") {
    return job.cancel_requested ? "Stopping." : `Waiting for a worker.${measured}`;
  }
  return `${phase}${measured}`;
}

/** The pill class for a lane state, shared with packet 15b for the same reason as above. */
export function pillClass(state: JobState): string {
  if (state === "succeeded") {
    return "pill ok";
  }
  if (state === "failed" || state === "interrupted") {
    return "pill";
  }
  if (state === "cancelled") {
    return "pill";
  }
  return "pill acc";
}

/** A boundary as the matches table shows it: elapsed media time, never a clock.

  Deliberately its own copy of the editor's `formatElapsed` rather than an import: the editor
  renders this panel, so importing back into it would put a cycle between the two screens for
  the sake of eight lines.
*/
function formatBoundary(seconds: number): string {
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

function scalar(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    return String(value);
  }
  if (typeof value === "boolean") {
    return value ? "yes" : "no";
  }
  return "";
}

/** One review item, in the order it reads on screen.

  The keys differ per type — `ambiguous_start` carries a `timestamp`, `too_short` a `start` and
  an `end`, `refinement_stopped` a window — so every field is offered only when present and a
  nested value is dropped rather than stringified.
*/
function heldLine(item: Record<string, unknown>): string[] {
  const parts: string[] = [];
  const type = scalar(item.type);
  if (type !== "") {
    parts.push(type);
  }
  const start = item.start ?? item.timestamp ?? item.window_start;
  const end = item.end ?? item.window_end;
  if (start !== undefined && scalar(start) !== "") {
    const from = Number(start);
    parts.push(Number.isFinite(from) ? formatBoundary(from) : scalar(start));
  }
  if (end !== undefined && scalar(end) !== "") {
    const to = Number(end);
    parts.push(Number.isFinite(to) ? formatBoundary(to) : scalar(end));
  }
  const stage = scalar(item.stage);
  if (stage !== "") {
    parts.push(stage);
  }
  const reason = scalar(item.reason);
  if (reason !== "") {
    parts.push(reason);
  }
  return parts;
}

export function BoundaryReview({
  api,
  project,
  source,
  onSeek,
  onProjectChange,
  onProjectReload,
  pollMs = DEFAULT_POLL_MS,
}: BoundaryReviewProps) {
  const [form, setForm] = useState<OptionForm>(EMPTY_FORM);
  const [job, setJob] = useState<JobView | null>(null);
  const [logLines, setLogLines] = useState<string[]>([]);
  const [proposal, setProposal] = useState<DetectionProposal | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [answering, setAnswering] = useState(false);
  /** Bumped by Check status, which is how a stopped timer is started again. */
  const [attempt, setAttempt] = useState(0);
  const cursorRef = useRef(0);
  /** The job this screen is on, as the last record it accepted. */
  const jobRef = useRef<JobView | null>(null);
  /** Whether any route has already reported this job terminal. */
  const terminalRef = useRef(false);
  /** The job whose proposal has been asked for, so a terminal read happens once. */
  const proposalReadRef = useRef<string | null>(null);

  const jobId = job?.job_id ?? null;
  const polling = job !== null && jobIsLive(job.state);

  /** Adopts a job record, and remembers a terminal one for good. */
  const recordJob = useCallback((next: JobView) => {
    if (!jobIsLive(next.state)) {
      terminalRef.current = true;
    }
    jobRef.current = next;
    setJob(next);
  }, []);

  /**
   * Reads one job's proposal and puts it on screen only while that job is still the one in view.
   *
   * The guard is the job, not a mount flag. This read outlives the poll cycle that caused it —
   * the terminal record it follows tears that cycle down on its way to the render that shows the
   * run's answer — and a dev-runtime remount must not discard a fact about the job the operator
   * is looking at. A failed read clears the marker so the next attempt asks again.
   */
  const readProposal = useCallback(
    async (id: string): Promise<DetectionProposal | null> => {
      try {
        const document = await api.proposal(id);
        if (jobRef.current?.job_id === id) {
          setProposal(document);
        }
        return document;
      } catch (caught) {
        proposalReadRef.current = null;
        if (jobRef.current?.job_id === id) {
          setError(asApiError(caught));
        }
        return null;
      }
    },
    [api],
  );

  /**
   * The timer: one status read and one page of log per cycle, until the job is terminal.
   *
   * The cycle is scheduled rather than run in the effect body so a double mount (the dev
   * runtime's StrictMode pass) cancels a timer that never fired instead of leaving two polling
   * the same job. It stops at the terminal record and reads nothing else: the proposal is another
   * effect, because `setJob(terminal)` ends this one — and this `active` flag — in the same render
   * that starts the read the screen is waiting for.
   */
  useEffect(() => {
    if (jobId === null || !polling) {
      return;
    }
    let active = true;
    let timer = 0;

    const cycle = async () => {
      let next: JobView;
      let page: { lines: string[]; next_cursor: number };
      try {
        const [view, logPage] = await Promise.all([api.job(jobId), api.log(jobId, cursorRef.current)]);
        next = view;
        page = logPage;
      } catch (caught) {
        setError(asApiError(caught));
        return;
      }
      if (!active) {
        return;
      }
      cursorRef.current = page.next_cursor;
      if (page.lines.length > 0) {
        setLogLines((held) => [...held, ...page.lines].slice(-MAX_LOG_LINES));
      }
      // A terminal answer from another route — a Cancel, or the poll that saw the run end first —
      // owns the job's state. A read that left earlier and arrived later never moves it back.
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

  /** The one place a proposal is read: when the job this screen holds stops being live. */
  useEffect(() => {
    if (jobId === null || polling || proposalReadRef.current === jobId) {
      return;
    }
    proposalReadRef.current = jobId;
    void readProposal(jobId);
  }, [attempt, jobId, polling, readProposal]);

  const editOption = useCallback((key: NumberOption, value: string) => {
    setForm((held) => ({ ...held, [key]: value }));
  }, []);

  const startDetection = useCallback(
    async (event: FormEvent) => {
      event.preventDefault();
      if (source === null || project === null || submitting) {
        return;
      }
      setSubmitting(true);
      setError(null);
      setNotice(null);
      const options = optionsOf(form);
      try {
        const queued = await api.submit(source.grant_id, hasOptions(options) ? options : undefined);
        cursorRef.current = 0;
        terminalRef.current = false;
        proposalReadRef.current = null;
        setLogLines([]);
        setProposal(null);
        recordJob(queued);
        setNotice("Detection queued.");
      } catch (caught) {
        setError(asApiError(caught));
      } finally {
        setSubmitting(false);
      }
    },
    [api, form, project, recordJob, source, submitting],
  );

  const cancelJob = useCallback(async () => {
    if (jobId === null) {
      return;
    }
    setError(null);
    try {
      recordJob(await api.cancel(jobId));
      setNotice("Cancellation requested.");
    } catch (caught) {
      setError(asApiError(caught));
    }
  }, [api, jobId, recordJob]);

  const applyProposals = useCallback(async () => {
    if (jobId === null || project === null || answering) {
      return;
    }
    setAnswering(true);
    setError(null);
    try {
      const next = await api.apply(jobId, project.revision);
      onProjectChange?.(next);
      setNotice(`Applied ${next.matches.length} matches at revision ${next.revision}.`);
      await readProposal(jobId);
    } catch (caught) {
      setError(asApiError(caught));
    } finally {
      setAnswering(false);
    }
  }, [answering, api, jobId, onProjectChange, project, readProposal]);

  const rejectProposal = useCallback(async () => {
    if (jobId === null || answering) {
      return;
    }
    setAnswering(true);
    setError(null);
    try {
      setProposal(await api.reject(jobId));
      setNotice("Rejected. Your project was not changed.");
    } catch (caught) {
      setError(asApiError(caught));
    } finally {
      setAnswering(false);
    }
  }, [answering, api, jobId]);

  const refused = error === null ? [] : refusedFields(error);
  const revision = error === null ? null : conflictRevision(error);
  const decided = proposal?.decision ?? null;
  const openProposal = proposal !== null && proposal.status === "complete";
  const canApply =
    openProposal &&
    decided === null &&
    project !== null &&
    (proposal?.matches.length ?? 0) > 0 &&
    !answering;
  const canReject = proposal !== null && decided === null && !polling && !answering;

  return (
    <div className="col grow review">
      {error !== null ? (
        <div className="review__alerts">
          <ErrorNotice error={error} />
          {refused.length > 0 ? (
            <p className="review__refused">
              Refused option: {refused.join(", ")}
            </p>
          ) : null}
          {revision !== null ? (
            <div className="row">
              <span className="muted">
                The project is at revision {revision}. Nothing was applied.
              </span>
              {onProjectReload ? (
                <button type="button" className="btn" onClick={onProjectReload}>
                  Re-read project
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
      {notice !== null ? (
        <p className="status" role="status">
          {notice}
        </p>
      ) : null}

      <section className="card review__start" aria-label="Boundary detection">
        <h3 className="card__heading">Boundary detection</h3>
        <p className="status">
          <span className={source === null ? "dot off" : "dot"} />
          {source === null ? "No video is open." : `Detecting on ${source.name}`}
        </p>
        <form className="col" onSubmit={(event) => void startDetection(event)}>
          <details className="review__options">
            <summary>Budget and cache options</summary>
            {NUMBER_OPTIONS.map(({ key, label }) => (
              <div className="row" key={key}>
                <label className="l" htmlFor={`review-${key}`}>
                  {label}
                </label>
                <input
                  id={`review-${key}`}
                  className="input grow"
                  type="text"
                  inputMode="numeric"
                  value={form[key]}
                  onChange={(event: ChangeEvent<HTMLInputElement>) =>
                    editOption(key, event.target.value)
                  }
                />
              </div>
            ))}
            <div className="row">
              <label className="l review__check" htmlFor="review-cache_fine">
                <input
                  id="review-cache_fine"
                  type="checkbox"
                  checked={form.cache_fine}
                  onChange={(event) =>
                    setForm((held) => ({ ...held, cache_fine: event.target.checked }))
                  }
                />
                Cache fine frames
              </label>
              <label className="l review__check" htmlFor="review-temporal">
                <input
                  id="review-temporal"
                  type="checkbox"
                  checked={form.temporal}
                  onChange={(event) =>
                    setForm((held) => ({ ...held, temporal: event.target.checked }))
                  }
                />
                Temporal refinement
              </label>
            </div>
          </details>
          <div className="row">
            <button
              type="submit"
              className="btn primary grow"
              disabled={source === null || project === null || polling || submitting}
            >
              {job === null ? "Start detection" : "Detect again"}
            </button>
          </div>
        </form>
      </section>

      {job === null ? null : (
        <section className="card review__job" aria-label="Detection job">
          <h3 className="card__heading">Job</h3>
          <div className="row">
            <span className={pillClass(job.state)}>{job.state}</span>
            <span className="status grow" role="status">
              {progressLine(job)}
            </span>
          </div>
          {logLines.length > 0 ? (
            <ul className="review__log mono" aria-label="Job log">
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
            {error !== null ? (
              <button
                type="button"
                className="btn ghost"
                // The report this button answers is the one it is re-reading, so it closes here
                // rather than waiting on a poll that a lost read already proved it cannot make.
                onClick={() => {
                  setError(null);
                  setAttempt((value) => value + 1);
                }}
              >
                Check status
              </button>
            ) : null}
          </div>
        </section>
      )}

      {proposal === null || jobIsLive(proposal.state) ? null : (
        <section className="card review__proposal" aria-label="Proposal">
          <h3 className="card__heading">Proposal</h3>
          <p className="status">
            <span className={openProposal ? "dot" : "dot warn"} />
            {proposal.status === "complete"
              ? `${proposal.matches.length} matches proposed.`
              : proposal.status === "incomplete"
                ? "The run stopped part-way and proposes nothing to apply."
                : proposal.status === "cancelled"
                  ? "The run was cancelled."
                  : "The run failed."}
          </p>
          {proposal.error !== null ? (
            <p className="review__failure mono">{`${proposal.error.code}: ${proposal.error.message}`}</p>
          ) : null}
          {proposal.provenance.source_name !== null || proposal.provenance.model !== null ? (
            <p className="dim">
              {[proposal.provenance.source_name, proposal.provenance.model]
                .filter((entry): entry is string => entry !== null)
                .join(" · ")}
            </p>
          ) : null}
          {decided !== null ? (
            <p className="status">
              <span className="pill ok">{decided.decision}</span>
              {decided.decision === "applied"
                ? "Already applied to this project."
                : "Already rejected. Your project was not changed."}
            </p>
          ) : null}
          {proposal.review_items.length > 0 ? (
            <div className="review__held">
              <h4 className="card__heading">Held for review</h4>
              <ul>
                {proposal.review_items.map((item, index) => (
                  <li key={index}>
                    {heldLine(item).length > 0 ? heldLine(item).join(" · ") : "Review item"}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {openProposal && proposal.matches.length > 0 ? (
            <div className="tablewrap review__table">
              <table aria-label="Proposed matches">
                <thead>
                  <tr>
                    <th scope="col">#</th>
                    <th scope="col">Start</th>
                    <th scope="col">End</th>
                    <th scope="col">Players</th>
                    <th scope="col">Characters</th>
                    <th scope="col">Flags</th>
                  </tr>
                </thead>
                <tbody>
                  {proposal.matches.map((row, index) => (
                    <tr key={`${row.start}-${index}`}>
                      <td>{index + 1}</td>
                      <td>{boundaryCell(row, index, onSeek)}</td>
                      <td className="mono">{row.end === null ? "Open" : formatBoundary(row.end)}</td>
                      <td>{`${row.player1} vs ${row.player2}`}</td>
                      <td>{`${row.character1} / ${row.character2}`}</td>
                      <td>{row.review_flags.join(", ")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : null}
          <div className="row">
            <button
              type="button"
              className="btn primary"
              onClick={() => void applyProposals()}
              disabled={!canApply}
            >
              Apply Proposals
            </button>
            <button
              type="button"
              className="btn ghost"
              onClick={() => void rejectProposal()}
              disabled={!canReject}
            >
              Reject
            </button>
          </div>
        </section>
      )}
    </div>
  );
}

/** One proposed boundary: a seek when a playhead can be moved, plain text when it cannot. */
function boundaryCell(
  row: ProposalMatch,
  index: number,
  onSeek: ((seconds: number) => void) | undefined,
) {
  const text = formatBoundary(row.start);
  if (onSeek === undefined) {
    return <span className="mono">{text}</span>;
  }
  return (
    <button
      type="button"
      className="review__time mono"
      aria-label={`Seek to ${text} for proposal ${index + 1}`}
      onClick={() => onSeek(row.start)}
    >
      {text}
    </button>
  );
}
