"use strict";

/** What a page is allowed to ask the shell for, and everything it is not. */

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { OPEN_WINDOW_CHANNEL } = require("../src/channels");
const { MAX_QUERY_ENTRIES, registerOpenWindowIpc, validateOpenWindow } = require("../src/ipc");
const { windowEntry } = require("../src/windows");
const { FakeIpcMain } = require("./fakes");

const known = (name) => windowEntry(name) !== undefined;
const check = (name, query) => validateOpenWindow(name, query, { isKnownWindow: known });

test("a known window and a string query are accepted as they stand", () => {
  assert.deepEqual(check("settings", { section: "youtube" }), {
    ok: true,
    name: "settings",
    query: { section: "youtube" },
  });
});

test("no query means an empty one", () => {
  assert.deepEqual(check("match-json", undefined), { ok: true, name: "match-json", query: {} });
  assert.deepEqual(check("match-json", null), { ok: true, name: "match-json", query: {} });
  assert.deepEqual(check("match-json", {}), { ok: true, name: "match-json", query: {} });
});

test("a window the table does not know is refused", () => {
  for (const name of ["devtools", "nowhere", "Settings", "bracket_picker", "", "settings "]) {
    const result = check(name, undefined);
    assert.equal(result.ok, false, name);
  }
  assert.match(check("nowhere", undefined).error, /unknown window|not a window name/);
});

test("a name that is not a short plain string is refused", () => {
  for (const name of [undefined, null, 42, true, {}, [], () => {}, "a".repeat(65)]) {
    assert.equal(check(name, undefined).ok, false, String(name));
  }
});

test("a name that carries a path or an address is refused", () => {
  for (const name of ["../settings", "/window/settings", "settings?x=1", "..\\settings", "set#tings"]) {
    assert.equal(check(name, undefined).ok, false, name);
  }
});

test("a query must be a flat map of strings", () => {
  const bad = [
    "string",
    42,
    [],
    [""],
    { match: 4 },
    { match: true },
    { match: null },
    { match: undefined },
    { nested: { a: 1 } },
    { "bad key": "value" },
    JSON.parse('{"__proto__":"value"}'),
    { "": "value" },
    { match: "a".repeat(513) },
  ];
  for (const query of bad) {
    const result = check("match-json", query);
    assert.equal(result.ok, false, JSON.stringify(query) ?? String(query));
    assert.match(result.error, /query/);
  }
});

test("a query is bounded in size", () => {
  const many = Object.fromEntries(
    Array.from({ length: MAX_QUERY_ENTRIES + 1 }, (_, index) => [`k${index}`, "v"])
  );
  assert.equal(check("match-json", many).ok, false);
  const fits = Object.fromEntries(
    Array.from({ length: MAX_QUERY_ENTRIES }, (_, index) => [`k${index}`, "v"])
  );
  assert.equal(check("match-json", fits).ok, true);
});

test("a checked query is a copy of what was asked for", () => {
  const query = { slot: "1", tab: "p2" };
  const result = check("character-picker", query);
  assert.equal(result.ok, true);
  assert.deepEqual(result.query, { slot: "1", tab: "p2" });
  assert.notEqual(result.query, query);
  query.extra = "value";
  assert.deepEqual(result.query, { slot: "1", tab: "p2" });
});

/** Sends one message down the bridge's channel and reports what the shell did. */
function send(ipcMain, { name = "settings", query, sender = "http://127.0.0.1:4317/live" } = {}) {
  const event = { sender: { webContents: { getURL: () => sender } } };
  ipcMain.emit(OPEN_WINDOW_CHANNEL, event, name, query);
  return event;
}

test("a valid request opens the window it names", () => {
  const ipcMain = new FakeIpcMain();
  const opened = [];
  registerOpenWindowIpc({
    ipcMain,
    isKnownWindow: known,
    openWindow: (name, query) => {
      opened.push([name, query]);
      return { ok: true, created: true };
    },
  });
  send(ipcMain, { name: "match-json", query: { match: "m_0004" } });
  assert.deepEqual(opened, [["match-json", { match: "m_0004" }]]);
});

test("an invalid request never reaches the window manager", () => {
  const ipcMain = new FakeIpcMain();
  const opened = [];
  const logs = [];
  registerOpenWindowIpc({
    ipcMain,
    isKnownWindow: known,
    openWindow: (name, query) => {
      opened.push([name, query]);
      return { ok: true };
    },
    log: (line) => logs.push(line),
  });

  send(ipcMain, { name: "nowhere" });
  send(ipcMain, { name: "settings", query: { nested: { a: 1 } } });
  send(ipcMain, { name: 42 });

  assert.deepEqual(opened, []);
  assert.equal(logs.length, 3);
});

test("a sender that is not this app's origin is refused", () => {
  const ipcMain = new FakeIpcMain();
  const opened = [];
  const logs = [];
  registerOpenWindowIpc({
    ipcMain,
    isKnownWindow: known,
    openWindow: (name, query) => {
      opened.push([name, query]);
      return { ok: true };
    },
    isTrustedSender: (url) => url.startsWith("http://127.0.0.1:4317"),
    log: (line) => logs.push(line),
  });

  send(ipcMain, { sender: "http://evil.example/live" });
  send(ipcMain, { sender: "" });
  assert.deepEqual(opened, []);
  assert.match(logs[0], /untrusted|refused/);
});

test("a message that arrives on the channel is the only way in, and unregistering ends it", () => {
  const ipcMain = new FakeIpcMain();
  const opened = [];
  const unregister = registerOpenWindowIpc({
    ipcMain,
    isKnownWindow: known,
    openWindow: (name) => {
      opened.push(name);
      return { ok: true };
    },
  });
  assert.equal(ipcMain.listenerCount(OPEN_WINDOW_CHANNEL), 1);
  send(ipcMain, { name: "settings" });
  unregister();
  assert.equal(ipcMain.listenerCount(OPEN_WINDOW_CHANNEL), 0);
  assert.deepEqual(opened, ["settings"]);
});
