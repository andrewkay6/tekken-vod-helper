// Proof of concept: an Electron shell around the existing `tvh` backend.
//
// What it proves (see README.md): one backend per app, started and stopped by the shell;
// a native menu bar shaped like the Tk app; a dialog in its own window sharing the
// backend session; a native file picker; and H.264/AAC playback of real VODs.
// It holds no application logic: everything goes through the HTTP API.
"use strict";

const { app, BrowserWindow, Menu, dialog, shell } = require("electron");
const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const readline = require("node:readline");

const IS_WIN = process.platform === "win32";
const ICON = path.join(__dirname, "icon.png");

let backend = null; // the tvh child process
let base = null; // http://127.0.0.1:<port>
let mainWindow = null;
let bracketWindow = null;
let quitting = false;

// ---- backend ---------------------------------------------------------------

function findTvh() {
  if (process.env.TVH_BACKEND) return process.env.TVH_BACKEND;
  const exe = IS_WIN ? "tvh.exe" : "tvh";
  // A desktop launcher often starts with a minimal PATH that lacks ~/.local/bin,
  // which is where `uv tool install` puts tvh.
  const candidates = [path.join(os.homedir(), ".local", "bin", exe)];
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (dir) candidates.push(path.join(dir, exe));
  }
  return candidates.find((c) => fs.existsSync(c)) || null;
}

function startBackend() {
  return new Promise((resolve, reject) => {
    const tvh = findTvh();
    if (!tvh) {
      reject(new Error("Could not find `tvh`. Install it with `uv tool install <wheel>`, or set TVH_BACKEND."));
      return;
    }
    console.log(`[poc] starting backend: ${tvh}`);
    backend = spawn(tvh, ["--no-browser", "--port", "0"], {
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });
    const timer = setTimeout(() => reject(new Error("Backend did not print its address within 60 seconds.")), 60000);
    const onLine = (line) => {
      const m = /^open: (http:\/\/127\.0\.0\.1:\d+)(\/api\/v1\/session\/bootstrap\?token=\S+)$/.exec(line.trim());
      if (m) {
        clearTimeout(timer);
        console.log(`[poc] backend listening at ${m[1]}`);
        resolve({ base: m[1], bootstrap: m[1] + m[2] });
      } else if (line.trim()) {
        console.log(`[tvh] ${line.replace(/token=\S+/g, "token=<hidden>")}`);
      }
    };
    readline.createInterface({ input: backend.stdout }).on("line", onLine);
    readline.createInterface({ input: backend.stderr }).on("line", onLine);
    backend.on("exit", (code, signal) => {
      console.log(`[poc] backend exited (code ${code}, signal ${signal})`);
      clearTimeout(timer);
      const wasRunning = backend !== null;
      backend = null;
      if (!quitting && wasRunning) {
        dialog.showErrorBox("TVH backend stopped", `The backend exited unexpectedly (code ${code}).`);
        app.quit();
      }
      reject(new Error(`Backend exited before it was ready (code ${code}).`));
    });
  });
}

function stopBackend() {
  if (!backend) return Promise.resolve();
  const child = backend;
  return new Promise((resolve) => {
    const done = () => resolve();
    child.once("exit", done);
    if (IS_WIN) {
      // The uv tool shim starts python as its own child; take the whole tree.
      spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], { windowsHide: true });
    } else {
      child.kill("SIGTERM");
      setTimeout(() => {
        if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
      }, 5000);
    }
    setTimeout(done, 7000);
  });
}

// ---- windows -----------------------------------------------------------------

function createMainWindow(bootstrapUrl) {
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    title: "KWTekken VOD Helper",
    icon: ICON,
    show: false,
    webPreferences: { contextIsolation: true, sandbox: true },
  });
  mainWindow.once("ready-to-show", () => mainWindow.show());
  // The bootstrap URL signs this Electron session in and redirects to the app; every
  // later window shares the session cookie because they share the default session.
  mainWindow.loadURL(bootstrapUrl);
  mainWindow.on("closed", () => {
    mainWindow = null;
    app.quit();
  });
}

function setMode(mode) {
  const modes = {
    overlay: ["/live", "KWTekken Overlay Control", [920, 800]],
    vod: ["/editor", "KWTekken VOD Helper", [1280, 820]],
    upload: ["/upload", "KWTekken Upload Manager", [1280, 820]],
  };
  const [route, title, [w, h]] = modes[mode];
  if (!mainWindow) return;
  mainWindow.loadURL(base + route);
  mainWindow.setSize(w, h);
  mainWindow.once("page-title-updated", (e) => e.preventDefault());
  mainWindow.setTitle(title);
}

function openBracketPicker() {
  if (bracketWindow) {
    bracketWindow.focus();
    return;
  }
  bracketWindow = new BrowserWindow({
    width: 900,
    height: 700,
    title: "start.gg Bracket Picker",
    parent: mainWindow,
    icon: ICON,
    webPreferences: { contextIsolation: true, sandbox: true },
  });
  bracketWindow.on("page-title-updated", (e) => e.preventDefault());
  // The real picker screen does not exist yet; the Live workspace stands in. What this
  // proves is a second native window on the same backend and the same signed-in session.
  bracketWindow.loadURL(base + "/live");
  bracketWindow.webContents.once("did-finish-load", async () => {
    const session = await bracketWindow.webContents.executeJavaScript(
      "fetch('/api/v1/session').then(r => r.status)"
    );
    console.log(`[poc] bracket window: GET /api/v1/session -> ${session} (200 means shared session)`);
    bracketWindow.setTitle(`start.gg Bracket Picker (session ${session === 200 ? "shared" : "NOT shared: " + session})`);
  });
  bracketWindow.on("closed", () => (bracketWindow = null));
}

// Runs inside the main window, on the backend's origin, so it uses the page's session
// cookie and repeats the CSRF token the way the real client does.
const GRANT_SCRIPT = (relativePath) => `
  (async () => {
    const session = await fetch('/api/v1/session').then(r => r.json());
    const roots = await fetch('/api/v1/files/roots').then(r => r.json());
    const r = await fetch('/api/v1/files/grants', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-TVH-CSRF': session.csrf_token },
      body: JSON.stringify({ root_id: roots[0].root_id, path: ${JSON.stringify(relativePath)} }),
    });
    return { status: r.status, body: await r.json() };
  })()`;

async function openVideo() {
  if (!mainWindow) return;
  const result = await dialog.showOpenDialog(mainWindow, {
    title: "Open video",
    properties: ["openFile"],
    filters: [{ name: "Video", extensions: ["mp4", "mkv", "mov", "webm", "m4v"] }, { name: "All files", extensions: ["*"] }],
  });
  if (result.canceled || !result.filePaths.length) return;
  return playFile(result.filePaths[0]);
}

function playFile(picked) {
  return new Promise((resolve) => {
    // Never let one file hang the run: report a timeout instead.
    setTimeout(() => {
      console.log(`[poc] playback ${path.basename(picked)}: no answer within 30 s`);
      resolve("timeout");
    }, 30000);
    playFileInner(picked, resolve);
  });
}

async function playFileInner(picked, resolve) {
  // tvh's default allowed root is the home directory. The real shell will hand the
  // picked path over an authenticated channel instead (FileGrants.register_native).
  const rel = path.relative(os.homedir(), picked);
  if (rel.startsWith("..") || path.isAbsolute(rel)) {
    dialog.showErrorBox("Outside the allowed folder", "For this proof of concept, pick a video inside your home folder.");
    return resolve("outside home");
  }
  const grant = await mainWindow.webContents.executeJavaScript(GRANT_SCRIPT(rel.split(path.sep).join("/")));
  console.log(`[poc] grant for ${path.basename(picked)} -> ${grant.status}`);
  if (grant.status !== 200 && grant.status !== 201) {
    if (!SELFTEST) dialog.showErrorBox("Could not open the video", JSON.stringify(grant.body));
    return resolve("grant failed " + grant.status);
  }
  const player = new BrowserWindow({
    width: 1280,
    height: 760,
    title: `Playback test: ${path.basename(picked)}`,
    parent: mainWindow,
    icon: ICON,
    webPreferences: { contextIsolation: true, sandbox: true },
  });
  player.on("page-title-updated", (e) => e.preventDefault());
  // Chromium's own player on the byte-range media route: this is exactly the path the
  // Editor's <video> element uses.
  player.loadURL(`${base}/api/v1/media/${encodeURIComponent(grant.body.grant_id)}`);
  player.webContents.once("dom-ready", async () => {
    const report = await player.webContents.executeJavaScript(`
      new Promise((resolve) => {
        const v = document.querySelector('video');
        if (!v) return resolve('no <video> element: Chromium could not treat this file as playable media');
        const finish = () => resolve(v.error ? 'error ' + v.error.code + ': ' + (v.error.message || '')
          : 'ok: ' + v.videoWidth + 'x' + v.videoHeight + ', ' + Math.round(v.duration) + ' s');
        if (v.readyState >= 1 || v.error) return finish();
        v.addEventListener('loadedmetadata', finish, { once: true });
        v.addEventListener('error', finish, { once: true });
        setTimeout(finish, 15000);
      })`);
    console.log(`[poc] playback ${path.basename(picked)}: ${report}`);
    player.setTitle(`Playback test: ${path.basename(picked)} (${report})`);
    resolve(report);
  });
}

// TVH_POC_SELFTEST="/abs/a.mp4:/abs/b.mkv" runs the checks with no clicking and quits:
// the bracket window's shared session, then playback of each file, then a clean exit.
const SELFTEST = process.env.TVH_POC_SELFTEST;
// A headless test machine has no sound card; an unopenable audio sink can stall playback.
if (SELFTEST) app.commandLine.appendSwitch("mute-audio");

async function runSelfTest() {
  await new Promise((r) => mainWindow.webContents.once("did-finish-load", r));
  openBracketPicker();
  await new Promise((r) => bracketWindow.webContents.once("did-finish-load", () => setTimeout(r, 1500)));
  for (const file of SELFTEST.split(path.delimiter).filter(Boolean)) {
    await playFile(file);
  }
  await showCodecReportLog();
  console.log("[poc] self-test done; quitting");
  app.quit();
}

async function showCodecReportLog() {
  const realBox = dialog.showMessageBox;
  dialog.showMessageBox = async () => ({ response: 0 });
  try {
    await showCodecReport();
  } finally {
    dialog.showMessageBox = realBox;
  }
}

async function showCodecReport() {
  if (!mainWindow) return;
  const report = await mainWindow.webContents.executeJavaScript(`
    (() => {
      const v = document.createElement('video');
      const types = {
        'MP4 H.264 + AAC': 'video/mp4; codecs="avc1.640028, mp4a.40.2"',
        'MP4 HEVC': 'video/mp4; codecs="hvc1.1.6.L120.90"',
        'WebM VP9 + Opus': 'video/webm; codecs="vp9, opus"',
        'MP4 AV1': 'video/mp4; codecs="av01.0.08M.08"',
        'Matroska (generic)': 'video/x-matroska',
      };
      return Object.entries(types).map(([k, t]) => k + ': ' + (v.canPlayType(t) || 'no')).join('\\n');
    })()`);
  const text = `Electron ${process.versions.electron}, Chromium ${process.versions.chrome}\n\n${report}`;
  console.log(`[poc] codec report\n${text}`);
  dialog.showMessageBox(mainWindow, { type: "info", title: "Codec support", message: "Codec support", detail: text });
}

function buildMenu() {
  const template = [
    {
      label: "File",
      submenu: [
        { label: "Open Video…", accelerator: "CmdOrCtrl+O", click: openVideo },
        { type: "separator" },
        { role: "quit", label: "Exit" },
      ],
    },
    {
      label: "Mode",
      submenu: [
        { label: "Overlay Control", click: () => setMode("overlay") },
        { label: "VOD Editor", click: () => setMode("vod") },
        { label: "Upload Manager", click: () => setMode("upload") },
      ],
    },
    {
      label: "Tools",
      submenu: [{ label: "start.gg Bracket Picker…", accelerator: "CmdOrCtrl+B", click: openBracketPicker }],
    },
    {
      label: "Help",
      submenu: [
        { label: "Codec Support…", click: showCodecReport },
        { role: "toggleDevTools" },
        { label: "Open Backend in Browser", click: () => base && shell.openExternal(base + "/") },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

// ---- lifecycle -----------------------------------------------------------------

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.whenReady().then(async () => {
    buildMenu();
    try {
      const started = await startBackend();
      base = started.base;
      createMainWindow(started.bootstrap);
      if (SELFTEST) runSelfTest();
    } catch (err) {
      dialog.showErrorBox("TVH could not start", String(err.message || err));
      quitting = true;
      await stopBackend();
      app.exit(1);
    }
  });

  app.on("before-quit", (event) => {
    if (quitting) return;
    quitting = true;
    event.preventDefault();
    stopBackend().then(() => app.exit(0));
  });

  app.on("window-all-closed", () => app.quit());
}
