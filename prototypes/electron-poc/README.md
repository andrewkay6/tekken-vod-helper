# Electron shell proof of concept

This tests the 2026-12-01 decision (docs/full-stack-plan.md) to put the app in an Electron shell.

It starts the installed `tvh` backend, signs its window in, and gives it a menu bar shaped like
the Tk app:
- **File:** Open Video.
- **Mode:** Overlay Control, VOD Editor, Upload Manager.
- **Tools:** start.gg Bracket Picker, in its own window.
- **Help:** Codec Support, DevTools.

When the app quits, it stops the backend.

The shell holds no application logic. Everything goes through the HTTP API.

## Needs

`tvh` installed (`uv tool install <wheel>`). The shell looks in `~/.local/bin` and then on PATH.
Set `TVH_BACKEND` to use another one.

## Build

```bash
npm install
npx electron-builder --linux AppImage   # dist/tvh-shell-poc-0.0.1-linux-x86_64.AppImage
npx electron-builder --win zip          # dist/tvh-shell-poc-0.0.1-win-x64.zip (unsigned)
```

## Checks to run by hand on each machine

1. The app opens one window titled "KWTekken VOD Helper" with the File, Mode, Tools and Help menus.
2. Mode → Overlay Control, VOD Editor and Upload Manager each switch the window and its size.
3. Tools → start.gg Bracket Picker opens a second window. Its title says "session shared".
4. File → Open Video opens the native file dialog. Choose a real VOD in your home folder,
   both an `.mp4` and an `.mkv`. A playback window opens, plays with sound and seeks, and its
   title reports the size and length.
5. Help → Codec Support reports `probably` for MP4 H.264 + AAC.
6. Closing the main window quits the app. Afterwards no `tvh` process is left running:
   check with `pgrep -af tvh`, or Task Manager on Windows.
7. Starting the app a second time focuses the running one instead of opening another.

## Self-test without clicking

```bash
TVH_POC_SELFTEST="/home/me/a.mp4:/home/me/b.mkv" ./tvh-shell-poc-0.0.1-linux-x86_64.AppImage
```

This prints `[poc]` lines: whether the Bracket Picker shares the session, then a grant and
playback result for each file, then the codec report. It then quits and stops the backend.
On Windows, separate the files with `;`.
