# Installing Tekken VOD Helper

Tekken VOD Helper runs as a local web server with its own command, `tvh`. One install
command, no clone, no Node, no virtualenv to make:

```sh
uv tool install https://github.com/andrewkay6/tekken-vod-helper/releases/download/v0.1.0/tekken_vod_helper-0.1.0-py3-none-any.whl
tvh
```

`tvh` starts the server on your own machine only and opens your browser already signed
in. Everything below is the same on Linux, macOS and Windows; where they differ, the
differences are spelled out.

There are two prerequisites: [uv](#1-uv) and [FFmpeg](#2-ffmpeg). uv brings its own
Python (3.13), so you do not install or choose a Python yourself.

## Prerequisites

### 1. uv

`uv` is the installer this project ships for; it resolves Python and the dependencies and
puts `tvh` on your PATH.

**macOS** (Homebrew):

```sh
brew install uv
```

**Windows** (winget):

```powershell
winget install --id astral-sh.uv -e
```

**Arch Linux** (official repository):

```sh
sudo pacman -S uv
```

**Fedora** (official repository):

```sh
sudo dnf install uv
```

**Debian and Ubuntu** do not package uv in their default repositories. Use the
official installer, which writes to `~/.local/bin` and does not touch system Python:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Close and reopen the terminal so `~/.local/bin` is on PATH; `uv --version` should print a
version.

### 2. FFmpeg

The app needs both `ffmpeg` and `ffprobe` on `PATH` to read a recording, cut clips and
prepare playback. Everything else — opening a project, editing the match list, saving —
works without them, and `tvh` tells you once at startup if they are missing instead of
failing.

| System | Command |
| --- | --- |
| Debian, Ubuntu | `sudo apt install ffmpeg` |
| Fedora | enable [RPM Fusion](https://rpmfusion.org/Configuration) first, then `sudo dnf install ffmpeg` |
| Arch Linux | `sudo pacman -S ffmpeg` |
| macOS | `brew install ffmpeg` |
| Windows | `winget install --id Gyan.FFmpeg -e` (open a new terminal afterwards) |

Check it:

```sh
ffmpeg -version
ffprobe -version
```

## Installing

The wheels are attached to the GitHub releases, one per version, and the name follows the
version:

```text
https://github.com/andrewkay6/tekken-vod-helper/releases/download/v<version>/tekken_vod_helper-<version>-py3-none-any.whl
```

So for 0.1.0:

```sh
uv tool install https://github.com/andrewkay6/tekken-vod-helper/releases/download/v0.1.0/tekken_vod_helper-0.1.0-py3-none-any.whl
```

Install it, then run `tvh`. If uv says the tool's executables are not on your PATH, run
`uv tool update-shell`, or use the full path uv prints.

## Running

```sh
tvh
```

The first run creates the data directory and opens your browser on a signed-in address.
Press Ctrl+C to stop it. Options:

| Option | Meaning |
| --- | --- |
| `--data-dir DIR` | Where projects, jobs and cached work live. Created if missing. Default: the per-OS directory below. |
| `--allowed-root DIR` | A directory the Editor may open files from. Repeatable. Giving one replaces the default rather than adding to it. Default: your home directory. |
| `--port N` | Which loopback port to bind. Default: `0`, which asks the operating system for a free one. |
| `--no-browser` | Serve and print the sign-in address, but open nothing. |
| `--version` | Print the installed version. |
| `--help` | List the options. |

`tvh` binds `127.0.0.1` and nothing else. It is not reachable from another machine, and
there is no option to make it so; remote use is a separate, unimplemented piece of the
plan.

Run one `tvh` per data directory. A second instance pointed at the same directory is not
supported: the two would drive the same job queue. Choosing and remembering the port, and
focusing the running instance instead of starting a second one, is deferred work.

### What it prints

```text
open: http://127.0.0.1:41235/api/v1/session/bootstrap?token=…
```

That line is printed once, after the server is listening, and it is the only place the
sign-in credential appears. It is single-use: opening it signs your browser in and spends
it, which is why reloading the page works and re-opening the link says the credential is
not valid. If you need a fresh one, stop `tvh` (Ctrl+C) and start it again. Nothing else
about the credential is logged, including the request that carries it.

## Where your files are

**Application data** — projects in progress, job state, cached playback work:

| System | Location |
| --- | --- |
| Linux and other POSIX | `$XDG_DATA_HOME/tvh`, or `~/.local/share/tvh` when that is unset |
| macOS | `~/Library/Application Support/TVH` |
| Windows | `%LOCALAPPDATA%\TVH` (usually `C:\Users\<you>\AppData\Local\TVH`) |

**Credentials** — the start.gg token, the YouTube OAuth client and the refresh token.
Never in a project file and never in the data directory:

| System | Location |
| --- | --- |
| Windows | The Credential Manager, under the same entries the desktop app has always used |
| Linux, macOS | `~/.config/tvh/credentials.json`, or `$XDG_CONFIG_HOME/tvh/credentials.json`; the file is readable only by you |

Set `TVH_CREDENTIALS_FILE` to keep it somewhere else. A token saved by the legacy desktop
app is read by `tvh` and the other way round: one store, not two copies.

**Your recordings** stay where they are. Nothing is copied into the data directory unless
you ask for work that produces files, and clips export next to the source video.

### Allowed roots

The browser never sends the server a path it should open. It sends an id for a file the
server agreed to look at, and the server only agrees to files inside an **allowed root**.
By default the root is your home directory, which is why opening a recording works out of
the box. Point `--allowed-root` at the folders your recordings live in to narrow that:

```sh
tvh --allowed-root ~/Videos --allowed-root /mnt/captures
```

Anything outside the roots cannot be granted, so it cannot be read, whatever the browser
asks for. This is a local file-access policy, not a user account system: on loopback,
whatever can reach this port is you.

## Upgrading

Install the new version's URL with `--force`:

```sh
uv tool install --force https://github.com/andrewkay6/tekken-vod-helper/releases/download/v0.2.0/tekken_vod_helper-0.2.0-py3-none-any.whl
```

`uv tool upgrade tekken-vod-helper` is not the way to move between releases here. Your
install is pinned to one exact wheel URL, so there is nothing newer for uv to resolve
against it; the upgrade is the install of the new URL. Use it for a version you already
have and you keep the version you already have.

`tvh --version` says which version is installed.

## Uninstalling

```sh
uv tool uninstall tekken-vod-helper
```

That removes the program and leaves your data and credentials where they are. To clear
them too, delete the application data directory above; on Linux and macOS also
`~/.config/tvh/credentials.json` if you stored tokens. Your exported clips are beside your
video files and are never touched by either command.

## Troubleshooting

**The browser did not open.** `tvh` prints one line saying so and keeps serving. Copy the
`open: http://127.0.0.1:…` line, including the `?token=…` part, into a browser on the same
machine. With `--no-browser` this is the intended path rather than a fallback.

**`ffmpeg`/`ffprobe` not found.** One line at startup says which, and the app runs. Editing
and saving work; clipping and playback do not. Install FFmpeg from the table above, then
restart `tvh` — it looks again when it starts. If FFmpeg is installed but not on `PATH`,
add its folder to `PATH` (on Windows, a new terminal after `winget install` is usually all
it takes).

**The port is already in use.** `tvh` reports the address-in-use error from uvicorn and
exits without starting. Leave `--port` alone and the operating system picks a free port;
if you need a specific one, pick a different one.

**`tvh: command not found` after installing.** The tool's bin directory is not on your
PATH: `uv tool update-shell`, then open a new terminal.

**The link says the credential is not valid.** It is single-use and that one was already
spent — which is what a reload does. Stop and restart `tvh` for a new one.

**Opening the address from another device does not work.** It cannot: the server listens
on loopback only. That is a current limitation, not a firewall setting to change.

## Entry points and the legacy rollback

The installed `tvh` runs the default application: the loopback server and its web
UI, signed in. From a source checkout, the same application and two deliberate
extras are one command:

```sh
python -m tekken_vod_helper                     # default: loopback web app, browser opens signed in
python -m tekken_vod_helper serve --data-dir DIR --static-dir DIR   # server-only, operator-owned
python -m tekken_vod_helper desktop-legacy      # transitional rollback: the Tkinter app
```

`python -m tekken_vod_helper` accepts the `tvh` options (`--data-dir`,
`--allowed-root`, `--port`, `--no-browser`, `--exit-with-parent`, `--version`) and
none of these paths imports Tk, VLC or customtkinter.

`serve` is the explicit server-only mode: `--data-dir` is required, the process is
yours, and SIGINT/SIGTERM stop it orderly. `--static-dir` serves the built UI;
omit it for an API-only process.

`desktop-legacy` is the rollback the architecture plan keeps for one transition
release: it runs the legacy Tkinter desktop app. If its GUI dependencies are
missing it prints one line and exits 2 instead of a traceback. From an installed
wheel, add them once with the `[desktop]` extra (`customtkinter`, `python-vlc`;
Tk itself comes from the interpreter) and the same command rolls back. From a
clone, `requirements-desktop-legacy.txt` (or plain `requirements.txt`, which
resolves to the same set it always did) installs them. Your data, exports,
projects and credentials are shared by both sides — rolling back loses nothing,
and rolling forward is installing the new wheel URL again.

## What the app does

The web application serves every shipped workspace:

- **VOD Editor** — open a `.tvh.json` project and a recording, play the granted
  file, mark, edit, reorder and save the match list, with crash recovery. Export
  and Boundary review live inside the editor window.
- **Overlay Control** — the live screen and the overlay state OBS consumes,
  published through the port 1337 listener and read-only overlay routes.
- **Export** — per-match clips, thumbnails and upload text as jobs with progress,
  cancellation and retry.
- **start.gg Bracket Picker** — a secondary window that loads your tournaments,
  applies selected sets to the project, and populates the player lists.
- **Boundary review** — review boundary-detection proposals and apply them
  explicitly to the match list.
- **Upload Manager** — match exported clips to YouTube videos, review and save
  metadata edits locally, and submit updates and playlist choices to YouTube.
- **Settings and secondary windows** — settings, character picker, match JSON and
  project-recovery windows.
- **Electron desktop shell** (`desktop/`) — a native window around the same web
  UI with a menu bar; it holds no application logic.

Credentials are one store shared by the web app, the legacy shell and the API —
see [Where your files are](#where-your-files-are) above and the
[README](../README.md).

## Remaining caveats

- **Portraits** — character art is third-party and is not redistributed with the
  wheel, so thumbnails that would show one fall back to the plain layout.
- **Loopback only** — the server binds `127.0.0.1` and there is no option to
  change that; remote use is a separate, unimplemented piece of the plan.
- **Playback preparation UI** — the preparation API (remux or proxy, with cancel
  and retry) exists, but wiring it into the editor screen is follow-up work; the
  editor plays the granted file directly for now.
- **Electron desktop shell** — the shell is built and its logic is tested without
  Electron, but the manual Windows and Linux launch/close smokes are open work.

To run the app from a clone instead of an install — which is what you want in order to
change it — see the [README](../README.md).
