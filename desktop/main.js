"use strict";

/** The desktop shell: one backend, one main window, one window per dialog, one menu bar.

  This file's whole job is to connect Electron to the modules under `src/`, which is why it is
  the only place besides `preload.js` that may load Electron and why there is nothing here a
  test would want to reach: discovery, the bootstrap line, the window table, the menu shape,
  the IPC checks and the navigation rules are all in `src/` with their own checks.

  The app itself is the backend's — every screen, command and job is HTTP against the session
  this window signs in with. The shell owns windows, menus, dialogs and the backend's life.
*/

const path = require("node:path");
const { app, BrowserWindow, Menu, dialog, ipcMain, session, shell } = require("electron");

const { OPEN_WINDOW_CHANNEL } = require("./src/channels");
const backend = require("./src/backend");
const diagnostics = require("./src/diagnostics");
const { registerOpenWindowIpc } = require("./src/ipc");
const { MODES, buildMenuTemplate, modeForPath } = require("./src/menu");
const { createNavigationGuard, isSameOrigin } = require("./src/navigation");
const { createWindowManager, windowEntry, windowForPath } = require("./src/windows");

const APP_TITLE = "KWTekken VOD Helper";
const PRELOAD = path.join(__dirname, "preload.js");
const MAIN_WINDOW_SIZE = { width: 1280, height: 820 };

/** The mode the window opens in: Overlay Control, as the legacy app opens (`/live`). */
const DEFAULT_MODE = "live";

let backendHandle = null;
let backendInfo = null;
let mainWindow = null;
let currentMode = DEFAULT_MODE;
let quitting = false;

function log(message) {
  console.log(`[tvh-desktop] ${message}`);
}

function errorLog(message) {
  console.error(`[tvh-desktop] ${message}`);
}

/** The origin every window belongs to, once the backend has said where it is. */
function base() {
  return backendInfo?.base ?? "";
}

function versions() {
  return {
    app: app.getVersion(),
    electron: process.versions.electron,
    chrome: process.versions.chrome,
    node: process.versions.node,
    platform: `${process.platform}/${process.arch}`,
  };
}

const windows = createWindowManager({
  base,
  preload: PRELOAD,
  createWindow: (options) => new BrowserWindow(options),
  mainWindow: () => mainWindow,
  log,
});

const guard = createNavigationGuard({
  base,
  openExternal: (url) => shell.openExternal(url).catch((error) => errorLog(`browser: ${error?.message ?? error}`)),
  openWindow: (name, query) => windows.open(name, query),
  resolveWindow: (pathname) => windowForPath(pathname),
  log,
});

// ---- menu ---------------------------------------------------------------------

function showMenu() {
  const template = buildMenuTemplate({
    currentMode,
    setMode,
    openWindow: (name) => {
      const result = windows.open(name);
      if (!result.ok) {
        errorLog(`menu: ${result.error}`);
      }
    },
    quit: () => app.quit(),
    showCodecSupport,
    toggleDevTools,
    showAbout,
  });
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function setMode(mode) {
  const route = MODES.find((entry) => entry.key === mode)?.route;
  if (!mainWindow || !route) {
    return;
  }
  currentMode = mode;
  showMenu();
  mainWindow.loadURL(base() + route);
}

async function showCodecSupport() {
  if (!mainWindow) {
    return;
  }
  const answer = await mainWindow.webContents.executeJavaScript(diagnostics.codecProbeScript(), true);
  await dialog.showMessageBox(mainWindow, {
    type: "info",
    title: "Codec Support",
    message: "Codec support in this build",
    detail: diagnostics.formatCodecReport(answer, versions()),
    buttons: ["OK"],
  });
}

function toggleDevTools() {
  mainWindow?.webContents.toggleDevTools();
}

async function showAbout() {
  await dialog.showMessageBox(mainWindow ?? undefined, {
    type: "info",
    title: `About ${APP_TITLE}`,
    message: APP_TITLE,
    detail: diagnostics.formatAbout({
      versions: versions(),
      backend: backendInfo,
      dataDir: app.getPath("userData"),
    }),
    buttons: ["OK"],
  });
}

// ---- windows ------------------------------------------------------------------

function createMainWindow(bootstrapUrl) {
  mainWindow = new BrowserWindow({
    ...MAIN_WINDOW_SIZE,
    title: APP_TITLE,
    icon: path.join(__dirname, "icon.png"),
    show: false,
    // The page gets the bridge and nothing else: no Node, no fs, and an isolated world.
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      preload: PRELOAD,
    },
  });
  mainWindow.once("ready-to-show", () => mainWindow.show());
  // The window's title is the app's, not the page's; `frontend` keeps them identical, and
  // this is what stops a mid-navigation title flash reaching the title bar.
  mainWindow.on("page-title-updated", (event) => event.preventDefault());
  mainWindow.on("closed", () => {
    mainWindow = null;
    app.quit();
  });
  // One URL carries the single-use credential; the backend swaps it for the session cookie
  // and redirects, so the address bar's history and the logs are left without a token.
  mainWindow.loadURL(bootstrapUrl);
  // The sign-in lands on `/`, which a browser shows as the Editor; the desktop app opens in
  // Overlay Control, as the legacy app does, so the first finished load moves there once.
  mainWindow.webContents.once("did-finish-load", () => {
    if (modeForPath(pathnameOf(mainWindow.webContents.getURL())) !== DEFAULT_MODE) {
      setMode(DEFAULT_MODE);
    }
  });
  for (const event of ["did-navigate", "did-navigate-in-page"]) {
    mainWindow.webContents.on(event, (_changed, url) => {
      const mode = modeForPath(pathnameOf(url));
      if (mode !== null && mode !== currentMode) {
        currentMode = mode;
        showMenu();
      }
    });
  }
}

function pathnameOf(url) {
  try {
    return new URL(url).pathname;
  } catch {
    return "";
  }
}

/** Every window, including one a page asked for: same origin or nothing. */
function installNavigationGuards(contents) {
  const cancel = (event, url) => {
    if (!guard.onWillNavigate({ url })) {
      event.preventDefault();
    }
  };
  contents.on("will-navigate", cancel);
  contents.on("will-redirect", cancel);
  contents.setWindowOpenHandler((details) => guard.onWindowOpen(details));
}

// ---- backend ------------------------------------------------------------------

async function startBackend() {
  const handle = backend.startBackend({
    log,
    resourcesDir: process.resourcesPath,
    projectRoot: __dirname,
  });
  backendHandle = handle;
  void handle.exited.then((outcome) => reportBackendStopped(outcome));
  const info = await handle.started;
  backendInfo = { base: info.base, port: info.port, command: info.command, source: info.source };
  log(`backend ${info.command} (from ${info.source}) serving ${info.base}`);
  return handle;
}

function reportBackendStopped(outcome) {
  if (quitting || !backendInfo) {
    return;
  }
  errorLog(`backend stopped (code ${String(outcome?.code)}, signal ${String(outcome?.signal)})`);
  dialog.showErrorBox(
    `${APP_TITLE} backend stopped`,
    `The backend exited unexpectedly (code ${String(outcome?.code)}). The app will now close.`,
  );
  quitting = true;
  app.exit(1);
}

async function stopBackend() {
  const handle = backendHandle;
  if (!handle) {
    return;
  }
  backendHandle = null;
  const result = await handle.stop();
  if (!result.stopped) {
    errorLog(`the backend did not stop (pid ${String(result.pid)})`);
  }
}

// ---- lifecycle ----------------------------------------------------------------

if (!app.requestSingleInstanceLock()) {
  // A second launch is an operator who thinks the first one did not work: show them the
  // window they are looking for instead of starting a second backend against their project.
  app.quit();
} else {
  app.on("second-instance", () => {
    if (!mainWindow) {
      return;
    }
    if (mainWindow.isMinimized()) {
      mainWindow.restore();
    }
    mainWindow.focus();
  });

  app.on("web-contents-created", (_event, contents) => installNavigationGuards(contents));

  app.whenReady().then(async () => {
    // Nothing this app does needs a permission: no camera, no clipboard, no notifications.
    session.defaultSession.setPermissionRequestHandler((_contents, _permission, callback) =>
      callback(false)
    );
    registerOpenWindowIpc({
      ipcMain,
      channel: OPEN_WINDOW_CHANNEL,
      isKnownWindow: (name) => windowEntry(name) !== undefined,
      isTrustedSender: (url) => isSameOrigin(url, base()),
      openWindow: (name, query) => windows.open(name, query),
      log,
    });
    showMenu();
    try {
      const handle = await startBackend();
      createMainWindow((await handle.started).bootstrapUrl);
      const health = await handle.readiness();
      log(
        health
          ? `health ${health.status} (api v${health.api_version}, instance ${health.instance_id}, build ${health.build_id})`
          : "the backend did not answer /health",
      );
    } catch (error) {
      dialog.showErrorBox(`${APP_TITLE} could not start`, String(error?.message ?? error));
      quitting = true;
      await stopBackend();
      app.exit(1);
    }
  });

  app.on("before-quit", (event) => {
    if (quitting) {
      return;
    }
    quitting = true;
    event.preventDefault();
    windows.closeAll();
    stopBackend().finally(() => app.exit(0));
  });

  app.on("window-all-closed", () => app.quit());

  // Ctrl+C in the terminal, `kill` and a closed terminal are a quit like any other, so the
  // backend is stopped. A kill nothing can catch is covered by the backend's
  // `--exit-with-parent` pipe.
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) {
    process.on(signal, () => app.quit());
  }
}
