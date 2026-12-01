# Tekken VOD Helper — frontend

The web UI: React 19, TypeScript and Vite, built into `dist/` and served by the same Python
process that answers `/api/v1`. Node is only needed to build it; the running app needs neither
Node nor a network.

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

    src/api/client.ts            the typed HTTP client: /api/v1, same-origin, X-TVH-CSRF on writes
    src/App.tsx                  the shell: startup, the five workspaces, path routing, focus rules
    src/ErrorNotice.tsx          the one error presentation (server message, then code)
    src/features/editor/         the editor screen: project, matches, timeline
      api.ts                       the editor's own API, mirroring the project schemas
      video.ts                     the playback seam a timeline command reads its playhead from
      Editor.tsx                   the screen
      __fixtures__/                the request contract, replayed by tests/server/test_editor_contract.py

`App` takes `client` and an optional `editorApi`. The editor renders only when an `editorApi` is
handed to it, which is what keeps the shell testable without one; `main.tsx` is where the real
`ApiClient` and the `HttpEditorApi` built over it meet.

## Rules this directory is written against

- The toolchain is pinned. Nothing is added, removed or upgraded, and every dependency resolves
  from `frontend/.offline-npm/cache`.
- No remote URL. No CDN, no web font, no analytics — the built page has to work on an offline
  machine, and a test over the built `index.html` says so.
- One `<main>`, one `<h1>`, one `<h2>` per screen. A feature screen starts at `<h3>` and adds no
  landmark, no eyebrow label and no subtitle under a heading.
- Everything the operator can reach is keyboard-operable with a visible focus, and the layout
  holds at a 360px viewport with no sideways page scroll.
- No server path, no credential and no CSRF token is ever rendered: the API answers presence for
  paths (`state.paths`, `has_source_path`) and `has_password` for the OBS secret, and that is all
  a browser is given.
- A write is never repeated automatically. A refusal is shown, and the operator decides.
