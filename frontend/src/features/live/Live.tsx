/** Overlay Control: the listener, the scoreboard it serves, and the OBS endpoint.

  This is the `#overlay` window of `prototypes/desktop-mockups/mockups.html` over packet 18a's
  routes, and the legacy Tk live panel in `tekken_vod_helper/app.py`, which is where the control
  names come from. Three rules shape the file.

  **The server holds the scoreboard, one revision at a time.** The screen reads
  `GET /api/v1/overlay` for what the overlay is serving and every write carries that revision, so
  a stale view is refused rather than published over. A write is answered with the normalized
  snapshot the service actually published, and this screen adopts it and puts the form back on it:
  the trimmed names, the accent colour and the opacity the overlay will show are the server's
  answer and not a local guess.

  **Typing publishes, as the legacy app did.** The Tk app re-published the overlay 120 ms after any
  scoreboard field changed; this screen does it after `AUTO_PUBLISH_MS` (faster). The form is not
  rewritten by those answers, so a trailing space being typed survives the server's trimming.
  `Apply & Publish` still publishes at once. Every write is queued behind the one in flight, and
  the buttons first send any typing still waiting, so `Capture Match` and `Swap` act on what is
  on stream.

  **A secret is never read back.** The OBS password reaches this screen only as `has_password`. A
  blank password field sends no `password` key at all, so saving the endpoint keeps the saved
  credential; removing it is a separate, deliberate action that sends `""`.
*/

import { useCallback, useEffect, useId, useRef, useState, type ChangeEvent, type SyntheticEvent } from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { onOverlayChange } from "../../overlaySync";
import { onToggleAdvancedData, openWindow, setAdvancedData } from "../../windows";
import {
  type LiveApi,
  type ObsCheckView,
  type ObsSettingsView,
  type ObsUpdateRequest,
  type OverlayAppliedView,
  type OverlayApplyRequest,
  type OverlayStateView,
  type OverlayStatusView,
} from "./api";
import "./live.css";

/** The scoreboard as this screen holds it: the listener, what it serves, the revision. */
interface Board {
  status: OverlayStatusView;
  overlay: OverlayStateView;
  character1: string;
  character2: string;
  revision: number;
}

/** The form's own fields. Scores stay text so the service stays their only parser. */
interface Draft {
  description: string;
  subtitle: string;
  p1name: string;
  p2name: string;
  p1score: string;
  p2score: string;
  character1: string;
  character2: string;
}

/** The OBS card's fields, with the password's third state held beside the text. */
interface ObsDraft {
  host: string;
  port: string;
  password: string;
  clearPassword: boolean;
}

const PORT_MIN = 1;
const PORT_MAX = 65535;

/** The two codes packet 16 answers a refused start with, in the operator's words. */
const START_ERROR_TEXT: Record<string, string> = {
  overlay_port_conflict:
    "Another program already holds this port. Free it and start the listener again.",
  overlay_start_failed: "The overlay listener could not be started. Try again, or check the server log.",
};

/** Packet 09's code for "no project", which every route of this family answers the same way. */
const NO_PROJECT_CODE = "save_path_required";

/** What one machine code means for the listener, or the code itself when it is a new one. */
function startErrorText(code: string): string {
  return START_ERROR_TEXT[code] ?? `The overlay listener could not be started (${code}).`;
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "live_failed",
    message: "The overlay screen could not finish that.",
    retryable: true,
  });
}

/** The one failure this screen answers with its own card instead of a message. */
function isConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409 && error.code === "revision_conflict";
}

function isNoProject(error: unknown): boolean {
  return error instanceof ApiError && error.status === 422 && error.code === NO_PROJECT_CODE;
}

/** How long after the last keystroke the scoreboard is published (the legacy app used 120 ms). */
export const AUTO_PUBLISH_MS = 50;

function draftOf(board: Board): Draft {
  return {
    description: board.overlay.description,
    subtitle: board.overlay.subtitle,
    p1name: board.overlay.p1name,
    p2name: board.overlay.p2name,
    p1score: String(board.overlay.p1score),
    p2score: String(board.overlay.p2score),
    character1: board.character1,
    character2: board.character2,
  };
}

function obsDraftOf(settings: ObsSettingsView): ObsDraft {
  return { host: settings.host, port: String(settings.port), password: "", clearPassword: false };
}

/**
 * The scoreboard the service holds, with this form's edits merged into it.
 *
 * `PUT /api/v1/overlay` replaces the whole snapshot, so the fields this window does not draw —
 * the two countries, the two teams, the font, the accent colour and the opacity — ride along from
 * the last read. Sent as absent they would fall back to the service's defaults, and a scoreboard
 * would lose something the operator never touched.
 */
function snapshotRequest(board: Board, draft: Draft, expectedRevision: number): OverlayApplyRequest {
  return {
    expected_revision: expectedRevision,
    description: draft.description,
    subtitle: draft.subtitle,
    p1name: draft.p1name,
    p1country: board.overlay.p1country,
    p1score: draft.p1score,
    p1team: board.overlay.p1team,
    p2name: draft.p2name,
    p2country: board.overlay.p2country,
    p2score: draft.p2score,
    p2team: board.overlay.p2team,
    font: board.overlay.font,
    accent_color: board.overlay.accent_color,
    opacity: board.overlay.opacity,
    character1: draft.character1,
    character2: draft.character2,
  };
}

/** A port as the route takes it: a whole number in range, or `null` for "not usable text". */
function parsePort(value: string): number | null {
  const text = value.trim();
  if (!/^\d+$/.test(text)) {
    return null;
  }
  const port = Number(text);
  return port >= PORT_MIN && port <= PORT_MAX ? port : null;
}

export interface LiveProps {
  api: LiveApi;
}

export function Live({ api }: LiveProps) {
  const [board, setBoard] = useState<Board | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [obs, setObs] = useState<ObsSettingsView | null>(null);
  const [obsDraft, setObsDraft] = useState<ObsDraft | null>(null);
  const [obsCheck, setObsCheck] = useState<ObsCheckView | null>(null);
  const [phase, setPhase] = useState<"loading" | "ready" | "failed">("loading");
  const [loadError, setLoadError] = useState<ApiError | null>(null);
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState(0);
  // The Technical Settings disclosure. In a browser this is the section's own business and the
  // state below is all there is to it; in the shell it is half of one state the View menu's
  // "Show Advanced Data" checkbox shares, which is what the sync below keeps in step.
  const [technical, setTechnical] = useState(false);
  const [manualEdit, setManualEdit] = useState(false);
  /** The last value the shell and this page agreed on, so neither echoes the other's change. */
  const technicalSyncRef = useRef(false);

  // The writes read the board as it is when the click lands rather than as it was when the
  // handler was built, and an adopted answer has to be visible to the next handler in the tick
  // that adopted it.
  const boardRef = useRef<Board | null>(null);
  const draftRef = useRef<Draft | null>(null);
  const obsRef = useRef<ObsSettingsView | null>(null);
  const busyRef = useRef(false);
  const chainRef = useRef<Promise<unknown>>(Promise.resolve());
  const autoTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  draftRef.current = draft;

  const listenerHeading = useId();
  const scoreboardHeading = useId();
  const obsHeading = useId();
  const fieldIds = useId();

  /** Adopts an answer's scoreboard and puts the form back on what the service published. */
  const commitApplied = useCallback((answer: OverlayAppliedView) => {
    const current = boardRef.current;
    if (current === null) {
      return;
    }
    const next: Board = {
      status: current.status,
      overlay: answer.overlay,
      character1: answer.character1,
      character2: answer.character2,
      revision: answer.revision,
    };
    boardRef.current = next;
    setBoard(next);
    setDraft(draftOf(next));
  }, []);

  /** Moves the revision without touching the scoreboard: a write that changed no snapshot. */
  const commitRevision = useCallback((revision: number) => {
    const current = boardRef.current;
    if (current === null || current.revision === revision) {
      return;
    }
    const next: Board = { ...current, revision };
    boardRef.current = next;
    setBoard(next);
  }, []);

  const handleFailure = useCallback((error: unknown) => {
    const apiError = asApiError(error);
    if (isConflict(apiError)) {
      setConflict(true);
      setActionError(null);
      return;
    }
    setActionError(apiError);
    setConflict(false);
  }, []);

  /**
   * One write, at the revision this screen is looking at, queued behind the one in flight.
   *
   * Queued rather than refused, so a typed change and a click both land, each at the revision
   * the write before it answered with. `quiet` is the auto-publish: it leaves the form enabled
   * and the notice alone, and keeps a refusal to itself unless it is a conflict, the way the
   * legacy auto-apply ignored a half-typed field.
   */
  const run = useCallback(
    <T,>(
      action: (revision: number) => Promise<T>,
      quiet = false,
    ): Promise<T | null> => {
      const next = chainRef.current.then(async () => {
        const current = boardRef.current;
        if (current === null) {
          return null;
        }
        busyRef.current = true;
        if (!quiet) {
          setBusy(true);
          setActionError(null);
          setNotice(null);
        }
        try {
          return await action(current.revision);
        } catch (error) {
          if (!quiet || isConflict(asApiError(error))) {
            handleFailure(error);
          }
          return null;
        } finally {
          busyRef.current = false;
          if (!quiet) {
            setBusy(false);
          }
        }
      });
      chainRef.current = next.catch(() => undefined);
      return next;
    },
    [handleFailure],
  );

  /** Publishes what is typed now, adopting the answer everywhere but the form being typed in. */
  const autoPublish = useCallback(async () => {
    const applied = await run((revision) => {
      const held = boardRef.current;
      const form = draftRef.current;
      if (held === null || form === null) {
        return Promise.resolve(null);
      }
      return api.applyOverlay(snapshotRequest(held, form, revision));
    }, true);
    if (applied === null) {
      return;
    }
    const current = boardRef.current;
    if (current === null) {
      return;
    }
    const next: Board = {
      status: current.status,
      overlay: applied.overlay,
      character1: applied.character1,
      character2: applied.character2,
      revision: applied.revision,
    };
    boardRef.current = next;
    setBoard(next);
  }, [api, run]);

  const scheduleAutoPublish = useCallback(() => {
    if (autoTimerRef.current !== null) {
      clearTimeout(autoTimerRef.current);
    }
    autoTimerRef.current = setTimeout(() => {
      autoTimerRef.current = null;
      void autoPublish();
    }, AUTO_PUBLISH_MS);
  }, [autoPublish]);

  /** Sends typing still waiting on its timer, so the next write queues behind it. */
  const flushAutoPublish = useCallback(() => {
    if (autoTimerRef.current === null) {
      return;
    }
    clearTimeout(autoTimerRef.current);
    autoTimerRef.current = null;
    void autoPublish();
  }, [autoPublish]);

  useEffect(
    () => () => {
      if (autoTimerRef.current !== null) {
        clearTimeout(autoTimerRef.current);
      }
    },
    [],
  );

  /**
   * The two reads that open the screen.
   *
   * The overlay half is the screen, so a refusal there is the whole screen's failure. The OBS
   * half is one card, so a refusal there is that card's message and a retry, and an operator can
   * still run a scoreboard on a machine whose OBS is closed.
   */
  useEffect(() => {
    let active = true;
    setPhase("loading");
    setLoadError(null);
    void (async () => {
      const [overlayResult, obsResult] = await Promise.allSettled([
        api.overlay(),
        api.obsSettings(),
      ]);
      if (!active) {
        return;
      }
      if (overlayResult.status === "rejected") {
        setLoadError(asApiError(overlayResult.reason));
        setPhase("failed");
        return;
      }
      const next: Board = {
        status: overlayResult.value.status,
        overlay: overlayResult.value.overlay,
        character1: overlayResult.value.character1,
        character2: overlayResult.value.character2,
        revision: overlayResult.value.revision,
      };
      boardRef.current = next;
      setBoard(next);
      setDraft(draftOf(next));
      if (obsResult.status === "fulfilled") {
        obsRef.current = obsResult.value.obs;
        setObs(obsResult.value.obs);
        setObsDraft(obsDraftOf(obsResult.value.obs));
        commitRevision(obsResult.value.revision);
      } else {
        const error = asApiError(obsResult.reason);
        obsRef.current = null;
        setObs(null);
        setObsDraft(null);
        setActionError(error);
        setConflict(isConflict(error));
      }
      setPhase("ready");
    })();
    return () => {
      active = false;
    };
  }, [api, attempt, commitRevision]);

  const retryLoad = useCallback(() => {
    setConflict(false);
    setActionError(null);
    setNotice(null);
    setAttempt((value) => value + 1);
  }, []);

  /** Re-reads after a refused write, which is the only way out of a conflict. */
  const reload = retryLoad;

  /**
   * Another window (the Bracket Picker) published a scoreboard: show it, as the legacy app's
   * single shared form did. Skipped while this screen is mid-write, whose own answer wins.
   */
  useEffect(
    () =>
      onOverlayChange(() => {
        if (busyRef.current) {
          return;
        }
        void api.overlay().then(
          (answer) => {
            const current = boardRef.current;
            if (current === null || busyRef.current) {
              return;
            }
            const next: Board = {
              status: answer.status,
              overlay: answer.overlay,
              character1: answer.character1,
              character2: answer.character2,
              revision: answer.revision,
            };
            boardRef.current = next;
            setBoard(next);
            setDraft(draftOf(next));
            setConflict(false);
          },
          () => {},
        );
      }),
    [api],
  );

  /** Starts the listener. A refused start is a 200 with a code, so it is not an error path. */
  const startListener = useCallback(async () => {
    const answer = await run((revision) => api.startOverlay(revision));
    if (answer === null) {
      return;
    }
    const current = boardRef.current;
    if (current !== null) {
      const next: Board = { ...current, status: answer.status, revision: answer.revision };
      boardRef.current = next;
      setBoard(next);
    }
    setNotice(
      answer.status.running
        ? `The overlay listener is running on port ${answer.status.port}.`
        : answer.status.error === null
          ? "The overlay listener is not running."
          : startErrorText(answer.status.error),
    );
  }, [api, run]);

  /**
   * The legacy app starts the overlay listener when it opens, with no button for it, so this
   * screen starts it once on opening when it is not already running. A start that failed before
   * is left for the operator, whose warning above the scoreboard says why.
   */
  const autoStartedRef = useRef(false);
  useEffect(() => {
    if (phase !== "ready" || autoStartedRef.current) {
      return;
    }
    const current = boardRef.current;
    if (current === null) {
      return;
    }
    autoStartedRef.current = true;
    if (!current.status.running && current.status.error === null) {
      void startListener();
    }
  }, [phase, startListener]);

  const stopListener = useCallback(async () => {
    const answer = await run((revision) => api.stopOverlay(revision));
    if (answer === null) {
      return;
    }
    const current = boardRef.current;
    if (current !== null) {
      const next: Board = { ...current, status: answer.status, revision: answer.revision };
      boardRef.current = next;
      setBoard(next);
    }
    setNotice("The overlay listener is stopped.");
  }, [api, run]);

  /** Trades the two sides as the route answers it. */
  const swapPlayers = useCallback(async () => {
    flushAutoPublish();
    const form = draftRef.current;
    const applied = await run((revision) =>
      api.swapPlayers({
        expected_revision: revision,
        character1: form?.character1 ?? "",
        character2: form?.character2 ?? "",
      }),
    );
    if (applied === null) {
      return;
    }
    commitApplied(applied);
    setNotice("The two sides were swapped.");
  }, [api, commitApplied, flushAutoPublish, run]);

  const resetScores = useCallback(async () => {
    flushAutoPublish();
    const applied = await run((revision) => api.resetScores({ expected_revision: revision }));
    if (applied === null) {
      return;
    }
    commitApplied(applied);
    setNotice("Both scores were reset to zero.");
  }, [api, commitApplied, flushAutoPublish, run]);

  /** Open Bracket Picker…: the shell's second window, or a browser window shaped like it. */
  const openBracketPicker = useCallback(() => {
    openWindow("bracket-picker");
  }, []);

  /**
   * Tells the shell where the disclosure stands, once per change.
   *
   * The value is compared against the last one the two sides agreed on, so a change the menu
   * made does not come back as a report of itself, and a report of a value the shell already
   * holds is not sent twice.
   */
  const reportTechnical = useCallback((open: boolean) => {
    if (technicalSyncRef.current === open) {
      return;
    }
    technicalSyncRef.current = open;
    setAdvancedData(open);
  }, []);

  /**
   * The shell's View menu drives this section, and a fresh load tells the shell the section is
   * collapsed, so the checkbox and the disclosure cannot disagree across a reload. With no shell
   * there is nothing to listen to and nothing to tell, and the section is the page's own.
   */
  useEffect(() => {
    const stop = onToggleAdvancedData((shown) => {
      technicalSyncRef.current = shown;
      setTechnical(shown);
    });
    if (stop === null) {
      return;
    }
    technicalSyncRef.current = false;
    setAdvancedData(false);
    return stop;
  }, []);

  const handleTechnicalToggle = useCallback(
    (event: SyntheticEvent<HTMLDetailsElement>) => {
      const open = event.currentTarget.open;
      setTechnical(open);
      reportTechnical(open);
    },
    [reportTechnical],
  );

  const editObsHost = useCallback((event: ChangeEvent<HTMLInputElement>) => {
    setObsDraft((held) => (held === null ? held : { ...held, host: event.target.value }));
  }, []);

  const editObsPort = useCallback((event: ChangeEvent<HTMLInputElement>) => {
    setObsDraft((held) => (held === null ? held : { ...held, port: event.target.value }));
  }, []);

  /** Typing a password and asking to remove the saved one cannot both be true. */
  const editObsPassword = useCallback((event: ChangeEvent<HTMLInputElement>) => {
    setObsDraft((held) =>
      held === null ? held : { ...held, password: event.target.value, clearPassword: false },
    );
  }, []);

  const askClearPassword = useCallback(() => {
    setObsDraft((held) => (held === null ? held : { ...held, password: "", clearPassword: true }));
  }, []);

  /**
   * Saves the endpoint, offering only what changed.
   *
   * An untouched field leaves the document rather than being sent as its own current value,
   * because "absent means keep" is the route's rule — and a blank password field is exactly the
   * difference between keeping a credential and wiping it.
   */
  const saveObs = useCallback(async () => {
    const settings = obsRef.current;
    const form = obsDraft;
    if (settings === null || form === null) {
      return;
    }
    const host = form.host.trim();
    const port = parsePort(form.port);
    if (port === null) {
      setActionError(
        new ApiError({
          status: 422,
          code: "invalid_obs_port",
          message: `The OBS port must be a whole number from ${PORT_MIN} to ${PORT_MAX}.`,
        }),
      );
      return;
    }
    const offered: ObsUpdateRequest = { expected_revision: 0 };
    if (host !== "" && host !== settings.host) {
      offered.host = host;
    }
    if (port !== settings.port) {
      offered.port = port;
    }
    if (form.password !== "") {
      offered.password = form.password;
    } else if (form.clearPassword) {
      offered.password = "";
    }
    const answer = await run((revision) => api.saveObsSettings({ ...offered, expected_revision: revision }));
    if (answer === null) {
      return;
    }
    obsRef.current = answer.obs;
    setObs(answer.obs);
    setObsDraft(obsDraftOf(answer.obs));
    commitRevision(answer.revision);
    setNotice(
      offered.password === undefined
        ? "The OBS endpoint was saved. The saved password was left alone."
        : offered.password === ""
          ? "The OBS endpoint was saved and the stored password was removed."
          : "The OBS endpoint and its password were saved.",
    );
  }, [api, commitRevision, obsDraft, run]);

  /** Asks OBS how it is doing, with the endpoint the project already holds. */
  const checkObs = useCallback(async () => {
    const answer = await run((revision) => api.checkObs({ expected_revision: revision }));
    if (answer === null) {
      return;
    }
    setObsCheck(answer);
    commitRevision(answer.revision);
  }, [api, commitRevision, run]);

  const copyUrl = useCallback(async () => {
    const url = boardRef.current?.status.url ?? "";
    if (url === "") {
      return;
    }
    try {
      await navigator.clipboard.writeText(url);
      setNotice("The browser-source URL was copied.");
    } catch {
      setNotice("Nothing was copied. Select the address and copy it yourself.");
    }
  }, []);

  const editField = useCallback(
    (field: keyof Draft) => (event: ChangeEvent<HTMLInputElement>) => {
      setDraft((held) => {
        const next = held === null ? held : { ...held, [field]: event.target.value };
        draftRef.current = next;
        return next;
      });
      scheduleAutoPublish();
    },
    [scheduleAutoPublish],
  );

  /** The score stepper, which is the form's only arithmetic and never goes below nil. */
  const stepScore = useCallback((field: "p1score" | "p2score", delta: number) => {
    setDraft((held) => {
      if (held === null) {
        return held;
      }
      const value = Number.parseInt(held[field], 10);
      const stepped = Math.max(0, (Number.isFinite(value) ? value : 0) + delta);
      const next = { ...held, [field]: String(stepped) };
      draftRef.current = next;
      return next;
    });
    scheduleAutoPublish();
  }, [scheduleAutoPublish]);

  if (phase === "loading") {
    return (
      <div className="live">
        <p className="status" role="status">
          Opening Overlay Control…
        </p>
      </div>
    );
  }

  if (phase === "failed") {
    const error = asApiError(loadError);
    return (
      <div className="live">
        {isNoProject(error) ? (
          <NoProjectCard onRetry={retryLoad} />
        ) : (
          <ErrorNotice error={error} heading="Overlay Control could not load" onRetry={retryLoad} alwaysRetry />
        )}
      </div>
    );
  }

  const shown = board as Board;
  const form = draft as Draft;
  const running = shown.status.running;
  const url = shown.status.url ?? "";

  return (
    <div className="live">
      <div className="live__top">
        <div className="live__status">
          <p className="live__pill status">
            <span className={running ? "dot" : "dot off"} />
            {running ? `Overlay live on :${shown.status.port}` : "Overlay listener stopped"}
          </p>
          <p className="live__pill status">
            <span className={obsCheck?.connected ? "dot" : "dot off"} />
            {obsCheck === null
              ? "OBS not checked"
              : obsCheck.connected
                ? "OBS connected"
                : "OBS not connected"}
          </p>
        </div>
        <button
          type="button"
          className="btn primary live__picker-cta"
          onClick={openBracketPicker}
          disabled={busy}
        >
          Open Bracket Picker…
        </button>
      </div>

      {actionError !== null || conflict || notice !== null ? (
        <div className="live__alerts">
          {isNoProject(actionError) ? (
            <NoProjectCard onRetry={retryLoad} />
          ) : actionError !== null ? (
            <ErrorNotice error={actionError} onRetry={retryLoad} />
          ) : null}
          {conflict ? (
            <div className="card live__conflict" role="alert">
              <p>
                Another window changed this project, so nothing here is written until it is read
                again.
              </p>
              <div className="row">
                <button type="button" className="btn primary" onClick={reload}>
                  Reload Overlay Control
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

      {!running && shown.status.error !== null ? (
        <p className="live__warning" role="alert">
          {startErrorText(shown.status.error)}
          <code className="live__code">{shown.status.error}</code>
        </p>
      ) : null}

      <div className="live__preview" aria-hidden="true">
        <div className="live__preview-bar">
          <div className="live__preview-side live__preview-side--p1">
            <span className="live__preview-name">{form.p1name || "Player 1"}</span>
            <span className="live__preview-score">{form.p1score || "0"}</span>
          </div>
          <span className="live__preview-round">{form.subtitle || "Match"}</span>
          <div className="live__preview-side live__preview-side--p2">
            <span className="live__preview-name">{form.p2name || "Player 2"}</span>
            <span className="live__preview-score">{form.p2score || "0"}</span>
          </div>
        </div>
        {form.description ? <div className="live__preview-event">{form.description}</div> : null}
      </div>

      <section className="live__board" aria-labelledby={scoreboardHeading}>
        <h2 className="live__sr-heading" id={scoreboardHeading}>
          Scoreboard
        </h2>

        <div className="live__versus">
          <div className="live__player live__player--p1">
            <label className="live__side-label live__side-label--p1" htmlFor={`${fieldIds}-p1name`}>
              P1
            </label>
            <input
              id={`${fieldIds}-p1name`}
              className={manualEdit ? "live__inline-name live__inline-name--editable" : "live__inline-name"}
              type="text"
              value={form.p1name}
              onChange={editField("p1name")}
              placeholder="Player 1"
              readOnly={!manualEdit}
              disabled={busy}
            />
            <div className="live__score">
              <button
                type="button"
                className="live__step"
                aria-label="Decrease P1 score"
                onClick={() => stepScore("p1score", -1)}
                disabled={busy}
              >
                −
              </button>
              <input
                className="live__score-value mono"
                type="text"
                inputMode="numeric"
                aria-label="P1 score"
                value={form.p1score}
                onChange={editField("p1score")}
                disabled={busy}
              />
              <button
                type="button"
                className="live__step live__step--plus"
                aria-label="Increase P1 score"
                onClick={() => stepScore("p1score", 1)}
                disabled={busy}
              >
                +
              </button>
            </div>
          </div>

          <div className="live__swap-col">
            <button
              type="button"
              className="live__swap-btn"
              onClick={() => void swapPlayers()}
              disabled={busy}
              title="Swap Players"
              aria-label="⇄ Swap Players"
            >
              ⇄
            </button>
          </div>

          <div className="live__player live__player--p2">
            <label className="live__side-label live__side-label--p2" htmlFor={`${fieldIds}-p2name`}>
              P2
            </label>
            <input
              id={`${fieldIds}-p2name`}
              className={manualEdit ? "live__inline-name live__inline-name--editable" : "live__inline-name"}
              type="text"
              value={form.p2name}
              onChange={editField("p2name")}
              placeholder="Player 2"
              readOnly={!manualEdit}
              disabled={busy}
            />
            <div className="live__score">
              <button
                type="button"
                className="live__step"
                aria-label="Decrease P2 score"
                onClick={() => stepScore("p2score", -1)}
                disabled={busy}
              >
                −
              </button>
              <input
                className="live__score-value mono"
                type="text"
                inputMode="numeric"
                aria-label="P2 score"
                value={form.p2score}
                onChange={editField("p2score")}
                disabled={busy}
              />
              <button
                type="button"
                className="live__step live__step--plus"
                aria-label="Increase P2 score"
                onClick={() => stepScore("p2score", 1)}
                disabled={busy}
              >
                +
              </button>
            </div>
          </div>
        </div>

        <div className="live__meta-bar">
          <div className="live__meta-field">
            <label className="l" htmlFor={`${fieldIds}-description`}>
              Event
            </label>
            <input
              id={`${fieldIds}-description`}
              className={manualEdit ? "live__inline-meta live__inline-meta--editable" : "live__inline-meta"}
              type="text"
              value={form.description}
              onChange={editField("description")}
              readOnly={!manualEdit}
              disabled={busy}
            />
          </div>
          <div className="live__meta-field">
            <label className="l" htmlFor={`${fieldIds}-round`}>
              Round
            </label>
            <input
              id={`${fieldIds}-round`}
              className={manualEdit ? "live__inline-meta live__inline-meta--editable" : "live__inline-meta"}
              type="text"
              value={form.subtitle}
              onChange={editField("subtitle")}
              readOnly={!manualEdit}
              disabled={busy}
            />
          </div>
          <button type="button" className="btn live__reset-btn" onClick={() => void resetScores()} disabled={busy}>
            Reset Scores
          </button>
        </div>
      </section>

      <details
        className="live__technical"
        open={technical}
        onToggle={handleTechnicalToggle}
      >
        <summary className="live__technical-summary">Technical Settings</summary>
        <section className="card live__manual-card">
          <label className="live__toggle-row" htmlFor={`${fieldIds}-manual-edit`}>
            <input
              id={`${fieldIds}-manual-edit`}
              type="checkbox"
              checked={manualEdit}
              onChange={(event) => setManualEdit(event.target.checked)}
            />
            <span>Allow manual player, event, and round edits</span>
          </label>
        </section>
        <section className="card live__listener" aria-labelledby={listenerHeading}>
          <h2 className="card__heading" id={listenerHeading}>
            Overlay listener
          </h2>
          <div className="row">
            <p className="status grow">
              <span className={running ? "dot" : "dot off"} />
              {running
                ? `Running on port ${shown.status.port}`
                : `Stopped, port ${shown.status.port} free`}
            </p>
            <button
              type="button"
              className={running ? "btn" : "btn primary"}
              onClick={() => void startListener()}
              disabled={busy || running}
            >
              Start listener
            </button>
            <button
              type="button"
              className="btn"
              onClick={() => void stopListener()}
              disabled={busy || !running}
            >
              Stop listener
            </button>
          </div>
          <div className="row">
            <label className="l live__label" htmlFor={`${fieldIds}-url`}>
              Browser source
            </label>
            <input
              id={`${fieldIds}-url`}
              className="input mono grow"
              type="text"
              readOnly
              value={url}
              placeholder="Start the listener to get its address"
            />
            <button type="button" className="btn" onClick={() => void copyUrl()} disabled={url === ""}>
              Copy URL
            </button>
          </div>
        </section>
        <section className="card live__obs" aria-labelledby={obsHeading}>
          <h2 className="card__heading" id={obsHeading}>
            OBS WebSocket
          </h2>
          {obs === null || obsDraft === null ? (
            <div className="row">
              <p className="status grow">The OBS endpoint could not be read.</p>
              <button type="button" className="btn ghost" onClick={retryLoad} disabled={busy}>
                Retry
              </button>
            </div>
          ) : (
            <>
              <div className="row">
                <label className="l live__label" htmlFor={`${fieldIds}-host`}>
                  Host
                </label>
                <input
                  id={`${fieldIds}-host`}
                  className="input grow"
                  type="text"
                  value={obsDraft.host}
                  onChange={editObsHost}
                  disabled={busy}
                />
                <label className="l" htmlFor={`${fieldIds}-port`}>
                  Port
                </label>
                <input
                  id={`${fieldIds}-port`}
                  className="input mono live__port"
                  type="text"
                  inputMode="numeric"
                  value={obsDraft.port}
                  onChange={editObsPort}
                  disabled={busy}
                />
              </div>
              <div className="row">
                <label className="l live__label" htmlFor={`${fieldIds}-password`}>
                  Password
                </label>
                <input
                  id={`${fieldIds}-password`}
                  className="input grow"
                  type="password"
                  autoComplete="new-password"
                  value={obsDraft.password}
                  placeholder={obs.has_password ? "Saved — leave blank to keep it" : "No password saved"}
                  onChange={editObsPassword}
                  disabled={busy}
                />
                {obs.has_password ? (
                  <button
                    type="button"
                    className="btn danger"
                    onClick={askClearPassword}
                    disabled={busy || obsDraft.password !== "" || obsDraft.clearPassword}
                  >
                    Remove saved password
                  </button>
                ) : null}
              </div>
              {obsDraft.clearPassword ? (
                <p className="status" role="status">
                  Saving will remove the stored password.
                </p>
              ) : null}
              <div className="row">
                <button type="button" className="btn" onClick={() => void saveObs()} disabled={busy}>
                  Save OBS Settings
                </button>
                <button type="button" className="btn" onClick={() => void checkObs()} disabled={busy}>
                  Test Connection
                </button>
              </div>
              {obsCheck !== null ? (
                <p className="status" role="status">
                  <span className={obsCheck.connected ? "dot" : "dot warn"} />
                  {obsCheck.message}
                  {obsCheck.connected
                    ? ` — ${obsCheck.recording ? `recording${obsCheck.paused ? ", paused" : ""}` : "not recording"}, ${obsCheck.timecode}`
                    : ""}
                </p>
              ) : null}
            </>
          )}
        </section>
      </details>
    </div>
  );
}

/** Packet 09's no-project answer, in the words this window owes an operator. */
function NoProjectCard({ onRetry }: { onRetry: () => void }) {
  return (
    <div className="card live__no-project" role="alert">
      <p>
        Overlay Control could not initialize its session state. Reload to try again.
      </p>
      <div className="row">
        <button type="button" className="btn" onClick={onRetry}>
          Reload Overlay Control
        </button>
      </div>
    </div>
  );
}
