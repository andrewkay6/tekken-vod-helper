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

/** The three main-window modes, keyed the way the shell's Mode menu knows them. */
export type ModeKey = "live" | "editor" | "upload";

/** A native grant the shell's picker earned, for the Editor to open directly.

  The shell asked the backend to grant the exact path its own native picker chose, over the
  route only the shell may use, and this is what came back: whether the file is a video or a
  project, the opaque grant id the backend minted, and the file's base name for display. The
  key that authenticated the request and the path itself never reach the page — the grant id
  is the page's only address for the file, exactly as it is for a grant the browser's own
  forms earn.
*/
export interface OpenVideoGrant {
  kind: "video" | "project";
  grant_id: string;
  name: string;
}

/** What the shell's File → Open Video… delivers.

  A grant is opened directly. A string is the fallback the pre-fill flow has always
  delivered when the grant could not be made (backend not ready, 403, 422, network error):
  the picked path, out of which the Editor takes the file's name.
*/
export type OpenVideoMessage = OpenVideoGrant | string;

/** One main-window size: what the shell makes the main window when this mode is showing. */
export interface ModeSize {
  width: number;
  height: number;
}

/**
 * The main window's size in each mode — the table the shell mirrors.
 *
 * The overlay is the narrow window the proof of concept drew it at, the editor is the roomy one
 * the shell has always opened at, and the upload queue sits between. `desktop/src/windows.js`
 * carries the same numbers and `desktop/test/windows.test.js` reads this file as text and fails
 * when the two disagree, so switching modes resizes the main window to one opinion of the
 * geometry whether the switch came from the shell's menu or from a message this page sent.
 *
 * The literal's format is part of the contract: the parity check parses this object as text, so
 * keep one mode per line in `name: { width: N, height: M }` shape.
 */
export const MODE_SIZES: Readonly<Record<ModeKey, ModeSize>> = {
  live: { width: 920, height: 800 },
  editor: { width: 1280, height: 820 },
  upload: { width: 1080, height: 740 },
};

/** One mode's size, or `undefined` when the mode is not one of the three. */
export function modeSize(mode: string): ModeSize | undefined {
  return Object.prototype.hasOwnProperty.call(MODE_SIZES, mode)
    ? MODE_SIZES[mode as ModeKey]
    : undefined;
}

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

/** What the Electron preload bridge offers a page.

  Every method after `openWindow` is optional: a shell built before a message existed simply
  does not carry it, and each helper below checks for the method before asking. A page never
  reaches Electron directly — the bridge is `window.tvhDesktop` and nothing else.
*/
export interface TvhDesktopBridge {
  /** Asks the shell for one of the table's secondary windows. */
  openWindow(name: string, query?: Record<string, string>): void;
  /** Asks the shell to close this window; only a secondary window's own page may. */
  closeWindow?(): void;
  /** Listens for what the shell's File → Open Video… picker earned — a native grant, or
    the picked path when the grant could not be made; returns the unsubscribe. */
  onOpenVideo?(callback: (message: OpenVideoMessage) => void): () => void;
  /** Listens for the View menu's advanced-data toggle; returns the unsubscribe. */
  onToggleAdvancedData?(callback: (shown: boolean) => void): () => void;
  /** Tells the shell where this page's advanced-data disclosure stands. */
  setAdvancedData?(shown: boolean): void;
  /** Asks the shell to size the main window for a mode, from the `MODE_SIZES` table. */
  setModeSize?(mode: ModeKey): void;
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

/**
 * Closes the window this page is in, asking the shell when there is one to ask.
 *
 * A secondary window in the shell closes its own native window through the bridge; a browser
 * tab falls back to `window.close()`, which only works for a window a script opened — the same
 * limitation the rest of the browser fallback lives with.
 */
export function closeCurrentWindow(): void {
  const desktop = window.tvhDesktop;
  if (desktop !== undefined && typeof desktop.closeWindow === "function") {
    desktop.closeWindow();
    return;
  }
  window.close();
}

/**
 * Tells the shell where the page's advanced-data disclosure stands.
 *
 * The View menu's checkbox and Overlay Control's Technical Settings section are one state, and
 * the page is its source: every change this page makes is reported, so the checkbox tells the
 * truth about what the operator is looking at. In a browser there is no menu to tell.
 */
export function setAdvancedData(shown: boolean): void {
  const desktop = window.tvhDesktop;
  if (desktop !== undefined && typeof desktop.setAdvancedData === "function") {
    desktop.setAdvancedData(shown);
  }
}

/**
 * Listens for the View menu's advanced-data toggle, when the shell carries one.
 *
 * Returns the unsubscribe, or `null` when there is no shell to listen to — the caller's effect
 * can hand either straight back as its cleanup.
 */
export function onToggleAdvancedData(callback: (shown: boolean) => void): (() => void) | null {
  const desktop = window.tvhDesktop;
  if (desktop === undefined || typeof desktop.onToggleAdvancedData !== "function") {
    return null;
  }
  return desktop.onToggleAdvancedData(callback);
}

/**
 * Listens for what the shell's File → Open Video… picker earned, when the shell has one.
 *
 * Returns the unsubscribe, or `null` when there is no shell to listen to. What arrives is a
 * native grant (`OpenVideoGrant`) the page opens directly, or — when the grant could not be
 * made — the picked path as a string, the name pre-fill fallback the Editor has always
 * handled. Either way it has already been through the shell's own picker, its own bounds
 * check, and the backend's own grant route.
 *
 * Subscribing also tells the shell the page is listening, so a delivery that landed while
 * this window was still loading — its Editor not yet mounted, its screen not yet subscribed
 * — is delivered the moment this call registers, not lost to the load event that fired first.
 */
export function onOpenVideo(callback: (message: OpenVideoMessage) => void): (() => void) | null {
  const desktop = window.tvhDesktop;
  if (desktop === undefined || typeof desktop.onOpenVideo !== "function") {
    return null;
  }
  return desktop.onOpenVideo(callback);
}

/**
 * Asks the shell to size the main window for a mode.
 *
 * The shell resizes on every mode change it sees anyway; this is the page's way to ask for the
 * same geometry when the page made the change itself. A browser has no window to size, and the
 * call asks for nothing there.
 */
export function setModeSize(mode: ModeKey): void {
  const desktop = window.tvhDesktop;
  if (desktop !== undefined && typeof desktop.setModeSize === "function") {
    desktop.setModeSize(mode);
  }
}
