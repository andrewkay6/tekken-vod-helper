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
const crypto = require("node:crypto");
const { app, BrowserWindow, Menu, dialog, ipcMain, nativeImage, session, shell } = require("electron");

const {
  ADVANCED_DATA_CHANNEL,
  CLOSE_WINDOW_CHANNEL,
  MODE_SIZE_CHANNEL,
  OPEN_VIDEO_CHANNEL,
  OPEN_WINDOW_CHANNEL,
} = require("./src/channels");
const backend = require("./src/backend");
const diagnostics = require("./src/diagnostics");
const {
  OPEN_VIDEO_DIALOG_FILTERS,
  registerAdvancedDataIpc,
  registerCloseWindowIpc,
  registerModeSizeIpc,
  registerOpenVideoReadyIpc,
  registerOpenWindowIpc,
  validateOpenVideoDelivery,
  validateOpenVideoPath,
} = require("./src/ipc");
const { deliverOpenVideoPick } = require("./src/native-grant");
const { MODES, buildMenuTemplate, modeForPath } = require("./src/menu");
const { createNavigationGuard, isSameOrigin } = require("./src/navigation");
const {
  MAIN_WINDOW_MIN_SIZE,
  createWindowManager,
  modeSize,
  resizeToModeSize,
  windowEntry,
  windowForPath,
} = require("./src/windows");

const APP_TITLE = "KWTekken VOD Helper";
const APP_ICON_PATH = path.join(__dirname, "icon.png");
const PRELOAD = path.join(__dirname, "preload.js");
const MAIN_WINDOW_SIZE = { width: 920, height: 800 };

function loadAppIcon() {
  const image = nativeImage.createFromPath(APP_ICON_PATH);
  return image.isEmpty() ? APP_ICON_PATH : image;
}

/**
 * This run's native-grant key: fresh on every launch, and only ever in two places — the
 * backend's spawn environment below, and the `X-TVH-Shell-Key` header of the one request
 * the shell's own picker makes (see `src/native-grant.js`). The launcher pops it from the
 * environment the moment the backend starts, so no child of that backend — FFmpeg
 * included — inherits it, and the key dies with this process. It never reaches a window:
 * the renderer gets the grant the request earned, not the key that asked for it.
 */
const shellGrantKey = crypto.randomBytes(32).toString("hex");

/** The mode the window opens in: Overlay Control, as the legacy app opens (`/live`). */
const DEFAULT_MODE = "live";

let backendHandle = null;
let backendInfo = null;
let mainWindow = null;
let currentMode = DEFAULT_MODE;
let quitting = false;
/** Where the View menu's checkbox stands; Overlay Control's disclosure mirrors it. */
let advancedDataShown = false;
/** A delivery the picker chose while the window still had to move to the Editor first: a
  native grant (`{kind, grant_id, name}`), or — when the grant could not be made — the
  picked path the name pre-fill flow delivers. */
let pendingOpenVideo = null;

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
  icon: loadAppIcon(),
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
    openVideo: openVideoPicker,
    advancedData: advancedDataShown,
    toggleAdvancedData: () => setAdvancedDataFromMenu(!advancedDataShown),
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
  // The mode owns the main window's size: `frontend/src/windows.ts` is the table, and every
  // switch — the menu, a navigation the page made itself, or a `setModeSize` message — lands
  // on the same geometry.
  resizeToModeSize(mainWindow, mode);
  mainWindow.loadURL(base() + route);
}

/** The View menu's checkbox: the shell's half of the advanced-data state, pushed to the page. */
function setAdvancedDataFromMenu(shown) {
  advancedDataShown = shown;
  showMenu();
  mainWindow?.webContents.send(ADVANCED_DATA_CHANNEL, shown);
}

/**
 * File → Open Video…: the native picker, the grant it earns, and the delivery.
 *
 * The Editor is the window a video is opened in, so a pick made anywhere else first moves the
 * main window there. The picked path is then asked of the backend over the route only this
 * shell may use (`src/native-grant.js`): on success the page gets the grant — `{kind,
 * grant_id, name}` — and opens the file directly; on any failure (backend not ready, 403,
 * 422, network error) the pick degrades to the name pre-fill it has always been, delivered
 * exactly as it always was, and the reason goes to the error log without the path or the
 * key. The delivery is held until the page says it is listening — the Editor's subscription
 * signals ready, and the shell then flushes the held delivery — because the load event fires
 * before React's screens mount, and a message sent at load time would arrive before anyone
 * is subscribed to hear it.
 */
async function openVideoPicker() {
  if (!mainWindow) {
    return;
  }
  const { canceled, filePaths } = await dialog.showOpenDialog(mainWindow, {
    title: "Open Video",
    buttonLabel: "Open",
    properties: ["openFile"],
    filters: OPEN_VIDEO_DIALOG_FILTERS,
  });
  if (canceled || filePaths.length === 0) {
    return;
  }
  const picked = validateOpenVideoPath(filePaths[0]);
  if (!picked.ok) {
    errorLog(`menu: ${picked.error}`);
    return;
  }
  const delivery = await deliverOpenVideoPick({
    base: base(),
    key: shellGrantKey,
    filePath: picked.path,
  });
  if (!delivery.ok) {
    // The reason is fixed text from `src/native-grant.js`: it names neither the path nor
    // the key, because the error log is read by people and machines alike.
    errorLog(`open video: ${delivery.error}`);
  }
  pendingOpenVideo = delivery.ok ? delivery.message : delivery.fallback;
  if (modeForPath(pathnameOf(mainWindow.webContents.getURL())) === "editor") {
    // The Editor is already on screen and subscribed, so the delivery can go straight down; a page
    // that was not listening gets the same delivery from the ready signal it sends on mounting.
    flushPendingOpenVideo();
    return;
  }
  setMode("editor");
}

/** Hands the held delivery to the main window, once; a later ready signal finds nothing to send. */
function flushPendingOpenVideo() {
  if (pendingOpenVideo === null || mainWindow === null) {
    return;
  }
  const held = pendingOpenVideo;
  pendingOpenVideo = null;
  sendOpenVideo(held);
}

function sendOpenVideo(delivery) {
  // The channel carries one of two shapes — a grant or the pre-fill path — and both are
  // checked before they go down, so neither can be widened by accident.
  const checked = validateOpenVideoDelivery(delivery);
  if (!checked.ok) {
    errorLog(`open video: a held delivery was refused (${checked.error})`);
    return;
  }
  mainWindow?.webContents.send(OPEN_VIDEO_CHANNEL, checked.delivery);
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
  // The app opens in Overlay Control, so it opens at Overlay Control's size — the mode table
  // in `src/windows.js` is the one opinion of the geometry, from the first paint onward.
  const initialSize = modeSize(DEFAULT_MODE) ?? MAIN_WINDOW_SIZE;
  mainWindow = new BrowserWindow({
    width: initialSize.width,
    height: initialSize.height,
    minWidth: MAIN_WINDOW_MIN_SIZE.width,
    minHeight: MAIN_WINDOW_MIN_SIZE.height,
    title: APP_TITLE,
    icon: loadAppIcon(),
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
  // No pending-pick flush here on purpose: the load event fires before React's screens mount,
  // so a path sent at this moment would arrive before the Editor subscribes to it. The Editor's
  // subscription signals ready (see `registerOpenVideoReadyIpc` below), and that signal — not
  // the load — is what releases a held pick.
  for (const event of ["did-navigate", "did-navigate-in-page"]) {
    mainWindow.webContents.on(event, (_changed, url) => {
      const mode = modeForPath(pathnameOf(url));
      if (mode !== null && mode !== currentMode) {
        currentMode = mode;
        showMenu();
        // A navigation the page made itself still lands on the mode's geometry.
        resizeToModeSize(mainWindow, mode);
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
    // The per-launch native-grant key rides the spawn environment and nowhere else: the
    // launcher pops it before anything the backend starts can inherit it, and the shell's
    // own environment is left without it.
    spawnEnv: { ...process.env, TVH_SHELL_GRANT_KEY: shellGrantKey },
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
    // A secondary window asking to close itself: the name is the shell's to find, from the
    // sender's own webContents, and the main window is never the answer.
    registerCloseWindowIpc({
      ipcMain,
      channel: CLOSE_WINDOW_CHANNEL,
      isTrustedSender: (url) => isSameOrigin(url, base()),
      findWindow: (contents) =>
        windows.names().find((name) => windows.current(name)?.webContents === contents) ?? null,
      closeWindow: (name) => windows.close(name),
      log,
    });
    // The page reporting where its Technical Settings disclosure stands moves the checkbox,
    // and nothing goes back: the page is the source of this change, not its destination.
    registerAdvancedDataIpc({
      ipcMain,
      channel: ADVANCED_DATA_CHANNEL,
      isTrustedSender: (url) => isSameOrigin(url, base()),
      setAdvancedData: (shown) => {
        advancedDataShown = shown;
        showMenu();
      },
      log,
    });
    // A page asking for a mode's geometry: the same table the menu and the navigations use.
    registerModeSizeIpc({
      ipcMain,
      channel: MODE_SIZE_CHANNEL,
      isTrustedSender: (url) => isSameOrigin(url, base()),
      modes: MODES.map((entry) => entry.key),
      resize: (mode) => resizeToModeSize(mainWindow, mode),
      log,
    });
    // The Editor saying it is listening releases a pick the shell held for a page that was
    // still loading. Only the main window hosts the Editor, the channel's one consumer, so a
    // signal from any other window is heard but not answered with a path it could not show.
    registerOpenVideoReadyIpc({
      ipcMain,
      channel: OPEN_VIDEO_CHANNEL,
      isTrustedSender: (url) => isSameOrigin(url, base()),
      onReady: (sender) => {
        if (sender === mainWindow?.webContents) {
          flushPendingOpenVideo();
        }
      },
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
