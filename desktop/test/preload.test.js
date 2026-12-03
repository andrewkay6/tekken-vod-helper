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

const { OPEN_WINDOW_CHANNEL } = require("../src/channels");

const SHELL = path.join(__dirname, "..");
const preloadSource = fs.readFileSync(path.join(SHELL, "preload.js"), "utf8");
const mainSource = fs.readFileSync(path.join(SHELL, "main.js"), "utf8");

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

test("that object offers openWindow and nothing else", () => {
  const body = /exposeInMainWorld\(\s*["']tvhDesktop["']\s*,\s*\{([\s\S]*?)\}\s*\)/.exec(preloadSource);
  assert.ok(body, "no tvhDesktop object was found in the preload");
  const keys = [...body[1].matchAll(/(?:^|[,{\s])(["']?[\w$]+["']?)\s*:/gm)].map((m) => m[1].replace(/["']/g, ""));
  assert.deepEqual(keys, ["openWindow"]);
});

test("one message goes out, on the channel the shell listens to", () => {
  assert.deepEqual([...preloadSource.matchAll(/ipcRenderer\.([\w$]+)/g)].map((m) => m[1]), ["send"]);
  const channels = [...preloadSource.matchAll(/ipcRenderer\.send\(\s*["']([^"']+)["']/g)].map((m) => m[1]);
  assert.deepEqual(channels, [OPEN_WINDOW_CHANNEL]);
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
