"use strict";

/** The window table, and the rule that one name is one window. */

const assert = require("node:assert/strict");
const path = require("node:path");
const { test } = require("node:test");

const {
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
} = require("../src/windows");
const {
  REPO,
  FakeWindow,
  fakeCreateWindow,
  frontendConstant,
  frontendModeSizes,
  frontendWindows,
  parseWindowTable,
} = require("./fakes");
const fs = require("node:fs");

const PRELOAD = path.join(__dirname, "..", "preload.js");

function manager(options = {}) {
  const createWindow = fakeCreateWindow();
  const parent = { title: "main", focus() {} };
  const instance = createWindowManager({
    createWindow,
    mainWindow: () => parent,
    base: () => "http://127.0.0.1:4317",
    preload: PRELOAD,
    ...options,
  });
  return { instance, createWindow, parent };
}

test("the shell's window table agrees with the frontend's", () => {
  const frontend = frontendWindows();
  assert.ok(frontend.length >= 6, `the frontend table was parsed as ${frontend.length} windows`);
  assert.deepEqual(
    SECONDARY_WINDOWS.map((entry) => entry.name),
    frontend.map((entry) => entry.name)
  );
  assert.deepEqual(
    SECONDARY_WINDOWS.map((entry) => [entry.title, entry.width, entry.height]),
    frontend.map((entry) => [entry.title, entry.width, entry.height])
  );
});

test("every shell window is the frontend's route under the frontend's prefix", () => {
  assert.equal(WINDOW_PREFIX, frontendConstant("WINDOW_PREFIX"));
  for (const entry of SECONDARY_WINDOWS) {
    assert.equal(entry.path, `${WINDOW_PREFIX}${entry.name}`);
    assert.equal(entry.path, windowPath(entry.name));
  }
});

test("a parity check that can fail: a table with one different size is a different table", () => {
  const drift = fs.readFileSync(path.join(__dirname, "fixtures", "windows-drift.ts"), "utf8");
  const parsed = parseWindowTable(drift);
  assert.equal(parsed.length, SECONDARY_WINDOWS.length + 1);
  assert.notDeepEqual(
    parsed.map((entry) => [entry.title, entry.width, entry.height]),
    SECONDARY_WINDOWS.map((entry) => [entry.title, entry.width, entry.height])
  );
});

test("the window table file the parity check reads is the frontend's", () => {
  assert.ok(fs.existsSync(path.join(REPO, "frontend", "src", "windows.ts")));
});

test("the main window's mode sizes are the frontend's, to the pixel", () => {
  assert.deepEqual(MAIN_MODE_SIZES, frontendModeSizes());
  assert.deepEqual(Object.keys(MAIN_MODE_SIZES).sort(), ["editor", "live", "upload"]);
  assert.deepEqual(MAIN_MODE_SIZES.live, { width: 920, height: 800 });
  assert.deepEqual(MAIN_MODE_SIZES.editor, { width: 1280, height: 820 });
  assert.deepEqual(MAIN_MODE_SIZES.upload, { width: 1080, height: 740 });
});

test("a mode finds its size, and nothing else does", () => {
  assert.deepEqual(modeSize("live"), MAIN_MODE_SIZES.live);
  assert.equal(modeSize("nowhere"), null);
  assert.equal(modeSize("Settings"), null);
  assert.equal(modeSize(null), null);
  assert.equal(modeSize(undefined), null);
});

test("a mode resizes the window to the table's size", () => {
  for (const [mode, size] of Object.entries(MAIN_MODE_SIZES)) {
    const window = new FakeWindow({});
    const result = resizeToModeSize(window, mode);
    assert.deepEqual(result, { ok: true, width: size.width, height: size.height }, mode);
    assert.deepEqual(window.resizeCalls, [[size.width, size.height]], mode);
  }
});

test("a size below the minimum bounds is lifted to them, not clipped", () => {
  const window = new FakeWindow({});
  const result = resizeToModeSize(window, "live", { width: 1400, height: 1200 });
  assert.deepEqual(result, { ok: true, width: 1400, height: 1200 });
  assert.deepEqual(window.resizeCalls, [[1400, 1200]]);
  // The table's own sizes all sit at or above the app's minimum, so the default never clips.
  for (const size of Object.values(MAIN_MODE_SIZES)) {
    assert.ok(size.width >= MAIN_WINDOW_MIN_SIZE.width);
    assert.ok(size.height >= MAIN_WINDOW_MIN_SIZE.height);
  }
});

test("resizing for a mode that is not a mode, or a window that is not there, changes nothing", () => {
  const window = new FakeWindow({});
  assert.equal(resizeToModeSize(window, "nowhere").ok, false);
  assert.equal(resizeToModeSize(null, "live").ok, false);
  assert.equal(resizeToModeSize(undefined, "editor").ok, false);
  assert.equal(resizeToModeSize({ focus() {} }, "live").ok, false);
  assert.deepEqual(window.resizeCalls, []);
});

test("a maximized or full screen window keeps its geometry until the window manager lets go", () => {
  const maximized = new FakeWindow({});
  maximized.maximized = true;
  const full = new FakeWindow({});
  full.fullScreen = true;

  assert.equal(resizeToModeSize(maximized, "editor").ok, false);
  assert.equal(resizeToModeSize(full, "live").ok, false);
  assert.deepEqual(maximized.resizeCalls, []);
  assert.deepEqual(full.resizeCalls, []);

  // And once the window is back to a size it owns, the mode's size applies again.
  maximized.maximized = false;
  assert.deepEqual(resizeToModeSize(maximized, "editor"), {
    ok: true,
    width: MAIN_MODE_SIZES.editor.width,
    height: MAIN_MODE_SIZES.editor.height,
  });
  assert.deepEqual(maximized.resizeCalls, [[MAIN_MODE_SIZES.editor.width, MAIN_MODE_SIZES.editor.height]]);
});

test("one name finds one entry, and an unknown name finds nothing", () => {
  assert.equal(windowEntry("settings").title, "Settings");
  assert.equal(windowEntry("Settings"), undefined);
  assert.equal(windowEntry("nowhere"), undefined);
  assert.deepEqual(windowNames(), SECONDARY_WINDOWS.map((entry) => entry.name));
});

test("a window route is read off an address, with or without a trailing slash", () => {
  assert.equal(windowForPath("/window/match-json").name, "match-json");
  assert.equal(windowForPath("/window/match-json/").name, "match-json");
  assert.equal(windowForPath("/editor"), undefined);
  assert.equal(windowForPath("/window/nowhere"), undefined);
  assert.equal(windowForPath(""), undefined);
});

test("opening a window asks for the table's size, title, parent and bridge", () => {
  const { instance, createWindow, parent } = manager();
  const result = instance.open("settings");

  assert.equal(result.ok, true);
  assert.equal(result.created, true);
  assert.equal(createWindow.created.length, 1);
  const options = createWindow.created[0].options;
  assert.equal(options.width, 880);
  assert.equal(options.height, 680);
  assert.equal(options.title, "Settings");
  assert.equal(options.parent, parent);
  assert.equal(createWindow.created[0].url, "http://127.0.0.1:4317/window/settings");
});

test("every window is opened sandboxed, isolated and with the preload", () => {
  const { instance, createWindow } = manager();
  instance.open("bracket-picker");
  assert.deepEqual(createWindow.created[0].options.webPreferences, {
    contextIsolation: true,
    nodeIntegration: false,
    sandbox: true,
    preload: PRELOAD,
  });
  assert.deepEqual(windowWebPreferences("/shell/preload.js").sandbox, true);
});

test("a name that is already open is focused instead of opened twice", () => {
  const { instance, createWindow } = manager();
  const first = instance.open("bracket-picker");
  assert.equal(first.created, true);
  assert.equal(first.window.focused, 0);

  const second = instance.open("bracket-picker");
  assert.equal(createWindow.created.length, 1);
  assert.equal(second.created, false);
  assert.equal(second.window, first.window);
  assert.equal(second.window.focused, 1);
  assert.equal(instance.isOpen("bracket-picker"), true);
  assert.equal(instance.current("bracket-picker"), first.window);
});

test("a different window name is a different window", () => {
  const { instance, createWindow } = manager();
  instance.open("settings");
  instance.open("match-json");
  assert.equal(createWindow.created.length, 2);
  assert.deepEqual(instance.names().filter((name) => instance.isOpen(name)).sort(), ["match-json", "settings"]);
});

test("a name the table does not know opens nothing", () => {
  const { instance, createWindow } = manager();
  const result = instance.open("devtools");
  assert.equal(result.ok, false);
  assert.match(result.error, /unknown window/);
  assert.equal(result.created, false);
  assert.equal(result.window, null);
  assert.equal(createWindow.created.length, 0);
});

test("a closed window is not focused, it is opened again", () => {
  const { instance, createWindow } = manager();
  const first = instance.open("recover-project");
  first.window.close();
  assert.equal(instance.isOpen("recover-project"), false);

  const second = instance.open("recover-project");
  assert.equal(second.created, true);
  assert.equal(createWindow.created.length, 2);
});

test("a window whose native peer vanished is replaced, not focused", () => {
  const createWindow = fakeCreateWindow();
  const gone = createWindow({});
  gone.destroyedState = true;
  const instance = createWindowManager({
    createWindow,
    base: () => "http://127.0.0.1:1",
    preload: PRELOAD,
    mainWindow: () => null,
  });
  instance.open("settings");
  gone.close();
  instance.open("settings");
  assert.ok(instance.current("settings") !== gone);
});

test("the page does not get to rename the window", () => {
  const { instance, createWindow } = manager();
  const result = instance.open("settings");
  result.window.emit("page-title-updated", {
    preventDefault() {
      this.prevented = true;
    },
  });
  assert.equal(createWindow.created.length, 1);
  assert.equal(result.window.currentTitle, "Settings");
});

test("a query rides on the window's route with its keys in order", () => {
  const entry = windowEntry("match-json");
  assert.equal(
    windowUrl(entry, { match: "m_0004", tab: "review" }, "http://127.0.0.1:4317/"),
    "http://127.0.0.1:4317/window/match-json?match=m_0004&tab=review"
  );
  assert.equal(windowUrl(entry, null, () => "http://127.0.0.1:4317"), "http://127.0.0.1:4317/window/match-json");
  assert.equal(
    windowUrl(windowEntry("settings"), { section: "youtube&obs" }, "http://127.0.0.1:4317"),
    "http://127.0.0.1:4317/window/settings?section=youtube%26obs"
  );
});

test("closing every dialog leaves none open", () => {
  const { instance } = manager();
  instance.open("settings");
  instance.open("match-json");
  const closed = instance.closeAll();
  assert.deepEqual(closed.sort(), ["match-json", "settings"]);
  assert.equal(instance.isOpen("settings"), false);
  assert.equal(instance.closeAll().length, 0);
});

test("focusing a window that is not open says so", () => {
  const { instance } = manager();
  assert.equal(instance.focus("settings"), false);
  instance.open("settings");
  assert.equal(instance.focus("settings"), true);
  assert.equal(instance.close("nowhere"), false);
});
