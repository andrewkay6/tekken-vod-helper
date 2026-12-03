"use strict";

// The only bridge this app gives a page: ask the shell for one of its windows.
//
// A sandboxed preload cannot require a helper file, so the channel name is repeated here and
// `test/preload.test.js` fails if it ever disagrees with src/channels.js. Nothing else is
// exported: no Node, no fs, no shell, no process — a page reaches the backend over HTTP with
// its own session cookie, which is the whole design of the shell.

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("tvhDesktop", {
  openWindow: (name, query) => ipcRenderer.send("tvh:open-window", name, query),
});
