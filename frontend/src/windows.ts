/** The desktop app's separate windows, and the one way a page opens one.

  The Electron shell owns real windows; this module owns their names, their sizes and their
  titles, all read off the approved mockups in `prototypes/desktop-mockups/mockups.html` (see
  the "2026-12-01 owner decision" note in `docs/full-stack-plan.md`). A route of
  `/window/<name>` renders one of these, and `openWindow` asks for one.

  Until the shell's preload bridge exists, `openWindow` falls back to `window.open` with the
  table's size and the name as the window target, so a browser tab gets a second window per
  dialog instead of losing the screen, and a second call focuses the one already open. Both
  windows share the session cookie, which is why nothing here passes a credential.
*/

/** One secondary window: what the shell sizes it to and what its title bar says. */
export interface DesktopWindow {
  /** The route segment and the `window.open` target, e.g. `bracket-picker`. */
  name: string;
  /** The heading the window page shows. */
  heading: string;
  /** The window title, which is also `document.title` while this window is showing. */
  title: string;
  width: number;
  height: number;
}

/** The six secondary windows this build knows about, in mockup order. */
export const DESKTOP_WINDOWS: readonly DesktopWindow[] = [
  {
    name: "bracket-picker",
    heading: "start.gg Bracket Picker",
    title: "start.gg Bracket Picker",
    width: 1180,
    height: 700,
  },
  {
    name: "settings",
    heading: "Settings",
    title: "Settings",
    width: 880,
    height: 680,
  },
  {
    name: "character-picker",
    heading: "Choose Character",
    title: "Choose Character",
    width: 640,
    height: 560,
  },
  {
    name: "match-json",
    heading: "Match JSON",
    title: "Match JSON",
    width: 880,
    height: 620,
  },
  {
    name: "recover-project",
    heading: "Recover Project",
    title: "Recover Project",
    width: 520,
    height: 210,
  },
  {
    name: "match-youtube-video",
    heading: "Match YouTube Video",
    title: "Match YouTube Video",
    width: 760,
    height: 520,
  },
];

/** The address bar's prefix for a secondary window. */
export const WINDOW_PREFIX = "/window/";

/** One window by name, or `undefined` when the shell does not know that window. */
export function desktopWindow(name: string): DesktopWindow | undefined {
  return DESKTOP_WINDOWS.find((entry) => entry.name === name);
}

/** The route a secondary window answers on. */
export function windowPath(name: string): string {
  return `${WINDOW_PREFIX}${name}`;
}

/** The window one route asks for, reading a live address. */
export function windowForPath(path: string): DesktopWindow | undefined {
  if (!path.startsWith(WINDOW_PREFIX)) {
    return undefined;
  }
  return desktopWindow(path.slice(WINDOW_PREFIX.length).replace(/\/$/, ""));
}

/** What the Electron preload bridge will offer a page; only opening a window is ours to ask. */
export interface TvhDesktopBridge {
  openWindow(name: string, query?: Record<string, string>): void;
}

declare global {
  interface Window {
    /** Present only inside the Electron shell, and only once a later packet adds the preload. */
    tvhDesktop?: TvhDesktopBridge;
  }
}

/**
 * Opens one of the desktop app's windows.
 *
 * The bridge wins whenever it is there, because a native window is what the owner approved;
 * the fallback keeps the same screen reachable in a browser. A name the table does not know
 * opens nothing at all, since there would be no size or title to ask for — the route for such
 * a name falls back to the main window the way any unknown path does.
 */
export function openWindow(name: string, query?: Record<string, string>): void {
  const desktop = window.tvhDesktop;
  if (desktop !== undefined && typeof desktop.openWindow === "function") {
    desktop.openWindow(name, query);
    return;
  }
  const entry = desktopWindow(name);
  if (entry === undefined) {
    return;
  }
  const suffix = new URLSearchParams(query ?? {}).toString();
  const path = suffix === "" ? windowPath(entry.name) : `${windowPath(entry.name)}?${suffix}`;
  const features = `width=${entry.width},height=${entry.height}`;
  window.open(path, entry.name, features);
}
