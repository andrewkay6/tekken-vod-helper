"use strict";

/** The bridge itself: what it hands a page, and what it never hands it.

  `preload.js` cannot require a helper (a sandboxed preload gets only Electron and a handful of
  Node shims), so what it does is checked by reading it: the object it exposes, the single
  message it sends, and the module list that must stay one entry long.
*/

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const {
  ADVANCED_DATA_CHANNEL,
  CLOSE_WINDOW_CHANNEL,
  MODE_SIZE_CHANNEL,
  OPEN_VIDEO_CHANNEL,
  OPEN_VIDEO_PAGE_READY_SIGNAL,
  OPEN_WINDOW_CHANNEL,
} = require("../src/channels");

const SHELL = path.join(__dirname, "..");
const preloadSource = fs.readFileSync(path.join(SHELL, "preload.js"), "utf8");
const mainSource = fs.readFileSync(path.join(SHELL, "main.js"), "utf8");

/** The bridge's methods, in the order the preload lists them. */
const BRIDGE_METHODS = [
  "openWindow",
  "closeWindow",
  "onOpenVideo",
  "onToggleAdvancedData",
  "setAdvancedData",
  "setModeSize",
];

function shellFiles(dir = SHELL, found = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      shellFiles(full, found);
    } else if (entry.name.endsWith(".js")) {
      found.push(full);
    }
  }
  return found;
}

const ELECTRON_REQUIRE = /require\(\s*["']electron["']\s*\)/;

function requiredModules(source) {
  return [...source.matchAll(/require\(\s*["']([^"']+)["']\s*\)/g)].map((match) => match[1]);
}

test("the bridge hands the page one object", () => {
  const exposed = [...preloadSource.matchAll(/exposeInMainWorld\(\s*["']([\w$]+)["']/g)].map((m) => m[1]);
  assert.deepEqual(exposed, ["tvhDesktop"]);
});

test("that object offers the six bridge methods, and nothing else", () => {
  const body = /exposeInMainWorld\(\s*["']tvhDesktop["']\s*,\s*\{([\s\S]*?)\n\}\s*\)/.exec(preloadSource);
  assert.ok(body, "no tvhDesktop object was found in the preload");
  const keys = [...body[1].matchAll(/(?:^|[,{\s])(["']?[\w$]+["']?)\s*:/gm)].map((m) => m[1].replace(/["']/g, ""));
  assert.deepEqual(keys, BRIDGE_METHODS);
});

test("every message rides a channel the shell declares, and every listener can be removed", () => {
  const sent = [...preloadSource.matchAll(/ipcRenderer\.send\(\s*["']([^"']+)["']/g)].map((m) => m[1]);
  const listened = [...preloadSource.matchAll(/ipcRenderer\.on\(\s*["']([^"']+)["']/g)].map((m) => m[1]);
  const removed = [...preloadSource.matchAll(/ipcRenderer\.removeListener\(\s*["']([^"']+)["']/g)].map((m) => m[1]);

  // The four messages the page may send, plus the ready signal `onOpenVideo` sends when it
  // subscribes — the shell's delivery of a held pick hangs off exactly that signal — and the two
  // channels the shell may push to the page.
  assert.deepEqual(sent, [
    OPEN_WINDOW_CHANNEL,
    CLOSE_WINDOW_CHANNEL,
    OPEN_VIDEO_CHANNEL,
    ADVANCED_DATA_CHANNEL,
    MODE_SIZE_CHANNEL,
  ]);
  assert.deepEqual(listened, [OPEN_VIDEO_CHANNEL, ADVANCED_DATA_CHANNEL]);
  assert.deepEqual(removed, listened);

  const declared = new Set(Object.values({
    OPEN_WINDOW_CHANNEL,
    CLOSE_WINDOW_CHANNEL,
    OPEN_VIDEO_CHANNEL,
    ADVANCED_DATA_CHANNEL,
    MODE_SIZE_CHANNEL,
  }));
  for (const channel of [...sent, ...listened]) {
    assert.ok(declared.has(channel), `${channel} is not a channel src/channels.js declares`);
  }
});

test("the ready signal is the one payload the page may send on the open-video channel", () => {
  const readySend = /ipcRenderer\.send\(\s*"tvh:open-video"\s*,\s*"([^"]*)"/.exec(preloadSource);
  assert.ok(readySend, "onOpenVideo does not signal the shell it is listening");
  assert.equal(readySend[1], OPEN_VIDEO_PAGE_READY_SIGNAL);
  // It is sent once, where the listener is added — subscribing *is* saying ready.
  assert.equal(
    (preloadSource.match(/ipcRenderer\.send\(\s*"tvh:open-video"/g) ?? []).length,
    1,
  );
});

test("the bridge loads Electron and nothing else, once", () => {
  assert.deepEqual(requiredModules(preloadSource), ["electron"]);
  assert.equal((preloadSource.match(/require\(/g) ?? []).length, 1);
  assert.equal(preloadSource.includes("import("), false);
  assert.equal((preloadSource.match(/contextBridge\./g) ?? []).length, 1);
  assert.deepEqual([...preloadSource.matchAll(/contextBridge\.([\w$]+)/g)].map((m) => m[1]), [
    "exposeInMainWorld",
  ]);
});

test("the bridge only ever sends, listens and removes listeners", () => {
  const methods = [...preloadSource.matchAll(/ipcRenderer\.([\w$]+)/g)].map((m) => m[1]);
  assert.ok(methods.length > 0);
  for (const method of methods) {
    assert.ok(["send", "on", "removeListener"].includes(method), `ipcRenderer.${method} is new surface`);
  }
});

test("only the two files Electron loads may load Electron", () => {
  const loaders = shellFiles()
    .filter((file) => ELECTRON_REQUIRE.test(fs.readFileSync(file, "utf8")))
    .map((file) => path.relative(SHELL, file))
    .sort();
  assert.deepEqual(loaders, ["main.js", "preload.js"]);
});

test("a shell module that reaches the machine does it through an argument, not an import", () => {
  for (const file of shellFiles(path.join(SHELL, "src"))) {
    const modules = requiredModules(fs.readFileSync(file, "utf8"));
    assert.ok(!modules.includes("electron"), `${path.basename(file)} loads Electron`);
    assert.ok(!modules.some((m) => m.startsWith("./") && !m.startsWith("./channels")), path.basename(file));
  }
});

test("the main window is sandboxed, isolated, and the app is single-instance", () => {
  assert.match(mainSource, /contextIsolation\s*:\s*true/);
  assert.match(mainSource, /nodeIntegration\s*:\s*false/);
  assert.match(mainSource, /sandbox\s*:\s*true/);
  assert.match(mainSource, /requestSingleInstanceLock/);
  assert.match(mainSource, /second-instance/);
});

test("every window this shell opens is handed the preload", () => {
  assert.match(mainSource, /preload:\s*PRELOAD/);
  assert.match(mainSource, /setWindowOpenHandler/);
  assert.match(mainSource, /will-navigate/);
});

test("the shell registers every bridge message and wires the native picker", () => {
  // Each registration the preload's surface implies must be present exactly once, so a message
  // the bridge can send is one the shell can never leave unanswered.
  for (const registration of [
    "registerOpenWindowIpc",
    "registerCloseWindowIpc",
    "registerAdvancedDataIpc",
    "registerModeSizeIpc",
    "registerOpenVideoReadyIpc",
  ]) {
    const calls = mainSource.match(new RegExp(`\\b${registration}\\(`, "g")) ?? [];
    assert.equal(calls.length, 1, `${registration} is registered ${calls.length} times`);
  }
  // File → Open Video… reaches the page through the shell's own dialog, never through a
  // parallel business-logic path: the picker is the only producer of the open-video message.
  assert.match(mainSource, /dialog\.showOpenDialog/);
  assert.equal((mainSource.match(/webContents\.send\(OPEN_VIDEO_CHANNEL/g) ?? []).length, 1);
  // A held pick is released by the page's ready signal, not by a load event that fires before
  // the Editor subscribes — the flush hangs off `flushPendingOpenVideo`, called from both the
  // ready handler and the already-on-editor path (the definition itself has no `;` call form).
  assert.match(mainSource, /function flushPendingOpenVideo/);
  assert.equal((mainSource.match(/flushPendingOpenVideo\(\);/g) ?? []).length, 2);
  assert.equal(mainSource.includes('on("did-finish-load"'), false);
  // The main window is sized from the mode table, and never below its minimum.
  assert.match(mainSource, /resizeToModeSize\(mainWindow/);
  assert.match(mainSource, /minWidth:\s*MAIN_WINDOW_MIN_SIZE\.width/);
  assert.match(mainSource, /minHeight:\s*MAIN_WINDOW_MIN_SIZE\.height/);
});
