import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

import { ApiError, type Capabilities, type Health, type ProjectFeatures, type Session } from "./api/client";
import { ErrorNotice } from "./ErrorNotice";
import { BracketPicker } from "./features/bracket/BracketPicker";
import type { BracketApi } from "./features/bracket/api";
import type { DetectionApi } from "./features/detection/api";
import type { ExportApi } from "./features/export/api";
import type { EditorApi } from "./features/editor/api";
import { Live } from "./features/live/Live";
import type { LiveApi } from "./features/live/api";
import type { UploadsApi } from "./features/uploads/api";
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
];

/** `/` and anything unknown land on Overlay Control, which is the app's only main screen. */
const DEFAULT_PATH = "/live";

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
  liveApi,
  bracketApi,
  windowsApi,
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

  const desktop = windowForPath(path);
  if (desktop !== undefined) {
    return (
      <DesktopWindowPage
        entry={desktop}
        bracketApi={bracketApi}
        windowsApi={windowsApi}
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
  const live = workspace.id === "live" && liveApi !== undefined ? renderLive(liveApi) : null;
  const panelClass =
    live !== null ? "workspace__panel workspace__panel--live" : "workspace__panel";

  return (
    <div className="app">
      <a className="skip-link" href="#tvh-main">
        Skip to content
      </a>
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
          {live ?? (
            <p className="workspace__body">{showPlaceholder ? workspace.placeholder : NOT_AVAILABLE}</p>
          )}
        </section>
      </main>
    </div>
  );
}

function DesktopWindowPage({
  entry,
  bracketApi,
  windowsApi,
}: {
  entry: DesktopWindow;
  bracketApi?: BracketApi;
  windowsApi?: WindowsApi;
}) {
  const picker =
    entry.name === "bracket-picker" && bracketApi !== undefined ? (
      <BracketPicker api={bracketApi} />
    ) : null;
  const screen = picker ?? renderWindow(entry.name, windowsApi);
  return (
    <main
      className={picker === null ? "window" : "window window--picker"}
      id="tvh-main"
      tabIndex={-1}
    >
      <h1 className="window__heading" tabIndex={-1}>
        {entry.heading}
      </h1>
      {screen ?? <p className="window__body">{NOT_AVAILABLE}</p>}
    </main>
  );
}

function renderWindow(name: string, windowsApi?: WindowsApi): ReactNode {
  switch (name) {
    case "settings":
      return windowsApi === undefined ? null : <SettingsWindow api={windowsApi} />;
    default:
      return null;
  }
}

/** Overlay Control keeps the shell's heading too: the window is titled, the screen is not. */
function renderLive(liveApi: LiveApi): ReactNode {
  return <Live api={liveApi} />;
}
