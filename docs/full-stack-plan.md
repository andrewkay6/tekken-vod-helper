# Full stack migration plan

Status: proposed implementation plan; no runtime changes yet. Created 2026-10-21
on `plan/full-stack-single-app`, based on `3f141cb`.

## Product decision

Build a local-first full stack application: a web interface backed by the existing
Python media and integration code. Ship both together. The ordinary user opens
**Tekken VOD Helper**, works in one window, and closes it when finished. Starting
a server, choosing ports, installing Node, and managing two processes are developer
or operator concerns, never steps in the normal user workflow.

Recommend **FastAPI + Uvicorn**, **React + TypeScript + Vite**, and a thin
**pywebview launcher**. Python remains the backend language; Tkinter and VLC are
replaced as presentation dependencies. Use a single backend process and one
background execution lane initially. Keep JSON projects and export sidecars;
there is no immediate need for a database, Redis, Celery, or separate frontend
hosting. This is a recommendation to validate in the first milestone, not an
assertion that packaging and codec compatibility have already been proved.

Assume Windows is the first release target because the existing setup and
credential storage target Windows. Require headless backend tests on Linux.
Validate the shell on the actual Windows target before building out the UI.
Mac/Linux desktop distribution is a later milestone with its own smoke tests.

> **2026-11-29 owner decision — cross-platform browser/server-first:**
> Pivot the primary target from a Windows-only `pywebview` wrapper to a truly
> cross-platform **browser/server-first** application (`python -m tekken_vod_helper serve`,
> running locally on Linux, macOS, or Windows — or hosted on devbox over Tailscale).
> Standard browsers handle the UI and H.264/AAC MP4 playback (with remux/proxy fallback
> in packet 12). Native desktop shell packaging (`pywebview`, packet 05) and Windows
> installer bundling (packet 23) become optional later milestones rather than gates on
> Gates B and C. Credential storage (packet 20) uses a cross-platform provider interface
> (local store / OS keyring, keeping Windows Credential Manager as one backend).

> **2026-12-01 owner decision — desktop-shaped app in an Electron shell:**
> After trying the packet 23a build, the owner wants the app to keep HTML/CSS for its UI
> but match the legacy desktop app's shape and windows. That means one main window with a
> native menu bar and the Overlay Control, VOD Editor and Upload Manager modes. Its dialogs
> each open in their own window: the start.gg Bracket Picker, Settings, the character
> pickers, Recover project, Match JSON and Match YouTube video. Browser use is expected to
> be rare and stays only as a fallback.
>
> The shell is **Electron**, not pywebview. It was chosen for one engine on Windows and
> Linux, H.264/AAC playback without system codecs, native menus, modal and child windows,
> and native file dialogs. The shell stays thin: it starts and stops the Python backend and
> owns windows, menus and file dialogs. Every feature still goes through the HTTP API, so a
> later move to Tauri would replace only the shell.
>
> Distribution becomes an AppImage (Linux) and an installer (Windows) carrying a bundled
> Python backend; this replaces the planned Windows bundle (23b). The `tvh` wheel
> (packet 23a) remains for development and headless server use. Packet 05 returns as an
> Electron proof of concept before screen work resumes, and each screen packet follows
> the legacy layout in tekken_vod_helper/app.py.

The [packet backlog](full-stack-packets.md) is the implementation order. The
[Qwen handoff](full-stack-qwen.md) defines how to execute one packet at a time.

## One application, two deliberate modes

| Concern | Default application | Explicit server-only mode |
| --- | --- | --- |
| Entry point after cutover | `python -m tekken_vod_helper` or installed shortcut | `python -m tekken_vod_helper serve` |
| Interface | One branded native window displaying the web UI | Same UI available in a browser, API also available |
| Listener | Loopback, allocated port | Loopback by default; operator chooses bind/port |
| Lifetime | Launcher owns API and child processes | Operator owns service; browser disconnect does not stop it |
| File selection | Native picker through a very small shell bridge | Picker rooted in configured server media/output directories |
| Exit | Save/recover changes; resolve active jobs; terminate owned children | SIGINT/SIGTERM initiates orderly shutdown |
| Dependencies | Installer includes backend and built UI; webview prerequisites checked | Backend dependencies and bundled UI; no Tk, VLC, or shell required |

Use an opt-in `desktop-web` entry during migration; leave the existing entry point
working until parity gates pass. At cutover make the web app the default and retain
an explicit `desktop-legacy` command for one transition release.

The shell provides only open/save/folder dialogs, window focus, and lifecycle.
Editing, export, detection, and integrations must all work through the HTTP API.
Do not implement parallel business logic in the shell bridge.

On launch show a branded loading/error window, start the loopback API, wait for a
readiness response that includes the expected instance ID and frontend build ID,
then navigate to the app. Never show a blank window while silently starting.
Bound startup and shutdown waits; expose a copyable diagnostic on failure.
An app-data lock plus authenticated local activation channel makes a second launch
focus the existing window. A stale lock or an unrelated occupied port must not be
mistaken for a healthy instance. Never kill a process simply because it owns a port.

Closing with a running job offers **Keep working**, **Wait then quit**, or
**Cancel job and quit**. Default close with no job flushes pending edits/recovery,
stops workers and API, and leaves no child FFmpeg/model-request processes behind.
Do not use browser unload events or heartbeat loss as shutdown authority. In
server-only mode reconnecting shows persisted project state and job status.

## What the repository tells us

| Existing area | Migration treatment |
| --- | --- |
| `app.py` (~6,300 lines) | Extract behavior in small units before adding API wrappers; never import this module from the new backend |
| `models.py`, `util.py` | Preserve project compatibility and timestamp rules; add API schemas separately |
| `_build_export_jobs`, export writers in `app.py` | Move into UI-independent services and characterize current output. Ends and holds now come from `boundary_review.export_plan`, so a service re-run must keep holding a clip rather than cutting it |
| `ffmpeg_tools.py` | Reuse slicing/probing; add owned-process cancellation through a separate runner. `slice_clip` already returns a cut receipt, which the service keeps writing |
| `thumbnails.py` | Done in packet 01: PIL drawing lives here with no `ImageTk` import, and the Tk photo adapters live in `desktop/images.py` |
| `desktop/images.py` | Desktop-only Tk bridge; imports loudly fail without `PIL.ImageTk` so a headless host can never load a half-working shell |
| `boundary_workflow.py`, analyzer/reasoning/media/scoring modules | Reuse algorithms and budget/cache/provenance rules; wrap as jobs without changing cutting policy |
| `boundary_*` modules (24 files, ~27,500 lines) | Already headless: `boundary_review_flow.py` deliberately holds the reviewer behaviour with no widgets, and all 24 import with Tk, VLC, customtkinter and `PIL.ImageTk` blocked. They enter the migration as services behind packet 22's detection job, not as new code to port |
| `overlay_server.py`, `overlay_static/` | Preserve OBS-facing URLs and state contract during migration. The scoreboard history it appends is a file contract (below), so packet 16 keeps it |
| `obs_client.py`, `startgg_client.py` | Keep transport code, extract controller decisions and caches |
| `youtube_client.py`, upload methods in `app.py` | Preserve matching, review, local saves, explicit submission, playlist behavior; resumable session state is a new on-disk contract (below) |
| `discord_notify.py`, `discord_commands.py` | Not reached from `app.py` at all: the announcement scripts and gateway bot import them directly, so they are already headless services. Migration treats them as out of scope for Gates A-D and keeps the existing rule that posting is always explicit |
| `windows_credentials.py` | Preserve Windows credential targets; inject a credential interface for tests and headless platforms |
| `scripts/setup-windows-shortcut.ps1` | Switch launcher only at cutover; add a reproducible distribution build. It installs `requirements.txt`, which keeps resolving to the same set after packet 01's dependency split |
| `scripts/archive_event_vod.py`, `scripts/move_vods_to_storage.py` | Operator tooling outside the application; the archive's four-way SHA-256 agreement and JSON receipt stay a script contract. Not part of any gate |
| `prototypes/mobile-review/` | The post-event review page, explicitly out of scope here. Its range-serving `server.py` is kept as evidence for packet 06, not as code to migrate |

Important compatibility examples: marking a start within 0.25 seconds of an
existing start is rejected; adding a new start fills the preceding unset end;
explicit export ends are capped to known duration; other ends derive from the next
start or video duration. Preserve stable `tvh-...` IDs, actual output layout,
manifest relocation, title shortening, saved video-ID matches, and recovery
dismissal. The README describes copies in match folders, but current
`_build_export_jobs` writes clips directly into `_youtube_uploads`; fixtures must
capture the code's actual behavior before anyone changes the documentation or layout.

Sidecar contents have moved since this table was first written, and the packet 00
goldens now record the current output:

* `match.json` starts from `MatchSegment.to_dict()`, which writes the optional
  `recovery` and `review` blocks when they hold anything. Planning an export builds
  the review panel, and the panel projects its own reading onto every row, so a
  planned export now writes `review: {"orientation": ..., "decisions": [...]}` into
  each `match.json` even for a hand-marked project. A recovered row additionally
  carries its whole `recovery` block.
* `_youtube_uploads/manifest.json` keeps `version`, `upload_directory` and
  `entries`, and adds `held`, `unplaced_play` and `review_counts` whenever the
  writer was given the export plan that `_build_export_jobs` just built. A held
  clip is absent from `entries` and present in `held` with its reasons: the plan
  that holds a boundary and the manifest that ships must not disagree.
* Each written clip gets a sibling `<clip name>.cut-receipt.json` from the
  `slice_clip` receipt, naming the requested bounds and the cut mode asked for and
  used. A copy is explicitly recorded as starting on a keyframe, and the delivered
  source range is recorded as *not measured* in both modes.
* Overlay scoreboard changes append one JSON line per visible change to
  `overlay-YYYY-MM-DD.jsonl` under the configured history directory
  (`~/Videos/tvh-overlay-history` by default); appearance-only edits are not
  recorded, and a failed append is swallowed so the live overlay survives.
* A full-VOD upload session persists its resumable session URI with the file
  identity (absolute path, size, mtime) in a sidecar state file, and resumes from
  the offset YouTube confirms. A state file that does not match the file is not a
  resume point.

## Runtime and dependency configuration (packet 01)

Dependency groups now live in four files, so "what the backend needs" is a
question with a short answer:

| File | Installs | Used by |
| --- | --- | --- |
| `requirements-base.txt` | Pillow, websocket-client | headless backend, integrations, detection |
| `requirements-desktop-legacy.txt` | base + customtkinter, python-vlc | the legacy Tk shell only |
| `requirements-test.txt` | base + pytest | the test suite |
| `requirements.txt` | base + desktop-legacy | unchanged entry point for `scripts/setup-windows-shortcut.ps1` and the README |

`requirements.txt` resolves to the same set it always did; the split only lets a
headless install stop pulling GUI packages. Tk itself is not a wheel: it comes from
the interpreter (bundled by the Windows installer, `python3-tk` on Linux), which is
why it is a comment in `requirements-desktop-legacy.txt` rather than a line item.

**Supported backend Python: CPython 3.13.** That is the version this packet was
actually verified on (3.13.5, Linux): the headless import contract, the repaired
packet 00 goldens and the thumbnail generation check all pass there, and it is the
interpreter packet 02 should target until a wider matrix is tested. No
`requires-python` floor is declared below 3.13 yet; picking one is a packet 02
decision that needs a real run against it. The dev host's 3.14.8 is recorded in
the progress ledger and has not been re-verified since the resync.

**The legacy app's Python 3.8 claim is not a backend claim.** `README.md` still
describes the Python that the Windows setup script creates for the Tk shell, and
`requirements-base.txt` keeps its per-version Pillow markers so that install path
resolves exactly as before. Nothing in the new backend, its tests or its packaging
has ever run on 3.8, and no packet should infer otherwise.

> **2026-12-01 packet 23a — the installable distribution exists.** `pyproject.toml` now
> carries the packaging metadata for the headless server set (`requirements-server.txt`
> resolved for Python 3.13, the GUI packages behind an optional `desktop` extra),
> `scripts/build_release.py` stages the built UI inside the package and produces a pure
> `py3-none-any` wheel, and that wheel installs `tvh`, which serves on loopback and opens
> the browser already signed in. The requirements files above keep their job: they are how
> a checkout and the legacy desktop setup install, and `requirements.txt` still resolves as
> it always did. The dependency list is deliberately duplicated in `pyproject.toml` — a
> build backend cannot resolve a requirements file without a network — and
> `tests/distribution/test_pyproject.py` fails when the two disagree. Not in this packet:
> the Windows no-prerequisites bundle with FFmpeg inside it (23b) and the cutover of
> `python -m tekken_vod_helper` (25). See the packet 23a entry in
> [the ledger](full-stack-progress.md).

## Target boundaries and contracts

```text
launcher / installed shortcut             browser (explicit server mode)
             |                                       |
        native webview -------------------------------+
             | HTTP, same frontend build
     FastAPI: /api/v1/* + built UI + registered media
             |
     services: projects / editing / exports / uploads / live / detection
             |
     existing models, clients, media code + owned job runner
             |
     local files / FFmpeg / OBS / start.gg / YouTube / configured local LLM
```

Proposed locations: `services/` for UI-independent behavior, `server/` for schemas,
routes, authentication and application lifespan, `runtime/` for jobs/media cache,
`desktop/` for shell/lifecycle, all under `tekken_vod_helper/`; `frontend/` for UI.
Keep routers and UI screens small and organized by feature.

* One active project per application instance in v1. The server owns committed
  state; the frontend owns unsaved form drafts. Commands return the updated state
  and revision. Flush drafts before selection changes, exports, and close.
* API project envelope: `{project_id, revision, state}`. Runtime match IDs live
  outside legacy `ProjectState` JSON; they survive edits/reordering within the
  session and are rebuilt on project load. API edits address IDs, not list indexes.
  A replacement match-list import returns a new ID mapping atomically.
* Every mutation carries `expected_revision`. A stale write returns 409 and leaves
  state untouched. The UI offers reload/reapply; it must not silently overwrite.
  Export/detection inputs are immutable snapshots tied to a project revision.
* Preserve legacy `.tvh.json` import/export. Store runtime IDs, revisions, job
  history, and recovery metadata separately in app data. Atomic replace for JSON
  writes; relocate missing source/portrait paths through the UI. Never overwrite
  a user project just by opening or recovering it.
* Initial API families: `/health`, `/capabilities`, `/project` (load/save/recover,
  commands), `/files` (approved roots/picker registration), `/media/{id}`,
  `/jobs`, `/overlay`, `/integrations/{obs,startgg,youtube}`. Freeze exact request,
  response, and error schemas in the packet that introduces each family.
* Errors: `{code, message, details, retryable}`; no stack traces or credentials in
  responses. Separate dependency errors, invalid edits, conflict, and job failure.
  API paths must return JSON errors rather than the SPA HTML fallback.
* Start with polling `/jobs/{id}` at roughly one second while a job is active;
  stop polling on completion and pause in inactive views. No WebSocket requirement.
  Persist `queued/running/succeeded/failed/cancelled/interrupted`, progress phase,
  log cursor, snapshot revision, and artifact references. On restart mark orphaned
  running jobs interrupted; never automatically replay a YouTube submission.
* Use one resource-heavy worker lane initially. Job admission rejects conflicting
  work with an actionable response. HTTP handlers never perform blocking encoding,
  detection, OAuth waits, or external API calls on the event loop. Cancellation
  propagates to process groups and bounded network timeouts; report cancellation
  only after execution actually stops. Partial artifacts stay explicitly incomplete.

## Media and file UX: the first technical gate

Open local recordings by reference; do not upload a multi-hour recording back to
the same machine. The picker registers a file and yields an opaque media ID.
Server-only paths always refer to the server's filesystem. Show that distinction
in that mode, provide approved-root browsing and path remapping, and avoid implying
that a browser file input grants the server a usable local path. Client uploads
and a remote desktop shell are deferred.

Probe container, video/audio codecs, duration and timestamp origin. Serve playable
sources with correct MIME, HEAD, Content-Length and byte-range responses. Test
206 partial ranges, suffix ranges, 416 invalid ranges, seeking, and disconnects.
Use a library response implementation where possible.

Playback strategy, selected automatically with a visible explanation:

1. Direct playback for a proven compatible source and renderer.
2. Remux compatible MKV streams to a cached MP4 without changing source timing.
3. For unsupported codecs, generate an H.264/AAC preview proxy as a cancellable job.
   Source frames remain available for marking/review while the proxy prepares.

Exports always use the original source. Preserve source timestamp mapping in
proxy metadata, including nonzero starts and variable frame rate. Browser playback
time alone is not a claim of frame accuracy; exact review uses FFmpeg-extracted
source frames with source timestamps. A preview cannot change cut semantics.
Cache by source identity (resolved path, size, modification time, stream settings),
write into a temporary artifact and publish on success, invalidate changed sources,
cap disk usage, and never evict active playback. Display preparation progress,
disk-full failures, and retry/cancel controls.

Before committing to the shell, manually test native Windows WebView playback on
an actual OBS recording, MKV H.264/AAC, an unsupported-codec fixture, and a long VOD.
Proposed acceptance budgets: ordinary compatible source playable within 3 seconds
after probe on a local SSD; seek response within 1 second; no full-source copy for
direct mode; UI remains responsive during every job. Record machine, fixture and
timings. Proxy completion depends on duration/hardware and must not block editing.
If shell playback or lifecycle fails, resolve or revise the architecture here
(evaluate a bundled Chromium shell); do not proceed hoping packaging fixes it.

## Security and integrations that affect the architecture

Even loopback needs an instance credential and origin/host checks: a random website
must not be able to edit local files or start FFmpeg. The launcher exchanges a
one-use bootstrap credential for an HttpOnly session, then removes it from the URL;
mutations require CSRF protection. Media requests use the same session. Keep UI
and API same-origin; development proxying is a separate explicit configuration.
File registration is restricted to native-picker grants or configured roots;
canonicalize paths and reject traversal, symlink escapes, and unregistered files.
Executable tool configuration is local/operator controlled.

Server mode can run headless on loopback immediately. Non-loopback binding must
refuse startup until operator authentication, allowed roots and TLS/reverse-proxy
configuration are supplied. That remote deployment gate is a separate later packet;
default local mode must never expose itself to the LAN automatically.
Credentials remain backend-only, outside project JSON and API state. Existing
project JSON can contain an OBS password: the API must redact it, preserve legacy
import compatibility, and avoid returning it to the browser. Keep the project
file's existing behavior until an explicit credential migration is implemented.
Windows uses existing credential targets. Headless hosts use an injected
operator-configured provider and report unavailable capabilities clearly.

Keep the existing overlay listener at `127.0.0.1:1337` initially so OBS URLs keep
working; it shares the application lifetime and reads a published overlay snapshot.
This intentionally read-only listener serves only overlay assets and `state.json`,
never application APIs or credentials. A conflict is visible in the Live screen
and can be retried; it must not prevent VOD editing. A future port consolidation
requires an explicit OBS migration and is outside the first cutover.

YouTube authorization must open the system browser with validated OAuth state and
a bounded callback lifetime. Distinguish local installed-app authorization from
remote server authorization; do not assume a loopback callback reaches a remote
server. Gate remote OAuth behind an independently verified provider configuration.
Preserve local review/save vs actual Submit, payload preview and confirmation,
default visibility behavior, saved matches, and playlist deduplication. Cancellation
or timeout cannot imply that an external mutation was undone: record per-video
outcomes and require reconciliation before retrying uncertain submissions.

## Migration and acceptance gates

**Gate A — prove the application envelope.** Packets 00–06: baseline fixtures,
headless dependency split, minimal server/UI, real shell lifecycle and media spike.
Do not expand screens until a single launch and clean exit work on Windows.

**Gate B — usable VOD editing and export.** Packets 07–15: project/recovery,
editing, owned jobs, robust media, editor, export. Demonstrate opening an existing
project, hearing audio, seeking, editing starts/ends/details, recovering a crash,
exporting and inspecting actual files without visiting a terminal.

**Gate C — existing workflows.** Packets 16–22: Live/OBS/start.gg, upload review,
YouTube submission, detection review. No loss of currently available workspaces.
Automated detection remains a reviewed proposal, never an automatic export.

**Gate D — distribution and cutover.** Packets 23–25: clean-machine artifact,
server-only smoke, full workflow/parity checks, default entry switch and docs.
Keep the legacy command until the transition release passes user acceptance.

Each numbered packet is a bounded feature, but has a separate **test contract**
and **implementation** turn. Split further if it requires more than three
production files or roughly 8k tokens of relevant input. Expect dozens of small
changes; this is a substantial migration, not a frontend reskin. Avoid calendar
estimates until Gate A exposes media and packaging costs.

## Baseline checks performed for this plan

On this machine (Python 3.14), `.venv/bin/python -m pytest -q` stops during
collection: `tkinter` is unavailable for `test_app_export_jobs.py`,
`test_overlay_integration.py`, and `test_project_recovery.py`.

Running with those three files explicitly ignored produced 175 passed, 2 failed,
1 skipped, 2 xfailed, and 11 passing subtests. Both failures are in
`tests/test_boundary_metadata.py`: player ordering is reversed in
`test_late_stable_header_and_played_characters_replace_stale_setup_metadata` and
`test_repeated_timestamp_does_not_verify_a_changed_header`.
Record them as baseline issues; do not weaken tests or fold detector changes into
this migration. Capture a repeatable baseline and resolve/track these separately
before claiming a fully green release. No implementation tests were added in
this planning change; the backlog specifies tests to write before each feature.

## References for the proposed technology choices

FastAPI can serve the built frontend from the backend process
([official static files guide](https://fastapi.tiangolo.com/tutorial/static-files/)).
pywebview supports URL-backed windows and close lifecycle events
([official usage guide](https://pywebview.flowrl.com/guide/usage.html)).
Those primitives motivate the proposed single-launch architecture; packaged
lifecycle still needs the Gate A tests.
Container and codec support vary independently, which is why MKV playback needs
the early compatibility gate
([MDN media containers](https://developer.mozilla.org/en-US/docs/Web/Media/Guides/Formats/Containers)).
