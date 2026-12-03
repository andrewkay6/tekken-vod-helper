#!/usr/bin/env python3
"""Build the one-shot installer for the Mac render worker (run by Andy: curl URL | ssh ak-llm@mac-studio bash).

The installer is self-contained: it carries the worker, the renderer and the overlay page (a base64 tarball),
the overlay font from a private devbox path (never committed), and the devbox's restricted public key.
"""
import argparse
import base64
import io
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

TEMPLATE = r'''#!/bin/bash
# TVH Mac render worker installer, built __BUILT__. Installs into ~/tvh-render for the current user (ak-llm):
#   - the worker + renderer, a Python venv with websocket-client
#   - the overlay font (Bahnschrift) into ~/Library/Fonts if missing
#   - a LaunchAgent (gg.kwtekken.tvh-render) that runs the worker inside the logged-in desktop session
#   - ONE authorized_keys line: the devbox key, restricted to the worker's ssh commands (no shell, no forwarding)
# Re-running it upgrades in place. To remove: launchctl bootout gui/$(id -u)/gg.kwtekken.tvh-render;
# rm ~/Library/LaunchAgents/gg.kwtekken.tvh-render.plist; delete the "tvh-render" line in ~/.ssh/authorized_keys.
main() {
set -u
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
R=~/tvh-render; ROOT="__ROOT__"; LABEL=gg.kwtekken.tvh-render
say() { echo "$*"; }; fail() { echo "STOPPED: $*"; exit 1; }
command -v ffmpeg >/dev/null || fail "ffmpeg not found (brew install ffmpeg)"
command -v python3 >/dev/null || fail "python3 not found"
ffmpeg -hide_banner -encoders 2>/dev/null | grep -q hevc_videotoolbox || fail "this ffmpeg has no hevc_videotoolbox"
mkdir -p $R/app $R/queue $R/jobs $R/logs
base64 -d > $R/app.tgz <<'BUNDLE'
__BUNDLE__
BUNDLE
rm -rf $R/app.new && mkdir $R/app.new && tar -xzf $R/app.tgz -C $R/app.new && rm -rf $R/app && mv $R/app.new $R/app && rm $R/app.tgz
say "worker installed: $R/app"
# The worker gets its own copy of the interpreter (not a symlink), so a macOS privacy grant (Full Disk
# Access for the storage drive) covers only this worker, not every Python script on the account.
if [ ! -f $R/venv/.copies ]; then rm -rf $R/venv; python3 -m venv --copies $R/venv || fail "could not create the venv"; touch $R/venv/.copies; fi
$R/venv/bin/python -m pip install -q --disable-pip-version-check websocket-client || fail "pip install websocket-client failed"
[ -f $R/config.json ] || printf '{"storage_root": "%s"}\n' "$ROOT" > $R/config.json
if ! ls ~/Library/Fonts/bahnschrift.ttf /Library/Fonts/bahnschrift.ttf >/dev/null 2>&1; then
  mkdir -p ~/Library/Fonts && base64 -d > ~/Library/Fonts/bahnschrift.ttf <<'FONT'
__FONT__
FONT
  say "font installed: ~/Library/Fonts/bahnschrift.ttf"
fi
if [ -x "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" ] || [ -x /Applications/Chromium.app/Contents/MacOS/Chromium ]; then
  say "browser: ok"
else
  say "browser: MISSING - install Google Chrome (brew install --cask google-chrome); the overlay needs it"
fi
if ls "$ROOT/VODs" >/dev/null 2>&1; then
  T="$ROOT/VODs/.tvh-render-write-test-$$"
  if touch "$T" 2>/dev/null; then rm -f "$T"; say "storage: $ROOT readable and writable from SSH"; else say "storage: $ROOT/VODs is NOT writable by $(whoami)"; fi
else say "storage: cannot list $ROOT/VODs as $(whoami)"; fi
mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys
KEY='__PUBKEY__'
LINE="restrict,command=\"$R/venv/bin/python $R/app/tvh_render_worker.py ssh\" $KEY"
grep -v "tvh-render (restricted)" ~/.ssh/authorized_keys > ~/.ssh/authorized_keys.new; echo "$LINE" >> ~/.ssh/authorized_keys.new
mv ~/.ssh/authorized_keys.new ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys
say "devbox key: restricted to the worker's commands"
mkdir -p ~/Library/LaunchAgents; P=~/Library/LaunchAgents/$LABEL.plist
cat > $P <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
 <key>Label</key><string>$LABEL</string>
 <key>ProgramArguments</key><array><string>$R/venv/bin/python</string><string>$R/app/tvh_render_worker.py</string><string>run</string></array>
 <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string><key>TVH_RENDER_GUI</key><string>1</string></dict>
 <key>RunAtLoad</key><true/>
 <key>KeepAlive</key><true/>
 <key>ProcessType</key><string>Standard</string>
 <key>Nice</key><integer>10</integer>
 <key>StandardOutPath</key><string>$R/logs/agent.out.log</string>
 <key>StandardErrorPath</key><string>$R/logs/agent.err.log</string>
</dict></plist>
PLIST
launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null
if launchctl bootstrap gui/$(id -u) $P 2>$R/logs/bootstrap.err; then
  say "LaunchAgent: started in the desktop session"
else
  say "LaunchAgent: NOT started ($(cat $R/logs/bootstrap.err)). $(whoami) must be logged in on the Mac's desktop (Screen Sharing is fine); then re-run this installer."
fi
sleep 6
PYBIN=$(cd $R/venv/bin && pwd -P)/$(basename $(readlink -f $R/venv/bin/python 2>/dev/null || echo python))
say "worker interpreter (grant this Full Disk Access if storage is blocked): $PYBIN"
if [ -f $R/heartbeat.json ]; then say "worker heartbeat: $(cat $R/heartbeat.json | tr -d '\n')"; else say "worker heartbeat: none yet (see $R/logs/agent.err.log)"; fi
echo; echo "Done. Paste the lines above back to Claude."
}
main < /dev/null
'''


def bundle() -> str:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        tar.add(REPO / "mac" / "tvh_render_worker.py", "tvh_render_worker.py")
        tar.add(REPO / "tekken_vod_helper" / "__init__.py", "tekken_vod_helper/__init__.py")
        tar.add(REPO / "tekken_vod_helper" / "reconstruct.py", "tekken_vod_helper/reconstruct.py")
        tar.add(REPO / "tekken_vod_helper" / "overlay_static", "tekken_vod_helper/overlay_static",
                filter=lambda info: None if "__pycache__" in info.name else info)
    return base64.encodebytes(data.getvalue()).decode()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--pubkey", default=str(Path.home() / ".ssh" / "tvh-render-mac.pub"))
    ap.add_argument("--font", default=str(Path.home() / ".local" / "share" / "fonts" / "bahnschrift.ttf"))
    ap.add_argument("--root", default="/Volumes/SharedStorage/Videos/Tekken")
    args = ap.parse_args()
    import time
    key = Path(args.pubkey).read_text().strip()
    if "tvh-render (restricted)" not in key or "'" in key:
        raise SystemExit("unexpected public key")
    text = (TEMPLATE.replace("__BUILT__", time.strftime("%Y-%m-%d %-I:%M %p"))
            .replace("__ROOT__", args.root).replace("__PUBKEY__", key)
            .replace("__BUNDLE__", bundle().strip())
            .replace("__FONT__", base64.encodebytes(Path(args.font).read_bytes()).decode().strip()))
    out = Path(args.out)
    out.write_text(text)
    out.chmod(0o600)
    print(out, len(text), "bytes")


if __name__ == "__main__":
    main()
