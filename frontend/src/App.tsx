import { useCallback, useEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";

import { ApiError, type Capabilities, type Health, type ProjectFeatures, type Session } from "./api/client";
import { ErrorNotice } from "./ErrorNotice";
import { BracketPicker } from "./features/bracket/BracketPicker";
import type { BracketApi } from "./features/bracket/api";
import type { DetectionApi } from "./features/detection/api";
import type { ExportApi } from "./features/export/api";
import { Editor } from "./features/editor/Editor";
import type { EditorApi } from "./features/editor/api";
import { Live } from "./features/live/Live";
import type { LiveApi } from "./features/live/api";
import { Uploads } from "./features/uploads/Uploads";
import type { UploadsApi } from "./features/uploads/api";
import { MatchYouTubeVideoWindow } from "./features/uploads/MatchYouTubeVideoWindow";
import { WindowCloseButton } from "./features/secondary/WindowCloseButton";
import { CharacterPickerWindow } from "./features/windows/CharacterPickerWindow";
import { MatchJsonWindow } from "./features/windows/MatchJsonWindow";
import { RecoverProjectWindow } from "./features/windows/RecoverProjectWindow";
import { SettingsWindow } from "./features/windows/SettingsWindow";
import type { WindowsApi } from "./features/windows/api";
import { type DesktopWindow, windowForPath } from "./windows";

/** Every screen the main window can be, including its startup states. */
const MAIN_WINDOW_TITLE = "KWTekken VOD Helper";

const NOT_AVAILABLE = "Not available in this build yet.";

/** The part of the client the shell needs to start up. */
export interface AppApiClient {
  health(): Promise<Health>;
  session(): Promise<Session>;
  capabilities(): Promise<Capabilities>;
}

export interface AppProps {
  client: AppApiClient;
  /**
   * The editor's own API. Without it the Editor workspace stays the placeholder packet 13a
   * left there, which is what makes a shell test that has no editor say nothing about one.
   */
  editorApi?: EditorApi;
  /**
   * The Overlay Control API, for the same reason as `editorApi`: a shell test that has no live
   * client says nothing about the live screen, and the live screen's tests own that contract.
   */
  liveApi?: LiveApi;
  /**
   * The Bracket Picker's own API, on the editor's seam: without it the secondary window stays
   * the placeholder packet 13b left there, so the shell can be tested with no start.gg in it.
   */
  bracketApi?: BracketApi;
  /**
   * The detection API the VOD Editor's Boundary review tab drives. It is built over the same
   * client as `editorApi` in `main.tsx`, so one session and one CSRF token serve both.
   */
  detectionApi?: DetectionApi;
  /**
   * The export API the VOD Editor's two export controls drive.
   *
   * Wired exactly the way `detectionApi` is — one `ApiClient` in `main.tsx` builds both, so an
   * export's plan and submission repeat the same session's CSRF token as every other write. It is
   * optional for packet 13b's reason: with none the two controls keep the disabled placeholder
   * that packet left there, so a shell test that wires no export API still renders the editor.
   */
  exportApi?: ExportApi;
  /**
   * The API the four utility windows read and write. Without it those routes stay the
   * placeholder packet 13b left on them, for the same reason the editor does: a shell test
   * that wires no integrations is not a test of the integration screens, and it should not
   * have to invent an API to render a title.
   */
  windowsApi?: WindowsApi;
  /**
   * The upload API the Upload Manager mode and its Match YouTube Video window drive.
   *
   * Built over the same `ApiClient` as every other feature seam in `main.tsx`, so a staged edit
   * and a submission repeat the same session's CSRF token and name the same review revision. It
   * is optional for packet 13b's reason: with none `/upload` and its window keep the placeholder
   * that packet left there, so a shell test that wires no upload API says nothing about one.
   */
  uploadsApi?: UploadsApi;
}

/** One screen of the main window. */
interface Workspace {
  id: string;
  path: string;
  /** The heading the screen owns, which is also where focus lands after a navigation. */
  heading: string;
  /** The mode switch's label for this screen, or null when the desktop app reaches it elsewhere. */
  mode: string | null;
  /** The capability flag this screen needs, or null when it has none in this build. */
  feature: keyof ProjectFeatures | null;
  /** Whether this packet has anything to show here. */
  built: boolean;
  placeholder: string;
  /** The VOD Editor is the window, so the mockup gives it no title of its own to draw. */
  headingHidden: boolean;
}

/**
 * The routable screens, in the order the mode switch shows the three it draws.
 *
 * `/export` and `/detection` keep their routes because a desktop operator may still be
 * looking at an address the earlier packets used; the app just does not offer them as modes,
 * because export and boundary review live inside the VOD Editor window.
 */
const WORKSPACES: readonly Workspace[] = [
  {
    id: "live",
    path: "/live",
    heading: "Overlay Control",
    mode: "Overlay",
    feature: null,
    built: true,
    placeholder: "The overlay control panel will appear here.",
    headingHidden: false,
  },
  {
    id: "editor",
    path: "/editor",
    heading: "VOD Editor",
    mode: "VOD Editor",
    feature: "project",
    built: true,
    placeholder: "The match editor will appear here.",
    headingHidden: true,
  },
  {
    id: "upload",
    path: "/upload",
    heading: "Upload Manager",
    mode: "Upload",
    feature: null,
    built: false,
    placeholder: "",
    headingHidden: false,
  },
  {
    id: "export",
    path: "/export",
    heading: "Export",
    mode: null,
    feature: "project",
    built: true,
    placeholder: "Export planning and job control will appear here.",
    headingHidden: false,
  },
  {
    id: "detection",
    path: "/detection",
    heading: "Boundary review",
    mode: null,
    feature: null,
    built: false,
    placeholder: "",
    headingHidden: false,
  },
];

const MODES = WORKSPACES.filter((workspace) => workspace.mode !== null);

/** `/` and anything unknown land on the editor, which is the app's front door. */
const DEFAULT_PATH = "/editor";

type Startup =
  | { kind: "loading" }
  | { kind: "unavailable"; error: ApiError }
  | { kind: "signed-out" }
  | { kind: "error"; error: ApiError }
  | { kind: "ready"; features: ProjectFeatures };

function workspaceFor(path: string): Workspace {
  return WORKSPACES.find((workspace) => workspace.path === path) as Workspace;
}

function normalizePath(path: string): string {
  const desktop = windowForPath(path);
  if (desktop !== undefined) {
    return path;
  }
  return WORKSPACES.some((workspace) => workspace.path === path) ? path : DEFAULT_PATH;
}

function isUnauthenticated(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401 && error.code === "unauthenticated";
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "startup_failed",
    message: "The application could not finish starting.",
    retryable: true,
  });
}

/**
 * Health first, then the session, then what this server can do.
 *
 * The order is the user's: an unreachable server is worth saying before anything else,
 * and an unsigned browser cannot answer any other question. Reading the session here is
 * also what gives the client its CSRF token, so the first mutation does not have to ask.
 */
async function runStartup(client: AppApiClient): Promise<Startup> {
  try {
    await client.health();
  } catch (error) {
    return unavailable(error);
  }
  try {
    await client.session();
  } catch (error) {
    return isUnauthenticated(error) ? { kind: "signed-out" } : unavailable(error);
  }
  try {
    const capabilities = await client.capabilities();
    return { kind: "ready", features: capabilities.features };
  } catch (error) {
    return unavailable(error);
  }
}

/** No answer or a server-side failure is "can't reach"; anything else is a real answer. */
function unavailable(error: unknown): Startup {
  const apiError = asApiError(error);
  if (apiError.status === 0 || apiError.status >= 500) {
    return { kind: "unavailable", error: apiError };
  }
  return { kind: "error", error: apiError };
}

export function App({
  client,
  editorApi,
  liveApi,
  bracketApi,
  detectionApi,
  exportApi,
  windowsApi,
  uploadsApi,
}: AppProps) {
  const [startup, setStartup] = useState<Startup>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);
  const [path, setPath] = useState<string>(() => normalizePath(window.location.pathname));
  const headingRef = useRef<HTMLHeadingElement | null>(null);

  // Focus follows a navigation, never a first paint: an app that grabbed the heading on
  // load would take it from whatever the reader was looking at.
  const focusPending = useRef(false);

  useEffect(() => {
    let active = true;
    setStartup({ kind: "loading" });
    void runStartup(client).then((next) => {
      if (active) {
        setStartup(next);
      }
    });
    return () => {
      active = false;
    };
  }, [client, attempt]);

  // The address bar is the truth about where the user is, so a path the router had to
  // correct is written back rather than left showing something the app ignores.
  useEffect(() => {
    if (window.location.pathname !== path) {
      window.history.replaceState(null, "", path);
    }
  }, [path]);

  // The title is the window's, not the page's: the shell shows it in the title bar and a
  // browser shows it in the tab, and both have to say which of the app's windows this is.
  useEffect(() => {
    document.title = windowForPath(path)?.title ?? MAIN_WINDOW_TITLE;
  }, [path]);

  useEffect(() => {
    const onPopState = () => {
      focusPending.current = true;
      setPath(normalizePath(window.location.pathname));
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  useEffect(() => {
    if (!focusPending.current) {
      return;
    }
    focusPending.current = false;
    headingRef.current?.focus();
  }, [path]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  const navigate = useCallback(
    (nextPath: string) => (event: MouseEvent<HTMLAnchorElement>) => {
      // A modified or non-primary click means "open this somewhere else", which is the
      // browser's decision, not the router's.
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      ) {
        return;
      }
      event.preventDefault();
      if (nextPath === path) {
        return;
      }
      focusPending.current = true;
      window.history.pushState(null, "", nextPath);
      setPath(nextPath);
    },
    [path],
  );

  const desktop = windowForPath(path);
  if (desktop !== undefined) {
    return (
      <DesktopWindowPage
        entry={desktop}
        bracketApi={bracketApi}
        windowsApi={windowsApi}
        uploadsApi={uploadsApi}
      />
    );
  }

  if (startup.kind === "loading") {
    return (
      <main className="screen" role="status">
        Connecting to Tekken VOD Helper…
      </main>
    );
  }

  if (startup.kind === "unavailable") {
    return (
      <main className="screen">
        <ErrorNotice
          error={startup.error}
          heading="Can't reach Tekken VOD Helper"
          headingLevel={1}
          onRetry={retry}
          alwaysRetry
        />
      </main>
    );
  }

  if (startup.kind === "signed-out") {
    return (
      <main className="screen">
        <h1 className="screen__heading">Open the app from its startup link</h1>
        <p className="screen__body">
          The server prints a one-time link when it starts; open that link in this browser to
          connect.
        </p>
        <button type="button" className="btn" onClick={retry}>
          Retry
        </button>
      </main>
    );
  }

  if (startup.kind === "error") {
    return (
      <main className="screen">
        <ErrorNotice
          error={startup.error}
          heading="Tekken VOD Helper could not start"
          headingLevel={1}
          onRetry={retry}
        />
      </main>
    );
  }

  const currentPath = normalizePath(path);
  const workspace = workspaceFor(currentPath);
  const allowed = workspace.feature === null || startup.features[workspace.feature];
  const showPlaceholder = workspace.built && allowed;
  const editor =
    workspace.id === "editor" && editorApi !== undefined && startup.features.project
      ? renderEditor(editorApi, detectionApi, exportApi)
      : null;
  const live = workspace.id === "live" && liveApi !== undefined ? renderLive(liveApi) : null;
  // The Upload Manager brings the whole mode: its actions, its queue and its row editor are the
  // screen, so it takes the panel's edges the way the other two full-window modes do.
  const upload =
    workspace.id === "upload" && uploadsApi !== undefined ? <Uploads api={uploadsApi} /> : null;
  const screen = editor ?? live ?? upload;
  const panelClass =
    editor !== null
      ? "workspace__panel workspace__panel--editor"
      : live !== null
        ? "workspace__panel workspace__panel--live"
        : upload !== null
          ? "workspace__panel workspace__panel--uploads"
          : "workspace__panel";

  return (
    <div className="app">
      <a className="skip-link" href="#tvh-main">
        Skip to content
      </a>
      {/* In the desktop shell the native Mode menu switches modes, as in the legacy app, so the
          page draws no mode bar of its own; a plain browser has no menu and keeps it. */}
      {window.tvhDesktop !== undefined ? null : (
        <header className="menubar">
          <div className="menubar__spacer" />
          <nav className="mode" aria-label="Modes">
            {MODES.map((entry) => (
              <a
                key={entry.id}
                className={entry.path === currentPath ? "mode__item mode__item--current" : "mode__item"}
                href={entry.path}
                onClick={navigate(entry.path)}
                aria-current={entry.path === currentPath ? "page" : undefined}
              >
                {entry.mode}
              </a>
            ))}
          </nav>
        </header>
      )}
      <main className="workspace" id="tvh-main" tabIndex={-1}>
        <section className={panelClass} aria-labelledby={`workspace-${workspace.id}`}>
          <h2
            className={
              workspace.headingHidden
                ? "workspace__heading workspace__heading--hidden"
                : "workspace__heading"
            }
            id={`workspace-${workspace.id}`}
            ref={headingRef}
            tabIndex={-1}
          >
            {workspace.heading}
          </h2>
          {screen ?? (
            <p className="workspace__body">{showPlaceholder ? workspace.placeholder : NOT_AVAILABLE}</p>
          )}
        </section>
      </main>
    </div>
  );
}

/**
 * A secondary window: the app's dialog, in its own native window or its own browser one.
 *
 * It leaves out the mode switch because the window *is* the mode the shell opened it from,
 * and it owns its heading so the same focus rule that serves the main window lands somewhere
 * sensible when a traversal brings one up. The heading is the frame's, never the screen's:
 * `windows.ts` names the window and one level-one heading is what makes that name the first
 * thing a reader or a screen reader reaches.
 *
 * The Bracket Picker and the four utility windows arrive on the editor's seam: with no API
 * for them a window keeps the placeholder packet 13b left there, which is what lets a shell
 * test say nothing about start.gg or the integration screens.
 */
function DesktopWindowPage({
  entry,
  bracketApi,
  windowsApi,
  uploadsApi,
}: {
  entry: DesktopWindow;
  bracketApi?: BracketApi;
  windowsApi?: WindowsApi;
  uploadsApi?: UploadsApi;
}) {
  const picker =
    entry.name === "bracket-picker" && bracketApi !== undefined ? (
      <BracketPicker api={bracketApi} />
    ) : null;
  const screen = picker ?? renderWindow(entry.name, windowsApi, uploadsApi);
  // The character picker is the one window that grew a close affordance of its own: the shell's
  // `closeWindow` bridge message lets a secondary window ask its own window to close. When the
  // real picker is mounted the screen owns that single button and draws it in its own action
  // bar, so the frame only draws its copy in the placeholder state - never two at once. The
  // other five windows stay the title bar's business.
  const closeable = entry.name === "character-picker" && screen === null;
  return (
    <main
      className={picker === null ? "window" : "window window--picker"}
      id="tvh-main"
      tabIndex={-1}
    >
      {closeable ? (
        <div className="window__head">
          <h1 className="window__heading" tabIndex={-1}>
            {entry.heading}
          </h1>
          <WindowCloseButton />
        </div>
      ) : (
        <h1 className="window__heading" tabIndex={-1}>
          {entry.heading}
        </h1>
      )}
      {screen ?? <p className="window__body">{NOT_AVAILABLE}</p>}
    </main>
  );
}

/**
 * The window's own screen, for the five the shell has built, from one dispatch point.
 *
 * Each case answers its screen when the API it reads has been wired and null when it has not,
 * which is the whole reason a window can be built a packet at a time: `bracket-picker` is 18c's
 * and `match-youtube-video` is 21b's, and a shell test that wires neither sees the one sentence
 * the frame already owns rather than a half-drawn form whose API belongs to somebody else. Both
 * APIs are therefore optional here, and adding a window means adding a case rather than another
 * branch beside this one.
 */
function renderWindow(name: string, windowsApi?: WindowsApi, uploadsApi?: UploadsApi): ReactNode {
  switch (name) {
    case "settings":
      return windowsApi === undefined ? null : <SettingsWindow api={windowsApi} />;
    case "character-picker":
      return windowsApi === undefined ? null : <CharacterPickerWindow api={windowsApi} />;
    case "match-json":
      return windowsApi === undefined ? null : <MatchJsonWindow api={windowsApi} />;
    case "recover-project":
      return windowsApi === undefined ? null : <RecoverProjectWindow api={windowsApi} />;
    case "match-youtube-video":
      return uploadsApi === undefined ? null : <MatchYouTubeVideoWindow api={uploadsApi} />;
    default:
      return null;
  }
}

/** The editor keeps the shell's own panel, so it adds no landmark and no second heading. */
function renderEditor(
  editorApi: EditorApi,
  detectionApi?: DetectionApi,
  exportApi?: ExportApi,
): ReactNode {
  return <Editor api={editorApi} detectionApi={detectionApi} exportApi={exportApi} />;
}

/** Overlay Control keeps the shell's heading too: the window is titled, the screen is not. */
function renderLive(liveApi: LiveApi): ReactNode {
  return <Live api={liveApi} />;
}
