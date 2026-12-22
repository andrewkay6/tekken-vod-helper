"use strict";

/** What a page is allowed to ask the shell for, and everything it is not. */

const assert = require("node:assert/strict");
const { test } = require("node:test");

const {
  ADVANCED_DATA_CHANNEL,
  CLOSE_WINDOW_CHANNEL,
  MODE_SIZE_CHANNEL,
  OPEN_VIDEO_CHANNEL,
  OPEN_VIDEO_PAGE_READY_SIGNAL,
  OPEN_WINDOW_CHANNEL,
} = require("../src/channels");
const {
  MAX_GRANT_ID_LENGTH,
  MAX_GRANT_NAME_LENGTH,
  MAX_PATH_LENGTH,
  MAX_QUERY_ENTRIES,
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
} = require("../src/ipc");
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
  assert.deepEqual(check("bracket-picker", undefined), { ok: true, name: "bracket-picker", query: {} });
  assert.deepEqual(check("bracket-picker", null), { ok: true, name: "bracket-picker", query: {} });
  assert.deepEqual(check("bracket-picker", {}), { ok: true, name: "bracket-picker", query: {} });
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
    const result = check("bracket-picker", query);
    assert.equal(result.ok, false, JSON.stringify(query) ?? String(query));
    assert.match(result.error, /query/);
  }
});

test("a query is bounded in size", () => {
  const many = Object.fromEntries(
    Array.from({ length: MAX_QUERY_ENTRIES + 1 }, (_, index) => [`k${index}`, "v"])
  );
  assert.equal(check("bracket-picker", many).ok, false);
  const fits = Object.fromEntries(
    Array.from({ length: MAX_QUERY_ENTRIES }, (_, index) => [`k${index}`, "v"])
  );
  assert.equal(check("bracket-picker", fits).ok, true);
});

test("a checked query is a copy of what was asked for", () => {
  const query = { slot: "1", tab: "p2" };
  const result = check("bracket-picker", query);
  assert.equal(result.ok, true);
  assert.deepEqual(result.query, { slot: "1", tab: "p2" });
  assert.notEqual(result.query, query);
  query.extra = "value";
  assert.deepEqual(result.query, { slot: "1", tab: "p2" });
});

/**
 * Sends one message down the bridge's channel and reports what the shell did.
 *
 * The event carries the sender the way Electron's `IpcMainEvent` does: `event.sender` *is* the
 * WebContents, and the address lives on `getURL()` there — not one level deeper. A fake that
 * wrapped the address differently would be testing a shape the real shell never sends.
 */
function send(ipcMain, { name = "settings", query, sender = "http://127.0.0.1:4317/live" } = {}) {
  const event = { sender: { getURL: () => sender } };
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
  send(ipcMain, { name: "bracket-picker", query: { match: "m_0004" } });
  assert.deepEqual(opened, [["bracket-picker", { match: "m_0004" }]]);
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

// ------------------------------------------------------------- closeWindow

/**
 * An event shaped the way Electron's `IpcMainEvent` is: `event.sender` *is* the WebContents,
 * carrying its own address. This is the shape the real shell sends, and a test built on it fails
 * against a handler that reaches one level deeper for the address or the sender — which is how
 * the close-window handler's `undefined`-sender bug was caught.
 */
function bridgeEvent(url, webContents) {
  return { sender: webContents ?? { getURL: () => url } };
}

test("a secondary window closing itself closes the window the shell finds it in", () => {
  const ipcMain = new FakeIpcMain();
  const closed = [];
  const contents = { getURL: () => "http://127.0.0.1:4317/window/character-picker" };
  const seen = [];
  const unregister = registerCloseWindowIpc({
    ipcMain,
    findWindow: (sender) => {
      seen.push(sender);
      return sender === contents ? "character-picker" : null;
    },
    closeWindow: (name) => closed.push(name),
  });

  ipcMain.emit(CLOSE_WINDOW_CHANNEL, bridgeEvent(contents.getURL(), contents));

  // The sender handed to `findWindow` is the event's own sender — the WebContents itself — not
  // a property read off it, which is `undefined` in real Electron and would refuse every close.
  assert.deepEqual(seen, [contents]);
  assert.deepEqual(closed, ["character-picker"]);
  assert.equal(ipcMain.listenerCount(CLOSE_WINDOW_CHANNEL), 1);
  unregister();
  assert.equal(ipcMain.listenerCount(CLOSE_WINDOW_CHANNEL), 0);
});

test("the sender's address is read off the sender itself, and the older spellings still read", () => {
  // The real shape: getURL() on the sender. The fallbacks matter because a message handler must
  // refuse a sender it cannot read, never accept one it misreads.
  const ipcMain = new FakeIpcMain();
  const seen = [];
  registerAdvancedDataIpc({
    ipcMain,
    setAdvancedData: () => {},
    isTrustedSender: (url) => {
      seen.push(url);
      return url.startsWith("http://127.0.0.1:4317");
    },
  });

  ipcMain.emit(ADVANCED_DATA_CHANNEL, { sender: { getURL: () => "http://127.0.0.1:4317/live" } }, true);
  // The legacy wrapper shape, kept readable so an older fake still resolves to its address.
  ipcMain.emit(
    ADVANCED_DATA_CHANNEL,
    { sender: { webContents: { getURL: () => "http://127.0.0.1:4317/editor" } } },
    true,
  );
  // An address nowhere to be read is no address, and an untrusted one never reaches the shell.
  ipcMain.emit(ADVANCED_DATA_CHANNEL, { sender: {} }, true);
  ipcMain.emit(ADVANCED_DATA_CHANNEL, { sender: { getURL: () => "http://evil.example/live" } }, true);

  assert.deepEqual(seen, ["http://127.0.0.1:4317/live", "http://127.0.0.1:4317/editor", "", "http://evil.example/live"]);
});

test("closeWindow never closes the main window, nor a sender the shell does not track", () => {
  const ipcMain = new FakeIpcMain();
  const closed = [];
  const logs = [];
  registerCloseWindowIpc({
    ipcMain,
    // The main window is a sender the shell's table does not answer for.
    findWindow: () => null,
    closeWindow: (name) => closed.push(name),
    log: (line) => logs.push(line),
  });

  ipcMain.emit(CLOSE_WINDOW_CHANNEL, bridgeEvent("http://127.0.0.1:4317/live"));

  assert.deepEqual(closed, []);
  assert.equal(logs.length, 1);
  assert.match(logs[0], /not one of the shell's secondary windows/);
});

test("closeWindow refuses a sender that is not this app's origin", () => {
  const ipcMain = new FakeIpcMain();
  const closed = [];
  const logs = [];
  registerCloseWindowIpc({
    ipcMain,
    findWindow: () => "character-picker",
    closeWindow: (name) => closed.push(name),
    isTrustedSender: (url) => url.startsWith("http://127.0.0.1:4317"),
    log: (line) => logs.push(line),
  });

  ipcMain.emit(CLOSE_WINDOW_CHANNEL, bridgeEvent("http://evil.example/window/character-picker"));

  assert.deepEqual(closed, []);
  assert.match(logs[0], /untrusted|refused/);
});

// ------------------------------------------------------------ advanced data

test("the advanced-data report is a boolean, and only a boolean", () => {
  assert.deepEqual(validateSetAdvancedData(true), { ok: true, shown: true });
  assert.deepEqual(validateSetAdvancedData(false), { ok: true, shown: false });
  for (const shown of ["true", "false", 1, 0, null, undefined, {}, []]) {
    assert.equal(validateSetAdvancedData(shown).ok, false, String(shown));
  }
});

test("the shell acts on an accepted advanced-data report, and on nothing else", () => {
  const ipcMain = new FakeIpcMain();
  const seen = [];
  const logs = [];
  const unregister = registerAdvancedDataIpc({
    ipcMain,
    setAdvancedData: (shown) => seen.push(shown),
    isTrustedSender: (url) => url.startsWith("http://127.0.0.1:4317"),
    log: (line) => logs.push(line),
  });

  const report = (shown, url = "http://127.0.0.1:4317/live") => {
    ipcMain.emit(ADVANCED_DATA_CHANNEL, bridgeEvent(url), shown);
  };
  report(true);
  report(false);
  report("yes");
  report(1);
  report(true, "http://evil.example/live");

  assert.deepEqual(seen, [true, false]);
  assert.equal(logs.length, 3);
  unregister();
  assert.equal(ipcMain.listenerCount(ADVANCED_DATA_CHANNEL), 0);
});

// --------------------------------------------------------------- mode size

test("a mode size is one of the three modes the shell was given, or nothing", () => {
  const modes = ["live", "editor", "upload"];
  for (const mode of modes) {
    assert.deepEqual(validateModeSize(mode, { modes }), { ok: true, mode });
  }
  for (const mode of ["nowhere", "Live", "", "settings", 42, null, undefined, {}]) {
    assert.equal(validateModeSize(mode, { modes }).ok, false, String(mode));
  }
  // The list is the shell's to hand over: with none, nothing is a mode.
  assert.equal(validateModeSize("live").ok, false);
});

test("the shell resizes for an accepted mode and refuses anything else", () => {
  const ipcMain = new FakeIpcMain();
  const resized = [];
  const logs = [];
  const unregister = registerModeSizeIpc({
    ipcMain,
    modes: ["live", "editor", "upload"],
    resize: (mode) => resized.push(mode),
    isTrustedSender: (url) => url.startsWith("http://127.0.0.1:4317"),
    log: (line) => logs.push(line),
  });

  const ask = (mode, url = "http://127.0.0.1:4317/editor") => {
    ipcMain.emit(MODE_SIZE_CHANNEL, bridgeEvent(url), mode);
  };
  ask("editor");
  ask("live");
  ask("upload");
  ask("nowhere");
  ask("editor", "http://evil.example/editor");

  assert.deepEqual(resized, ["editor", "live", "upload"]);
  assert.equal(logs.length, 2);
  unregister();
  assert.equal(ipcMain.listenerCount(MODE_SIZE_CHANNEL), 0);
});

// -------------------------------------------------------------- open video

test("the picker offers the four extensions, and the path check holds to them", () => {
  assert.deepEqual(OPEN_VIDEO_EXTENSIONS, ["mp4", "mkv", "mov", "tvh.json"]);

  assert.deepEqual(validateOpenVideoPath("/exports/vods/fightnight.mp4"), {
    ok: true,
    path: "/exports/vods/fightnight.mp4",
  });
  assert.equal(validateOpenVideoPath("C:\\vods\\fightnight.MKV").ok, true);
  assert.equal(validateOpenVideoPath("/exports/vods/project.tvh.json").ok, true);

  for (const path of ["", "   ", 42, null, undefined, {}, []]) {
    assert.equal(validateOpenVideoPath(path).ok, false, String(path));
  }
  assert.equal(validateOpenVideoPath("/exports/vods/fightnight.txt").ok, false);
  assert.equal(validateOpenVideoPath("/exports/vods/fight").ok, false);
  assert.equal(validateOpenVideoPath("/exports/\u0000/fightnight.mp4").ok, false);
  assert.equal(validateOpenVideoPath(`${"a".repeat(MAX_PATH_LENGTH)}.mp4`).ok, false);
  assert.equal(validateOpenVideoPath(`${"a".repeat(MAX_PATH_LENGTH - 4)}.mp4`).ok, true);
});

test("the dialog's filters make project files visible without widening what the path check accepts", () => {
  // An OS file dialog matches a filter by the final extension, and a `.tvh.json` file's final
  // extension is `json`: without the plain `json` in the project group, project files would be
  // invisible on Windows and macOS. The path check stays strict about what may actually arrive.
  assert.deepEqual(OPEN_VIDEO_DIALOG_FILTERS, [
    { name: "Videos", extensions: ["mp4", "mkv", "mov"] },
    { name: "TVH projects", extensions: ["tvh.json", "json"] },
  ]);
  assert.equal(validateOpenVideoPath("/exports/vods/notes.json").ok, false);
  assert.equal(validateOpenVideoPath("/exports/vods/project.tvh.json").ok, true);
});

test("the open-video delivery is a native grant or the pre-fill path, and nothing else", () => {
  // The grant: the shell's kind, the backend's opaque id, and the picked file's base name.
  assert.deepEqual(
    validateOpenVideoDelivery({ kind: "video", grant_id: "g-abc123", name: "fightnight.mkv" }),
    {
      ok: true,
      delivery: { kind: "video", grant_id: "g-abc123", name: "fightnight.mkv" },
    },
  );
  assert.equal(
    validateOpenVideoDelivery({ kind: "project", grant_id: "g-1", name: "e.tvh.json" }).ok,
    true,
  );

  // The fallback: the picked path, checked by the same bounds as always.
  assert.deepEqual(validateOpenVideoDelivery("/exports/vods/fightnight.mkv"), {
    ok: true,
    delivery: "/exports/vods/fightnight.mkv",
  });
  assert.equal(validateOpenVideoDelivery("/exports/vods/notes.txt").ok, false);
  assert.equal(validateOpenVideoDelivery("").ok, false);

  // Anything else is refused before it reaches a window.
  for (const payload of [
    null,
    undefined,
    42,
    true,
    [],
    {},
    { kind: "video", grant_id: "g" },
    { kind: "video", name: "n.mkv" },
    { kind: "video", grant_id: "", name: "n.mkv" },
    { kind: "video", grant_id: 5, name: "n.mkv" },
    { kind: "media", grant_id: "g", name: "n.mkv" },
    { kind: "video", grant_id: "g", name: "" },
    { kind: "video", grant_id: "g", name: "a\u0000b" },
    { kind: "video", grant_id: "g".repeat(MAX_GRANT_ID_LENGTH + 1), name: "n" },
    { kind: "video", grant_id: "g", name: "n".repeat(MAX_GRANT_NAME_LENGTH + 1) },
  ]) {
    assert.equal(validateOpenVideoDelivery(payload).ok, false, String(payload));
  }
});

test("the page may only signal ready on the open-video channel, and nothing else rides it", () => {
  assert.equal(OPEN_VIDEO_PAGE_READY_SIGNAL, "ready");
  assert.deepEqual(validateOpenVideoReady("ready"), { ok: true });
  for (const payload of ["/exports/vods/fightnight.mp4", "", "READY", true, 0, null, undefined, {}]) {
    assert.equal(validateOpenVideoReady(payload).ok, false, String(payload));
  }
});

test("the ready signal reaches the shell as the sender, and only from this app's origin", () => {
  const ipcMain = new FakeIpcMain();
  const ready = [];
  const logs = [];
  const unregister = registerOpenVideoReadyIpc({
    ipcMain,
    onReady: (sender) => ready.push(sender),
    isTrustedSender: (url) => url.startsWith("http://127.0.0.1:4317"),
    log: (line) => logs.push(line),
  });

  const editorContents = { getURL: () => "http://127.0.0.1:4317/editor" };
  ipcMain.emit(OPEN_VIDEO_CHANNEL, bridgeEvent(editorContents.getURL(), editorContents), "ready");
  // A stray payload on the channel is refused, not delivered as a ready signal.
  ipcMain.emit(
    OPEN_VIDEO_CHANNEL,
    bridgeEvent("http://127.0.0.1:4317/editor", editorContents),
    "/exports/vods/fightnight.mp4",
  );
  // An untrusted sender is refused before its payload is even read: its `getURL` must be the
  // foreign one, not a trusted sender's contents reused here.
  ipcMain.emit(OPEN_VIDEO_CHANNEL, bridgeEvent("http://evil.example/editor"), "ready");

  assert.deepEqual(ready, [editorContents]);
  assert.equal(logs.length, 2);
  unregister();
  assert.equal(ipcMain.listenerCount(OPEN_VIDEO_CHANNEL), 0);
});

test("the channel names the shell and the bridge agree on are all distinct", () => {
  const channels = [
    OPEN_WINDOW_CHANNEL,
    CLOSE_WINDOW_CHANNEL,
    OPEN_VIDEO_CHANNEL,
    ADVANCED_DATA_CHANNEL,
    MODE_SIZE_CHANNEL,
  ];
  assert.equal(new Set(channels).size, channels.length);
  for (const channel of channels) {
    assert.match(channel, /^tvh:[a-z-]+$/);
  }
});
