"use strict";

/** The shell's secondary windows: one entry per dialog, and the rule that a name opens one.

  `frontend/src/windows.ts` is the source of truth for what these windows are called, what
  they are titled and how big they are; `test/windows.test.js` reads that file as text and
  fails when the two tables disagree. Everything Electron-shaped arrives as an argument
  (`createWindow`, `mainWindow`, `preload`), so the whole module runs under `node --test`.
*/

/** The address prefix a secondary window answers on; `windows.ts` owns the same constant. */
const WINDOW_PREFIX = "/window/";

/** The window's own route, given its name. */
function windowPath(name) {
  return `${WINDOW_PREFIX}${name}`;
}

/**
 * The main window's size in each of the three modes.
 *
 * `frontend/src/windows.ts` owns the same table — it is the frontend's `MODE_SIZES`, and
 * `test/windows.test.js` reads that file as text and fails when the two disagree — so switching
 * modes resizes the main window to one opinion of the geometry, wherever the switch came from.
 * The overlay is the narrow window the proof of concept drew it at; the editor is the roomy one
 * the shell has always opened at; the upload queue sits between.
 */
const MAIN_MODE_SIZES = {
  live: { width: 920, height: 800 },
  editor: { width: 1280, height: 820 },
  upload: { width: 1080, height: 740 },
};

/** The main window is never resized below this, whatever a mode asks for. */
const MAIN_WINDOW_MIN_SIZE = { width: 880, height: 620 };

/** One mode's size from the table, or `null` when the mode is not one of the three. */
function modeSize(mode) {
  return Object.prototype.hasOwnProperty.call(MAIN_MODE_SIZES, mode)
    ? MAIN_MODE_SIZES[mode]
    : null;
}

/**
 * Resizes a window to a mode's table size, never below the minimum bounds.
 *
 * The clamp is the "without clipping" half: a mode whose size sat below the window's minimum
 * would be lifted to the minimum rather than handed to the window manager as a size it would
 * refuse anyway. A window that is not there, or a mode that is not a mode, changes nothing — and
 * neither does a maximized or full screen window: resizing under the window manager's own
 * geometry fights it for the size the operator asked for, so the mode's size waits until the
 * window comes back to a size it owns. A window without the query methods (a bare fake, or a
 * window the platform does not give) is resized as normal.
 */
function resizeToModeSize(window, mode, min = MAIN_WINDOW_MIN_SIZE) {
  const size = modeSize(mode);
  if (
    size === null ||
    window === null ||
    window === undefined ||
    typeof window.setSize !== "function"
  ) {
    return { ok: false, reason: "no such mode, or no window to size" };
  }
  if (typeof window.isMaximized === "function" && window.isMaximized()) {
    return { ok: false, reason: "the window is maximized" };
  }
  if (typeof window.isFullScreen === "function" && window.isFullScreen()) {
    return { ok: false, reason: "the window is full screen" };
  }
  const width = Math.max(size.width, min.width);
  const height = Math.max(size.height, min.height);
  window.setSize(width, height);
  return { ok: true, width, height };
}

/**
 * The six dialogs, in the order `windows.ts` lists them.
 *
 * No heading here on purpose: a heading is the page's, drawn inside the window, while the
 * title below is what the window manager's title bar says.
 */
const SECONDARY_WINDOWS = [
  { name: "bracket-picker", path: windowPath("bracket-picker"), title: "start.gg Bracket Picker", width: 1180, height: 700 },
  { name: "settings", path: windowPath("settings"), title: "Settings", width: 880, height: 680 },
  { name: "character-picker", path: windowPath("character-picker"), title: "Choose Character", width: 640, height: 560 },
  { name: "match-json", path: windowPath("match-json"), title: "Match JSON", width: 880, height: 620 },
  { name: "recover-project", path: windowPath("recover-project"), title: "Recover Project", width: 520, height: 210 },
  { name: "match-youtube-video", path: windowPath("match-youtube-video"), title: "Match YouTube Video", width: 760, height: 520 },
];

/** One window by name, or `undefined` when the shell has never heard of it. */
function windowEntry(name) {
  return SECONDARY_WINDOWS.find((entry) => entry.name === name);
}

function windowNames() {
  return SECONDARY_WINDOWS.map((entry) => entry.name);
}

/** The window a path asks for, read off the address the page is on. */
function windowForPath(path) {
  const text = String(path ?? "");
  if (!text.startsWith(WINDOW_PREFIX)) {
    return undefined;
  }
  return windowEntry(text.slice(WINDOW_PREFIX.length).replace(/\/$/, ""));
}

/**
 * The address one window loads: the backend's origin, the window's route, and the query.
 *
 * Keys are sorted so that one dialog asked for twice with the same pairs lands on the same
 * address, which is what makes a focused window the right answer to the second request.
 */
function windowUrl(entry, query, base) {
  const pairs = Object.entries(query ?? {})
    .filter(([, value]) => typeof value === "string")
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  const search = new URLSearchParams(pairs).toString();
  const root = String(typeof base === "function" ? base() : base ?? "").replace(/\/$/, "");
  return search === "" ? `${root}${entry.path}` : `${root}${entry.path}?${search}`;
}

/** What every window this shell opens asks for: the bridge and nothing else. */
function windowWebPreferences(preload) {
  return {
    contextIsolation: true,
    nodeIntegration: false,
    sandbox: true,
    preload,
  };
}

/**
 * Opens the app's dialogs, at most one of each.
 *
 * A name the table does not know is refused rather than guessed at: there would be no size,
 * no title and no route to load. A window already open is focused instead of duplicated,
 * because two Bracket Pickers on one project is two places for a click to be wrong.
 */
function createWindowManager(options = {}) {
  const {
    createWindow = () => {
      throw new Error("createWindow was not provided");
    },
    mainWindow = () => null,
    base = () => "",
    preload = "",
    webPreferences = windowWebPreferences(preload),
    log = () => {},
  } = options;

  const open = new Map();

  const manager = {
    entry(name) {
      return windowEntry(name);
    },
    names() {
      return windowNames();
    },
    isOpen(name) {
      return open.has(name);
    },
    /** The window this name is showing, or `null`. */
    current(name) {
      return open.get(name) ?? null;
    },
    open(name, query) {
      const entry = windowEntry(name);
      if (entry === undefined) {
        return { ok: false, error: `unknown window: ${name}`, created: false, window: null };
      }
      const existing = open.get(name);
      if (existing && typeof existing.isDestroyed === "function" && !existing.isDestroyed()) {
        existing.focus();
        return { ok: true, entry, created: false, window: existing };
      }
      if (existing) {
        open.delete(name);
      }

      const window = createWindow({
        width: entry.width,
        height: entry.height,
        title: entry.title,
        // The main window is the parent, so a dialog is drawn over the app it belongs to
        // and dies with it rather than outliving the shell.
        parent: mainWindow(),
        webPreferences,
      });
      open.set(name, window);
      // The page may set its own document.title; the title bar keeps the table's, which is
      // what the menu and the task switcher were written against.
      window.on?.("page-title-updated", (event) => event?.preventDefault?.());
      window.on?.("closed", () => {
        if (open.get(name) === window) {
          open.delete(name);
        }
      });
      const url = windowUrl(entry, query, base);
      window.loadURL?.(url);
      log(`opened ${name} at ${url}`);
      return { ok: true, entry, created: true, window, url };
    },
    focus(name) {
      const window = open.get(name);
      if (!window) {
        return false;
      }
      window.focus();
      return true;
    },
    close(name) {
      const window = open.get(name);
      if (!window) {
        return false;
      }
      window.close?.();
      open.delete(name);
      return true;
    },
    /** Every dialog window, for the quit path that must leave nothing holding the session. */
    closeAll() {
      const names = [...open.keys()];
      for (const name of names) {
        manager.close(name);
      }
      return names;
    },
  };
  return manager;
}

module.exports = {
  MAIN_MODE_SIZES,
  MAIN_WINDOW_MIN_SIZE,
  SECONDARY_WINDOWS,
  WINDOW_PREFIX,
  createWindowManager,
  modeSize,
  resizeToModeSize,
  windowEntry,
  windowForPath,
  windowNames,
  windowPath,
  windowUrl,
  windowWebPreferences,
};
