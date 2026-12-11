"use strict";

/** The one HTTP call the main process makes for the shell's own native picker.

  File → Open Video… chooses a path on the operator's machine. The backend grants that
  exact path through a route only this process may use — `POST /api/v1/files/native-grants`,
  authenticated by the per-launch key in the `X-TVH-Shell-Key` header — and the answer is
  the same grant model the file family answers with. This module is the whole of that call,
  kept out of `main.js` so the request can be driven with a fake `fetch` and no backend,
  and so the key, the header name and the route live in one place.

  Two rules the request lives by:

  - **No `Origin` header is sent, and none may be added.** The route refuses any request
    that carries one: the shell's main process is not a browser and sends none, and every
    browser `fetch` sends one, which is what keeps a page that learned the key from ever
    using the route.
  - **Nothing that fails may say more than the status.** The path is the operator's file
    location and the key is this run's secret; neither may reach an error string, a log
    line, or anything else that gets printed. Every failure answers with fixed text and
    the picked path back as the pre-fill fallback, so the operator still gets today's
    behaviour when the grant cannot be made.
*/

/** The route the shell's main process POSTs the picked path to. */
const NATIVE_GRANTS_PATH = "/api/v1/files/native-grants";

/** The header the request authenticates with, and the only one it carries besides the body. */
const SHELL_KEY_HEADER = "X-TVH-Shell-Key";

/** How long a native-grant request may take before it is a failure and a fallback. */
const GRANT_TIMEOUT_MS = 5_000;

/** The base name a delivery carries for display: the picked file's own, never its path. */
function baseNameOf(filePath) {
  return String(filePath).split(/[\\/]/).pop() ?? String(filePath);
}

/** Whether a picked file is a TVH project (`.tvh.json` as a whole suffix) or a video. */
function nativeGrantKind(filePath) {
  return String(filePath).toLowerCase().endsWith(".tvh.json") ? "project" : "video";
}

/**
 * The native-grant request itself: one POST, the key header, the path in the body.
 *
 * `fetchImpl` is injectable so a test drives the whole request without a backend; the
 * production default is Node's own `fetch`. A missing base or key is a failure like any
 * other — the backend may not be up yet, and the pick still has to fall back.
 */
async function requestNativeGrant(options = {}) {
  const {
    base,
    key,
    filePath,
    fetchImpl = fetch,
    timeoutMs = GRANT_TIMEOUT_MS,
  } = options;
  if (typeof base !== "string" || base === "") {
    return { ok: false, error: "the backend has not said where it is serving" };
  }
  if (typeof key !== "string" || key === "") {
    return { ok: false, error: "this run has no shell grant key" };
  }
  const url = `${base.replace(/\/+$/, "")}${NATIVE_GRANTS_PATH}`;
  let response;
  try {
    response = await fetchImpl(url, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        [SHELL_KEY_HEADER]: key,
      },
      body: JSON.stringify({ path: filePath }),
      signal: AbortSignal.timeout(timeoutMs),
      // No Origin header on purpose, and nothing here may add one: the route refuses any
      // request that carries it, because every browser fetch does.
    });
  } catch {
    return { ok: false, error: "the backend could not be reached for the native grant" };
  }
  if (response?.ok !== true) {
    const status = Number(response?.status);
    return {
      ok: false,
      error: `the backend refused the native grant (HTTP ${Number.isFinite(status) ? status : "?"})`,
    };
  }
  let grant;
  try {
    grant = await response.json();
  } catch {
    return { ok: false, error: "the backend's native grant answer was not JSON" };
  }
  const grantId = grant !== null && typeof grant === "object" ? grant.grant_id : undefined;
  if (typeof grantId !== "string" || grantId === "") {
    return { ok: false, error: "the backend's native grant answer carried no grant id" };
  }
  return { ok: true, grant: { grant_id: grantId } };
}

/**
 * What the shell holds for the page after a pick: a grant, or the pre-fill it replaces.
 *
 * On success the delivery is `{kind, grant_id, name}` — the page opens the file directly,
 * and `name` is the picked file's base name for display. On any failure — backend not
 * ready, 403, 422, network error, a malformed answer — the result carries a fixed reason
 * that names neither the path nor the key, and the picked path back as `fallback`: today's
 * name pre-fill, delivered exactly as it always was.
 */
async function deliverOpenVideoPick(options = {}) {
  const { base, key, filePath, fetchImpl, timeoutMs } = options;
  const granted = await requestNativeGrant({
    base,
    key,
    filePath,
    ...(fetchImpl === undefined ? {} : { fetchImpl }),
    ...(timeoutMs === undefined ? {} : { timeoutMs }),
  });
  if (!granted.ok) {
    return { ok: false, error: granted.error, fallback: filePath };
  }
  return {
    ok: true,
    message: {
      kind: nativeGrantKind(filePath),
      grant_id: granted.grant.grant_id,
      name: baseNameOf(filePath),
    },
  };
}

module.exports = {
  GRANT_TIMEOUT_MS,
  NATIVE_GRANTS_PATH,
  SHELL_KEY_HEADER,
  deliverOpenVideoPick,
  nativeGrantKind,
  requestNativeGrant,
};