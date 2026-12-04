"""Rebuild the streamed picture from the separate recordings.

Since 2026-12-03 production OBS writes, per press of Record, the combined program recording plus a clean
game feed and a camera feed (Source Record). This module rebuilds the combined view from the clean feeds,
so the scoreboard can be corrected after the fact and the whole thing can be rendered once, straight to
1440p, instead of upscaling a recording with the overlay baked in.

Three separable steps, so the expensive one can run wherever the best encoder is:

1. ``build_timeline``: the overlay history log (one line per visible scoreboard change, wall-clock times)
   plus the recording's start time become scoreboard states on the video's own clock. Optional patches
   (hand edits, or the owner-reviewed project's names) correct it.
2. ``OverlayRenderer``: headless Chromium draws the real overlay page for each state as a transparent PNG,
   at the output resolution, including the page's own fade when text changes. Output is an ffconcat list.
3. ``render_command``: one ffmpeg pass that scales the clean game, places the camera exactly where the OBS
   scene puts it, lays the overlay on top and encodes.
"""
from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

OVERLAY_STATIC = Path(__file__).resolve().parent / "overlay_static"

#: Fields the overlay page draws or styles itself with.
TEXT_FIELDS = ("description", "subtitle", "p1name", "p1score", "p2name", "p2score")
STYLE_FIELDS = ("font", "accent_color", "opacity")
STATE_FIELDS = TEXT_FIELDS + ("p1team", "p2team", "p1country", "p2country") + STYLE_FIELDS
DEFAULT_STYLE = {"font": "Bahnschrift", "accent_color": "#f3135e", "opacity": 1.0}
BLANK_STATE = dict({"description": "", "subtitle": "", "p1name": "", "p1score": 0, "p2name": "",
                    "p2score": 0, "p1team": "", "p2team": "", "p1country": "", "p2country": ""},
                   **DEFAULT_STYLE)

#: The overlay page's own fade on changed text (index.css ``.fade``).
FADE_SECONDS = 0.45


@dataclass(frozen=True)
class SceneLayout:
    """Where production's "Scene" puts each picture on the 1920x1080 canvas (OBS scene JSON, 2026-12-03).

    The camera's displayed size is its native size times OBS's scale, so it is computed from the camera
    file at render time, exactly as OBS does it.
    """

    canvas_width: int = 1920
    canvas_height: int = 1080
    camera_x: float = 780.5
    camera_y: float = 878.0
    camera_scale_x: float = 0.14023438096046448
    camera_scale_y: float = 0.14027777314186096

    @classmethod
    def from_obs_scene(cls, scene_collection: dict, scene: str = "Scene", camera: str = "Webcam") -> "SceneLayout":
        sources = {source["name"]: source for source in scene_collection["sources"]}
        items = {item["name"]: item for item in sources[scene]["settings"]["items"]}
        item = items[camera]
        if item.get("align", 5) != 5 or item.get("bounds_type", 0) != 0 or item.get("rot", 0):
            raise ValueError("only top-left aligned, unbounded, unrotated camera items are supported")
        video = scene_collection.get("resolution") or {}
        return cls(canvas_width=int(video.get("x", 1920)), canvas_height=int(video.get("y", 1080)),
                   camera_x=float(item["pos"]["x"]), camera_y=float(item["pos"]["y"]),
                   camera_scale_x=float(item["scale"]["x"]), camera_scale_y=float(item["scale"]["y"]))


# --------------------------------------------------------------------------------------------- timeline

def read_history(paths: Iterable[Path]) -> List[dict]:
    """All history lines from one or more ``overlay-YYYY-MM-DD.jsonl`` files, oldest first."""
    rows = []
    for path in paths:
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    rows.sort(key=lambda row: float(row["epoch"]))
    return rows


def recording_start_epoch(file_name: str, utc_offset: str) -> float:
    """OBS names a recording by its local start time (second precision): ``2026-12-03 19-30-00 ...mkv``.

    ``utc_offset`` is the PC's offset at that time, e.g. ``-0500`` (the history lines carry it in ``at``).
    """
    match = re.search(r"(\d{4}-\d{2}-\d{2}) (\d{2})-(\d{2})-(\d{2})", Path(file_name).name)
    if not match:
        raise ValueError("no OBS start stamp in {!r}".format(file_name))
    sign = -1 if utc_offset.startswith("-") else 1
    hours, minutes = int(utc_offset[-4:-2]), int(utc_offset[-2:])
    zone = timezone(sign * timedelta(hours=hours, minutes=minutes))
    stamp = datetime.strptime("{} {}:{}:{}".format(*match.groups()), "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone)
    return stamp.timestamp()


def history_utc_offset(rows: Sequence[dict]) -> str:
    for row in rows:
        match = re.search(r"([+-]\d{4})$", str(row.get("at", "")))
        if match:
            return match.group(1)
    raise ValueError("history lines carry no UTC offset")


def _state(row: dict, style: dict) -> dict:
    state = dict(BLANK_STATE)
    state.update(style)
    for key in STATE_FIELDS:
        if key in row and row[key] is not None:
            state[key] = row[key]
    state["p1score"] = int(state["p1score"] or 0)
    state["p2score"] = int(state["p2score"] or 0)
    return state


def build_timeline(history: Sequence[dict], start_epoch: float, duration: float,
                   style: Optional[dict] = None, patches: Sequence[dict] = (),
                   delay: float = 0.0) -> List[dict]:
    """Scoreboard states on the recording's clock: ``[{"t": seconds, "state": {...}}, ...]``.

    The first entry is at t=0 and shows whatever was up when recording started. ``delay`` shifts every
    change later (the live browser source polled once a second, so on stream a change appeared up to 1 s
    after it was typed). ``patches`` are ``{"start": s, "end": s, "set": {field: value}}`` on the same clock
    and win over the history inside their window; this is how a reviewed project corrects names.
    """
    style = dict(DEFAULT_STYLE, **(style or {}))
    entries = [{"t": 0.0, "state": _state({}, style)}]
    for row in history:
        t = float(row["epoch"]) - start_epoch + delay
        state = _state(row, style)
        if t <= 0:
            entries[0] = {"t": 0.0, "state": state}
        elif t < duration:
            entries.append({"t": round(t, 3), "state": state})
    cuts = sorted({0.0} | {e["t"] for e in entries}
                  | {float(p[k]) for p in patches for k in ("start", "end") if 0 < float(p[k]) < duration})
    timeline = []
    for t in cuts:
        base = [e for e in entries if e["t"] <= t][-1]["state"]
        state = dict(base)
        for patch in patches:
            if float(patch["start"]) <= t < float(patch["end"]):
                state.update(patch["set"])
        if not timeline or timeline[-1]["state"] != state:
            timeline.append({"t": round(t, 3), "state": state})
    return timeline


def project_games_problems(project: dict) -> List[str]:
    """What stops a reviewed project from drawing a correct scoreboard. Empty when every set is complete.

    Each match needs ``games: [{"end": seconds, "winner": 1 or 2}, ...]`` on the project's clock, in order,
    inside the set, ending with one side ahead (and matching ``final_score`` "a-b" when that is given, e.g.
    from start.gg).
    """
    problems = []
    for i, match in enumerate(project.get("matches", []), 1):
        label = "set {} ({} vs {})".format(i, match.get("player1", "?"), match.get("player2", "?"))
        games = match.get("games")
        if not games:
            problems.append("{}: no games".format(label))
            continue
        wins, last = [0, 0], float(match["start"])
        for game in games:
            if game.get("winner") not in (1, 2):
                problems.append("{}: a game has no winner".format(label))
                break
            end = float(game["end"])
            if not last <= end <= float(match["end"]) + 30:
                problems.append("{}: game end {:.0f} s is outside the set or out of order".format(label, end))
            last = end
            wins[game["winner"] - 1] += 1
        if wins[0] == wins[1]:
            problems.append("{}: games end level at {}-{}".format(label, *wins))
        final = match.get("final_score")
        if final and final != "{}-{}".format(*wins):
            problems.append("{}: games give {}-{} but final_score says {}".format(label, wins[0], wins[1], final))
    return problems


def timeline_from_project(project: dict, duration: float, shift: float = 0.0, description: Optional[str] = None,
                          style: Optional[dict] = None, delay: float = 0.0) -> List[dict]:
    """The scoreboard built from the reviewed match JSON alone (Andy, 2026-12-03).

    From each set's start until the next set starts, the board shows that set's names and round; a game's win
    is added at its ``end`` (+ ``delay``). Before the first set only the description is up. ``shift`` is
    subtracted from project times to put them on the rendered file's clock.
    """
    style = dict(DEFAULT_STYLE, **(style or {}))
    overlay = project.get("overlay") or {}
    base = dict(BLANK_STATE, **style)
    base["description"] = description if description is not None else (
        overlay.get("description") or project.get("event_name", ""))
    for key in ("p1team", "p2team", "p1country", "p2country"):
        base[key] = ""
    changes = [(0.0, dict(base))]
    matches = sorted(project.get("matches", []), key=lambda m: float(m["start"]))
    for n, match in enumerate(matches):
        next_start = float(matches[n + 1]["start"]) - shift if n + 1 < len(matches) else float("inf")
        state = dict(base, subtitle=match.get("round_name", ""), p1name=match.get("player1", ""),
                     p2name=match.get("player2", ""), p1score=0, p2score=0)
        changes.append((float(match["start"]) - shift, dict(state)))
        for game in match.get("games") or []:
            if game.get("winner") in (1, 2):
                key = "p{}score".format(game["winner"])
                state = dict(state, **{key: state[key] + 1})
                at = float(game["end"]) - shift + delay
                if at < next_start:  # never let a late win repaint the next set's board
                    changes.append((at, dict(state)))
    timeline = []
    # Clamp before sorting (a stable sort keeps insertion order on ties): a set starting in the first frames can land
    # a hair below zero after ``shift``, and sorting the raw times put it ahead of the blank opening board, which then
    # overwrote it at 0:00. BB12 set 1 ran without names until its first game ended (2026-12-04).
    for t, state in sorted(((max(0.0, min(t, duration)), s) for t, s in changes), key=lambda c: c[0]):
        if t >= duration and timeline:
            continue
        if timeline and timeline[-1]["t"] == round(t, 3):
            timeline[-1]["state"] = state
        elif not timeline or timeline[-1]["state"] != state:
            timeline.append({"t": round(t, 3), "state": state})
    return timeline


def patches_from_project(project: dict, fields: Sequence[str] = ("p1name", "p2name")) -> List[dict]:
    """Owner-reviewed sets as patches: each set's player names (and optionally more) over its span.

    ``project`` is a TVH project JSON whose ``matches`` carry ``start``/``end`` on the recording's clock
    and ``player1``/``player2``/``round_name``.
    """
    source = {"p1name": "player1", "p2name": "player2", "subtitle": "round_name"}
    patches = []
    for match in project.get("matches", []):
        values = {f: match[source[f]] for f in fields if match.get(source[f])}
        if values:
            patches.append({"start": float(match["start"]), "end": float(match["end"]), "set": values})
    return patches


# ------------------------------------------------------------------------------------- overlay frames

class _Devtools:
    """The few Chrome DevTools Protocol calls needed, over websocket-client."""

    def __init__(self, url: str) -> None:
        import websocket  # websocket-client, already a TVH dependency through obs_client

        self.ws = websocket.create_connection(url, timeout=60, suppress_origin=True)
        self.next_id = 0

    def call(self, method: str, **params):
        self.next_id += 1
        self.ws.send(json.dumps({"id": self.next_id, "method": method, "params": params}))
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == self.next_id:
                if "error" in message:
                    raise RuntimeError("{}: {}".format(method, message["error"]))
                return message.get("result", {})

    def evaluate(self, expression: str):
        result = self.call("Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise RuntimeError("page error: {}".format(result["exceptionDetails"]))
        return result["result"].get("value")

    def close(self) -> None:
        self.ws.close()


#: Browsers outside PATH. Windows Edge/Chrome rasterize text like OBS's browser source (DirectWrite); Linux
#: Chromium places every glyph identically but clips the accent of a capital É in the 19 px title (BB11 check,
#: 2026-12-03). The Mac render worker uses Chrome on macOS (Andy's choice, 2026-12-03).
BROWSER_PATHS = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Chromium.app/Contents/MacOS/Chromium",
                 r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                 r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                 r"C:\Program Files\Google\Chrome\Application\chrome.exe")


def find_chromium() -> str:
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "msedge", "chrome"):
        path = shutil.which(name)
        if path:
            return path
    for path in BROWSER_PATHS:
        if os.path.exists(path):
            return path
    raise FileNotFoundError("no Chromium, Chrome or Edge found")


class OverlayRenderer:
    """Draws the live overlay page (``overlay_static``) for given states, as transparent PNGs."""

    def __init__(self, out_dir: Path, width: int = 2560, height: int = 1440,
                 canvas: Sequence[int] = (1920, 1080), chromium: Optional[str] = None,
                 font_file: Optional[str] = None) -> None:
        self.out_dir = Path(out_dir)
        self.width, self.height = width, height
        self.canvas = canvas
        self.chromium = chromium or find_chromium()
        # Serve the overlay font with the page instead of relying on system font lookup: a browser started
        # without a desktop login on macOS does not see ~/Library/Fonts and silently falls back to Helvetica.
        self.font_file = font_file

    @contextlib.contextmanager
    def _page(self):
        site = Path(tempfile.mkdtemp(prefix="tvh-overlay-site-"))
        profile = Path(tempfile.mkdtemp(prefix="tvh-overlay-chromium-"))
        httpd = browser = tools = None
        try:
            shutil.copytree(OVERLAY_STATIC, site, dirs_exist_ok=True)
            if self.font_file:
                shutil.copy(self.font_file, site / "overlay-font.ttf")
                css = site / "index.css"
                css.write_text('@font-face { font-family: "Bahnschrift"; src: url("overlay-font.ttf"); '
                               'font-weight: 300 700; font-stretch: 75% 100%; }\n' + css.read_text(encoding="utf-8"),
                               encoding="utf-8")
            (site / "state.json").write_text(json.dumps(BLANK_STATE), encoding="utf-8")
            handler = functools.partial(_QuietHandler, directory=str(site))
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            browser = subprocess.Popen(
                [self.chromium, "--headless=new", "--remote-debugging-port=0", "--user-data-dir=" + str(profile),
                 "--hide-scrollbars", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                 "--font-render-hinting=none",
                 # macOS without a desktop login: don't wait on the keychain (2026-12-03, Mac render worker).
                 "--use-mock-keychain", "--password-store=basic", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=(profile / "chrome-stderr.log").open("wb"))
            port_file = profile / "DevToolsActivePort"
            deadline = time.monotonic() + 30
            while not port_file.exists() or not port_file.read_text().strip():
                if time.monotonic() > deadline or browser.poll() is not None:
                    try:
                        tail = (profile / "chrome-stderr.log").read_text(errors="replace")[-1500:]
                    except OSError:
                        tail = ""
                    raise RuntimeError("Chromium did not start (exit {}): {}".format(browser.poll(), tail.strip()))
                time.sleep(0.1)
            port = int(port_file.read_text().split()[0])
            pages = json.load(urllib.request.urlopen("http://127.0.0.1:{}/json/list".format(port), timeout=10))
            page = next(p for p in pages if p.get("type") == "page")
            tools = _Devtools(page["webSocketDebuggerUrl"])
            tools.call("Page.enable")
            tools.call("Emulation.setDeviceMetricsOverride", width=self.canvas[0], height=self.canvas[1],
                       deviceScaleFactor=self.width / self.canvas[0], mobile=False)
            tools.call("Emulation.setDefaultBackgroundColorOverride", color={"r": 0, "g": 0, "b": 0, "a": 0})
            # The live page polls state.json every second; here each state is applied directly instead.
            tools.call("Page.addScriptToEvaluateOnNewDocument", source="window.setInterval = () => 0;")
            tools.call("Page.navigate", url="http://127.0.0.1:{}/index.html".format(httpd.server_address[1]))
            tools.evaluate("""new Promise((resolve, reject) => {
                const start = Date.now();
                const check = () => {
                  if (document.readyState === 'complete' && typeof plateSvg === 'string' && plateSvg.length)
                    document.fonts.ready.then(resolve);
                  else if (Date.now() - start > 20000) reject(new Error('overlay page did not load'));
                  else setTimeout(check, 50);
                };
                check();
            })""")
            yield tools
        finally:
            if tools:
                tools.close()
            if browser:
                browser.terminate()
                try:
                    browser.wait(10)
                except subprocess.TimeoutExpired:
                    browser.kill()
            if httpd:
                httpd.shutdown()
            shutil.rmtree(site, ignore_errors=True)
            shutil.rmtree(profile, ignore_errors=True)

    def _shot(self, tools: _Devtools, key: str) -> str:
        name = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16] + ".png"
        path = self.out_dir / name
        if not path.exists():
            data = tools.call("Page.captureScreenshot", format="png", fromSurface=True,
                              captureBeyondViewport=False)["data"]
            path.write_bytes(base64.b64decode(data))
        return name

    def render(self, timeline: Sequence[dict], duration: float, fade: bool = True,
               fade_fps: float = 30.0) -> Path:
        """Write the PNGs and ``overlay.ffconcat`` (image + how long it shows) covering ``duration``."""
        self.out_dir.mkdir(parents=True, exist_ok=True)
        shown: List[tuple] = []  # (start seconds, file name)
        with self._page() as tools:
            previous = None
            for index, entry in enumerate(timeline):
                state = entry["state"]
                start = float(entry["t"])
                end = float(timeline[index + 1]["t"]) if index + 1 < len(timeline) else duration
                tools.evaluate("applyState({})".format(json.dumps(state)))
                # The page starts its fade on the next animation frame; let it, then drive it by hand.
                tools.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
                animations = tools.evaluate(
                    "(window.__fades = document.getAnimations()).forEach(a => a.pause()), window.__fades.length")
                key = json.dumps(state, sort_keys=True)
                if fade and animations and previous is not None:
                    steps = max(1, int(round(FADE_SECONDS * fade_fps)))
                    for step in range(steps):
                        at = start + step / fade_fps
                        if at >= end:
                            break
                        ms = 1000.0 * step / fade_fps
                        tools.evaluate("window.__fades.forEach(a => a.currentTime = {})".format(ms))
                        prev_key = json.dumps(previous, sort_keys=True)
                        shown.append((at, self._shot(tools, "fade|{}|{}|{}".format(prev_key, key, step))))
                    start = min(end, start + steps / fade_fps)
                tools.evaluate("window.__fades.forEach(a => a.finish())")
                if start < end:
                    shown.append((start, self._shot(tools, "still|" + key)))
                previous = state
        lines = ["ffconcat version 1.0"]
        for index, (start, name) in enumerate(shown):
            stop = shown[index + 1][0] if index + 1 < len(shown) else duration
            lines += ["file '{}'".format(name), "duration {:.6f}".format(max(stop - start, 0.001))]
        lines.append("file '{}'".format(shown[-1][1]))  # the concat demuxer needs the last file twice
        listing = self.out_dir / "overlay.ffconcat"
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return listing


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, _format, *_args):
        return


# --------------------------------------------------------------------------------------------- render

#: Encoder settings. ``nvenc`` mirrors scripts/upscale-to-1440p.ps1 (the streaming PC's upscale).
ENCODERS: Dict[str, List[str]] = {
    "nvenc": ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "18",
              "-b:v", "35M", "-maxrate", "60M", "-bufsize", "120M", "-profile:v", "high"],
    "videotoolbox": ["-c:v", "h264_videotoolbox", "-b:v", "40M", "-maxrate", "60M", "-bufsize", "120M",
                     "-profile:v", "high", "-allow_sw", "0"],
    # Mac default (tuning 2026-12-03, 60 s of BB11 + 1440p camera + overlay vs a near-lossless reference):
    # VMAF 97.2 at 4.9x realtime, ~77 Mbps. PC NVENC above: 97.6 at 2.1x, ~61 Mbps. H.264 VT: 95.7 at 80 Mbps.
    "videotoolbox_hevc": ["-c:v", "hevc_videotoolbox", "-q:v", "65", "-tag:v", "hvc1", "-allow_sw", "0"],
    "x264": ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-profile:v", "high"],
}
HWACCEL = {"nvenc": ["-hwaccel", "cuda"], "videotoolbox": ["-hwaccel", "videotoolbox"],
           "videotoolbox_hevc": ["-hwaccel", "videotoolbox"], "x264": []}


@dataclass
class RenderJob:
    clean_game: str
    camera: Optional[str]
    overlay: Optional[str]          # overlay.ffconcat
    output: str
    camera_size: Sequence[int] = (1920, 1080)   # the camera file's native size (ffprobe)
    camera_offset: float = 0.05     # camera file starts this much later than the clean game file
    main: Optional[str] = None      # combined recording, only needed for the mic
    main_offset: float = 0.083      # clean game file starts this much later than the combined one
    mic_track: int = 1              # audio stream index in the combined file (0 = Track1, 1 = "Mic")
    mic_gain_db: Optional[float] = None   # None = no mic in the output
    width: int = 2560
    height: int = 1440
    encoder: str = "x264"
    duration: Optional[float] = None    # render only this many seconds (benchmarks)
    start: float = 0.0                  # ... starting here
    layout: SceneLayout = field(default_factory=SceneLayout)
    hwaccel: bool = True                # hardware decode of the inputs
    quality: Optional[int] = None       # videotoolbox_hevc constant quality (-q:v), default 65
    scaler: str = "lanczos"             # game upscale: lanczos/bicubic on the CPU, or "vt" (VideoToolbox GPU)
    prio_speed: bool = False            # VideoToolbox: favour encoder throughput over compression effort
    audio: bool = True                  # False: video only (parallel segments; audio is added by mux_command)


def render_command(job: RenderJob, ffmpeg: str = "ffmpeg") -> List[str]:
    """One ffmpeg call that composes and encodes the whole thing."""
    k = job.width / job.layout.canvas_width
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-stats"]
    hw = HWACCEL[job.encoder] if job.hwaccel else []
    seek = ["-ss", "{:.3f}".format(job.start)] if job.start else []
    if job.scaler == "vt":
        cmd += ["-init_hw_device", "videotoolbox=vt", "-filter_hw_device", "vt"]
    cmd += hw + seek + ["-i", job.clean_game]
    inputs = 1
    gpu_only = job.scaler == "vt" and not job.camera and not job.overlay and job.encoder.startswith("videotoolbox")
    if gpu_only:
        # Plain upscale: frames stay on the GPU from the scaler into the hardware encoder.
        graph = ["[0:v]format=nv12,hwupload,scale_vt=w={}:h={}[base]".format(job.width, job.height)]
    elif job.scaler == "vt":
        # GPU upscale; frames come back to the CPU for the camera/overlay composite.
        graph = ["[0:v]format=nv12,hwupload,scale_vt=w={}:h={},hwdownload,format=nv12,setsar=1[base]".format(
            job.width, job.height)]
    elif job.scaler in ("lanczos", "bicubic", "bilinear"):
        graph = ["[0:v]scale={}:{}:flags={},setsar=1[base]".format(job.width, job.height, job.scaler)]
    else:
        raise ValueError("unknown scaler {!r}".format(job.scaler))
    last = "base"
    if job.camera:
        cam_w = 2 * round(job.camera_size[0] * job.layout.camera_scale_x * k / 2)
        cam_h = 2 * round(job.camera_size[1] * job.layout.camera_scale_y * k / 2)
        cam_seek = max(job.start - job.camera_offset, 0.0)
        cmd += hw + ["-ss", "{:.3f}".format(cam_seek), "-i", job.camera]
        if job.start < job.camera_offset:
            graph.append("[{}:v]scale={}:{}:flags=lanczos,setpts=PTS+{:.3f}/TB[cam]".format(
                inputs, cam_w, cam_h, job.camera_offset - job.start))
        else:
            graph.append("[{}:v]scale={}:{}:flags=lanczos[cam]".format(inputs, cam_w, cam_h))
        graph.append("[{}][cam]overlay=x={}:y={}:eof_action=pass[withcam]".format(
            last, round(job.layout.camera_x * k), round(job.layout.camera_y * k)))
        last, inputs = "withcam", inputs + 1
    if job.overlay:
        cmd += ["-ss", "{:.3f}".format(job.start), "-f", "concat", "-safe", "0", "-i", job.overlay] if job.start \
            else ["-f", "concat", "-safe", "0", "-i", job.overlay]
        graph.append("[{}:v]format=rgba[ov]".format(inputs))
        graph.append("[{}][ov]overlay=0:0:eof_action=repeat:format=auto[composed]".format(last))
        last, inputs = "composed", inputs + 1
    graph.append("[{}]{}[v]".format(last, "null" if gpu_only else "format=yuv420p"))
    audio_map = ["-map", "0:a:0"]
    audio_codec = ["-c:a", "copy"]
    if not job.audio:
        audio_map, audio_codec = [], ["-an"]
    elif job.main and job.mic_gain_db is not None:
        cmd += ["-ss", "{:.3f}".format(job.start + job.main_offset), "-i", job.main]
        graph.append("[{}:a:{}]volume={}dB[mic]".format(inputs, job.mic_track, job.mic_gain_db))
        graph.append("[0:a:0][mic]amix=inputs=2:normalize=0:duration=first[a]")
        audio_map, audio_codec = ["-map", "[a]"], ["-c:a", "aac", "-b:a", "192k"]
        inputs += 1
    cmd += ["-filter_complex", ";".join(graph), "-map", "[v]"] + audio_map
    if job.duration:
        cmd += ["-t", "{:.3f}".format(job.duration)]
    encoder = list(ENCODERS[job.encoder])
    if job.quality is not None and "-q:v" in encoder:
        encoder[encoder.index("-q:v") + 1] = str(int(job.quality))
    if job.prio_speed and job.encoder.startswith("videotoolbox"):
        encoder += ["-prio_speed", "1"]
    cmd += encoder + ([] if gpu_only else ["-pix_fmt", "yuv420p"]) + ["-r", "60000/1001"] + audio_codec
    cmd += ["-movflags", "+faststart", job.output]
    return cmd


def segment_bounds(start: float, total: float, count: int) -> List[tuple]:
    """Split [start, start+total) into ``count`` (start, duration) pieces on whole frames (60000/1001)."""
    frame = 1001 / 60000
    frames = int(round(total / frame))
    cuts = [round(frames * i / count) for i in range(count + 1)]
    return [(start + cuts[i] * frame, (cuts[i + 1] - cuts[i]) * frame) for i in range(count)]


def mux_command(segment_list: str, job: "RenderJob", total: float, ffmpeg: str = "ffmpeg") -> List[str]:
    """Join video-only segments (concat, no re-encode) and add the audio once from the originals."""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-stats",
           "-f", "concat", "-safe", "0", "-i", segment_list]
    cmd += (["-ss", "{:.3f}".format(job.start)] if job.start else []) + ["-i", job.clean_game]
    if job.main and job.mic_gain_db is not None:
        cmd += ["-ss", "{:.3f}".format(job.start + job.main_offset), "-i", job.main]
        cmd += ["-filter_complex", "[2:a:{}]volume={}dB[mic];[1:a:0][mic]amix=inputs=2:normalize=0:duration=first[a]"
                .format(job.mic_track, job.mic_gain_db), "-map", "0:v", "-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-map", "0:v", "-map", "1:a:0", "-c:a", "copy"]
    cmd += ["-c:v", "copy", "-t", "{:.3f}".format(total), "-movflags", "+faststart", job.output]
    return cmd


def probe_size(path: str, ffprobe: str = "ffprobe") -> tuple:
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout.strip().split(",")
    return int(out[0]), int(out[1])


def probe_duration(path: str, ffprobe: str = "ffprobe") -> float:
    out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout.strip()
    return float(out)
