"use strict";

/** The only thing a page may ask the shell for, and what makes that ask acceptable.

  A renderer is untrusted input by construction: a VOD's chapter title is as good a place as
  any to put something a page would not have been allowed to type. So every field of an
  `openWindow` message is checked here, before `src/windows.js` is told anything, and what
  fails never reaches a window.
*/

const { OPEN_WINDOW_CHANNEL } = require("./channels");

/** How much of a query the shell will carry into a window's address. */
const MAX_QUERY_ENTRIES = 8;
const MAX_QUERY_KEY_LENGTH = 64;
const MAX_QUERY_VALUE_LENGTH = 512;
const MAX_NAME_LENGTH = 64;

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
    const senderUrl = event?.sender?.webContents?.getURL?.() ?? event?.senderFrame?.url ?? "";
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

module.exports = {
  MAX_QUERY_ENTRIES,
  MAX_QUERY_KEY_LENGTH,
  MAX_QUERY_VALUE_LENGTH,
  OPEN_WINDOW_CHANNEL,
  registerOpenWindowIpc,
  validateOpenWindow,
};
