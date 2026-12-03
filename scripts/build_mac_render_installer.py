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
#   - starts the worker in the background (the devbox restarts it over its key when needed)
#   - ONE authorized_keys line: the devbox key, restricted to the worker's ssh commands (no shell, no forwarding)
# Re-running it upgrades in place. To remove: pkill -f tvh_render_worker.py; rm -rf ~/tvh-render;
# delete the "tvh-render (restricted)" line in ~/.ssh/authorized_keys.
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
[ -x $R/venv/bin/python ] || python3 -m venv $R/venv || fail "could not create the venv"
$R/venv/bin/python -m pip install -q --disable-pip-version-check websocket-client || fail "pip install websocket-client failed"
[ -f $R/config.json ] || printf '{"storage_root": "%s"}\n' "$ROOT" > $R/config.json
if [ ! -f ~/Library/Fonts/bahnschrift.ttf ] && [ ! -f /Library/Fonts/bahnschrift.ttf ]; then
  mkdir -p ~/Library/Fonts && base64 -d > ~/Library/Fonts/bahnschrift.ttf <<'FONT'
__FONT__
FONT
  say "font installed: ~/Library/Fonts/bahnschrift.ttf"
fi
# Overlay browser: Google's chrome-headless-shell (Chrome for Testing), pinned at build time. Full Chrome
# waits on the window server when nobody is logged in to the desktop.
HS=$R/chrome-headless-shell
if [ "$(cat $HS/VERSION 2>/dev/null)" != "__HS_VERSION__" ]; then
  rm -rf $HS.new && mkdir -p $HS.new && curl -fsSL -o $HS.new/hs.zip "__HS_URL__" \
    && (cd $HS.new && unzip -q hs.zip && rm hs.zip) && echo "__HS_VERSION__" > $HS.new/VERSION \
    && rm -rf $HS && mv $HS.new $HS && say "browser: chrome-headless-shell __HS_VERSION__ installed" \
    || say "browser: could not download chrome-headless-shell"
else say "browser: chrome-headless-shell __HS_VERSION__"; fi
xattr -dr com.apple.quarantine $HS 2>/dev/null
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
# No LaunchAgent: macOS privacy blocks agents from the storage drive without a Full Disk Access grant, which
# needs the Mac's screen. The devbox starts the worker over its restricted key instead ("start").
launchctl bootout gui/$(id -u)/$LABEL 2>/dev/null; rm -f ~/Library/LaunchAgents/$LABEL.plist
pkill -f "$R/app/tvh_render_worker.py run" 2>/dev/null; sleep 1
say "worker: $(SSH_ORIGINAL_COMMAND=start $R/venv/bin/python $R/app/tvh_render_worker.py ssh)"
sleep 6
say "overlay test: $(cd $R && $R/venv/bin/python - 2>&1 <<'PY' | tail -1
import sys, tempfile, time
sys.path.insert(0, "app")
import tvh_render_worker as w
from tekken_vod_helper import reconstruct as rc
out = tempfile.mkdtemp(prefix="tvh-overlay-test-")
t = time.time()
state = {"description": "Basement Brawl (CAF\u00c9 EDITION)", "p1name": "Test", "p2name": "Test", "p1score": 1}
try:
    rc.OverlayRenderer(out, chromium=w.browser_path(w.config()), font_file=w.font_path()).render([{"t": 0, "state": state}], 1.0)
    print("ok in %.1f s" % (time.time() - t))
except Exception as exc:
    print("FAILED: %s" % exc)
PY
)"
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
    import json, urllib.request
    channel = json.load(urllib.request.urlopen(
        "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json",
        timeout=30))["channels"]["Stable"]
    hs_version = channel["version"]
    hs_url = next(d["url"] for d in channel["downloads"]["chrome-headless-shell"] if d["platform"] == "mac-arm64")
    if not hs_url.startswith("https://storage.googleapis.com/chrome-for-testing-public/"):
        raise SystemExit("unexpected chrome-headless-shell URL")
    key = Path(args.pubkey).read_text().strip()
    if "tvh-render (restricted)" not in key or "'" in key:
        raise SystemExit("unexpected public key")
    text = (TEMPLATE.replace("__BUILT__", time.strftime("%Y-%m-%d %-I:%M %p"))
            .replace("__ROOT__", args.root).replace("__HS_VERSION__", hs_version).replace("__HS_URL__", hs_url).replace("__PUBKEY__", key)
            .replace("__BUNDLE__", bundle().strip())
            .replace("__FONT__", base64.encodebytes(Path(args.font).read_bytes()).decode().strip()))
    out = Path(args.out)
    out.write_text(text)
    out.chmod(0o600)
    print(out, len(text), "bytes")


if __name__ == "__main__":
    main()
