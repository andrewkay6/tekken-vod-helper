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
*/

import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
} from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import {
  type EditorApi,
  type EditorCommand,
  type CommandFields,
  type Grant,
  type ProjectEnvelope,
  type ProjectMatch,
  type RecoveryAction,
  type Root,
} from "./api";
import { attachElementVideo, type VideoAdapter, type VideoAdapterFactory } from "./video";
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

const DETAIL_LABELS: Record<DetailField, string> = {
  player1: "Player 1",
  player2: "Player 2",
  character1: "Character 1",
  character2: "Character 2",
  round_name: "Round name",
  notes: "Notes",
};

/** What the keyboard leaves alone: text a user is typing, and rows that take Enter/Space. */
const TYPED_TARGET = "input, textarea, select, [contenteditable]:not([contenteditable='false'])";

/** What the browser activates on Space, so this screen must not play at the same time. */
const ACTIVATED_TARGET = "button, a[href], [role='button'], summary, tr[tabindex]";

/** Which revision of which project this browser last saw saved, kept across a reload. */
const SAVED_PREFIX = "tvh:editor:saved:";

/** A pick the operator is making: a project file, a video, or somewhere to save. */
type PickerKind = "project" | "video" | "save";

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

export function Editor({ api, createVideoAdapter }: EditorProps) {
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
  pickerRef.current = picker;
  if (createVideoAdapter) {
    factoryRef.current = createVideoAdapter;
  }

  const recoveryHeading = useId();
  const projectHeading = useId();
  const timelineHeading = useId();
  const detailsHeading = useId();
  const pickerHeading = useId();
  const fieldIds = useId();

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

  const markStart = useCallback(async () => {
    await runCommand("mark_start", { start: playheadSeconds() });
  }, [playheadSeconds, runCommand]);

  const setEnd = useCallback(async () => {
    const matchId = selectedRef.current;
    if (matchId === null) {
      return;
    }
    await runCommand("set_end", { match_id: matchId, end: playheadSeconds() });
  }, [playheadSeconds, runCommand]);

  const clearEnd = useCallback(async () => {
    const matchId = selectedRef.current;
    if (matchId === null) {
      return;
    }
    await runCommand("set_end", { match_id: matchId, end: null });
  }, [runCommand]);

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
      if (event.key === "m" || event.key === "M") {
        event.preventDefault();
        void markStart();
        return;
      }
      if (event.key === "e" || event.key === "E") {
        event.preventDefault();
        void setEnd();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [markStart, moveSelection, nudge, setEnd, togglePlay]);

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

  const openPicker = useCallback(
    async (kind: PickerKind) => {
      setPicker(kind);
      setActionError(null);
      setNotice(null);
      setPath("");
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
          setMedia(granted);
          setPlaying(false);
          setPlayhead(0);
          setLength(0);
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
    [api, closePicker, commit, handleFailure, path, rootId],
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

  /** The element the granted recording plays in, wrapped once for the whole page. */
  const attachVideo = useCallback((element: HTMLVideoElement | null) => {
    if (element === null) {
      adapterRef.current = null;
      return;
    }
    const adapter = factoryRef.current(element);
    adapter.subscribe((event) => {
      if (event.kind === "time") {
        setPlayhead(event.currentTime);
      } else {
        setLength(event.duration);
      }
    });
    adapterRef.current = adapter;
    setPlaying(!adapter.paused());
  }, []);

  const matches = envelope?.matches ?? [];
  const heldId = draft?.matchId ?? selected;
  const selectedMatch = matches.find((match) => match.match_id === heldId) ?? null;
  const formValues = draft?.values ?? (selectedMatch === null ? null : valuesOf(selectedMatch));
  const missingMedia = envelope?.missing_media ?? [];

  if (startup === "loading") {
    return (
      <div className="editor">
        <p className="editor__status" role="status">
          Opening your project…
        </p>
      </div>
    );
  }

  return (
    <div className="editor">
      {startupError !== null ? (
        <ErrorNotice error={startupError} onRetry={retryStartup} />
      ) : null}
      {prompt ? (
        <section className="editor__panel editor__panel--recovery" aria-labelledby={recoveryHeading}>
          <h3 className="editor__heading" id={recoveryHeading}>
            Unsaved work was found
          </h3>
          <p className="editor__text">
            A copy of unsaved work is waiting on this machine. Nothing is lost by leaving
            this alone.
          </p>
          <div className="editor__buttons">
            <button type="button" className="button" onClick={() => void runRecovery("accept")}>
              Restore it
            </button>
            <button
              type="button"
              className="button button--secondary"
              onClick={() => void runRecovery("dismiss")}
            >
              Keep current project
            </button>
            <button
              type="button"
              className="button button--danger"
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
        <div className="editor__panel editor__panel--conflict" role="alert">
          <p className="editor__text">This project changed in another window.</p>
          <div className="editor__buttons">
            <button
              type="button"
              className="button"
              onClick={() => void reloadAfterConflict()}
            >
              Reload project
            </button>
            {conflict.reloaded && conflict.draftMatchId !== null ? (
              <button
                type="button"
                className="button button--secondary"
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
        <div className="editor__confirm">
          <p className="editor__text">{confirmation.text}</p>
          <div className="editor__buttons">
            <button
              type="button"
              className="button button--danger"
              onClick={() => void confirmation.onConfirm()}
            >
              {confirmation.confirmLabel}
            </button>
            <button
              type="button"
              className="button button--secondary"
              onClick={() => setConfirmation(null)}
            >
              Cancel
            </button>
          </div>
        </div>
      ) : null}
      {notice !== null ? (
        <p className="editor__notice" role="status">
          {notice}
        </p>
      ) : null}

      <section className="editor__panel" aria-labelledby={projectHeading}>
        <h3 className="editor__heading" id={projectHeading}>
          Project
        </h3>
        <div className="editor__buttons">
          <button
            type="button"
            className="button button--secondary"
            onClick={() => void openPicker("project")}
          >
            Open project…
          </button>
          <button
            type="button"
            className="button button--secondary"
            onClick={() => void openPicker("video")}
          >
            Open video…
          </button>
          {envelope !== null ? (
            <button type="button" className="button" onClick={() => void saveProject()}>
              Save
            </button>
          ) : null}
        </div>
        {envelope === null ? (
          <p className="editor__status">No project is open.</p>
        ) : (
          <>
            <p className="editor__status">
              {envelope.state.event_name === ""
                ? "This project has no event name."
                : `Event: ${envelope.state.event_name}`}
            </p>
            {dirty ? (
              <p className="editor__dirty" role="status">
                Unsaved changes
              </p>
            ) : null}
            {missingMedia.length > 0 ? (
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
          </>
        )}
        {picker !== null ? (
          <form className="editor__picker" onSubmit={(event) => void submitPicker(event)}>
            <h4 className="editor__heading editor__heading--minor" id={pickerHeading}>
              {picker === "project"
                ? "Open a project"
                : picker === "video"
                  ? "Open a video"
                  : "Save this project"}
            </h4>
            {roots.length === 0 ? (
              <p className="editor__text">
                No folders are shared with the app. Start the server with --allowed-root DIR.
              </p>
            ) : (
              <>
                <div className="editor__field">
                  <label className="editor__label" htmlFor={`${fieldIds}-root`}>
                    Shared folder
                  </label>
                  <select
                    id={`${fieldIds}-root`}
                    className="editor__input"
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
                <div className="editor__field">
                  <label className="editor__label" htmlFor={`${fieldIds}-path`}>
                    {picker === "project"
                      ? "Path to the project file"
                      : picker === "video"
                        ? "Path to the video file"
                        : "Path to save to"}
                  </label>
                  <input
                    id={`${fieldIds}-path`}
                    className="editor__input"
                    type="text"
                    value={path}
                    autoComplete="off"
                    onChange={(event) => setPath(event.target.value)}
                  />
                </div>
                <div className="editor__buttons">
                  <button type="submit" className="button">
                    {picker === "project"
                      ? "Open file"
                      : picker === "video"
                        ? "Play file"
                        : "Save file"}
                  </button>
                  <button type="button" className="button button--secondary" onClick={closePicker}>
                    Cancel
                  </button>
                </div>
              </>
            )}
          </form>
        ) : null}
      </section>

      <section className="editor__panel" aria-labelledby={timelineHeading}>
        <h3 className="editor__heading" id={timelineHeading}>
          Timeline
        </h3>
        <video
          ref={attachVideo}
          className="editor__video"
          preload="metadata"
          src={media === null ? undefined : api.mediaUrl(media.grant_id)}
        />
        <p className="editor__playhead">
          {formatElapsed(playhead)}
          {length > 0 ? ` of ${formatElapsed(length)}` : ""}
        </p>
        <p className="editor__status">
          {media === null ? "No video is open." : `Loaded: ${media.name}`}
        </p>
        <div className="editor__buttons">
          <button type="button" className="button button--secondary" onClick={togglePlay}>
            {playing ? "Pause" : "Play"}
          </button>
          <button type="button" className="button" onClick={() => void markStart()}>
            Mark start
          </button>
          <button
            type="button"
            className="button button--secondary"
            onClick={() => void setEnd()}
            disabled={selectedMatch === null}
          >
            Set end
          </button>
          <button
            type="button"
            className="button button--secondary"
            onClick={() => void clearEnd()}
            disabled={selectedMatch === null}
          >
            Clear end
          </button>
          <button
            type="button"
            className="button button--secondary"
            onClick={() => void swapPlayers()}
            disabled={selectedMatch === null}
          >
            Swap players
          </button>
          <button
            type="button"
            className="button button--danger"
            onClick={deleteMatch}
            disabled={selectedMatch === null}
          >
            Delete match
          </button>
        </div>
        <div className="editor__table">
          <table className="matches">
            <caption className="matches__caption">Matches in this project</caption>
            <thead>
              <tr>
                <th scope="col">Start</th>
                <th scope="col">End</th>
                <th scope="col">Player 1</th>
                <th scope="col">Player 2</th>
                <th scope="col">Round</th>
              </tr>
            </thead>
            <tbody>
              {matches.map((match) => {
                const isSelected = match.match_id === heldId;
                return (
                  <tr
                    key={match.match_id}
                    tabIndex={0}
                    aria-selected={isSelected ? "true" : "false"}
                    className={isSelected ? "matches__row matches__row--selected" : "matches__row"}
                    onClick={() => void chooseMatch(match.match_id)}
                    onKeyDown={(event) => {
                      // Only a key the row itself was given: Enter and Space belong to whatever
                      // control inside the row has focus, whose activation this must not cancel.
                      if (event.target !== event.currentTarget) {
                        return;
                      }
                      if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
                        event.preventDefault();
                        void chooseMatch(match.match_id);
                      }
                    }}
                  >
                    <td>
                      <button
                        type="button"
                        className="matches__time"
                        onClick={(event) => {
                          event.stopPropagation();
                          seekPlayhead(match.start);
                          void chooseMatch(match.match_id);
                        }}
                      >
                        {formatElapsed(match.start)}
                      </button>
                    </td>
                    <td>{match.end === null ? "Open" : formatElapsed(match.end)}</td>
                    <td>{match.player1}</td>
                    <td>{match.player2}</td>
                    <td>{match.round_name}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
        {selectedMatch !== null && formValues !== null ? (
          <div className="editor__details">
            <h4 className="editor__heading editor__heading--minor" id={detailsHeading}>
              Match details
            </h4>
            <div className="editor__fields">
              {DETAIL_FIELDS.map((field) => (
                <div className="editor__field" key={field}>
                  <label className="editor__label" htmlFor={`${fieldIds}-${field}`}>
                    {DETAIL_LABELS[field]}
                  </label>
                  {field === "notes" ? (
                    <textarea
                      id={`${fieldIds}-${field}`}
                      name={field}
                      className="editor__input"
                      rows={2}
                      value={formValues[field]}
                      onChange={(event) => editDetail(field, event.target.value, selectedMatch)}
                    />
                  ) : (
                    <input
                      id={`${fieldIds}-${field}`}
                      name={field}
                      className="editor__input"
                      type="text"
                      value={formValues[field]}
                      onChange={(event) => editDetail(field, event.target.value, selectedMatch)}
                    />
                  )}
                </div>
              ))}
            </div>
            <div className="editor__buttons">
              <button type="button" className="button" onClick={() => void applyDraft()}>
                Apply
              </button>
            </div>
          </div>
        ) : null}
        <details className="editor__shortcuts">
          <summary>Keyboard shortcuts</summary>
          <ul className="editor__shortcut-list">
            <li>
              <kbd>Space</kbd> plays and pauses.
            </li>
            <li>
              <kbd>Left</kbd> and <kbd>Right</kbd> seek 5 seconds; with <kbd>Shift</kbd>, 1 second.
            </li>
            <li>
              <kbd>M</kbd> marks a start at the playhead.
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
      </section>
    </div>
  );
}
