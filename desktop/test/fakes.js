"use strict";

/** The fakes the shell's checks run on: processes, windows and an event emitter for IPC.

  Nothing here imports Electron, which is the point — a fake process that records signals and
  a fake window that records options exercise every branch `src/` has without a display, a
  backend, or a download of Electron itself.
*/

const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");

const REPO = path.join(__dirname, "..", "..");

class FakeStream extends EventEmitter {}

class FakeChild extends EventEmitter {
  constructor({ pid = 4242 } = {}) {
    super();
    this.pid = pid;
    this.stdout = new FakeStream();
    this.stderr = new FakeStream();
    this.exitCode = null;
    this.signalCode = null;
  }

  exitWith(code = 0, signal = null) {
    this.exitCode = code;
    this.signalCode = signal;
    this.emit("exit", code, signal);
  }
}

/** A `spawn` that hands out one recorded fake child. */
function fakeSpawn(child) {
  const calls = [];
  const spawnBackend = (command, args, options) => {
    calls.push({ command, args, options });
    return child;
  };
  spawnBackend.calls = calls;
  return spawnBackend;
}

class FakeWebContents extends EventEmitter {
  constructor() {
    super();
    this.url = "";
    this.devTools = 0;
    this.evaluated = [];
  }

  getURL() {
    return this.url;
  }

  toggleDevTools() {
    this.devTools += 1;
  }

  executeJavaScript(script) {
    this.evaluated.push(script);
    return Promise.resolve({});
  }
}

class FakeWindow extends EventEmitter {
  constructor(options = {}) {
    super();
    this.options = options;
    this.webContents = new FakeWebContents();
    this.url = null;
    this.focused = 0;
    this.shown = 0;
    this.closedCount = 0;
    this.destroyedState = false;
    this.resizeCalls = [];
    this.maximized = false;
    this.fullScreen = false;
    this.currentTitle = options.title ?? "";
  }

  loadURL(url) {
    this.url = url;
    this.webContents.url = url;
    return Promise.resolve();
  }

  setTitle(title) {
    this.currentTitle = title;
  }

  getTitle() {
    return this.currentTitle;
  }

  focus() {
    this.focused += 1;
  }

  show() {
    this.shown += 1;
  }

  setSize(width, height) {
    this.resizeCalls.push([width, height]);
  }

  isMaximized() {
    return this.maximized;
  }

  isFullScreen() {
    return this.fullScreen;
  }

  isMinimized() {
    return false;
  }

  restore() {}

  isDestroyed() {
    return this.destroyedState;
  }

  close() {
    if (this.destroyedState) {
      return;
    }
    this.destroyedState = true;
    this.closedCount += 1;
    this.emit("close");
    this.emit("closed");
  }
}

/** A `new BrowserWindow(options)` stand-in that keeps every window it was asked for. */
function fakeCreateWindow() {
  const created = [];
  const createWindow = (options) => {
    const window = new FakeWindow(options);
    created.push(window);
    return window;
  };
  createWindow.created = created;
  return createWindow;
}

class FakeIpcMain extends EventEmitter {}

/** An `EventEmitter` stand-in for a stream: lines in, whole lines out. */
function emitLines(stream, ...lines) {
  for (const line of lines) {
    stream.emit("data", line.endsWith("\n") ? line : `${line}\n`);
  }
}

/**
 * Reads a `DesktopWindow[]` literal out of the frontend's TypeScript as text.
 *
 * The point of the parity check is that the two tables are two files, so the frontend side is
 * parsed rather than imported: no TypeScript, no build, and no way for a shared helper to make
 * both sides agree by construction.
 */
function parseWindowTable(source) {
  const start = source.indexOf("DESKTOP_WINDOWS");
  if (start === -1) {
    throw new Error("DESKTOP_WINDOWS was not found in the frontend's window table");
  }
  const open = source.indexOf("[", start);
  const close = source.indexOf("];", open);
  if (open === -1 || close === -1) {
    throw new Error("the frontend's window table is not an array literal");
  }
  const body = source.slice(open + 1, close);
  const entries = [];
  let index = body.indexOf("{");
  while (index !== -1) {
    let depth = 0;
    let end = index;
    for (let at = index; at < body.length; at += 1) {
      if (body[at] === "{") {
        depth += 1;
      } else if (body[at] === "}") {
        depth -= 1;
        if (depth === 0) {
          end = at;
          break;
        }
      }
    }
    const block = body.slice(index, end + 1);
    const field = (name) => {
      const match = new RegExp(`\\b${name}:\\s*(?:"([^"]*)"|(\\d+))`).exec(block);
      return match ? (match[1] ?? Number(match[2])) : undefined;
    };
    entries.push({
      name: field("name"),
      heading: field("heading"),
      title: field("title"),
      width: field("width"),
      height: field("height"),
    });
    index = body.indexOf("{", end + 1);
  }
  return entries;
}

function readWindowTableFrom(file) {
  return parseWindowTable(fs.readFileSync(file, "utf8"));
}

/** The frontend's own window route table, from `frontend/src/windows.ts`. */
function frontendWindows() {
  return readWindowTableFrom(path.join(REPO, "frontend", "src", "windows.ts"));
}

/**
 * Reads the frontend's `MODE_SIZES` literal out of `frontend/src/windows.ts` as text.
 *
 * The same parity rule as the window table applies to the per-mode main window sizes: the
 * frontend's table is the source of truth, the shell mirrors it, and this parse is what fails
 * when the two disagree. The table's format is part of the contract — one mode per line, in
 * `name: { width: N, height: M }` shape — because a check that reads text needs text to read.
 */
function parseModeSizes(source) {
  const declaration = /MODE_SIZES[^=]*=\s*\{([\s\S]*?)\}\s*;/.exec(source);
  if (declaration === null) {
    throw new Error("MODE_SIZES was not found in the frontend's window table");
  }
  const entries = [
    ...declaration[1].matchAll(/([A-Za-z][\w$]*):\s*\{\s*width:\s*(\d+),\s*height:\s*(\d+)\s*\}/g),
  ];
  if (entries.length === 0) {
    throw new Error("the frontend's MODE_SIZES holds no modes this parser can read");
  }
  return Object.fromEntries(
    entries.map(([, mode, width, height]) => [mode, { width: Number(width), height: Number(height) }]),
  );
}

function frontendModeSizes() {
  return parseModeSizes(fs.readFileSync(path.join(REPO, "frontend", "src", "windows.ts"), "utf8"));
}

function frontendConstant(name) {
  const source = fs.readFileSync(path.join(REPO, "frontend", "src", "windows.ts"), "utf8");
  const match = new RegExp(`export const ${name}[^=]*=\\s*"([^"]*)"`).exec(source);
  if (!match) {
    throw new Error(`${name} was not found in the frontend's window table`);
  }
  return match[1];
}

module.exports = {
  FakeChild,
  FakeIpcMain,
  FakeStream,
  FakeWebContents,
  FakeWindow,
  REPO,
  emitLines,
  fakeCreateWindow,
  fakeSpawn,
  frontendConstant,
  frontendModeSizes,
  frontendWindows,
  parseModeSizes,
  parseWindowTable,
  readWindowTableFrom,
};
