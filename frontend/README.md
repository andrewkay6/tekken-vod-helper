# Tekken VOD Helper — frontend

The desktop app's UI: React 19, TypeScript and Vite, built into `dist/` and served by the same
Python process that answers `/api/v1`. Node is only needed to build it; the running app needs
neither Node nor a network. It is shaped as the Electron shell's windows
(`prototypes/desktop-mockups/mockups.html`), and it also runs in a browser as a fallback.

## Commands

Every command runs from the repository root through the vendored offline runner, which installs
from the pinned cache and never reaches the network:

```sh
python3 frontend/.offline-npm/run.py ci             # install the pinned lockfile
python3 frontend/.offline-npm/run.py run test       # vitest, on jsdom
python3 frontend/.offline-npm/run.py run typecheck  # tsc --noEmit
python3 frontend/.offline-npm/run.py run build      # dist/ + dist/build.json
```

With npm installed on the machine, `npm ci && npm run test` inside this directory is the same
three commands.

`dist/build.json` carries the `build_id` the server reports at `/api/v1/health`, so a launcher
can tell which bundle it is serving. The id is a digest of the emitted files, so rebuilding the
same source tree gives the same id.

## Layout

    src/theme.css                the mockups' tokens and component classes; dark only, imported once
    src/api/client.ts            the typed HTTP client: /api/v1, same-origin, X-TVH-CSRF on writes
    src/App.tsx                  the window frame: startup, the mode switch, path routing, focus rules
    src/windows.ts               the secondary windows' names, sizes and titles, and openWindow()
    src/ErrorNotice.tsx          the one error presentation (server message, then code)
    src/features/editor/         the VOD Editor screen: project, matches, timeline
      api.ts                       the editor's own API, mirroring the project schemas
      video.ts                     the playback seam a timeline command reads its playhead from
      Editor.tsx                   the screen
      __fixtures__/                the request contract, replayed by tests/server/test_editor_contract.py
    src/features/bracket/        the start.gg Bracket Picker window: tournaments, board, applies
      api.ts                       the picker's own API, mirroring the packet 18a start.gg schemas
      BracketPicker.tsx            the window

`App` takes `client` and the optional `editorApi` and `bracketApi`. Each screen renders only when
its own API is handed to it, which is what keeps the shell testable without either; `main.tsx` is
where the real `ApiClient` and the `HttpEditorApi` and `HttpBracketApi` built over it meet, sharing
one session and one CSRF token across both windows.

The main window answers `/live`, `/editor` and `/upload` as its three modes, plus `/export` and
`/detection`, which stay routable but live inside the VOD Editor in the desktop app. A secondary
window answers `/window/<name>`, with the name, size and title from `src/windows.ts`; opening one
goes through `openWindow()`, which prefers the Electron preload bridge `window.tvhDesktop` and
falls back to `window.open`. Nothing in this directory talks to Electron directly.

## Rules this directory is written against

- The toolchain is pinned. Nothing is added, removed or upgraded, and every dependency resolves
  from `frontend/.offline-npm/cache`.
- No remote URL. No CDN, no web font, no analytics — the built page has to work on an offline
  machine, and a test over the built `index.html` says so. The mockups' font links stay in the
  prototype: the stacks are named and fall back to what the machine has.
- Colours, radii and control sizes come from `src/theme.css` and nowhere else, and there is one
  theme: dark.
- A window fills itself. There is no page scroll at the mockups' sizes (1280x820 for the VOD
  Editor); a list scrolls inside the panel that owns it. Below the desktop widths the columns
  stack, because the browser is still a fallback.
- The screen says what it is once: the window's title bar, or one heading. No eyebrow label above
  a heading, no subtitle below one, no tagline and no caption beside either. Live status text is
  not decoration and is welcome.
- One `<main>` per window; a feature screen adds no landmark and starts below the frame's heading.
- The File, Mode, Tools and Help menus are the shell's native menus, so no page draws them. A
  separate window is asked for with `openWindow()`, never with an invented menu.
- Everything the operator can reach is keyboard-operable with a visible focus, and a shortcut chip
  only ever shows a key the screen actually binds.
- No server path, no credential and no CSRF token is ever rendered: the API answers presence for
  paths (`state.paths`, `has_source_path`) and `has_password` for the OBS secret, and that is all
  a browser is given.
- A write is never repeated automatically. A refusal is shown, and the operator decides.
- A control whose backend or screen does not exist yet is rendered disabled with a tooltip, and
  never sends a request.
