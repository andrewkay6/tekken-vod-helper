import { useCallback, useEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";

import { ApiError, type Capabilities, type Health, type ProjectFeatures, type Session } from "./api/client";
import { ErrorNotice } from "./ErrorNotice";
import { Editor } from "./features/editor/Editor";
import type { EditorApi } from "./features/editor/api";

/** The part of the client the shell needs to start up. */
export interface AppApiClient {
  health(): Promise<Health>;
  session(): Promise<Session>;
  capabilities(): Promise<Capabilities>;
}

export interface AppProps {
  client: AppApiClient;
  /**
   * The editor's own API. Without it the Editor workspace stays the placeholder packet 04
   * left there, which is what makes a shell test that has no editor say nothing about one.
   */
  editorApi?: EditorApi;
}

interface Workspace {
  id: string;
  label: string;
  path: string;
  /** The capability flag this screen needs, or null when it has none in this build. */
  feature: keyof ProjectFeatures | null;
  /** Whether this packet has anything to show here. */
  built: boolean;
  placeholder: string;
}

const WORKSPACES: readonly Workspace[] = [
  {
    id: "editor",
    label: "Editor",
    path: "/editor",
    feature: "project",
    built: true,
    placeholder: "The match editor will appear here.",
  },
  {
    id: "export",
    label: "Export",
    path: "/export",
    feature: "project",
    built: true,
    placeholder: "Export planning and job control will appear here.",
  },
  {
    id: "live",
    label: "Live",
    path: "/live",
    feature: null,
    built: false,
    placeholder: "",
  },
  {
    id: "upload",
    label: "Upload",
    path: "/upload",
    feature: null,
    built: false,
    placeholder: "",
  },
  {
    id: "detection",
    label: "Detection",
    path: "/detection",
    feature: null,
    built: false,
    placeholder: "",
  },
];

const NOT_AVAILABLE = "Not available in this build yet.";

/** `/` and anything unknown land on the editor, which is the app's front door. */
const DEFAULT_PATH = "/editor";

type Startup =
  | { kind: "loading" }
  | { kind: "unavailable"; error: ApiError }
  | { kind: "signed-out" }
  | { kind: "error"; error: ApiError }
  | { kind: "ready"; features: ProjectFeatures };

function workspaceFor(path: string): Workspace | undefined {
  return WORKSPACES.find((workspace) => workspace.path === path);
}

function normalizePath(path: string): string {
  return workspaceFor(path) === undefined ? DEFAULT_PATH : path;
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

export function App({ client, editorApi }: AppProps) {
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
        <button type="button" className="button" onClick={retry}>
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
  const workspace = workspaceFor(currentPath) as Workspace;
  const allowed = workspace.feature === null || startup.features[workspace.feature];
  const showPlaceholder = workspace.built && allowed;
  const editor =
    workspace.id === "editor" && editorApi !== undefined && startup.features.project
      ? renderEditor(editorApi)
      : null;

  return (
    <div className="app">
      <a className="skip-link" href="#tvh-main">
        Skip to content
      </a>
      <header className="app__header">
        <h1 className="app__name">Tekken VOD Helper</h1>
        <nav className="nav" aria-label="Workspaces">
          <ul className="nav__list">
            {WORKSPACES.map((entry) => (
              <li className="nav__item" key={entry.id}>
                <a
                  className={entry.path === currentPath ? "nav__link nav__link--current" : "nav__link"}
                  href={entry.path}
                  onClick={navigate(entry.path)}
                  aria-current={entry.path === currentPath ? "page" : undefined}
                >
                  {entry.label}
                </a>
              </li>
            ))}
          </ul>
        </nav>
      </header>
      <main className="workspace" id="tvh-main" tabIndex={-1}>
        <section className="workspace__panel" aria-labelledby={`workspace-${workspace.id}`}>
          <h2 className="workspace__heading" id={`workspace-${workspace.id}`} ref={headingRef} tabIndex={-1}>
            {workspace.label}
          </h2>
          {editor ?? (
            <p className="workspace__body">{showPlaceholder ? workspace.placeholder : NOT_AVAILABLE}</p>
          )}
        </section>
      </main>
    </div>
  );
}

/** The editor keeps the shell's own panel, so it adds no landmark and no second heading. */
function renderEditor(editorApi: EditorApi): ReactNode {
  return <Editor api={editorApi} />;
}
