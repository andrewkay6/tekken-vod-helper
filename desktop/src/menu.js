"use strict";

/** The menu bar, as data: a template built from callbacks, with nothing Electron in it.

  The shape is the legacy Tk app's (`tekken_vod_helper/app.py::_build_menu`) narrowed to what
  `docs/full-stack-plan.md` approved for the desktop shell: File, Mode, Tools and Help. A
  later packet that adds a control adds one object here and one callback in `main.js`, and
  `test/menu.test.js` is what keeps the two in step.
*/

/** The three modes, in the order the switch and the menu show them, with the route each is. */
const MODES = [
  { key: "live", label: "Overlay Control", route: "/live" },
  { key: "editor", label: "VOD Editor", route: "/editor" },
  { key: "upload", label: "Upload Manager", route: "/upload" },
];

/** The tools the shell can put in front of the operator without leaving the app. */
const TOOLS = [
  { label: "start.gg Bracket Picker", window: "bracket-picker", accelerator: "CmdOrCtrl+B" },
  { label: "Settings", window: "settings", accelerator: "CmdOrCtrl+," },
  { label: "Recover Project", window: "recover-project" },
  { label: "Match JSON", window: "match-json" },
];

const DEFAULTS = {
  live: "live",
  editor: "editor",
  upload: "upload",
};

/** The mode a route belongs to, or `null` when the route is not one of the three. */
function modeForPath(path) {
  const pathname = String(path ?? "");
  const found = MODES.find((mode) => mode.route === pathname);
  return found ? found.key : null;
}

function noOp() {}

/**
 * The application menu's template.
 *
 * `actions` is the whole interface to the shell: `setMode`, `openWindow`, `quit`,
 * `showCodecSupport`, `toggleDevTools`, `showAbout`, and `currentMode` for the radio state.
 * `openVideo` is optional, and its absence is what renders File → Open Video… disabled:
 * a native pick still has no way into the page (see the packet's progress entry), and a
 * control that silently threw a path away would be a worse lie than one that is grey.
 */
function buildMenuTemplate(actions = {}) {
  const {
    currentMode = DEFAULTS.editor,
    setMode = noOp,
    openWindow = noOp,
    openVideo,
    quit = noOp,
    showCodecSupport = noOp,
    toggleDevTools = noOp,
    showAbout = noOp,
  } = actions;

  return [
    {
      label: "File",
      submenu: [
        {
          label: "Open Video…",
          accelerator: "CmdOrCtrl+O",
          enabled: typeof openVideo === "function",
          click: typeof openVideo === "function" ? openVideo : noOp,
        },
        { type: "separator" },
        { label: "Quit", accelerator: "CmdOrCtrl+Q", click: quit },
      ],
    },
    {
      label: "Mode",
      submenu: MODES.map((mode) => ({
        label: mode.label,
        type: "radio",
        checked: mode.key === currentMode,
        click: () => setMode(mode.key),
      })),
    },
    {
      label: "Tools",
      submenu: TOOLS.map((tool) => ({
        label: tool.label,
        accelerator: tool.accelerator,
        click: () => openWindow(tool.window),
      })),
    },
    {
      label: "Help",
      submenu: [
        { label: "Codec Support…", click: showCodecSupport },
        { label: "Toggle DevTools", accelerator: "CmdOrCtrl+Shift+I", click: toggleDevTools },
        { label: "About", click: showAbout },
      ],
    },
  ];
}

module.exports = { DEFAULTS, MODES, TOOLS, buildMenuTemplate, modeForPath };
