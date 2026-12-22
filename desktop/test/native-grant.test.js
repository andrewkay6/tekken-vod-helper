"use strict";

/** The shell's native-grant request: the key header, the path body, no Origin, and the
  fallback when the grant cannot be made.

  `src/native-grant.js` is the one place the main process talks to the backend's
  native-grant route, and the key, the header name and the route live there. These checks
  drive the request with a fake `fetch` — no backend, no socket — and read `main.js` as
  text the way `preload.test.js` does, because what must hold is what the wiring says:
  the key is generated once per launch, rides only the spawn environment, and the pick
  degrades to the name pre-fill on every failure without saying the path or the key.
*/

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const {
  GRANT_TIMEOUT_MS,
  NATIVE_GRANTS_PATH,
  SHELL_KEY_HEADER,
  deliverOpenVideoPick,
  nativeGrantKind,
  requestNativeGrant,
} = require("../src/native-grant");

const SHELL = path.join(__dirname, "..");
const mainSource = fs.readFileSync(path.join(SHELL, "main.js"), "utf8");

const KEY = "9f5a2c7e41b8d063af29c81e5b740d92e6c31f8a05b27d49e1c6830af5b27d04";
const BASE = "http://127.0.0.1:4317";
const PICK = "/exports/vods/fightnight.mkv";

/** A `fetch` that records one request and answers with one canned response. */
function fakeFetch(answer) {
  const calls = [];
  const fetchImpl = (url, options) => {
    calls.push({ url, options });
    return typeof answer === "function" ? Promise.resolve(answer(url, options)) : answer;
  };
  fetchImpl.calls = calls;
  return fetchImpl;
}

const granted = (grantId) => ({
  ok: true,
  status: 201,
  json: async () => ({
    grant_id: grantId,
    name: "fightnight.mkv",
    kind: "file",
    size: 1024,
  }),
});

test("the request carries the key header and the path body, and no Origin", async () => {
  const fetchImpl = fakeFetch(granted("g-native"));
  const result = await requestNativeGrant({
    base: BASE,
    key: KEY,
    filePath: PICK,
    fetchImpl,
  });
  assert.equal(result.ok, true);
  assert.deepEqual(result.grant, { grant_id: "g-native" });

  const [call] = fetchImpl.calls;
  assert.equal(call.url, `${BASE}${NATIVE_GRANTS_PATH}`);
  assert.equal(call.options.method, "POST");
  assert.equal(call.options.headers[SHELL_KEY_HEADER], KEY);
  assert.equal(call.options.headers["content-type"], "application/json");
  assert.deepEqual(JSON.parse(call.options.body), { path: PICK });
  // The route refuses any request that carries an Origin: the main process is not a
  // browser and must not send one, whatever the fake fetch is handed.
  const headerNames = Object.keys(call.options.headers).map((name) => name.toLowerCase());
  assert.equal(headerNames.includes("origin"), false, headerNames.join(", "));
  // A trailing slash on the base must not double the path.
  const trailing = fakeFetch(granted("g-native"));
  await requestNativeGrant({ base: `${BASE}/`, key: KEY, filePath: PICK, fetchImpl: trailing });
  assert.equal(trailing.calls[0].url, `${BASE}${NATIVE_GRANTS_PATH}`);
  assert.equal(GRANT_TIMEOUT_MS > 0, true);
});

test("a success delivers the grant message the ready flow carries", async () => {
  const fetchImpl = fakeFetch(granted("g-native"));
  const delivery = await deliverOpenVideoPick({
    base: BASE,
    key: KEY,
    filePath: PICK,
    fetchImpl,
  });
  assert.deepEqual(delivery, {
    ok: true,
    message: { kind: "video", grant_id: "g-native", name: "fightnight.mkv" },
  });

  // A `.tvh.json` pick is a project, whole-suffix and case-insensitive; the name is the
  // picked file's base name, never its path.
  assert.equal(nativeGrantKind("/exports/vods/event.tvh.json"), "project");
  assert.equal(nativeGrantKind("/exports/vods/EVENT.TVH.JSON"), "project");
  assert.equal(nativeGrantKind("/exports/vods/event.json"), "video");
  assert.equal(nativeGrantKind("C:\\vods\\fightnight.MKV"), "video");
  const project = await deliverOpenVideoPick({
    base: BASE,
    key: KEY,
    filePath: "C:\\vods\\event.tvh.json",
    fetchImpl: fakeFetch(granted("g-proj")),
  });
  assert.deepEqual(project, {
    ok: true,
    message: { kind: "project", grant_id: "g-proj", name: "event.tvh.json" },
  });
});

test("every failure falls back to the picked path, with a fixed reason", async () => {
  const cases = [
    // The backend is not up yet: there is no address to ask.
    { options: { base: "", key: KEY, filePath: PICK }, answer: granted("g") },
    // A run without a key has nothing to authenticate with.
    { options: { base: BASE, key: "", filePath: PICK }, answer: granted("g") },
    // The network fails outright.
    {
      options: { base: BASE, key: KEY, filePath: PICK },
      answer: () => Promise.reject(new Error("ECONNREFUSED")),
    },
    // The route refuses: 403 for a wrong key or an Origin, 422 for a bad path.
    { options: { base: BASE, key: KEY, filePath: PICK }, answer: { ok: false, status: 403, json: async () => ({}) } },
    { options: { base: BASE, key: KEY, filePath: PICK }, answer: { ok: false, status: 422, json: async () => ({}) } },
    // The answer is not what the route promises.
    { options: { base: BASE, key: KEY, filePath: PICK }, answer: { ok: true, status: 201, json: async () => { throw new Error("not json"); } } },
    { options: { base: BASE, key: KEY, filePath: PICK }, answer: { ok: true, status: 201, json: async () => ({ name: "x" }) } },
  ];
  for (const { options, answer } of cases) {
    const delivery = await deliverOpenVideoPick({
      ...options,
      fetchImpl: fakeFetch(answer),
    });
    assert.equal(delivery.ok, false, JSON.stringify(options));
    assert.equal(delivery.fallback, PICK, "the pre-fill fallback is the picked path");
    assert.equal(typeof delivery.error, "string");
    assert.ok(delivery.error.length > 0);
  }
});

test("nothing said by a failure carries the path or the key", async () => {
  const cases = [
    { options: { base: "", key: KEY, filePath: PICK }, answer: granted("g") },
    { options: { base: BASE, key: "", filePath: PICK }, answer: granted("g") },
    {
      options: { base: BASE, key: KEY, filePath: PICK },
      answer: () => Promise.reject(new Error("connect ECONNREFUSED")),
    },
    { options: { base: BASE, key: KEY, filePath: PICK }, answer: { ok: false, status: 403, json: async () => ({}) } },
    { options: { base: BASE, key: KEY, filePath: PICK }, answer: { ok: true, status: 201, json: async () => { throw new Error("nope"); } } },
  ];
  for (const { options, answer } of cases) {
    const delivery = await deliverOpenVideoPick({
      ...options,
      fetchImpl: fakeFetch(answer),
    });
    assert.equal(delivery.ok, false);
    // The error is fixed text: neither the operator's file location nor this run's secret
    // may reach the shell's error log through it.
    assert.equal(delivery.error.includes(PICK), false, delivery.error);
    assert.equal(delivery.error.includes("fightnight.mkv"), false, delivery.error);
    assert.equal(delivery.error.includes(KEY), false, delivery.error);
  }
});

test("the main process generates a fresh key per launch and only the spawn env carries it", () => {
  // Fresh on every launch: a 32-byte CSPRNG, hex, generated once at module scope — the
  // process is one launch, so a launch is one key.
  assert.match(mainSource, /const shellGrantKey = crypto\.randomBytes\(32\)\.toString\("hex"\);/);
  // Only in the backend's spawn environment: the variable name appears exactly once, in
  // the `spawnEnv` literal handed to `startBackend`, and the key itself appears exactly
  // three times — the declaration, the spawn environment, and the one authenticated
  // request. Nowhere near a window, a URL, an argument list or a log line.
  assert.equal((mainSource.match(/TVH_SHELL_GRANT_KEY/g) ?? []).length, 1);
  assert.match(
    mainSource,
    /spawnEnv:\s*\{\s*\.\.\.process\.env,\s*TVH_SHELL_GRANT_KEY:\s*shellGrantKey\s*\}/,
  );
  assert.equal((mainSource.match(/shellGrantKey/g) ?? []).length, 3);
  // The spawn keeps packet 23d's manifest launch, args and windowsHide: no argument is
  // added for the key, and the shell's own environment is left without it.
  assert.equal(mainSource.includes("backendArgs"), false);
  assert.equal(/process\.env\.TVH_SHELL_GRANT_KEY\s*=/.test(mainSource), false);
});

test("the ready flow delivers the grant, and the fallback is today's pre-fill", () => {
  // The pick asks the backend, holds the grant on success and the picked path on any
  // failure, and the reason of a failure goes to the error log — the held value itself is
  // what the ready signal releases, exactly as the pre-fill flow always released it.
  assert.match(mainSource, /const delivery = await deliverOpenVideoPick\(\{/);
  assert.match(mainSource, /key: shellGrantKey,/);
  assert.match(mainSource, /filePath: picked\.path,/);
  assert.match(
    mainSource,
    /pendingOpenVideo = delivery\.ok \? delivery\.message : delivery\.fallback;/,
  );
  assert.match(mainSource, /errorLog\(`open video: \$\{delivery\.error\}`\);/);
  // Both shapes go through the channel's validation before they are sent.
  assert.match(mainSource, /const checked = validateOpenVideoDelivery\(delivery\);/);
  assert.equal((mainSource.match(/webContents\.send\(OPEN_VIDEO_CHANNEL/g) ?? []).length, 1);
  // The flush still hangs off the page's ready signal and the already-on-editor path,
  // and nowhere else.
  assert.match(mainSource, /function flushPendingOpenVideo/);
  assert.equal((mainSource.match(/flushPendingOpenVideo\(\);/g) ?? []).length, 2);
});