#!/usr/bin/env python3
"""Rebuild an event's streamed picture from the clean game, camera and overlay history.

  timeline  overlay history + recording start (+ corrections) -> timeline.json
  overlay   timeline.json -> transparent 1440p overlay PNGs + overlay.ffconcat (needs Chromium; devbox)
  render    clean game + camera + overlay.ffconcat -> 1440p MP4 (runs ffmpeg, or --print the command
            for the machine with the best encoder: nvenc on the streaming PC, videotoolbox on the Mac)

Example (BB12):
  scripts/reconstruct_vod.py timeline --history overlay-2026-12-03.jsonl \\
      --recording "2026-12-03 19-30-00.mkv" --clean "2026-12-03 19-30-01 clean-game.mkv" \\
      --project "BB12.owner-reviewed.tvh.json" --names-from-project --out build/work/bb12/recon/timeline.json
  scripts/reconstruct_vod.py overlay --timeline build/work/bb12/recon/timeline.json --out build/work/bb12/recon/overlay
  scripts/reconstruct_vod.py render --clean ... --camera ... --overlay build/work/bb12/recon/overlay/overlay.ffconcat \\
      --encoder nvenc --out "BB12 [1440p].mp4"
"""
import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tekken_vod_helper import reconstruct as rc  # noqa: E402


def cmd_timeline(args):
    history = rc.read_history(args.history)
    if args.start_epoch is not None:
        start = args.start_epoch
    else:
        offset = args.utc_offset or rc.history_utc_offset(history)
        start = rc.recording_start_epoch(args.recording, offset)
    start += args.clean_offset  # the timeline runs on the clean game file's clock
    duration = args.duration or rc.probe_duration(args.clean)
    style, patches = {}, []
    if args.project:
        project = json.loads(Path(args.project).read_text(encoding="utf-8"))
        overlay = project.get("overlay") or {}
        style = {k: overlay[k] for k in rc.STYLE_FIELDS if k in overlay}
        if args.names_from_project:
            # Project times are on the combined recording's clock; shift them onto the clean file's.
            for patch in rc.patches_from_project(project):
                patch["start"] -= args.clean_offset
                patch["end"] -= args.clean_offset
                patches.append(patch)
    for path in args.patches or []:
        patches += json.loads(Path(path).read_text(encoding="utf-8"))
    timeline = rc.build_timeline(history, start, duration, style=style, patches=patches, delay=args.delay)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"duration": duration, "start_epoch": start, "timeline": timeline}, indent=1),
                   encoding="utf-8")
    print("{} scoreboard states over {:.0f} s -> {}".format(len(timeline), duration, out))


def cmd_overlay(args):
    data = json.loads(Path(args.timeline).read_text(encoding="utf-8"))
    renderer = rc.OverlayRenderer(Path(args.out), width=args.width, height=args.height, chromium=args.chromium)
    listing = renderer.render(data["timeline"], data["duration"], fade=not args.no_fade)
    print(listing)


def cmd_render(args):
    layout = rc.SceneLayout()
    if args.scene_json:
        layout = rc.SceneLayout.from_obs_scene(json.loads(Path(args.scene_json).read_text(encoding="utf-8-sig")))
    camera_size = tuple(args.camera_size) if args.camera_size else (
        rc.probe_size(args.camera) if args.camera and not args.print else (1920, 1080))
    job = rc.RenderJob(clean_game=args.clean, camera=args.camera, overlay=args.overlay, output=args.out,
                       camera_size=camera_size, camera_offset=args.camera_offset, main=args.main,
                       main_offset=args.main_offset, mic_track=args.mic_track, mic_gain_db=args.mic_gain_db,
                       width=args.width, height=args.height, encoder=args.encoder, duration=args.duration,
                       start=args.start, layout=layout, hwaccel=not args.no_hwaccel)
    command = rc.render_command(job, ffmpeg=args.ffmpeg)
    if args.print:
        print(subprocess.list2cmdline(command) if os.name == "nt" else " ".join(shlex.quote(p) for p in command))
        return
    sys.exit(subprocess.run(command).returncode)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    t = sub.add_parser("timeline")
    t.add_argument("--history", nargs="+", required=True, help="overlay-YYYY-MM-DD.jsonl file(s)")
    t.add_argument("--recording", help="combined recording file name (its OBS start stamp)")
    t.add_argument("--start-epoch", type=float, help="combined recording start, overrides --recording")
    t.add_argument("--utc-offset", help="e.g. -0500; default: taken from the history")
    t.add_argument("--clean", help="clean game file, for its duration")
    t.add_argument("--duration", type=float)
    t.add_argument("--clean-offset", type=float, default=0.083,
                   help="seconds the clean game file starts after the combined one (measured 2026-12-03)")
    t.add_argument("--delay", type=float, default=0.0, help="shift every change later (live page polled 1/s)")
    t.add_argument("--project", help="TVH project JSON: overlay style, and set names with --names-from-project")
    t.add_argument("--names-from-project", action="store_true")
    t.add_argument("--patches", nargs="*", help='JSON files: [{"start":s,"end":s,"set":{"p1score":2}}]')
    t.add_argument("--out", required=True)
    t.set_defaults(func=cmd_timeline)

    o = sub.add_parser("overlay")
    o.add_argument("--timeline", required=True)
    o.add_argument("--out", required=True)
    o.add_argument("--width", type=int, default=2560)
    o.add_argument("--height", type=int, default=1440)
    o.add_argument("--no-fade", action="store_true")
    o.add_argument("--chromium", help="browser binary; default: Chromium/Chrome/Edge found on this machine")
    o.set_defaults(func=cmd_overlay)

    r = sub.add_parser("render")
    r.add_argument("--clean", required=True)
    r.add_argument("--camera")
    r.add_argument("--overlay", help="overlay.ffconcat")
    r.add_argument("--out", required=True)
    r.add_argument("--encoder", choices=sorted(rc.ENCODERS), default="x264")
    r.add_argument("--camera-size", type=int, nargs=2, help="camera native size; default: ffprobe")
    r.add_argument("--camera-offset", type=float, default=0.05)
    r.add_argument("--main", help="combined recording, to mix in the mic")
    r.add_argument("--main-offset", type=float, default=0.083)
    r.add_argument("--mic-track", type=int, default=1)
    r.add_argument("--mic-gain-db", type=float)
    r.add_argument("--scene-json", help="OBS scene collection JSON for the camera placement")
    r.add_argument("--width", type=int, default=2560)
    r.add_argument("--height", type=int, default=1440)
    r.add_argument("--start", type=float, default=0.0)
    r.add_argument("--duration", type=float)
    r.add_argument("--ffmpeg", default="ffmpeg")
    r.add_argument("--no-hwaccel", action="store_true", help="decode the inputs in software")
    r.add_argument("--print", action="store_true", help="print the ffmpeg command instead of running it")
    r.set_defaults(func=cmd_render)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
