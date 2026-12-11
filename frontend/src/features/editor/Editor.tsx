/** The editor screen: a granted recording, the project's matches, and the timeline.

  Everything here is a client of the frozen project API. Three rules shape the whole file.

  **The server holds the truth, one revision at a time.** Every edit goes through
  `POST /api/v1/project/commands` carrying the revision this screen read, and the whole
  envelope comes back, so no local state is ever recomputed into disagreement. A refused
  write changes nothing on the server, and this component keeps nothing of its own that it
  would then have to roll back: the draft survives, the selection survives, the error is shown.

  **A playhead is a number the editor borrows.** Timeline commands take seconds from the
  `VideoAdapter` in `./video`, never from a media element, which is what lets a test drive a
  mark without pretending to play a video.

  **Nothing is repeated for the user.** No path, no credential, no token: the API answers
  presence for paths (`state.paths`, `has_source_path`) and this screen can only show what it
  was sent. Times are elapsed media time, never a clock, because an operator marks a position
  in a recording and a 12-hour time would read as a wall clock.

  The layout is the VOD Editor window of `prototypes/desktop-mockups/mockups.html` (`#vod`) and
  the legacy Tk VOD mode in `tekken_vod_helper/app.py`, which is where the control names come
  from: video over a transport and a marking card on the left, the Matches tab, the table and
  the Selected Match card on the right. The keyboard is 13a's and the shortcut chips on the
  buttons are the keys this screen actually binds, so `S` moves a start, `E` sets an end and
  both `M` and `N` insert a new match.
*/

import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type FormEvent,
} from "react";

import { ApiClient, ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { onOpenVideo, openWindow, type OpenVideoGrant } from "../../windows";
import { BoundaryReview } from "../detection/BoundaryReview";
import { type DetectionApi, HttpDetectionApi, type JobError } from "../detection/api";
import { Export, type ExportMode } from "../export/Export";
import type { ExportApi } from "../export/api";
import {
  type EditorApi,
  type EditorCommand,
  type CommandFields,
  type Grant,
  type PlaybackSourceTimeMapping,
  type PlaybackStateView,
  type PlaybackStatus,
  type PlaybackStrategy,
  type ProjectEnvelope,
  type ProjectMatch,
  type RecoveryAction,
  type Root,
} from "./api";
import { MappedVideoAdapter, attachElementVideo, type VideoAdapter, type VideoAdapterFactory } from "./video";
import "./editor.css";

/** The keys `update_details` may be offered, in the order the form shows them. */
export const DETAIL_FIELDS = [
  "player1",
  "player2",
  "character1",
  "character2",
  "round_name",
  "notes",
] as const;

export type DetailField = (typeof DETAIL_FIELDS)[number];

type DetailValues = Record<DetailField, string>;

/** The field an operator reads on screen, in the words the legacy VOD mode used.

  The two character fields are named for the screen reader only: `#vod` puts a character box
  to the right of each player box and gives neither a label of its own, so an ambiguous "Char"
  would be worse than no visible text at all.
*/
const DETAIL_LABELS: Record<DetailField, string> = {
  player1: "P1",
  player2: "P2",
  character1: "Character 1",
  character2: "Character 2",
  round_name: "Round",
  notes: "Notes",
};

/** Whether the mockup draws this field's name beside the box. */
const VISIBLE_LABEL_FIELDS: readonly DetailField[] = ["player1", "player2", "round_name", "notes"];

/** The sentence every control whose screen this packet does not own carries as a tooltip. */
const NOT_AVAILABLE = "Not available in this build yet.";

/** The three strategies a ready preparation names, in the words the badge shows. */
const STRATEGY_LABELS: Record<PlaybackStrategy, string> = {
  direct: "Direct",
  remux: "Remux",
  proxy: "Proxy",
};

/** How often the state of a queued or running preparation is re-read. A test seam, not a
  setting: the browser asks about once a second, as packet 12b's family expects. */
const DEFAULT_PLAYBACK_POLL_MS = 1000;

/** Whether this family's state is one a preparation is still happening in. */
function isPreparationLive(status: PlaybackStatus): boolean {
  return status === "queued" || status === "running";
}

/** The job packet 10 named in a `job_conflict`, so the waiting view can name what this
  preparation waits behind. Same reading packet 15b's panel gives the same detail. */
function activeJobIdOf(error: ApiError): string | null {
  const value = error.details.active_job_id;
  return typeof value === "string" && value !== "" ? value : null;
}

/** The failed job's own pair, as the one error shape this screen shows failures in.
  The state view arrived over a healthy request, so this is a job outcome rather than a
  request failure; retrying means preparing again, which is what the Retry offers. */
function preparationFailure(error: JobError | null): ApiError {
  if (error !== null) {
    return new ApiError({
      status: 0,
      code: error.code,
      message: error.message,
      retryable: true,
    });
  }
  return new ApiError({
    status: 0,
    code: "playback_failed",
    message: "Playback preparation failed.",
    retryable: true,
  });
}

/** What the keyboard leaves alone: text a user is typing, and rows that take Enter/Space. */
const TYPED_TARGET = "input, textarea, select, [contenteditable]:not([contenteditable='false'])";

/** What the browser activates on Space, so this screen must not play at the same time. */
const ACTIVATED_TARGET = "button, a[href], [role='button'], summary, tr[tabindex]";

/** Which revision of which project this browser last saw saved, kept across a reload. */
const SAVED_PREFIX = "tvh:editor:saved:";

/** A pick the operator is making: a project file, a video, or somewhere to save. */
type PickerKind = "project" | "video" | "save";

/** The right column's two tabs; only Matches has a screen in this build. */
type EditorTab = "matches" | "review";

/** One edit of the marking card's two timestamp fields.

  Only the field the operator actually touched is sent, because a start and an end are two
  commands to a server that has no combined one, and re-writing the field nobody touched would
  buy a revision and a recovery copy for nothing. An end typed empty says "still running", which
  is how `set_end` clears it.
*/
interface TimeEdits {
  matchId: string;
  start: string;
  end: string;
  touchedStart: boolean;
  touchedEnd: boolean;
}

/** The two parts of the conflict screen, and whether this page has reloaded since. */
interface Conflict {
  draftMatchId: string | null;
  reloaded: boolean;
}

/** A local edit of one match's details, held until it is applied or flushed.

  `baseline` is the row as this screen last agreed with the server, not the row as it is now.
  The patch is what the operator changed; comparing what is on screen against a row some other
  window has since moved would turn every field the operator never touched into an edit that
  quietly reverts the other window's work.
*/
interface Draft {
  matchId: string;
  values: DetailValues;
  baseline: DetailValues;
}

/** A yes/no step the operator has to take before a write happens. */
interface Confirmation {
  text: string;
  confirmLabel: string;
  onConfirm: () => void;
}

export interface EditorProps {
  api: EditorApi;
  /** Replaced in tests so that no timeline command depends on JSDOM playback. */
  createVideoAdapter?: VideoAdapterFactory;
  /**
   * The API the Boundary review tab drives.
   *
   * The shell hands one over in `main.tsx`, built on the application's own client, so the tab
   * repeats the session's CSRF token like every other write. Without it this screen builds one
   * for itself, and `ApiClient` reads `GET /session` on the way to its first mutation, so a bare
   * `<Editor api={...}>` still posts authorised — it just pays for a session of its own.
   */
  detectionApi?: DetectionApi;
  /**
   * The API the two export controls drive.
   *
   * Optional for packet 13b's reason, and unlike `detectionApi` it is *not* replaced by a client
   * this screen builds for itself: without one the two controls stay exactly as that packet left
   * them — disabled, carrying the placeholder tooltip, asking for nothing — which is what lets a
   * shell test that wires no export API go on saying nothing about the export screen.
   */
  exportApi?: ExportApi;
  /**
   * How often the state of a queued or running playback preparation is re-read.
   *
   * A test seam, not a setting: the browser asks about once a second, and a check that drives
   * the preparation lifecycle drops it so the timer is a detail rather than a fixture.
   */
  pollMs?: number;
}

/** Elapsed media time as `M:SS` under an hour and `H:MM:SS` past one.

  Never a clock time: these are positions in a recording, and `8:20` is twenty seconds after
  the eighth minute whether that is 8:20 in the morning or not.
*/
export function formatElapsed(seconds: number): string {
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

/** Elapsed media time to the millisecond, as `H:MM:SS.mmm`.

  The mockup's marking card and playhead readout carry millisecond precision, which is what an
  operator needs when two matches start one second apart; the table stays on `formatElapsed`
  because a row is read rather than aimed at. Rounding goes through integer milliseconds so a
  value like `12.9996` can never be written as `12.1000`.
*/
export function formatPrecise(seconds: number): string {
  const whole = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  const millis = Math.round(whole * 1000);
  const total = Math.floor(millis / 1000);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = total % 60;
  const tail = String(millis % 1000).padStart(3, "0");
  return `${hours}:${minutes < 10 ? `0${minutes}` : minutes}:${rest < 10 ? `0${rest}` : rest}.${tail}`;
}

function valuesOf(match: ProjectMatch): DetailValues {
  const values = {} as DetailValues;
  for (const field of DETAIL_FIELDS) {
    values[field] = match[field];
  }
  return values;
}

/** The fields this draft's operator changed: the whole patch, and nothing beside it. */
function changedFields(draft: Draft): CommandFields {
  const fields: Partial<Record<DetailField, string>> = {};
  for (const field of DETAIL_FIELDS) {
    if (draft.values[field] !== draft.baseline[field]) {
      fields[field] = draft.values[field];
    }
  }
  return fields as CommandFields;
}

function isChanged(draft: Draft): boolean {
  return Object.keys(changedFields(draft)).length > 0;
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "editor_failed",
    message: "The editor could not finish that.",
    retryable: true,
  });
}

/** The one failure this screen answers with its own screen rather than a message. */
function isConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409 && error.code === "revision_conflict";
}

function readSavedRevision(projectId: string): number | null {
  try {
    const raw = window.sessionStorage.getItem(SAVED_PREFIX + projectId);
    if (raw === null) {
      return null;
    }
    const value = Number(raw);
    return Number.isInteger(value) ? value : null;
  } catch {
    return null;
  }
}

function writeSavedRevision(projectId: string, revision: number): void {
  try {
    window.sessionStorage.setItem(SAVED_PREFIX + projectId, String(revision));
  } catch {
    // A browser with no session storage still tracks dirtiness for the page it is on.
  }
}

export function Editor({
  api,
  createVideoAdapter,
  detectionApi,
  exportApi,
  pollMs = DEFAULT_PLAYBACK_POLL_MS,
}: EditorProps) {
  const detection = useMemo(
    () => detectionApi ?? new HttpDetectionApi(new ApiClient()),
    [detectionApi],
  );
  const [envelope, setEnvelope] = useState<ProjectEnvelope | null>(null);
  const [startup, setStartup] = useState<"loading" | "done">("loading");
  const [startupError, setStartupError] = useState<ApiError | null>(null);
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [prompt, setPrompt] = useState(false);
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null);
  const [media, setMedia] = useState<Grant | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [dirty, setDirty] = useState(false);
  const [picker, setPicker] = useState<PickerKind | null>(null);
  const [roots, setRoots] = useState<Root[]>([]);
  const [rootId, setRootId] = useState("");
  const [path, setPath] = useState("");
  const [playhead, setPlayhead] = useState(0);
  const [length, setLength] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [tab, setTab] = useState<EditorTab>("matches");
  const [timeEdits, setTimeEdits] = useState<TimeEdits | null>(null);
  /** Which of the two export controls opened the panel, or null while it is shut. */
  const [exportMode, setExportMode] = useState<ExportMode | null>(null);
  /** The preparation of the recording this screen is pointing at, as the family states it. */
  const [playback, setPlayback] = useState<PlaybackStateView | null>(null);
  /** A prepare or state read that failed on its way — distinct from a preparation the
   *  lane itself ended in failure, which lives in `playback`. */
  const [playbackError, setPlaybackError] = useState<ApiError | null>(null);
  /** True while the screen waits behind a job a `job_conflict` named: the state view on
   *  screen is the waiting one, not a job this preparation queued itself. */
  const [playbackWaiting, setPlaybackWaiting] = useState(false);
  /** Bumped by Retry, which is how a failed or cancelled preparation is asked for again. */
  const [playbackAttempt, setPlaybackAttempt] = useState(0);

  // The async paths below read state as it was when they were clicked, which means the
  // current values have to be reachable from outside a render. The refs are what makes a
  // flush that follows an awaited write see the envelope that write returned.
  const envelopeRef = useRef<ProjectEnvelope | null>(null);
  const selectedRef = useRef<string | null>(null);
  const draftRef = useRef<Draft | null>(null);
  const pickerRef = useRef<PickerKind | null>(null);
  const adapterRef = useRef<VideoAdapter | null>(null);
  const factoryRef = useRef<VideoAdapterFactory>(attachElementVideo);
  const busyRef = useRef(false);
  const promptDecided = useRef(false);
  /** The state view on screen, so a cancel or a late answer can tell what it was aimed at. */
  const playbackRef = useRef<PlaybackStateView | null>(null);
  /** The source-time map the timeline reads and seeks through; null until ready. */
  const mappingRef = useRef<PlaybackSourceTimeMapping | null>(null);
  /** The mapping-aware adapter the timeline talks to, once the element exists. */
  const mappedRef = useRef<MappedVideoAdapter | null>(null);
  pickerRef.current = picker;
  if (createVideoAdapter) {
    factoryRef.current = createVideoAdapter;
  }

  const recoveryHeading = useId();
  const projectHeading = useId();
  const detailsHeading = useId();
  const pickerHeading = useId();
  const fieldIds = useId();
  const tabIds = useId();

  const selectMatch = useCallback((matchId: string | null) => {
    selectedRef.current = matchId;
    setSelected(matchId);
  }, []);

  const dropDraft = useCallback(() => {
    draftRef.current = null;
    setDraft(null);
  }, []);

  /** Starts or continues a draft, holding the row it was taken from as its baseline. */
  const editDetail = useCallback((field: DetailField, value: string, row: ProjectMatch) => {
    const held = draftRef.current;
    const draft: Draft =
      held !== null && held.matchId === row.match_id
        ? { ...held, values: { ...held.values, [field]: value } }
        : {
            matchId: row.match_id,
            values: { ...valuesOf(row), [field]: value },
            baseline: valuesOf(row),
          };
    draftRef.current = draft;
    setDraft(draft);
  }, []);

  /**
   * Moves a draft's untouched fields onto the row the server now holds.
   *
   * What the operator typed is kept exactly as typed; everything else follows the row, so an
   * accepted swap here or a change from another window cannot be folded back into this patch as
   * something the operator meant to write.
   */
  const rebaseDraft = useCallback((next: ProjectEnvelope) => {
    const draft = draftRef.current;
    if (draft === null) {
      return;
    }
    const row = next.matches.find((match) => match.match_id === draft.matchId);
    if (row === undefined) {
      return;
    }
    const current = valuesOf(row);
    const values = { ...draft.values };
    const baseline = { ...draft.baseline };
    let moved = false;
    for (const field of DETAIL_FIELDS) {
      if (values[field] === baseline[field] && baseline[field] !== current[field]) {
        values[field] = current[field];
        baseline[field] = current[field];
        moved = true;
      }
    }
    if (moved) {
      const rebased: Draft = { matchId: draft.matchId, values, baseline };
      draftRef.current = rebased;
      setDraft(rebased);
    }
  }, []);

  /**
   * Settles the fields this screen just wrote, keeping anything typed since.
   *
   * A draft *is* the difference between its values and its baseline, so an accepted patch has to
   * move that baseline. Leave it where it was and the next Apply, or the next row the operator
   * selects, resends what the server already holds: a revision and a recovery copy bought by
   * nothing, and an old field riding along into every later edit. Advancing rather than dropping
   * outright also keeps a keystroke made while the write was in flight, which a drop would lose.
   */
  const settleDraft = useCallback(
    (sent: CommandFields) => {
      const draft = draftRef.current;
      if (draft === null) {
        return;
      }
      const baseline = { ...draft.baseline };
      for (const field of DETAIL_FIELDS) {
        if (field in sent) {
          baseline[field] = sent[field] ?? "";
        }
      }
      if (!isChanged({ ...draft, baseline })) {
        dropDraft();
        return;
      }
      const settled: Draft = { ...draft, baseline };
      draftRef.current = settled;
      setDraft(settled);
    },
    [dropDraft],
  );

  /** Adopts an envelope the server just answered with. */
  const commit = useCallback(
    (next: ProjectEnvelope, options: { saved?: boolean } = {}) => {
      const previous = envelopeRef.current;
      envelopeRef.current = next;
      setEnvelope(next);
      if (options.saved || readSavedRevision(next.project_id) === null) {
        writeSavedRevision(next.project_id, next.revision);
      }
      const lastSaved = readSavedRevision(next.project_id);
      setDirty(lastSaved === null ? false : next.revision > lastSaved);
      const selection = selectedRef.current;
      const stale =
        (previous !== null && previous.project_id !== next.project_id) ||
        (selection !== null && !next.matches.some((match) => match.match_id === selection));
      if (stale) {
        // Every runtime id belongs to the session that minted it, so a project swap leaves
        // nothing for a selection or a draft to point at.
        selectMatch(null);
        dropDraft();
        return;
      }
      rebaseDraft(next);
    },
    [dropDraft, rebaseDraft, selectMatch],
  );

  const handleFailure = useCallback((error: unknown) => {
    if (isConflict(error)) {
      const draft$ = draftRef.current;
      setConflict({
        // Only a draft can be reapplied, so only a draft's row decides whether that is offered.
        draftMatchId: draft$ === null ? null : draft$.matchId,
        reloaded: false,
      });
      setActionError(null);
      return;
    }
    setActionError(asApiError(error));
  }, []);

  /**
   * Keeps a copy of the unsaved work, which is never a modal.
   *
   * Ordinary copy failures are a quiet line, because the edit itself is safe in the project and
   * repeating the whole action would be worse than losing the copy. A copy refused because the
   * project moved elsewhere is not that: the screen's view is now stale for every write it
   * makes, so it goes to the conflict screen, which offers a reload and retries nothing.
   */
  const copyRecovery = useCallback(
    async (revision: number) => {
      try {
        commit(await api.recovery("write", revision));
      } catch (error) {
        if (isConflict(error)) {
          handleFailure(error);
          return;
        }
        setNotice(
          `The unsaved-work copy was not written: ${asApiError(error).message} The edits are still in this project.`,
        );
      }
    },
    [api, commit, handleFailure],
  );

  /** One command, at the revision this screen holds, answered with the new envelope.

    `settled` is the patch this call wrote, when it wrote one. It is retired *before* the returned
    envelope is adopted, because adopting rebases the draft onto that row: settle afterwards and a
    keystroke made while the request was in flight is compared against the baseline it had already
    returned to, reads as "never touched", and is silently replaced by the value the server just
    accepted. Settle first and that newer value differs from its new baseline, which is the one
    thing rebase is built to leave alone.
  */
  const runCommand = useCallback(
    async (
      command: EditorCommand,
      fields: CommandFields,
      settled?: CommandFields,
    ): Promise<ProjectEnvelope | null> => {
      const current = envelopeRef.current;
      if (current === null || busyRef.current) {
        return null;
      }
      busyRef.current = true;
      setActionError(null);
      setNotice(null);
      try {
        const next = await api.command(current.revision, command, fields);
        if (settled !== undefined) {
          settleDraft(settled);
        }
        commit(next);
        await copyRecovery(next.revision);
        return envelopeRef.current;
      } catch (error) {
        handleFailure(error);
        return null;
      } finally {
        busyRef.current = false;
      }
    },
    [api, commit, copyRecovery, handleFailure, settleDraft],
  );

  const playheadSeconds = useCallback(() => {
    const adapter = adapterRef.current;
    // With no media element behind it the front of the recording is the only honest answer.
    return adapter === null ? 0 : adapter.currentTime();
  }, []);

  /** Insert New Match, and `M`/`N`: a row opens at the playhead. */
  const markStart = useCallback(async () => {
    await runCommand("mark_start", { start: playheadSeconds() });
  }, [playheadSeconds, runCommand]);

  /** Start Now, and `S`: the selected match begins where the playhead is. */
  const setStartNow = useCallback(async () => {
    const matchId = selectedRef.current;
    if (matchId === null) {
      return;
    }
    await runCommand("set_start", { match_id: matchId, start: playheadSeconds() });
  }, [playheadSeconds, runCommand]);

  /** End Now, and `E`: the selected match ends where the playhead is. */
  const setEnd = useCallback(async () => {
    const matchId = selectedRef.current;
    if (matchId === null) {
      return;
    }
    await runCommand("set_end", { match_id: matchId, end: playheadSeconds() });
  }, [playheadSeconds, runCommand]);

  /**
   * The marking card's Apply, writing whichever timestamp the operator typed.
   *
   * A start and an end are two commands to a server that has no combined one, so the second is
   * only sent once the first was accepted: a refused start leaves the revision where it was, and
   * sending the end on top of that would be a write built on a number this screen no longer holds.
   * An end typed empty is sent as `null`, which is how the row says it is still running.
   */
  const applyTimes = useCallback(async () => {
    const matchId = selectedRef.current;
    const edits = timeEdits;
    if (matchId === null || edits === null || edits.matchId !== matchId) {
      return;
    }
    if (!edits.touchedStart && !edits.touchedEnd) {
      return;
    }
    if (edits.touchedStart && (await runCommand("set_start", { match_id: matchId, start: edits.start })) === null) {
      return;
    }
    if (edits.touchedEnd) {
      const end = edits.end.trim() === "" ? null : edits.end;
      if ((await runCommand("set_end", { match_id: matchId, end })) === null) {
        return;
      }
    }
    // Both fields go back to describing the row the server answered with, so a second Apply
    // sends nothing: the text the operator typed is now what the project holds.
    setTimeEdits(null);
  }, [runCommand, timeEdits]);

  /** One keystroke in the marking card, remembered against the row it was aimed at. */
  const editTime = useCallback((field: "start" | "end", value: string) => {
    const matchId = selectedRef.current;
    if (matchId === null) {
      return;
    }
    setTimeEdits((held) => {
      const row = envelopeRef.current?.matches.find((entry) => entry.match_id === matchId);
      const base: TimeEdits =
        held !== null && held.matchId === matchId
          ? held
          : {
              matchId,
              start: row === undefined ? "" : formatPrecise(row.start),
              end: row === undefined || row.end === null ? "" : formatPrecise(row.end),
              touchedStart: false,
              touchedEnd: false,
            };
      return field === "start"
        ? { ...base, start: value, touchedStart: true }
        : { ...base, end: value, touchedEnd: true };
    });
  }, []);

  /** Open Bracket Picker…: the shell's second window, or a browser window shaped like it. */
  const openBracketPicker = useCallback(() => {
    openWindow("bracket-picker");
  }, []);

  const swapPlayers = useCallback(async () => {
    const matchId = selectedRef.current;
    if (matchId === null) {
      return;
    }
    await runCommand("swap_players", { match_id: matchId });
  }, [runCommand]);

  const deleteMatch = useCallback(() => {
    const matchId = selectedRef.current;
    if (matchId === null) {
      return;
    }
    setConfirmation({
      text: "Delete this match? The row comes out of the timeline.",
      confirmLabel: "Delete the row",
      onConfirm: async () => {
        setConfirmation(null);
        const next = await runCommand("delete_match", { match_id: matchId });
        if (next !== null) {
          selectMatch(null);
        }
      },
    });
  }, [runCommand, selectMatch]);

  /** Writes what the draft changed, then lets the caller move on. */
  const flushDraft = useCallback(async (): Promise<boolean> => {
    const current = envelopeRef.current;
    const draft$ = draftRef.current;
    if (current === null || draft$ === null) {
      return true;
    }
    const match = current.matches.find((entry) => entry.match_id === draft$.matchId);
    if (match === undefined) {
      // The row it was written against is gone, so there is nothing left to flush.
      dropDraft();
      return true;
    }
    if (!isChanged(draft$)) {
      dropDraft();
      return true;
    }
    const fields = changedFields(draft$);
    const next = await runCommand(
      "update_details",
      { match_id: draft$.matchId, ...fields },
      fields,
    );
    return next !== null;
  }, [dropDraft, runCommand]);

  /** Selecting a row is a write-then-move: an unflushed draft goes first, or it is lost. */
  const chooseMatch = useCallback(
    async (matchId: string | null) => {
      if (matchId !== null && matchId === selectedRef.current && draftRef.current === null) {
        return;
      }
      if (!(await flushDraft())) {
        return;
      }
      selectMatch(matchId);
    },
    [flushDraft, selectMatch],
  );

  const applyDraft = useCallback(async () => {
    if (await flushDraft()) {
      setNotice(null);
    }
  }, [flushDraft]);

  const moveSelection = useCallback(
    async (step: number) => {
      const current = envelopeRef.current;
      if (current === null || current.matches.length === 0) {
        return;
      }
      const ids = current.matches.map((match) => match.match_id);
      const held = selectedRef.current;
      const index = held === null ? -1 : ids.indexOf(held);
      const target =
        index === -1
          ? step > 0
            ? 0
            : ids.length - 1
          : Math.min(ids.length - 1, Math.max(0, index + step));
      if (target === index) {
        return;
      }
      if (await flushDraft()) {
        selectMatch(ids[target]);
      }
    },
    [flushDraft, selectMatch],
  );

  const seekPlayhead = useCallback((seconds: number) => {
    const adapter = adapterRef.current;
    if (adapter === null) {
      return;
    }
    adapter.seek(seconds);
    setPlayhead(adapter.currentTime());
  }, []);

  const nudge = useCallback(
    (delta: number) => {
      const adapter = adapterRef.current;
      if (adapter === null) {
        return;
      }
      seekPlayhead(adapter.currentTime() + delta);
    },
    [seekPlayhead],
  );

  const togglePlay = useCallback(() => {
    const adapter = adapterRef.current;
    if (adapter === null) {
      return;
    }
    adapter.togglePlay();
    setPlaying(!adapter.paused());
  }, []);

  /**
   * Adopts a preparation state: the screen's playback view, and — when the preparation
   * is ready — the source-time map every timeline command reads and seeks through.
   */
  const adoptPlayback = useCallback((view: PlaybackStateView) => {
    playbackRef.current = view;
    setPlayback(view);
    setPlaybackWaiting(false);
    if (view.status === "ready") {
      mappingRef.current = view.source_time_mapping;
      mappedRef.current?.setMapping(mappingRef.current);
    }
  }, []);

  /**
   * The preparation of the recording this screen is pointing at, and the reads that keep
   * it current.
   *
   * A grant becomes the media by being granted, and it becomes playable by being prepared:
   * packet 12b's routes answer what the browser can actually play — the original file
   * directly, or a cached remux or proxy artifact — and this effect is the only place the
   * screen learns that. It prepares the new grant, adopts the state it is answered with,
   * and while the preparation is queued or running reads the state about once a second
   * until it ends ready, failed or cancelled.
   *
   * A `409 job_conflict` is not a refusal of this recording: the lane is busy with another
   * job, and packet 12b's submission queues nothing for this grant in that case, so the
   * state route has no record to read and answers `not_prepared` until something prepares
   * the grant. The screen therefore waits by submitting again: each wait tick re-sends the
   * preparation, which the lane answers with the same conflict while it is busy — naming
   * whatever owns it now — and with a queued job the moment it is free, which returns the
   * screen to the ordinary prepare-and-poll cycle. The server's own line is said
   * throughout, and the job it names is never offered a Cancel: packet 15b's rule for a
   * run this screen did not start.
   *
   * Every answer is checked against the view it was asked for, so a media change or an
   * unmount drops late answers instead of pointing the new recording at the old
   * preparation.
   */
  useEffect(() => {
    const playbackApi = api.playback;
    const grantId = media?.grant_id ?? null;
    if (playbackApi === undefined || grantId === null) {
      return;
    }
    let active = true;
    let timer = 0;
    setPlayback(null);
    setPlaybackError(null);
    setPlaybackWaiting(false);
    playbackRef.current = null;
    mappingRef.current = null;
    mappedRef.current?.setMapping(null);

    const schedule = (run: () => Promise<void>) => {
      timer = window.setTimeout(() => void run(), pollMs);
    };

    /** The ordinary cycle: read this grant's state until the preparation ends. */
    const pollState = async () => {
      try {
        const view = await playbackApi.playbackState(grantId);
        if (!active) {
          return;
        }
        adoptPlayback(view);
        if (isPreparationLive(view.status)) {
          schedule(pollState);
        }
      } catch (caught) {
        if (active) {
          setPlaybackError(asApiError(caught));
        }
      }
    };

    /**
     * One submission, and the wait behind a conflicting job. A `job_conflict` names the
     * job that owns the lane and queues nothing for this grant, so the wait is kept by
     * submitting again on each tick: packet 12b's submission is the lane's own answer to
     * "is the lane free yet" — the same conflict while it is busy, and a queued job the
     * moment it is free, which resumes the ordinary cycle above.
     */
    const submitPrepare = async () => {
      try {
        const view = await playbackApi.preparePlayback(grantId);
        if (!active) {
          return;
        }
        adoptPlayback(view);
        if (isPreparationLive(view.status)) {
          schedule(pollState);
        }
      } catch (caught) {
        if (!active) {
          return;
        }
        const error = asApiError(caught);
        if (error.status === 409 && error.code === "job_conflict") {
          // A wait, not a refusal: say the server's own line, hold the job it names as
          // what the preparation waits behind, and submit again on the next tick.
          const waiting: PlaybackStateView = {
            grant_id: grantId,
            status: "queued",
            strategy: null,
            explanation: error.message,
            playback_url: null,
            source_time_mapping: null,
            job_id: activeJobIdOf(error),
            error: null,
          };
          playbackRef.current = waiting;
          setPlayback(waiting);
          setPlaybackWaiting(true);
          schedule(submitPrepare);
          return;
        }
        setPlaybackError(error);
      }
    };

    void submitPrepare();

    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [adoptPlayback, api, media, playbackAttempt, pollMs]);

  /** Stops the job this preparation queued itself, through packet 10's cancel route, and
   *  lets one state read settle the family's view. A job a `job_conflict` named is not
   *  offered here — packet 15b's rule for a run this screen did not start. */
  const cancelPlayback = useCallback(async () => {
    const view = playbackRef.current;
    const playbackApi = api.playback;
    if (view === null || playbackApi === undefined || view.job_id === null) {
      return;
    }
    try {
      await playbackApi.cancelJob(view.job_id);
      if (playbackRef.current !== view) {
        // The media moved on while the cancel was in flight; the late answer is dropped.
        return;
      }
      const next = await playbackApi.playbackState(view.grant_id);
      if (playbackRef.current === view) {
        adoptPlayback(next);
      }
    } catch (caught) {
      if (playbackRef.current === view) {
        setPlaybackError(asApiError(caught));
      }
    }
  }, [adoptPlayback, api]);

  /** Prepares again: the one thing a failed or cancelled preparation offers. */
  const retryPlayback = useCallback(() => {
    setPlaybackAttempt((value) => value + 1);
  }, []);

  /** The row this screen is addressing, or null when nothing is selected. */
  const selectedRow = useCallback(() => {
    const current = envelopeRef.current;
    const matchId = selectedRef.current;
    if (current === null || matchId === null) {
      return null;
    }
    return current.matches.find((entry) => entry.match_id === matchId) ?? null;
  }, []);

  /** Go To Start: the playhead moves to the front of the selected match. */
  const goToStart = useCallback(() => {
    const row = selectedRow();
    if (row !== null) {
      seekPlayhead(row.start);
    }
  }, [seekPlayhead, selectedRow]);

  const runRecovery = useCallback(
    async (action: RecoveryAction) => {
      setConfirmation(null);
      const current = envelopeRef.current;
      try {
        commit(await api.recovery(action, current === null ? undefined : current.revision));
        setPrompt(false);
        setNotice(
          action === "accept"
            ? "The saved copy was loaded. Nothing was written to your project file yet."
            : action === "dismiss"
              ? "The copy was left where it is and will not be offered again."
              : "The copy was deleted.",
        );
      } catch (error) {
        handleFailure(error);
      }
    },
    [api, commit, handleFailure],
  );

  const retryStartup = useCallback(() => {
    setStartupError(null);
    setAttempt((value) => value + 1);
  }, []);

  /** The read that opens the screen, and the only place the recovery prompt is decided. */
  useEffect(() => {
    let active = true;
    setStartup("loading");
    void api
      .project()
      .then((first) => {
        if (!active) {
          return;
        }
        commit(first);
        // Asked once, from what the server said when this page opened: a copy this screen
        // wrote itself is not news to the operator who just made it.
        if (!promptDecided.current) {
          promptDecided.current = true;
          setPrompt(first.recovery.available && !first.recovery.dismissed_copy);
        }
        setStartup("done");
      })
      .catch((error: unknown) => {
        if (active) {
          setStartupError(asApiError(error));
          setStartup("done");
        }
      });
    return () => {
      active = false;
    };
  }, [api, attempt, commit]);

  /** The keyboard, while focus is somewhere this screen owns. */
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target;
      if (!(target instanceof Element) || event.defaultPrevented) {
        return;
      }
      if (event.metaKey || event.ctrlKey || event.altKey) {
        return;
      }
      if (target.closest(TYPED_TARGET)) {
        return;
      }
      const onControl = target.closest(ACTIVATED_TARGET) !== null;
      if (event.key === " " || event.key === "Spacebar") {
        // Space belongs to a focused control; it only ever means play from elsewhere.
        if (onControl) {
          return;
        }
        event.preventDefault();
        togglePlay();
        return;
      }
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        nudge(event.shiftKey ? -1 : -5);
        return;
      }
      if (event.key === "ArrowRight") {
        event.preventDefault();
        nudge(event.shiftKey ? 1 : 5);
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        void moveSelection(-1);
        return;
      }
      if (event.key === "ArrowDown") {
        event.preventDefault();
        void moveSelection(1);
        return;
      }
      if (event.key === "m" || event.key === "M" || event.key === "n" || event.key === "N") {
        // Both keys insert: `M` is the shortcut 13a shipped, `N` is the one the mockup's
        // "Insert New Match" chip shows.
        event.preventDefault();
        void markStart();
        return;
      }
      if (event.key === "s" || event.key === "S") {
        event.preventDefault();
        void setStartNow();
        return;
      }
      if (event.key === "e" || event.key === "E") {
        event.preventDefault();
        void setEnd();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [markStart, moveSelection, nudge, setEnd, setStartNow, togglePlay]);

  useEffect(() => {
    if (!dirty) {
      return;
    }
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  /**
   * Opens one of the picker's forms, with a path already in it when there is one to put.
   *
   * The shell's File → Open Video… picker hands a chosen path to `openPickedFile` below, which
   * opens this same form with that path in the box: the grant route names a shared folder and a
   * path under it, so the pick is a head start on the path, not a grant of its own — the
   * operator confirms the folder, and the existing submit is the only thing that writes.
   */
  const openPicker = useCallback(
    async (kind: PickerKind, initialPath = "") => {
      setPicker(kind);
      setActionError(null);
      setNotice(null);
      setPath(initialPath);
      try {
        const list = await api.roots();
        setRoots(list);
        setRootId(list.length > 0 ? list[0].root_id : "");
      } catch (error) {
        setRoots([]);
        setRootId("");
        setActionError(asApiError(error));
      }
    },
    [api],
  );

  const closePicker = useCallback(() => {
    setPicker(null);
    setPath("");
  }, []);

  /**
   * The media state a granted recording starts the screen's preparation from.
   *
   * The prepare flow above is keyed off `media`, so adopting a grant here is what starts
   * it: the playback state is cleared, the mapping is dropped, and the element that wraps
   * the video is pointed at the new grant by the effect. Both the picker's submit and the
   * shell's native grant arrive here, because both are the same fact: this recording is
   * granted, and the screen should play it.
   */
  const adoptGrantedVideo = useCallback((granted: Grant) => {
    setMedia(granted);
    setPlaying(false);
    setPlayhead(0);
    setLength(0);
    setPlayback(null);
    setPlaybackError(null);
    setPlaybackWaiting(false);
    playbackRef.current = null;
    mappingRef.current = null;
    mappedRef.current?.setMapping(null);
  }, []);

  /**
   * A native grant from the shell's picker, opened directly.
   *
   * The shell asked the backend to grant the exact path its own native picker chose, over
   * the route only the shell may use, so there is no folder to confirm and nothing to
   * type: a video grant becomes this screen's media — the prepare flow starts from it —
   * and a project grant loads through the same route the project form's submit uses. A
   * write in flight is not raced: the grant waits for the operator's next pick, exactly
   * as the picker's own submit waits while a command runs.
   */
  const openGranted = useCallback(
    async (grant: OpenVideoGrant) => {
      if (busyRef.current) {
        return;
      }
      if (grant.kind === "video") {
        setActionError(null);
        setNotice(null);
        adoptGrantedVideo({
          grant_id: grant.grant_id,
          name: grant.name,
          kind: "file",
          size: null,
        });
        return;
      }
      busyRef.current = true;
      setActionError(null);
      setNotice(null);
      try {
        commit(await api.load(grant.grant_id));
        setConflict(null);
        setPrompt(false);
        closePicker();
      } catch (error) {
        handleFailure(error);
      } finally {
        busyRef.current = false;
      }
    },
    [adoptGrantedVideo, api, closePicker, commit, handleFailure],
  );

  /**
   * The shell's File → Open Video… hands a delivery here.
   *
   * A native grant opens the file directly (see `openGranted` above). A path string is
   * the fallback for when the grant could not be made: the pick pre-fills the form exactly
   * as the name pre-fill flow has always done. A project file opens through the project
   * form and anything else through the video form. The fallback pick is an absolute path,
   * and the grant route names a shared folder plus a path *under* it — it refuses an
   * absolute path outright — so what goes in the box is the picked file's name, which is
   * the whole path when the file sits directly under a shared folder and the head start
   * it is when it does not. The notice says what to do with it; the existing submit is the
   * only thing that grants. With no shell there is no message, and the picker stays as it
   * was.
   */
  useEffect(() => {
    const stop = onOpenVideo((message) => {
      if (typeof message !== "string") {
        void openGranted(message);
        return;
      }
      const kind = message.toLowerCase().endsWith(".tvh.json") ? "project" : "video";
      const name = message.split(/[\\/]/).pop() ?? message;
      void openPicker(kind, name);
      setNotice(
        `The desktop picker chose ${name}. The app grants a file by a path under one of its shared folders, so check the folder and the name, then open it.`,
      );
    });
    return stop ?? undefined;
  }, [openGranted, openPicker]);

  const submitPicker = useCallback(
    async (event: FormEvent) => {
      event.preventDefault();
      const kind = pickerRef.current;
      const current = envelopeRef.current;
      if (kind === null) {
        return;
      }
      if (busyRef.current) {
        return;
      }
      busyRef.current = true;
      setActionError(null);
      try {
        const granted = await api.grant(rootId, path);
        if (kind === "video") {
          adoptGrantedVideo(granted);
        } else if (kind === "project") {
          commit(await api.load(granted.grant_id));
          setConflict(null);
          setPrompt(false);
        } else {
          if (current === null) {
            return;
          }
          commit(await api.save(current.revision, granted.grant_id), { saved: true });
        }
        closePicker();
      } catch (error) {
        handleFailure(error);
      } finally {
        busyRef.current = false;
      }
    },
    [adoptGrantedVideo, api, closePicker, commit, handleFailure, path, rootId],
  );

  const saveProject = useCallback(async () => {
    const current = envelopeRef.current;
    if (current === null) {
      return;
    }
    if (!current.has_source_path) {
      // Nowhere to save without being told where, so the operator says where.
      void openPicker("save");
      return;
    }
    if (busyRef.current) {
      return;
    }
    busyRef.current = true;
    setActionError(null);
    try {
      commit(await api.save(current.revision), { saved: true });
      setNotice("Saved.");
    } catch (error) {
      handleFailure(error);
    } finally {
      busyRef.current = false;
    }
  }, [api, commit, handleFailure, openPicker]);

  const reloadAfterConflict = useCallback(async () => {
    try {
      const next = await api.project();
      const draft$ = draftRef.current;
      commit(next);
      const kept = draft$ !== null && next.matches.some((match) => match.match_id === draft$.matchId);
      setConflict(kept && draft$ !== null ? { draftMatchId: draft$.matchId, reloaded: true } : null);
      setNotice("The project was re-read. Nothing you had not saved was sent again.");
    } catch (error) {
      handleFailure(error);
    }
  }, [api, commit, handleFailure]);

  const applyAfterConflict = useCallback(async () => {
    const current = envelopeRef.current;
    const draft$ = draftRef.current;
    if (current === null || draft$ === null) {
      setConflict(null);
      return;
    }
    const match = current.matches.find((entry) => entry.match_id === draft$.matchId);
    if (match === undefined) {
      dropDraft();
      setConflict(null);
      return;
    }
    const fields = changedFields(draft$);
    if (Object.keys(fields).length === 0) {
      dropDraft();
      setConflict(null);
      setNotice("The reloaded project already says that.");
      return;
    }
    // The alert this button belongs to is closed before the resend, not after it. If the resend
    // raises a conflict of its own — its revision refused, or the copy that follows an accepted
    // command found the project moved — that is a different, later fact, and it has to survive.
    setConflict(null);
    await runCommand("update_details", { match_id: draft$.matchId, ...fields }, fields);
  }, [dropDraft, runCommand]);

  /** The element the granted recording plays in, wrapped once for the whole page.
   *
   * What the timeline talks to is the mapping-aware adapter: every command reads and seeks
   * in source seconds, and packet 12b's source-time map — null until the preparation is
   * ready, which is the identity — is applied here, once, so no command knows about it.
   */
  const attachVideo = useCallback((element: HTMLVideoElement | null) => {
    if (element === null) {
      adapterRef.current = null;
      mappedRef.current = null;
      return;
    }
    const mapped = new MappedVideoAdapter(factoryRef.current(element));
    mapped.subscribe((event) => {
      if (event.kind === "time") {
        setPlayhead(event.currentTime);
      } else {
        setLength(event.duration);
      }
    });
    mappedRef.current = mapped;
    adapterRef.current = mapped;
    mapped.setMapping(mappingRef.current);
    setPlaying(!mapped.paused());
  }, []);

  const matches = envelope?.matches ?? [];
  const heldId = draft?.matchId ?? selected;
  const selectedMatch = matches.find((match) => match.match_id === heldId) ?? null;
  const formValues = draft?.values ?? (selectedMatch === null ? null : valuesOf(selectedMatch));
  const missingMedia = envelope?.missing_media ?? [];

  /**
   * Why the two export controls are off, or null when they are on.
   *
   * `has_source_path` is the whole test, because it is the client's copy of the server's: packet 09
   * answers `422 save_path_required` for a workspace holding no project file, and packet 15a's
   * contract gap 1 says an export is offered only for an open, saved project. Reading the flag here
   * rather than letting the click find out is what turns that refusal into a tooltip.
   */
  const exportReason =
    exportApi === undefined
      ? NOT_AVAILABLE
      : envelope === null
        ? "Open a project to export."
        : !envelope.has_source_path
          ? "Save this project to export."
          : null;
  const exportDisabled = exportReason !== null || exportMode !== null;

  /**
   * One box of the Selected Match card, labelled the way `#vod` draws the row it sits in.
   *
   * The two character boxes have no label of their own in the mockup, so they are named for the
   * screen reader alone; the other four take their visible name from `DETAIL_LABELS`, which is
   * what keeps the accessible name and the words on the screen the same words.
   */
  const detailBox = (field: DetailField, className: string, row: ProjectMatch, values: DetailValues) => {
    const visible = VISIBLE_LABEL_FIELDS.includes(field);
    const props = {
      id: `${fieldIds}-${field}`,
      name: field,
      className: `input ${className}`,
      value: values[field],
      "aria-label": visible ? undefined : DETAIL_LABELS[field],
      onChange: (event: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
        editDetail(field, event.target.value, row),
    };
    return field === "notes" ? <textarea rows={1} {...props} /> : <input type="text" {...props} />;
  };

  const lastMatch = matches.at(-1) ?? null;
  // A recording that has not described itself yet is still spanned by the rows on it, which is
  // what makes the bar mean something before the first metadata event lands.
  const span = length > 0 ? length : (lastMatch?.end ?? lastMatch?.start ?? 0);
  const startText =
    timeEdits !== null && selectedMatch !== null && timeEdits.matchId === selectedMatch.match_id
      ? timeEdits.start
      : selectedMatch === null
        ? ""
        : formatPrecise(selectedMatch.start);
  const endText =
    timeEdits !== null && selectedMatch !== null && timeEdits.matchId === selectedMatch.match_id
      ? timeEdits.end
      : selectedMatch === null || selectedMatch.end === null
        ? ""
        : formatPrecise(selectedMatch.end);

  if (startup === "loading") {
    return (
      <div className="editor">
        <p className="status" role="status">
          Opening your project…
        </p>
      </div>
    );
  }

  return (
    <div className="editor">
      {startupError !== null ||
      prompt ||
      conflict !== null ||
      actionError !== null ||
      confirmation !== null ||
      notice !== null ? (
        <div className="editor__alerts">
          {startupError !== null ? (
            <ErrorNotice error={startupError} onRetry={retryStartup} />
          ) : null}
          {prompt ? (
            <section className="card editor__recovery" aria-labelledby={recoveryHeading}>
              <h3 className="card__heading" id={recoveryHeading}>
                Unsaved work was found
              </h3>
              <p className="muted">
                A copy of unsaved work is waiting on this machine. Nothing is lost by leaving
                this alone.
              </p>
              <div className="row">
                <button type="button" className="btn" onClick={() => void runRecovery("accept")}>
                  Restore it
                </button>
                <button
                  type="button"
                  className="btn ghost"
                  onClick={() => void runRecovery("dismiss")}
                >
                  Keep current project
                </button>
                <button
                  type="button"
                  className="btn danger"
                  onClick={() =>
                    setConfirmation({
                      text: "Delete the saved copy? It cannot be brought back.",
                      confirmLabel: "Delete the copy",
                      onConfirm: () => void runRecovery("delete"),
                    })
                  }
                >
                  Discard it
                </button>
              </div>
            </section>
          ) : null}
          {conflict !== null ? (
            <div className="card editor__conflict" role="alert">
              <p>This project changed in another window.</p>
              <div className="row">
                <button type="button" className="btn" onClick={() => void reloadAfterConflict()}>
                  Reload project
                </button>
                {conflict.reloaded && conflict.draftMatchId !== null ? (
                  <button
                    type="button"
                    className="btn ghost"
                    onClick={() => void applyAfterConflict()}
                  >
                    Apply my changes again
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}
          {actionError !== null ? <ErrorNotice error={actionError} /> : null}
          {confirmation !== null ? (
            <div className="card editor__confirm">
              <p>{confirmation.text}</p>
              <div className="row">
                <button
                  type="button"
                  className="btn danger"
                  onClick={() => void confirmation.onConfirm()}
                >
                  {confirmation.confirmLabel}
                </button>
                <button
                  type="button"
                  className="btn ghost"
                  onClick={() => setConfirmation(null)}
                >
                  Cancel
                </button>
              </div>
            </div>
          ) : null}
          {notice !== null ? (
            <p className="status" role="status">
              {notice}
            </p>
          ) : null}
        </div>
      ) : null}

      <div className="editor__columns">
        <div className="editor__left">
          <video
            ref={attachVideo}
            className="editor__video"
            preload="metadata"
            src={
              playback !== null && playback.status === "ready" && playback.playback_url !== null
                ? playback.playback_url
                : undefined
            }
          />

          {media !== null && api.playback !== undefined ? (
            <div className="editor__playback" role="status">
              {playbackError !== null ? (
                <ErrorNotice error={playbackError} alwaysRetry onRetry={retryPlayback} />
              ) : playback === null ? (
                <span className="muted">Preparing playback…</span>
              ) : playback.status === "ready" ? (
                <>
                  <span className="editor__badge" title={playback.explanation}>
                    {STRATEGY_LABELS[playback.strategy ?? "direct"]}
                  </span>
                  {playback.source_time_mapping !== null && playback.source_time_mapping.is_vfr ? (
                    <span className="muted">
                      Frame-exact review uses the original recording.
                    </span>
                  ) : null}
                </>
              ) : isPreparationLive(playback.status) ? (
                <>
                  <span className="muted">{playback.explanation}</span>
                  {playback.job_id !== null && !playbackWaiting ? (
                    <button
                      type="button"
                      className="btn ghost"
                      onClick={() => void cancelPlayback()}
                    >
                      Cancel
                    </button>
                  ) : null}
                </>
              ) : playback.status === "failed" ? (
                <ErrorNotice
                  error={preparationFailure(playback.error)}
                  alwaysRetry
                  onRetry={retryPlayback}
                />
              ) : (
                <>
                  <span className="muted">{playback.explanation}</span>
                  <button type="button" className="btn" onClick={retryPlayback}>
                    Retry
                  </button>
                </>
              )}
            </div>
          ) : null}

          <section className="card editor__transport" aria-label="Playback">
            <div className="timeline" aria-hidden="true">
              <span className="timeline__bar">
                <span className="timeline__track" />
                <span className="timeline__progress" style={{ width: `${percentOf(playhead, span)}%` }} />
                {matches.map((match) => (
                  <span
                    key={match.match_id}
                    className={
                      match.match_id === heldId
                        ? "timeline__segment timeline__segment--selected"
                        : "timeline__segment"
                    }
                    style={{
                      left: `${percentOf(match.start, span)}%`,
                      width: `${percentOf((match.end ?? span) - match.start, span)}%`,
                    }}
                  />
                ))}
                <span className="timeline__playhead" style={{ left: `${percentOf(playhead, span)}%` }} />
              </span>
              <span className="timeline__labels mono dim">
                <span>{formatElapsed(0)}</span>
                <span>{formatElapsed(span)}</span>
              </span>
            </div>
            <div className="row">
              <button
                type="button"
                className="btn icon"
                aria-label="Previous match"
                title="Previous match"
                onClick={() => void moveSelection(-1)}
                disabled={matches.length === 0}
              >
                <svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor" aria-hidden="true">
                  <rect x="2" y="2" width="2" height="10" />
                  <path d="M12 2v10L5 7z" />
                </svg>
              </button>
              <button type="button" className="btn" onClick={() => nudge(-5)}>
                −5s
              </button>
              <button type="button" className="btn primary editor__play" onClick={togglePlay}>
                <span aria-hidden="true">{playing ? "❚❚" : "▶"}</span>{" "}
                {playing ? "Pause" : "Play"}
              </button>
              <button type="button" className="btn" onClick={() => nudge(5)}>
                +5s
              </button>
              <button
                type="button"
                className="btn icon"
                aria-label="Next match"
                title="Next match"
                onClick={() => void moveSelection(1)}
                disabled={matches.length === 0}
              >
                <svg width="14" height="14" viewBox="0 0 14 14" fill="currentColor" aria-hidden="true">
                  <rect x="10" y="2" width="2" height="10" />
                  <path d="M2 2v10l7-5z" />
                </svg>
              </button>
              <div className="mono editor__time">
                {formatPrecise(playhead)}
                {length > 0 ? <span className="dim"> / {formatPrecise(length)}</span> : null}
              </div>
            </div>
          </section>

          <section className="card editor__marking" aria-label="Marking">
            <div className="row">
              <button
                type="button"
                className="btn grow"
                onClick={() => void setStartNow()}
                disabled={selectedMatch === null}
              >
                Start Now<span className="kbd" aria-hidden="true">S</span>
              </button>
              <button
                type="button"
                className="btn grow"
                onClick={() => void setEnd()}
                disabled={selectedMatch === null}
              >
                End Now<span className="kbd" aria-hidden="true">E</span>
              </button>
              <button type="button" className="btn grow" onClick={() => void markStart()}>
                Insert New Match<span className="kbd" aria-hidden="true">N</span>
              </button>
              <button
                type="button"
                className="btn grow"
                onClick={goToStart}
                disabled={selectedMatch === null}
              >
                Go To Start
              </button>
            </div>
            <div className="row">
              <label className="l" htmlFor={`${fieldIds}-start`}>
                Start
              </label>
              <input
                id={`${fieldIds}-start`}
                className="input mono editor__stamp"
                type="text"
                value={startText}
                disabled={selectedMatch === null}
                onChange={(event) => editTime("start", event.target.value)}
              />
              <label className="l" htmlFor={`${fieldIds}-end`}>
                End
              </label>
              <input
                id={`${fieldIds}-end`}
                className="input mono editor__stamp"
                type="text"
                value={endText}
                disabled={selectedMatch === null}
                onChange={(event) => editTime("end", event.target.value)}
              />
              <button
                type="button"
                className="btn"
                onClick={() => void applyTimes()}
                disabled={selectedMatch === null}
              >
                Apply
              </button>
            </div>
          </section>

          <section className="card editor__project" aria-labelledby={projectHeading}>
            <h3 className="card__heading" id={projectHeading}>
              Project
            </h3>
            <div className="row">
              <button
                type="button"
                className="btn ghost"
                onClick={() => void openPicker("project")}
              >
                Open project…
              </button>
              <button
                type="button"
                className="btn ghost"
                onClick={() => void openPicker("video")}
              >
                Open video…
              </button>
              {envelope !== null ? (
                <button type="button" className="btn" onClick={() => void saveProject()}>
                  Save
                </button>
              ) : null}
              {dirty ? (
                <span className="editor__dirty" role="status">
                  Unsaved changes
                </span>
              ) : null}
            </div>
            {envelope === null ? (
              <p className="status">
                <span className="dot off" />
                No project is open.
              </p>
            ) : missingMedia.length > 0 ? (
              <p className="editor__warning">
                Missing media:{" "}
                {missingMedia.map((field, index) => (
                  <span key={field}>
                    {index > 0 ? ", " : ""}
                    <code>{field}</code>
                  </span>
                ))}
              </p>
            ) : null}
            {picker !== null ? (
              <form className="editor__picker" onSubmit={(event) => void submitPicker(event)}>
                <h4 className="card__heading" id={pickerHeading}>
                  {picker === "project"
                    ? "Open a project"
                    : picker === "video"
                      ? "Open a video"
                      : "Save this project"}
                </h4>
                {roots.length === 0 ? (
                  <p className="muted">
                    No folders are shared with the app. Start the server with --allowed-root DIR.
                  </p>
                ) : (
                  <>
                    <div className="row">
                      <label className="l" htmlFor={`${fieldIds}-root`}>
                        Shared folder
                      </label>
                      <select
                        id={`${fieldIds}-root`}
                        className="input grow"
                        value={rootId}
                        onChange={(event) => setRootId(event.target.value)}
                      >
                        {roots.map((root) => (
                          <option key={root.root_id} value={root.root_id}>
                            {root.label}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="row">
                      <label className="l" htmlFor={`${fieldIds}-path`}>
                        {picker === "project"
                          ? "Path to the project file"
                          : picker === "video"
                            ? "Path to the video file"
                            : "Path to save to"}
                      </label>
                      <input
                        id={`${fieldIds}-path`}
                        className="input grow"
                        type="text"
                        value={path}
                        autoComplete="off"
                        onChange={(event) => setPath(event.target.value)}
                      />
                    </div>
                    <div className="row">
                      <button type="submit" className="btn">
                        {picker === "project"
                          ? "Open file"
                          : picker === "video"
                            ? "Play file"
                            : "Save file"}
                      </button>
                      <button type="button" className="btn ghost" onClick={closePicker}>
                        Cancel
                      </button>
                    </div>
                  </>
                )}
              </form>
            ) : null}
          </section>

          <details className="editor__shortcuts">
            <summary>Keyboard shortcuts</summary>
            <ul>
              <li>
                <kbd>Space</kbd> plays and pauses.
              </li>
              <li>
                <kbd>Left</kbd> and <kbd>Right</kbd> seek 5 seconds; with <kbd>Shift</kbd>, 1 second.
              </li>
              <li>
                <kbd>M</kbd> and <kbd>N</kbd> insert a match at the playhead.
              </li>
              <li>
                <kbd>S</kbd> moves the selected match&apos;s start to the playhead.
              </li>
              <li>
                <kbd>E</kbd> sets the end of the selected match at the playhead.
              </li>
              <li>
                <kbd>Up</kbd> and <kbd>Down</kbd> move the selection, applying what you typed
                first.
              </li>
            </ul>
          </details>
        </div>

        <div className="editor__right">
          <div className="tabs" role="tablist" aria-label="Editor panels">
            <button
              type="button"
              role="tab"
              id={`${tabIds}-matches`}
              aria-controls={`${tabIds}-matches-panel`}
              aria-selected={tab === "matches"}
              onClick={() => setTab("matches")}
            >
              Matches
            </button>
            <button
              type="button"
              role="tab"
              id={`${tabIds}-review`}
              aria-controls={`${tabIds}-review-panel`}
              aria-selected={tab === "review"}
              onClick={() => setTab("review")}
            >
              Boundary review
            </button>
          </div>

          {/**
   * Both panels are mounted and one is hidden, because a detection outlives a tab click.
   *
   * Unmounting the review screen on a switch to Matches would drop the job, its log cursor and
   * its proposal, leaving a live run nobody is watching and a lane that answers the next
   * submission with `job_conflict`. The matches panel is also first in the DOM, which is where
   * the table queries look.
  */}
          <>
            <div
              className="col grow editor__matches"
              id={`${tabIds}-matches-panel`}
              role="tabpanel"
              aria-labelledby={`${tabIds}-matches`}
              hidden={tab !== "matches"}
            >
              <div className="row">
                <span className="l">Event</span>
                <div className="input grow">
                  {envelope === null || envelope.state.event_name === ""
                    ? "This project has no event name."
                    : envelope.state.event_name}
                </div>
              </div>

              <p className="status">
                <span className={media === null ? "dot off" : "dot"} />
                {media === null
                  ? "No video is open."
                  : `${media.name} · ${formatElapsed(length)} · ${matches.length} matches`}
              </p>

              <div className="tablewrap editor__table">
                <table className="matches" aria-label="Matches in this project">
                  <thead>
                    <tr>
                      <th scope="col">#</th>
                      <th scope="col">Start</th>
                      <th scope="col">End</th>
                      <th scope="col">Players</th>
                      <th scope="col">Characters</th>
                    </tr>
                  </thead>
                  <tbody>
                    {matches.map((match, index) => {
                      const isSelected = match.match_id === heldId;
                      return (
                        <tr
                          key={match.match_id}
                          tabIndex={0}
                          aria-selected={isSelected ? "true" : "false"}
                          className={isSelected ? "matches__row sel" : "matches__row"}
                          onClick={() => void chooseMatch(match.match_id)}
                          onKeyDown={(event) => {
                            // Only a key the row itself was given: Enter and Space belong to whatever
                            // control inside the row has focus, whose activation this must not cancel.
                            if (event.target !== event.currentTarget) {
                              return;
                            }
                            if (
                              event.key === "Enter" ||
                              event.key === " " ||
                              event.key === "Spacebar"
                            ) {
                              event.preventDefault();
                              void chooseMatch(match.match_id);
                            }
                          }}
                        >
                          <td>{index + 1}</td>
                          <td>
                            <button
                              type="button"
                              className="matches__time mono"
                              onClick={(event) => {
                                event.stopPropagation();
                                seekPlayhead(match.start);
                                void chooseMatch(match.match_id);
                              }}
                            >
                              {formatElapsed(match.start)}
                            </button>
                          </td>
                          <td className="mono">
                            {match.end === null ? "Open" : formatElapsed(match.end)}
                          </td>
                          <td>{`${match.player1} vs ${match.player2}`}</td>
                          <td>{`${match.character1} / ${match.character2}`}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              <section className="card editor__details" aria-labelledby={detailsHeading}>
                <h3 className="card__heading" id={detailsHeading}>
                  Selected Match
                </h3>
                {selectedMatch !== null && formValues !== null ? (
                  <>
                    <div className="row">
                      <label className="l editor__side" htmlFor={`${fieldIds}-player1`}>
                        P1
                      </label>
                      {detailBox("player1", "grow", selectedMatch, formValues)}
                      {detailBox("character1", "editor__char", selectedMatch, formValues)}
                    </div>
                    <div className="row">
                      <label className="l editor__side" htmlFor={`${fieldIds}-player2`}>
                        P2
                      </label>
                      {detailBox("player2", "grow", selectedMatch, formValues)}
                      {detailBox("character2", "editor__char", selectedMatch, formValues)}
                    </div>
                    <div className="row">
                      <label className="l editor__side" htmlFor={`${fieldIds}-round_name`}>
                        Round
                      </label>
                      {detailBox("round_name", "grow", selectedMatch, formValues)}
                      <label className="l" htmlFor={`${fieldIds}-notes`}>
                        Notes
                      </label>
                      {detailBox("notes", "grow", selectedMatch, formValues)}
                    </div>
                    <div className="row">
                      <button type="button" className="btn grow" onClick={openBracketPicker}>
                        Open Bracket Picker…
                      </button>
                      <button
                        type="button"
                        className="btn"
                        onClick={() => void swapPlayers()}
                        disabled={selectedMatch === null}
                      >
                        Swap
                      </button>
                      <button type="button" className="btn" onClick={() => void applyDraft()}>
                        Apply Details
                      </button>
                      <button
                        type="button"
                        className="btn danger"
                        onClick={deleteMatch}
                        disabled={selectedMatch === null}
                      >
                        Delete match
                      </button>
                    </div>
                  </>
                ) : null}
              </section>

              <div className="row editor__export">
                <button
                  type="button"
                  className="btn primary grow"
                  disabled={exportDisabled}
                  title={exportReason ?? undefined}
                  onClick={() => setExportMode("clips")}
                >
                  Export Clips
                </button>
                <button
                  type="button"
                  className="btn"
                  disabled={exportDisabled}
                  title={exportReason ?? undefined}
                  onClick={() => setExportMode("metadata")}
                >
                  Generate Metadata Only
                </button>
              </div>

              {exportApi !== undefined && exportMode !== null ? (
                <Export
                  api={exportApi}
                  project={envelope}
                  mode={exportMode}
                  onDismiss={() => setExportMode(null)}
                  onProjectReload={() => void reloadAfterConflict()}
                />
              ) : null}
            </div>

            <div
              className="col grow editor__review"
              id={`${tabIds}-review-panel`}
              role="tabpanel"
              aria-labelledby={`${tabIds}-review`}
              hidden={tab !== "review"}
            >
              <BoundaryReview
                api={detection}
                project={envelope}
                source={media}
                onSeek={seekPlayhead}
                onProjectChange={(next) => commit(next)}
                onProjectReload={() => void reloadAfterConflict()}
              />
            </div>
          </>
        </div>
      </div>
    </div>
  );
}

/** A position on the timeline bar, as a percentage of the span this screen can see. */
function percentOf(value: number, span: number): number {
  if (!(span > 0) || !Number.isFinite(value)) {
    return 0;
  }
  return Math.min(100, Math.max(0, (value / span) * 100));
}
