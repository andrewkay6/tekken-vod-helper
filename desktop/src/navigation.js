"use strict";

/** Who a window is allowed to talk to.

  The app is served by a backend the shell started on one loopback port; nothing else is
  this app's business in a window that holds a signed-in session cookie. So a navigation
  outside that origin is cancelled, an ordinary web link is handed to the system browser
  (which has no session to leak), and `window.open` never produces a window of its own —
  it is routed through the window table, which is where sizes and titles come from.
*/

/** Reads an absolute URL without throwing; a relative or broken one is not a destination. */
function parseAbsolute(url) {
  if (typeof url !== "string" || url === "") {
    return null;
  }
  try {
    return new URL(url);
  } catch {
    return null;
  }
}

/** Reads a URL, resolving a relative one against `base`; `null` when neither works. */
function parseUrl(url, base) {
  if (typeof url !== "string" || url === "") {
    return null;
  }
  try {
    return new URL(url, base ?? undefined);
  } catch {
    return null;
  }
}

function originOf(url, base) {
  return parseUrl(url, base)?.origin ?? null;
}

function isHttpProtocol(protocol) {
  return protocol === "http:" || protocol === "https:";
}

/** True when `url` is the same origin as the backend, which is the only place app code runs. */
function isSameOrigin(url, base) {
  const root = typeof base === "function" ? base() : base;
  const target = parseAbsolute(url);
  const rootUrl = parseAbsolute(root);
  if (target === null || rootUrl === null) {
    return false;
  }
  return target.origin === rootUrl.origin;
}

/** An http(s) address somewhere else: a link meant to be followed, in another program. */
function isExternalLink(url, base) {
  const root = typeof base === "function" ? base() : base;
  const target = parseUrl(url, root);
  if (target === null || !isHttpProtocol(target.protocol)) {
    return false;
  }
  const rootUrl = parseAbsolute(root);
  if (rootUrl === null) {
    return false;
  }
  return rootUrl.origin !== target.origin;
}

/**
 * Guards the navigation of every window this shell opens.
 *
 * `onWillNavigate` answers Electron's question — `true` lets the navigation through, `false`
 * cancels it — and `onWindowOpen` answers a page's, always with `deny`, because the only
 * windows in this app are the ones `src/windows.js` knows how to size and title. A
 * `window.open` at one of those routes is honoured as that window instead.
 */
function createNavigationGuard(options = {}) {
  const {
    base = () => "",
    openExternal = () => {},
    windowEntry = () => undefined,
    openWindow = () => {},
    log = () => {},
    resolveWindow = () => undefined,
  } = options;

  /** The dialog a same-origin address names, with its query, or `null`. */
  function tableTarget(url) {
    const root = typeof base === "function" ? base() : base;
    const target = parseAbsolute(url);
    const rootUrl = parseAbsolute(root);
    if (target === null || rootUrl === null || rootUrl.origin !== target.origin) {
      return null;
    }
    const entry = resolveWindow(target.pathname);
    if (entry === undefined || entry === null) {
      return null;
    }
    return { name: entry.name, query: Object.fromEntries(target.searchParams.entries()) };
  }

  return {
    onWillNavigate(details) {
      const url = typeof details === "string" ? details : details?.url;
      const root = typeof base === "function" ? base() : base;
      if (isSameOrigin(url, root)) {
        return true;
      }
      if (isExternalLink(url, root)) {
        log(`external link opened in the browser: ${url}`);
        openExternal(url);
        return false;
      }
      log(`cancelled navigation to ${url ?? "an unreadable address"}`);
      return false;
    },

    onWindowOpen(details) {
      const url = typeof details === "string" ? details : details?.url;
      const target = tableTarget(url);
      if (target !== null) {
        const result = openWindow(target.name, target.query);
        if (!result?.ok) {
          log(`refused window.open for ${url}: ${result?.error ?? "the shell said no"}`);
        }
        return { action: "deny" };
      }
      if (isExternalLink(url, typeof base === "function" ? base() : base)) {
        log(`external pop-up opened in the browser: ${url}`);
        openExternal(url);
        return { action: "deny" };
      }
      log(`denied pop-up navigation to ${url ?? "an unreadable address"}`);
      return { action: "deny" };
    },

    tableTarget,
  };
}

module.exports = {
  createNavigationGuard,
  isExternalLink,
  isSameOrigin,
  originOf,
  parseUrl,
};
