# KWTekken VOD Helper — the desktop shell

The Electron shell the 2026-12-01 decision chose (`docs/full-stack-plan.md`): one main window
with a native menu bar, one window per dialog, and the Python backend as a child process this
app starts and stops. `prototypes/electron-poc/` proved the approach; this is the shell that
replaces it.

The shell holds no application logic. Every screen, command and job is HTTP from the window to
the backend, using the session the bootstrap URL signed this app in with.

```text
main.js      Electron only: windows, menus, dialogs, lifecycle. Wires the modules below.
preload.js   Electron only: exposes window.tvhDesktop.openWindow and nothing else.
src/         Everything that is logic: testable without Electron.
  backend.js     finds tvh, reads its one `open:` line, stops the whole process tree
  windows.js     the dialog table (names, routes, titles, sizes) and the one-window rule
  menu.js        the File / Mode / Tools / Help template, built from callbacks
  ipc.js         what a page may ask for, and the bounds on it
  navigation.js  same origin in a window, the system browser for everything else
  diagnostics.js the codec report and the About text
test/        node:test checks. No dependencies, no Electron, no display.
```

## Run it

Needs Node 22.12+ and a `tvh` backend — either the wheel from packet 23a
(`uv tool install dist/tekken_vod_helper-*.whl`) or a checkout with the built UI.

```bash
cd desktop
npm install                  # pulls Electron; there is no lockfile in this packet
TVH_BACKEND=~/.local/bin/tvh npm start
```

The shell looks for the backend in this order:

1. `$TVH_BACKEND`
2. the bundle inside the installed app (`<resources>/backend/tvh`), and `resources/backend/tvh`
   beside this folder in a development checkout — packet 23c puts a backend there
3. `~/.local/bin/tvh` (where `uv tool install` puts it, and which a desktop session's `PATH`
   so often does not carry)
4. `PATH`

Nothing found is an error that says so and quits. It is started with `--no-browser --port 0`, the
`open: http://127.0.0.1:<port>/api/v1/session/bootstrap?token=…` line it prints is read (never
logged with its token), and that URL is the main window's first address: the backend swaps the
single-use credential for the session cookie and redirects, and every other window shares that
session because it shares the default session. When the app quits — or the main window closes —
the backend is stopped and the app exits only once it is gone.

## Menus and windows

**File** opens a video and quits. **Mode** is the three modes of the main window as a radio
group (Overlay Control `/live`, VOD Editor `/editor`, Upload Manager `/upload`), and it follows
the window when the operator navigates some other way. **Tools** opens the dialogs the shell owns
— the start.gg Bracket Picker, Settings, Recover Project and Match JSON — one window each,
focused rather than duplicated when already open. **Help** reports this build's codec support,
opens DevTools, and describes the build.

The dialog table lives in `frontend/src/windows.ts`; `test/windows.test.js` reads that file as
text and fails when the two tables disagree. A page asks for one through the bridge
(`window.tvhDesktop.openWindow(name, query)`); anything else a page tries — a foreign
navigation, a pop-up, a `file:` address — is cancelled or handed to the system browser.

File → Open Video… is present and **disabled**: a path the native picker chose still has no way
into the page. The bridge carries one message, by this packet's contract, and the plan forbids
parallel business logic in the shell (registering a grant from `main.js` would be exactly that),
so the item stays grey until the next packet adds the message that carries a picked path to the
Editor. The frontend's own Open video… control still works in the meantime.

## Tests

```bash
npm test          # node --test; 91 checks, no Electron, no network, no display
```

They cover the backend discovery order, the bootstrap line and its timeout, the early-exit and
process-tree-kill paths on fake processes, the window table's parity with `windows.ts`,
focus-instead-of-duplicate, the IPC bounds on a name and a query, the navigation allow/deny
rules, the menu template and every one of its callbacks, and the two Help read-outs.

The Electron-only parts are deliberately thin: `main.js` wires modules, `preload.js` exposes one
function. `test/preload.test.js` reads both as text, which is what keeps "the preload exposes
nothing but `openWindow`" a checked claim rather than a promise.

Nothing here is run against a real window in this repository: the checks need no display, and
the owner check runs them headless. The proof of concept's manual checklist
(`prototypes/electron-poc/README.md`) still belongs to a person on a machine with a screen.

## Not in this packet

Packet 23c does the shipping:

- `npm install` and a lockfile, then `electron-builder` for an AppImage and a Windows build;
- a real bundled backend in `desktop/backend/` (the `extraResources` slot in `package.json`
  already points at it, and the build fails until that directory exists) so the app needs no
  Python, no `uv` and no `PATH`;
- the app icon in `desktop/build/icon.png` (`files` in the build block already lists
  `icon.png`);
- the CI job that builds the UI, then the shell, then runs `npm test` headless;
- the manual smoke checklist on Linux and Windows, with `pgrep -af tvh` and Task Manager as the
  proof that quitting leaves no backend behind.
