# Tekken VOD Helper

A local web app for turning a Tekken tournament recording into match clips, with the
legacy Tkinter desktop shell kept as a one-release rollback.

Since the packet 25 cutover, `python -m tekken_vod_helper` (and the installed `tvh`)
starts the full-stack web application: a loopback server and its web UI in your
browser, already signed in. `python -m tekken_vod_helper desktop-legacy` still runs
the Tkinter shell for one transition release.

The workflow is a manual review:

- Open a local video file, including MKV.
- Play it in the browser preview, or scrub through preview frames.
- Mark where each new match begins.
- Optionally mark explicit match ends.
- Assign player names and characters.
- Set a project event name for exported thumbnails and upload text.
- Export one folder per match with:
  - sliced `.mp4` clip,
  - generated `thumbnail.jpg`,
  - upload-ready `title.txt` and `description.txt`,
  - `match.json` metadata.

## What the app does

The web application's screens — the same ones `tvh` and `python -m tekken_vod_helper`
serve:

- **VOD Editor** — open a `.tvh.json` project and a recording, play the granted file,
  mark, edit, reorder and save the match list, with crash recovery. Export and
  Boundary review live inside the editor window.
- **Overlay Control** (the `/live` workspace) — the live screen and the overlay state
  OBS consumes, published through the port 1337 listener and read-only overlay routes.
- **Export** — per-match clips, thumbnails and upload text as jobs with progress,
  cancellation and retry.
- **start.gg Bracket Picker** — a secondary window that loads your tournaments,
  applies selected sets to the project, and populates the player lists.
- **Boundary review** — review boundary-detection proposals and apply them explicitly
  to the match list.
- **Upload Manager** — match exported clips to YouTube videos, review and save
  metadata edits locally, and submit updates and playlist choices to YouTube.
- **Settings and secondary windows** — settings, character picker, match JSON and
  project-recovery windows open alongside the main screen.
- **Electron desktop shell** (`desktop/`) — a native window around the same web UI
  with a menu bar; it holds no application logic, every command is HTTP to the
  backend.

Credentials (the start.gg token, the YouTube OAuth client) are one store shared by
the web app, the legacy shell and the API — see
[Credentials and YouTube Sign-In](#credentials-and-youtube-sign-in).

## Install

To use the web app rather than change it, install a release wheel and run one command —
no clone, no Node, and uv brings its own Python:

```sh
uv tool install https://github.com/andrewkay6/tekken-vod-helper/releases/download/v0.1.0/tekken_vod_helper-0.1.0-py3-none-any.whl
tvh
```

`tvh` serves on loopback and opens your browser signed in. Prerequisites (uv, FFmpeg),
the options, where your data and credentials live on Linux, macOS and Windows, and the
current gaps are in [the install guide](docs/install.md). Wheels are attached to each
[release](https://github.com/andrewkay6/tekken-vod-helper/releases);
[`.github/workflows/release.yml`](.github/workflows/release.yml) builds one from a `v*`
tag after smoke-installing it on all three systems.

The wheel's `tvh` is the default web application. For the transitional legacy shell
from an installed wheel, add its GUI dependencies once with the `[desktop]` extra
(`customtkinter`, `python-vlc`; Tk itself comes from the interpreter) — then
`python -m tekken_vod_helper desktop-legacy` runs it. See
[the install guide](docs/install.md) for the rollback path.

Everything below is the development setup, which is what you want in order to change the
app. The rest of this README describes running the server from a source checkout, the
legacy desktop app and its rollback; both still work.

## Requirements

- Python 3.8+ (the desktop app; the headless backend targets Python 3.13 — see [docs/full-stack-plan.md](docs/full-stack-plan.md))
- FFmpeg and ffprobe
- VLC media player, for embedded video playback
- Pillow

Python dependencies are split by what needs a display:

| File | Installs |
| --- | --- |
| `requirements.txt` | Everything below — the headless backend plus the legacy Tk shell; what the Windows setup script installs, and what both entrypoint modes need during the transition |
| `requirements-base.txt` | Pillow, websocket-client — headless backend, integrations, detection |
| `requirements-server.txt` | base + FastAPI/uvicorn — the server-only API and the built web UI |
| `requirements-desktop-legacy.txt` | base + customtkinter, python-vlc — the legacy Tk shell |
| `requirements-test.txt` | base + pytest |

`requirements.txt` resolves to the same set it always did, so existing setups are unaffected. Install only `requirements-base.txt` on a machine with no display; Tk itself comes from the interpreter (bundled by the Windows installer, `python3-tk` on Linux) and is not installed by a wheel.

## Windows Setup

Clone the repository, then run the setup script from the repository root:

```powershell
git clone <repository-url>
cd tekken-vod-helper
.\scripts\setup-windows-shortcut.ps1
```

The script creates `.venv` if needed, installs `requirements.txt`, builds the web UI into `frontend/dist` when it is missing, and adds a **Tekken VOD Helper** shortcut to the current user's Start Menu. The build needs Node.js on PATH: the script uses the vendored offline wrapper `frontend/.offline-npm/run.py` when it is present and `npm` otherwise, and if the build cannot complete it refuses to create the default shortcut and prints what to do instead — fix the build and re-run, use `-Legacy`, or install the release wheel, which carries the built UI (see [Install](#install)). The shortcut runs:

```text
.venv\Scripts\python.exe -m tekken_vod_helper
```

which starts the full-stack web application — the same app `tvh` runs: a loopback
server and its web UI in your browser, already signed in. It runs in a console
window on purpose: that window shows the one-time signed-in address and any
one-line startup error, and **Ctrl+C** there stops the server.

It uses the checked-in `tekken_vod_helper\kwtekken-icon.ico`, so the Start Menu entry and launched app use the KW Tekken icon. To refresh dependencies or repair the shortcut after moving the clone, run the setup script again.

Install FFmpeg separately and either add it to `PATH` or configure `ffmpeg.exe` and `ffprobe.exe` in **Settings**. Install VLC separately so `python-vlc` can load the VLC runtime for embedded playback (the legacy shell's preview pane).

Optional setup flags:

```powershell
.\scripts\setup-windows-shortcut.ps1 -Desktop
.\scripts\setup-windows-shortcut.ps1 -Legacy
.\scripts\setup-windows-shortcut.ps1 -SkipDependencies
```

`-Desktop` also creates a desktop shortcut. `-Legacy` points the shortcut at the legacy
Tkinter shell (`-m tekken_vod_helper desktop-legacy`) — the one-command rollback during
the transition release. The legacy shortcut keeps the windowless `pythonw.exe` target as
before and needs no frontend build; run the setup script again without `-Legacy` to
restore the default shortcut.
`-SkipDependencies` only creates or repairs shortcuts (the UI build still runs when it
is missing, so the repaired shortcut works).

## Manual Development Setup

Create and activate a virtual environment, then install Python dependencies. Use `requirements.txt` for the full setup (web app plus the legacy shell); on a machine with no display, `requirements-server.txt` is enough for the web app and `requirements-base.txt` for the headless code alone. The Pillow pin is chosen by interpreter version — 10.4 below 3.9, 11.3 on 3.9, and 12 on 3.10 and newer; that last choice is a pin policy, and on Python 3.14 it installs Pillow 12 because Pillow 10.x does not support Python 3.14:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

To run the test suite, install `requirements-test.txt` as well.

## Run

From a checkout, one command and two deliberate modes:

```powershell
python -m tekken_vod_helper                     # default: loopback web app, browser opens signed in
python -m tekken_vod_helper serve --data-dir DIR --static-dir frontend/dist   # server-only
python -m tekken_vod_helper desktop-legacy      # transitional rollback: the Tkinter app
```

`python -m tekken_vod_helper` starts the same application `tvh` runs: a loopback
server and its web UI in your browser, already signed in. It accepts the same
options — `--data-dir`, `--allowed-root`, `--port`, `--no-browser`,
`--exit-with-parent`, `--version` — and prints the one-time signed-in address
when the socket is listening. `--help` lists everything, and none of these paths
imports Tk, VLC or customtkinter.

`serve` is the explicit server-only mode from [the architecture
plan](docs/full-stack-plan.md): the operator owns the process and the browser is
just another client. `--data-dir` is required; `--static-dir` serves the built UI.
SIGINT/SIGTERM stop it orderly.

`desktop-legacy` runs the legacy Tkinter shell for one transition release. If its
GUI dependencies (`requirements-desktop-legacy.txt`, or the `[desktop]` extra of an
installed wheel) are missing, it prints one line and exits 2 instead of a
traceback. Old projects, exports and the credential store are shared by both
sides — rolling back loses nothing.

The recovered local match detector and streamed, Qwen-driven historical backtests
share the same pipeline: see [boundary detection and backtesting](docs/boundary-workflow.md).
Its runtime context follows [the recovered cutting policy](docs/cutting-policy.md).

### The legacy desktop app

`desktop-legacy` runs the Tkinter app this project started with. App-level commands
live in its menu bar:

- **File**: open video, load/save project, exit.
- **Settings**: configure output override, portraits, FFmpeg paths, and re-encoding.

Use the large **Export Clips** button under the match editor to export the current project.

Set **Event** above the match list to include the event name in thumbnails, metadata, titles, and descriptions. Choose an optional thumbnail background image in **Settings -> Thumbnail background**. Put reusable social links or other upload boilerplate in **Settings -> Description boilerplate**.

## Frontend

The web UI is a React/TypeScript/Vite application in `frontend/`, served by the same process as the API. Node is only needed to build it; the packaged app ships its output.

```powershell
python frontend/.offline-npm/run.py ci   # or: npm ci, from frontend/
python frontend/.offline-npm/run.py run build
python -m tekken_vod_helper.server --data-dir DIR --static-dir frontend/dist
```

The server prints a one-time bootstrap link when it starts; open that link in your browser to sign the session in. `frontend/dist/build.json` carries the build id the server reports at `/api/v1/health`. Use `python frontend/.offline-npm/run.py run test` or `run typecheck` for the frontend checks, and see [frontend/README.md](frontend/README.md) for its layout and rules. See [the full-stack plan](docs/full-stack-plan.md) and [the packet ledger](docs/full-stack-progress.md).

Every workspace is built: the **VOD Editor** opens a `.tvh.json` project and a recording from a folder shared with `--allowed-root`, plays the granted file through the media range API, and marks, edits, saves and recovers the match list through `/api/v1/project`; Export, Boundary review, Overlay Control, the Upload Manager, the start.gg Bracket Picker and the Settings/secondary windows all run against the same API. Playback *preparation* (remux or proxy, with cancel and retry) has API routes (`/api/v1/playback/prepare` and its state/artifact routes); wiring it into the editor screen is follow-up work, so the editor plays the granted file directly for now.

## Credentials and YouTube Sign-In

Tokens and OAuth secrets never live in a project file or in API state. Both the legacy app and the server keep the same four entries in the same place: the Windows Credential Manager on Windows, and on Linux or macOS one JSON file that only its owner can read - `~/.config/tvh/credentials.json`, or wherever `TVH_CREDENTIALS_FILE` points.

That file is written with mode `600` inside a `700` directory, and it is keyed by the same target names the desktop app has always used - the start.gg API token, the YouTube OAuth client id and secret, and the YouTube refresh token. A token saved by one side is read by the other; there is no second copy to keep in sync.

The API can tell you whether something is configured and can never tell you what it is. `GET /api/v1/integrations/credentials` answers three booleans (`startgg_token`, `youtube_client`, `youtube_authorized`) plus the kind of store in use. No API response or error message repeats a stored value or the file's location, and the credential and authorization modules write no log line of their own.

One exception is worth knowing while it stays open: the server's request log is on by default and records request URLs, so a YouTube sign-in callback is written to the console with its `state` and authorization `code` in the address. The state is single-use and the pending record expires in ten minutes, but the `code` is a genuine one-time credential, so this is a real exposure rather than a cosmetic one - see contract gap 3 of the packet 20 entry in [the packet ledger](docs/full-stack-progress.md). Until that is masked, keep the server's console output out of shared channels and pastebins.

On a host with no usable store the kind is `unavailable` and writes are refused rather than silently dropped; an operator may also inject credentials for one process.

To sign in to YouTube, store a **Desktop app** OAuth client first - either the two values or the whole downloaded `client_secret_*.json` pasted as text - then connect YouTube. The consent link is shown by the app, and opening your system browser is a separate explicit request. Google then sends the browser to this server's own callback on the address you are already using, which answers a one-line page when it finishes.

That callback is checked against the local session cookie, and the cookie is `SameSite=Strict`, so a browser that treats the redirect back from Google as cross-site may arrive without it and be answered with an authentication error instead of the page. **Expect to paste:** when that happens, or when the browser cannot reach this server at all, copy the whole `http://127.0.0.1:...` address from its address bar and paste it when asked. Both routes do exactly the same thing and are equally safe - the state in that address is what authorizes the completion - and pasting is the path `scripts/youtube_auth.py` has always used, which still works. Until a consent smoke against a real account confirms that the automatic callback lands signed in, paste is the documented path rather than the fallback. Authorizing YouTube from a remote or hosted address is not implemented: only a loopback redirect is accepted, and anything else is refused.

## Portraits

By default, portraits load from the repository-level `portraits` folder. You can override the folder in **Settings**. If a saved project points to a portrait folder that no longer exists, the app falls back to the default portraits.

Portrait filenames should match character names after simple normalization:

- `Jin.png`
- `Devil Jin.jpg`
- `jack-8.webp`

The character selectors are editable, so new characters or local aliases can be typed directly.

## Developer Roster Update

Roster sync is a developer-only workflow. Update the bundled character list and portraits from the command line:

You can also run it from the command line:

```powershell
python scripts/sync_roster.py --download-portraits --portraits portraits
```

The generated portrait filenames are normalized from the visible character names, such as `Devil_Jin.png` and `Armor_King.webp`, so the thumbnail exporter can match them automatically.

For offline use, `scripts/import_roster_html.py` still accepts a saved fighters HTML file.

Larger knees-up / full-body renders from each fighter's tekken.com page can be saved as reference assets with `python scripts/sync_full_renders.py` (writes `portraits_full/` plus `manifest.json`; `--only-missing` adds new fighters only). The app does not use these; thumbnails still use `portraits/`.

## Export Notes

By default, clips export next to the source video in a folder named `<video name>_matches`. Set an output override in **Settings** if you want a fixed export location.

Explicit match ends are used when set. If a match has no end marked, export uses the next match start as its end, and the final match uses the video duration.

By default, clips export as `.mp4` using FFmpeg stream copy/remux for speed. Enable **Re-encode for more exact cuts** in **Settings** when starts need to be closer to the exact marked frame or the source codecs cannot be remuxed into MP4.

Each match folder also includes `title.txt` and `description.txt` for manual YouTube uploads without using the YouTube API.

Exports also create an `_youtube_uploads` folder inside the output directory. All exported `.mp4` files are copied there with stable `tvh-...` IDs in their filenames so the whole folder can be drag-dropped into YouTube Studio at once. Each match folder includes a `youtube.json` file, and `_youtube_uploads/manifest.json` points from each video file to its generated title, description, thumbnail, and match metadata.

In **Upload Manager**, click **Load Videos** and **Load Metadata Folder...**. Matching accepts spaces or underscores in place of the upload ID's hyphens. The status shows whether a match came from the title or a saved YouTube video ID. For missing IDs or ambiguous uploads, select the YouTube row and use **Match Selected Video...**. Manual matches and matches submitted to YouTube are saved in `_youtube_uploads/video_matches.json`, so they survive title changes; keep this file with the export folder.

The playlist dropdown applies to all videos in the submitted batch. It suggests a close event-name match when the tournament numbers agree; review the suggestion or choose **No playlist change**. Submission adds videos without duplicating existing playlist entries. Review each matched entry, save its changes locally, and use **Submit to YouTube...** to confirm the updates and playlist choice.

Generated titles over 100 characters first drop the edition subtitle (such as `CAFÉ EDITION`), then the round if necessary, keeping the tournament name (such as `Basement Brawl #7`). Loading existing metadata uses the same rule. Exceptionally long matchup text is shortened at a word boundary with an ellipsis while retaining the tournament name.

Selecting a matched video defaults its pending visibility to **Public**. You can override that choice. **Save All Pending Changes** prepares all matched metadata and pending edits for submission, including videos you have not selected individually; untouched matched entries default to Public. Unmatched entries are skipped. Saving locally does not submit changes to YouTube.

## YouTube 1440p Upscale

To upscale exported clips to 1440p with NVIDIA NVENC before uploading to YouTube:

```powershell
.\scripts\upscale-to-1440p.ps1
```

By default, this reads videos from `C:\Users\ak\Videos` and writes `.mp4` files to `C:\Users\ak\Videos\youtube_1440p`.

Useful options:

```powershell
.\scripts\upscale-to-1440p.ps1 -InputDir "C:\path\to\clips"
.\scripts\upscale-to-1440p.ps1 -InputDir "C:\path\to\clips" -Recurse
.\scripts\upscale-to-1440p.ps1 -Cq 16
.\scripts\upscale-to-1440p.ps1 -NvencPreset p7
```

Lower `-Cq` values produce larger, higher-quality files. The default is `18`.
The default NVENC preset is `p5`, which is faster than `p7` and still a good fit for 1440p YouTube uploads that will be re-encoded.
