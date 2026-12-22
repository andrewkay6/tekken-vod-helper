# KWTekken VOD Helper — the desktop shell

The Electron shell the 2026-12-01 decision chose (`docs/full-stack-plan.md`): one main window
with a native menu bar, one window per dialog, and the Python backend as a child process this
app starts and stops. `prototypes/electron-poc/` proved the approach; this is the shell that
replaces it.

The shell holds no application logic. Every screen, command and job is HTTP from the window to
the backend, using the session the bootstrap URL signed this app in with.

```text
main.js      Electron only: windows, menus, dialogs, lifecycle. Wires the modules below.
preload.js   Electron only: the window.tvhDesktop bridge — openWindow, closeWindow, the two
             listeners, the advanced-data report, and the mode-size request. Nothing else.
src/         Everything that is logic: testable without Electron.
  backend.js     finds tvh, reads its one `open:` line, stops the whole process tree
  windows.js     the dialog table (names, routes, titles, sizes), the per-mode main window
                 sizes, and the one-window rule
  menu.js        the File / Mode / View / Tools / Help template, built from callbacks
  ipc.js         what a page may ask for, and the bounds on it
  native-grant.js the one HTTP call the main process makes for its own picker: the
                 per-launch key, the `X-TVH-Shell-Key` header, the picked path, and the
                 pre-fill fallback when the grant cannot be made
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
2. the bundle inside the installed app (`<resources>/backend/`), and `resources/backend/`
   beside this folder in a development checkout — packet 23c puts a backend there. When the
   bundle's `bundle-manifest.json` carries a `launch` record (packet 23d's portable bundles
   always do), the shell spawns that command — the bundled interpreter itself, e.g.
   `python/bin/python3 -m tekken_vod_helper` — with its args ahead of the shell's own flags;
   without one it falls back to the `tvh`/`tvh.exe` name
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
the window when the operator navigates some other way. **View** holds the legacy app's
**Show Advanced Data** checkbox: ticking it opens Overlay Control's Technical Settings section,
and toggling the section there ticks the box back. **Tools** opens the dialogs the shell owns
— the start.gg Bracket Picker, Settings, Recover Project and Match JSON — one window each,
focused rather than duplicated when already open. **Help** reports this build's codec support,
opens DevTools, and describes the build.

File → Open Video… is live: the native picker offers two filters — Videos (`.mp4`, `.mkv`,
`.mov`) and TVH projects (`.tvh.json`, with plain `.json` alongside it because an OS file dialog
matches a filter by the *final* extension, and the path check keeps refusing anything that is not
really one of the four). The pick then goes straight to the backend through the route only this
shell may use — `POST /api/v1/files/native-grants`, from the main process, with the per-launch key
in the `X-TVH-Shell-Key` header and no `Origin` header (the route refuses any request that carries
one, and every browser `fetch` does). A success answers the same grant model the file family
answers with, and the Editor opens the file directly — a video becomes the media its preparation
flow starts from, a project loads through the same route the project form uses — holding nothing
but the grant, the file's base name, and whether it is a video or a project.

The key's lifetime is the whole of the route's safety: the main process generates a fresh
`crypto.randomBytes(32)` hex key on every launch, hands it to the backend only through the spawn
environment (`TVH_SHELL_GRANT_KEY`, beside the backend's other environment), and uses it only for
that one header. The launcher pops it from the environment the moment the backend starts, so no
child of that backend — FFmpeg included — inherits it; it lives in the route's own closure and in
this process's memory, and dies with them. It never reaches a window: the renderer gets the grant
the request earned, not the key that asked for it, and with no key configured the route does not
exist at all (`tvh` in a browser answers 404 for the path).

On any failure — the backend not up yet, 403, 422, a network error, a malformed answer — the pick
degrades to the name pre-fill it has always been, delivered exactly as it always was, and the
reason goes to the shell's error log without the path or the key. Delivery to the page is by the
page's ready signal, not by a load event: a pick that lands while the window is still moving to
the Editor is held, and the Editor's `onOpenVideo` subscription — which the bridge turns into one
`"ready"` message, the only payload the page may send on that channel — is what releases it,
because the load event fires before React's screens subscribe. The channel carries one of two
shapes, both validated before they are sent: the grant `{kind, grant_id, name}`, or the picked
path string for the Editor's pre-fill form (the Editor puts the picked file's *name* into that
form, because the browser-facing grant route names a shared folder and a path under it, so the
operator confirms the folder and the existing submit does the granting).

The main window's size belongs to the mode: `frontend/src/windows.ts` owns the table
(`MODE_SIZES`), `src/windows.js` mirrors it, and `test/windows.test.js` fails when the two
disagree. Switching modes — by menu, by a navigation the page made itself, or a `setModeSize`
message — resizes the window to that one geometry, never below the window's minimum bounds, and
never while the window is maximized or full screen.

The dialog table lives in `frontend/src/windows.ts`; `test/windows.test.js` reads that file as
text and fails when the two tables disagree. A page asks for one through the bridge
(`window.tvhDesktop.openWindow(name, query)`); anything else a page tries — a foreign
navigation, a pop-up, a `file:` address — is cancelled or handed to the system browser. A
secondary window can also ask its own window to close
(`window.tvhDesktop.closeWindow()`): the message carries no name, the shell finds the sender's
window itself, and the main window is never the answer. The character picker draws the Close
button that sends it; the other five dialogs are still the title bar's business.

## Tests

```bash
npm test          # node --test; 130 checks, no Electron, no network, no display
```

They cover the backend discovery order, the bootstrap line and its timeout, the early-exit and
process-tree-kill paths on fake processes, the window table's and the mode-size table's parity
with `windows.ts`, focus-instead-of-duplicate, the IPC bounds on a name and a query, the
close-window secondary-only guard, the advanced-data and mode-size validation, the ready signal
and the picked-path bounds, the native-grant request (the key header, the absent Origin, the
fallback, and the key's one spawn-env home), the maximized/full screen resize skip, the
navigation allow/deny rules, the menu template and every one of its callbacks, and the two Help
read-outs. The bridge event fakes carry the sender the way Electron's `IpcMainEvent` does —
`event.sender` *is* the WebContents — so a handler that reaches one level deeper for it fails
the checks.

The Electron-only parts are deliberately thin: `main.js` wires modules, `preload.js` exposes
the bridge and nothing else. `test/preload.test.js` reads both as text, which is what keeps
"the preload exposes the bridge and nothing beyond it" a checked claim rather than a promise.

Nothing here is run against a real window in this repository: the checks need no display, and
the owner check runs them headless. The proof of concept's manual checklist
(`prototypes/electron-poc/README.md`) still belongs to a person on a machine with a screen.

## Shipping (packets 23c and 23d)

The bundle, the icon and the CI jobs are in place, and since packet 23d the bundles are
portable: a pinned python-build-standalone runtime with the wheel installed into it, launched
through the manifest's `launch` record. `desktop/backend/` and `desktop/icon.png` are
**staged, never committed** — the same rule as `frontend/dist`: the build produces them, the
repository carries the sources.

### The backend bundle

`scripts/build_desktop_bundle.py` stages the self-contained backend into `desktop/backend/`
(the `extraResources` slot in `package.json` copies it to `<resources>/backend/`, where
`src/backend.js` looks for it). The production invocation — packet 23d's portable mode — is
`--python-runtime` alone, pointing at an extracted python-build-standalone `install_only`
tree (`python/` with `bin/python3` on POSIX, `python.exe` at its root on Windows) that
**already has the wheel pip-installed into it** (`<runtime python> -m pip install
dist/*.whl`; the CI job does exactly that):

```bash
python3 scripts/build_desktop_bundle.py \
    --out desktop/backend \
    --python-runtime path/to/extracted-install-only-python
```

What it stages, and why each piece sits where it does:

- **The launch record** — the manifest's `launch` block: `python/bin/python3` on POSIX,
  `python/python.exe` on Windows (forward slashes on every target), each with the args
  `["-m", "tekken_vod_helper"]`. The shell spawns that command directly, so the bundle needs
  no `PYTHONPATH` and no separate `site-packages/`, and Windows needs no launcher executable
  at all (the owner's decision: no `.exe` is produced or patched). A packet 23c bundle —
  `--wheel`/`--repo`/`--venv` staging — keeps the old entrypoint contract instead: `tvh` on
  POSIX (a generated launcher that execs the staged interpreter) and `tvh.exe` on Windows
  (a copied console script); a launch-based Windows bundle records `entrypoint: null`.
- **The interpreter** under `python/`, from `--python-runtime` (a standalone tree such as
  python-build-standalone, pinned in `desktop/python-runtime.json`) or `--venv` (a venv with
  the wheel already installed — its `Scripts/tvh.exe` is the Windows entrypoint). With the
  pinned standalone tree the app needs no system Python, no `uv` and no `PATH`; a `--venv`
  bundle still depends on the build machine (see below).
- **FFmpeg** — `--ffmpeg-dir` copies `ffmpeg`/`ffprobe` (or their `.exe` variants) *beside the
  staged interpreter*, which is exactly where `ffmpeg_tools._resolve_local_tool` looks: it
  derives the search root from `sys.executable` — so `--ffmpeg-dir` without a runtime is
  refused rather than planted where nothing would resolve it. The CI jobs stage **no FFmpeg**:
  the app runs on the operator's system install (`docs/install.md`), and `docs/licensing.md`
  records what bundling one would obligate — an LGPL-only *static* build from an explicit,
  pinned archive, checksum-verified, license text and source offer staged. The app runs fine
  without bundled media tools (one startup line, no clipping).
- **The icon** — `desktop/icon.png` is staged from the committed
  `tekken_vod_helper/kwtekken-icon.png` (`--icon-out` to move it), so `electron-builder`'s
  `files` list finds its icon without a second binary copy in the repository.
- **`bundle-manifest.json`** — version (from `tekken_vod_helper.__version__`), `build_id`
  (from the staged UI's `_web/build.json`), target OS, entrypoint name (or `null` for a
  launch-based Windows bundle), the `launch` block when there is one, `bundled_ffmpeg`,
  `self_contained`, and SHA-256 digests of the staged binaries and assets.

`--verify-only <dir> --target <os>` re-checks an already staged bundle: entrypoint (or
`launch.command` — present, relative, not escaping the bundle — plus an import probe that
runs `tekken_vod_helper`, `fastapi` and `uvicorn` through the staged interpreter), package
complete (`_web/index.html`, `_web/build.json`, `overlay_static/`, `characters.txt`,
`cutting-policy.md`, `kwtekken-icon.png`), version and build id single-sourced, every digest
matching, and — unless `--allow-non-self-contained` lifts it — nothing inside referencing a
path outside itself. `tests/distribution/test_bundle.py` is the contract; the CI jobs run both
the build and the verify.

### Self-contained or preview: the rule the builder enforces

A bundle that reads the build machine starts on the build machine and nowhere else. A copied
venv does exactly that: its `pyvenv.cfg` names the base interpreter by an absolute path on the
build machine (a Windows venv's `python.exe` is a redirector to it), so the artifact would run
on the runner and fail on a user's machine. The builder therefore scans the staged tree for
references that do not move with the bundle — `pyvenv.cfg` `home`/`base-*`, Debian-style
`orig-prefix.txt`, an entrypoint shebang naming an absolute interpreter (an in-bundle absolute
path counts too: it names the build machine's copy of the bundle; quoted tokens are handled),
and — read out of the *whole* entrypoint, because pip's real launcher stubs are ~108 KB and
more — the `#!<absolute python.exe>` line a copied pip console script records in its bytes
before its appended script zip — and **refuses** a bundle with any, unless
`--allow-non-self-contained` says it is a preview; then the manifest records
`self_contained: false` and verification lifts the requirement for it.

A launch-based runtime bundle (packet 23d) is the production path and verifies with the
requirement in place: the pinned `install_only` tree carries no `pyvenv.cfg`, the wheel is
pip-installed *inside* it, and the shell launches the interpreter the manifest names — a
clean tree stages as `self_contained: true` on both platforms. A runtime tree that somehow
grew a `pyvenv.cfg` is still refused: the scan does not care how the tree got there.

On top of the scan, **every bundle that stages a copied launcher executable carries an
unconditional finding**: the only Windows entrypoint the builder can stage there is a copied
console script, and none of those is relocatable — so a venv-based Windows bundle is a
preview by construction. That rule is about launcher executables only; it does not apply to
`launch`-based runtime bundles, which stage no launcher. The remaining venv uses are
development conveniences: `--venv` bundles are previews, and `--wheel`/`--repo` staging with
a Windows target is still refused (the copied launcher runs `python.exe` without a
`PYTHONPATH`, so it could not see a staged `site-packages/`). See `docs/licensing.md` for
what each runtime and media tool obliges the app to ship.

### The CI jobs

`.github/workflows/release.yml` carries two jobs beside 23a's wheel pipeline:

- **`desktop-test`** — `cd desktop && node --test "test/*.test.js"` (no Electron, no display,
  no network) and `tests/distribution/test_bundle.py`, on a pinned Python;
- **`desktop-build`** — a two-platform matrix (`ubuntu-latest` → `dist:linux` AppImage,
  `windows-latest` → `dist:win` NSIS + zip) that reads the runtime pin
  (`desktop/python-runtime.json`: release, asset names, SHA-256 digests), downloads the
  platform's `install_only` asset with `curl`, verifies its digest against the pin
  (`sha256sum -c` on Linux, PowerShell `Get-FileHash` on Windows) and fails on mismatch,
  extracts it, `pip install`s the wheel into it, stages `desktop/backend/` and
  `desktop/icon.png` through `build_desktop_bundle.py --python-runtime` (no preview flag),
  verifies the bundle the same way, installs the shell's dependencies (`npm ci` when a
  lockfile exists, `npm install` otherwise) and runs `electron-builder`. It uploads the
  installers only — never the unpacked app tree electron-builder also leaves in `dist/` — as
  **`tvh-desktop-linux` / `tvh-desktop-windows` artifacts**. They are portable (the manifest
  records `self_contained: true`), but they are still **not attached to tagged releases**:
  the `release` job attaches the wheel alone until the owner's first real CI run proves the
  installers. `workflow_dispatch` builds and uploads the artifacts without creating a
  release.

### Still open

- Attaching the desktop artifacts to `v*` releases once the owner's first real CI run proves
  the installers (the release job is deliberately untouched until then).
- `desktop/package-lock.json`: committing it needs a networked `npm install`, which this
  snapshot does not have; the CI job prefers `npm ci` the moment the lockfile lands.
- The manual smoke checklist on Linux and Windows (the proof of concept's list plus the four
  bridge flows 23b added), with `pgrep -af tvh` and Task Manager as the proof that quitting
  leaves no backend behind — now also the check that the bundled interpreter starts on a
  machine that never built the bundle.
- The FFmpeg decision, if a bundled FFmpeg is ever wanted: an explicit, pinned, LGPL, static
  archive, checksum-verified, with license text and source offer staged (`docs/licensing.md`).
