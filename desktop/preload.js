"use strict";

// The only bridge this app gives a page: the shell's windows, the shell's picker, and the one
// piece of view state the native menu shares with the page.
//
// A sandboxed preload cannot require a helper file, so the channel names are repeated here and
// `test/preload.test.js` fails if they ever disagree with src/channels.js. Nothing else is
// exported: no Node, no fs, no shell, no process — a page reaches the backend over HTTP with
// its own session cookie, which is the whole design of the shell. Each `on*` method hands the
// page a function that removes exactly the listener it added.
//
// `onOpenVideo` also tells the shell the page is listening, because a pick that landed while the
// window was still loading cannot be sent into a page that has not mounted yet: the shell holds
// such a pick and delivers it the moment this signal arrives. That signal — the literal "ready",
// repeated here for the same reason as the channel names — is the only thing the page may send
// on the open-video channel.

const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("tvhDesktop", {
  openWindow: (name, query) => ipcRenderer.send("tvh:open-window", name, query),
  closeWindow: () => ipcRenderer.send("tvh:close-window"),
  onOpenVideo: (callback) => {
    const listener = (_event, filePath) => callback(filePath);
    ipcRenderer.on("tvh:open-video", listener);
    ipcRenderer.send("tvh:open-video", "ready");
    return () => ipcRenderer.removeListener("tvh:open-video", listener);
  },
  onToggleAdvancedData: (callback) => {
    const listener = (_event, shown) => callback(shown);
    ipcRenderer.on("tvh:advanced-data", listener);
    return () => ipcRenderer.removeListener("tvh:advanced-data", listener);
  },
  setAdvancedData: (shown) => ipcRenderer.send("tvh:advanced-data", shown),
  setModeSize: (mode) => ipcRenderer.send("tvh:mode-size", mode),
});