"use strict";

/** The only things a page may ask the shell for, and what makes each ask acceptable.

  A renderer is untrusted input by construction: a VOD's chapter title is as good a place as
  any to put something a page would not have been allowed to type. So every field of every
  bridge message is checked here, before the shell is told anything, and what fails never
  reaches a window. The four messages beyond `openWindow` are each as narrow as their job:

  - `closeWindow` carries nothing at all — the shell works out *which* window the sender is,
    from the sender itself, and refuses unless it is one of the table's secondary windows. The
    main window is never the answer to a page asking for a close.
  - `setAdvancedData` carries one boolean: the View menu's checkbox and Overlay Control's
    Technical Settings disclosure are one state, and only a boolean can be that state.
  - `setModeSize` carries one of the three mode keys, checked against the list the shell was
    given; anything else is refused before the window is resized.
  - `openVideo` travels the other way (shell to page), and what it carries is still checked
    before it is sent: a native grant (`{kind, grant_id, name}`) when the backend granted
    the picked path, or the picked path itself when it could not — a bounded string, no NUL
    byte, and one of the extensions the picker itself offered.
*/

const {
  ADVANCED_DATA_CHANNEL,
  CLOSE_WINDOW_CHANNEL,
  MODE_SIZE_CHANNEL,
  OPEN_VIDEO_CHANNEL,
  OPEN_VIDEO_PAGE_READY_SIGNAL,
  OPEN_WINDOW_CHANNEL,
} = require("./channels");

/** How much of a query the shell will carry into a window's address. */
const MAX_QUERY_ENTRIES = 8;
const MAX_QUERY_KEY_LENGTH = 64;
const MAX_QUERY_VALUE_LENGTH = 512;
const MAX_NAME_LENGTH = 64;

/** The longest path the shell will hand a page, and the extensions its picker offers. */
const MAX_PATH_LENGTH = 4096;
const OPEN_VIDEO_EXTENSIONS = ["mp4", "mkv", "mov", "tvh.json"];

/** The bounds on a native grant the shell hands the page: an opaque id, and a display name. */
const MAX_GRANT_ID_LENGTH = 128;
const MAX_GRANT_NAME_LENGTH = 255;

/**
 * The native dialog's filters: two named groups, because an OS file dialog matches a filter by
 * the *final* extension — a `.tvh.json` file's final extension is `json`, so the project group
 * carries plain `json` to make those files visible at all. The path check below stays strict: a
 * picked file that is not really one of the four is refused before it goes anywhere.
 */
const OPEN_VIDEO_DIALOG_FILTERS = [
  { name: "Videos", extensions: ["mp4", "mkv", "mov"] },
  { name: "TVH projects", extensions: ["tvh.json", "json"] },
];

/** A query key that survives a URL, a CSS class and a React prop without special-casing. */
const QUERY_KEY = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/;
const WINDOW_NAME = /^[a-z0-9][a-z0-9-]{0,63}$/;

function invalid(error) {
  return { ok: false, error };
}

/**
 * Reads one `openWindow` request.
 *
 * The name must be a plausible name and must be in the window table; the query must be a
 * flat map of bounded strings. A key like `__proto__` is refused by the pattern rather than
 * by a special case, and a nested object is refused because there is no honest way to put
 * one in a query string. Returns the query it is safe to use, so what the window sees is
 * what this function checked.
 */
function validateOpenWindow(name, query, options = {}) {
  const { isKnownWindow = () => false } = options;

  if (typeof name !== "string" || name.length === 0 || name.length > MAX_NAME_LENGTH) {
    return invalid("window name must be a string of 1 to 64 characters");
  }
  if (!WINDOW_NAME.test(name)) {
    return invalid(`window name is not a window name: ${name}`);
  }
  if (!isKnownWindow(name)) {
    return invalid(`unknown window: ${name}`);
  }
  if (query === undefined || query === null) {
    return { ok: true, name, query: {} };
  }
  if (typeof query !== "object" || Array.isArray(query)) {
    return invalid("window query must be an object of strings");
  }

  const entries = Object.entries(query);
  if (entries.length > MAX_QUERY_ENTRIES) {
    return invalid(`window query may hold at most ${MAX_QUERY_ENTRIES} values`);
  }
  const checked = {};
  for (const [key, value] of entries) {
    if (typeof value !== "string") {
      return invalid(`window query value for ${key} must be a string`);
    }
    if (!QUERY_KEY.test(key)) {
      return invalid(`window query key is not a parameter name: ${key}`);
    }
    if (value.length > MAX_QUERY_VALUE_LENGTH) {
      return invalid(`window query value for ${key} is longer than ${MAX_QUERY_VALUE_LENGTH} characters`);
    }
    checked[key] = value;
  }
  return { ok: true, name, query: checked };
}

/**
 * Reads the sender's address off the event, the way Electron's `IpcMainEvent` carries it.
 *
 * `event.sender` *is* the WebContents — `getURL()` lives on the sender itself — so that is the
 * shape read first. The older spellings stay behind it as a fallback, so a fake that wrapped the
 * address one level deeper reads as the address it means rather than as no address.
 */
function senderUrlOf(event) {
  const sender = event?.sender;
  if (typeof sender?.getURL === "function") {
    return sender.getURL();
  }
  return sender?.webContents?.getURL?.() ?? event?.senderFrame?.url ?? "";
}

/**
 * Listens for the bridge's message and acts on it.
 *
 * `isTrustedSender` is checked from the *event*, not from anything the page said, so a
 * window on another origin cannot ask for a dialog of this app. Answers are returned rather
 * than thrown: a page that asks wrongly gets a no-op, and the shell gets on with the run.
 */
function registerOpenWindowIpc(options = {}) {
  const {
    ipcMain,
    isKnownWindow,
    openWindow,
    isTrustedSender = () => true,
    log = () => {},
    channel = OPEN_WINDOW_CHANNEL,
  } = options;

  const handler = (event, name, query) => {
    const senderUrl = senderUrlOf(event);
    if (!isTrustedSender(senderUrl)) {
      log(`refused openWindow from ${senderUrl || "an unknown sender"}`);
      return { ok: false, error: "untrusted sender" };
    }
    const request = validateOpenWindow(name, query, { isKnownWindow });
    if (!request.ok) {
      log(`refused openWindow: ${request.error}`);
      return request;
    }
    return openWindow(request.name, request.query);
  };

  ipcMain.on(channel, handler);
  return () => ipcMain.removeListener?.(channel, handler) ?? ipcMain.removeAllListeners?.(channel);
}

/**
 * The message a secondary window uses to close itself.
 *
 * The message carries no window name on purpose: a name would be something the page said, and
 * the page may not name a window. `findWindow` is asked instead, with the sender's own
 * `webContents`, and it answers with the table name of the sender's window or nothing — the
 * main window, and any sender the shell does not track, get nothing. Only then is `closeWindow`
 * called, with the name the *shell* found.
 */
function registerCloseWindowIpc(options = {}) {
  const {
    ipcMain,
    findWindow = () => null,
    closeWindow = () => {},
    isTrustedSender = () => true,
    log = () => {},
    channel = CLOSE_WINDOW_CHANNEL,
  } = options;

  const handler = (event) => {
    const senderUrl = senderUrlOf(event);
    if (!isTrustedSender(senderUrl)) {
      log(`refused closeWindow from ${senderUrl || "an unknown sender"}`);
      return { ok: false, error: "untrusted sender" };
    }
    const name = findWindow(event?.sender);
    if (typeof name !== "string" || name === "") {
      log("refused closeWindow: the sender is not one of the shell's secondary windows");
      return { ok: false, error: "only a secondary window may close itself" };
    }
    closeWindow(name);
    return { ok: true, name };
  };

  ipcMain.on(channel, handler);
  return () => ipcMain.removeListener?.(channel, handler) ?? ipcMain.removeAllListeners?.(channel);
}

/** The advanced-data report: one boolean, because the checkbox and the disclosure are one state. */
function validateSetAdvancedData(shown) {
  if (typeof shown !== "boolean") {
    return invalid("advanced data must be a boolean");
  }
  return { ok: true, shown };
}

/** Listens for the page reporting where its Technical Settings disclosure stands. */
function registerAdvancedDataIpc(options = {}) {
  const {
    ipcMain,
    setAdvancedData = () => {},
    isTrustedSender = () => true,
    log = () => {},
    channel = ADVANCED_DATA_CHANNEL,
  } = options;

  const handler = (event, shown) => {
    const senderUrl = senderUrlOf(event);
    if (!isTrustedSender(senderUrl)) {
      log(`refused advanced data from ${senderUrl || "an unknown sender"}`);
      return { ok: false, error: "untrusted sender" };
    }
    const request = validateSetAdvancedData(shown);
    if (!request.ok) {
      log(`refused advanced data: ${request.error}`);
      return request;
    }
    setAdvancedData(request.shown);
    return { ok: true, shown: request.shown };
  };

  ipcMain.on(channel, handler);
  return () => ipcMain.removeListener?.(channel, handler) ?? ipcMain.removeAllListeners?.(channel);
}

/** A mode the shell was told about, or nothing: the list is the shell's, not the page's. */
function validateModeSize(mode, options = {}) {
  const { modes = [] } = options;
  if (typeof mode !== "string" || !modes.includes(mode)) {
    return invalid(`unknown mode: ${String(mode)}`);
  }
  return { ok: true, mode };
}

/** Listens for a page asking the shell to size the main window for a mode. */
function registerModeSizeIpc(options = {}) {
  const {
    ipcMain,
    modes = [],
    resize = () => {},
    isTrustedSender = () => true,
    log = () => {},
    channel = MODE_SIZE_CHANNEL,
  } = options;

  const handler = (event, mode) => {
    const senderUrl = senderUrlOf(event);
    if (!isTrustedSender(senderUrl)) {
      log(`refused mode size from ${senderUrl || "an unknown sender"}`);
      return { ok: false, error: "untrusted sender" };
    }
    const request = validateModeSize(mode, { modes });
    if (!request.ok) {
      log(`refused mode size: ${request.error}`);
      return request;
    }
    resize(request.mode);
    return { ok: true, mode: request.mode };
  };

  ipcMain.on(channel, handler);
  return () => ipcMain.removeListener?.(channel, handler) ?? ipcMain.removeAllListeners?.(channel);
}

/**
 * The path the shell's own native picker chose, checked before it is sent to the page.
 *
 * The dialog is the shell's, so this is a belt-and-braces check rather than a wall: the path
 * must be a bounded string with no NUL byte, and it must end in one of the extensions the
 * picker itself offered, so a future caller cannot widen what flows down this channel by
 * accident.
 */
function validateOpenVideoPath(filePath, options = {}) {
  const { extensions = OPEN_VIDEO_EXTENSIONS } = options;
  if (typeof filePath !== "string" || filePath === "" || filePath.length > MAX_PATH_LENGTH) {
    return invalid(`picked path must be a non-empty path of at most ${MAX_PATH_LENGTH} characters`);
  }
  if (filePath.includes("\x00")) {
    return invalid("picked path contains a NUL byte");
  }
  const lower = filePath.toLowerCase();
  if (!extensions.some((extension) => lower.endsWith(`.${extension}`))) {
    return invalid(`picked path does not end in one of: ${extensions.join(", ")}`);
  }
  return { ok: true, path: filePath };
}

/**
 * What the open-video channel may hand the page: a native grant, or the pre-fill path.
 *
 * Since the native-grant packet the channel carries one of two shapes. The grant —
 * `{kind, grant_id, name}` — is what a successful native grant delivers, and the page opens
 * the file directly; `kind` is the shell's vocabulary (`video` or `project`), `grant_id` is
 * the opaque id the backend minted, and `name` is the picked file's base name for display.
 * The path string is the fallback the pre-fill flow has always delivered when the grant
 * could not be made (backend not ready, 403, 422, network error), and it is checked by the
 * same bounds as always. Anything else is refused before it reaches a window, so neither
 * shape can be widened by accident.
 */
function validateOpenVideoDelivery(delivery) {
  if (typeof delivery === "string") {
    const checked = validateOpenVideoPath(delivery);
    return checked.ok ? { ok: true, delivery } : checked;
  }
  if (delivery === null || typeof delivery !== "object" || Array.isArray(delivery)) {
    return invalid("the open-video delivery must be a native grant or a picked path");
  }
  const { kind, grant_id, name } = delivery;
  if (kind !== "video" && kind !== "project") {
    return invalid("the open-video grant kind must be video or project");
  }
  if (
    typeof grant_id !== "string" ||
    grant_id === "" ||
    grant_id.length > MAX_GRANT_ID_LENGTH
  ) {
    return invalid(
      `the open-video grant id must be a string of 1 to ${MAX_GRANT_ID_LENGTH} characters`,
    );
  }
  if (
    typeof name !== "string" ||
    name === "" ||
    name.length > MAX_GRANT_NAME_LENGTH ||
    name.includes("\x00")
  ) {
    return invalid("the open-video grant name must be a non-empty display name");
  }
  return { ok: true, delivery: { kind, grant_id, name } };
}

/**
 * The page's "I am listening now" signal, and nothing else may ride the open-video channel.
 *
 * A delivery that lands while the main window is still moving to the Editor cannot be sent
 * into a page that has not mounted yet — the load event fires before React's screens
 * subscribe — so the shell holds it and delivers it when the page signals ready. This
 * validation is what keeps the channel one-directional: the shell's deliveries go down, the
 * page's one signal comes up, and anything else is refused.
 */
function validateOpenVideoReady(payload) {
  if (payload !== OPEN_VIDEO_PAGE_READY_SIGNAL) {
    return invalid("the open-video channel carries the shell's paths; the page may only signal ready");
  }
  return { ok: true };
}

/** Listens for the page saying it is listening for open-video paths. */
function registerOpenVideoReadyIpc(options = {}) {
  const {
    ipcMain,
    onReady = () => {},
    isTrustedSender = () => true,
    log = () => {},
    channel = OPEN_VIDEO_CHANNEL,
  } = options;

  const handler = (event, payload) => {
    const senderUrl = senderUrlOf(event);
    if (!isTrustedSender(senderUrl)) {
      log(`refused open-video ready from ${senderUrl || "an unknown sender"}`);
      return { ok: false, error: "untrusted sender" };
    }
    const request = validateOpenVideoReady(payload);
    if (!request.ok) {
      log(`refused open-video ready: ${request.error}`);
      return request;
    }
    // The sender is handed over so the shell can deliver the held pick to the window that
    // actually hosts the channel's consumer, and not to whichever window signalled.
    onReady(event?.sender);
    return { ok: true };
  };

  ipcMain.on(channel, handler);
  return () => ipcMain.removeListener?.(channel, handler) ?? ipcMain.removeAllListeners?.(channel);
}

module.exports = {
  MAX_GRANT_ID_LENGTH,
  MAX_GRANT_NAME_LENGTH,
  MAX_PATH_LENGTH,
  MAX_QUERY_ENTRIES,
  MAX_QUERY_KEY_LENGTH,
  MAX_QUERY_VALUE_LENGTH,
  OPEN_VIDEO_DIALOG_FILTERS,
  OPEN_VIDEO_EXTENSIONS,
  registerAdvancedDataIpc,
  registerCloseWindowIpc,
  registerModeSizeIpc,
  registerOpenVideoReadyIpc,
  registerOpenWindowIpc,
  validateModeSize,
  validateOpenVideoDelivery,
  validateOpenVideoPath,
  validateOpenVideoReady,
  validateOpenWindow,
  validateSetAdvancedData,
};
