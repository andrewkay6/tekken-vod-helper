#!/usr/bin/env python3
"""Devbox client for the Mac render worker, over the restricted ``tvh-render`` SSH key.

  mac_render.py start                         # start the worker if it isn't running (submit does this too)
  mac_render.py health
  mac_render.py status [ID]
  mac_render.py log ID [LINES]
  mac_render.py cancel ID
  mac_render.py artifact ID NAME OUTFILE
  mac_render.py selftest                     # synthetic job: checks decode, encode and the overlay on the Mac
  mac_render.py submit JOB.json
  mac_render.py reconstruct --id bb12 --clean "VODs/<event>/recordings/<stamp> [clean-game].mkv" \\
      --camera "VODs/<event>/recordings/<stamp> [camera].mkv" --timeline timeline.json \\
      --output "VODs/<event>/<event> [1440p].mp4" [--quality 65]

Paths are relative to the Tekken storage root on the Mac. The timeline comes from
``reconstruct_vod.py timeline``.
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HOST = "tvh-render"


def ssh(command, stdin=None, binary=False):
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", HOST, command], input=stdin,
                            capture_output=True, timeout=120)
    if not binary:
        sys.stdout.write(result.stdout.decode(errors="replace"))
        sys.stderr.write(result.stderr.decode(errors="replace"))
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health")
    sub.add_parser("start")
    s = sub.add_parser("status"); s.add_argument("id", nargs="?")
    s = sub.add_parser("log"); s.add_argument("id"); s.add_argument("lines", nargs="?", default="40")
    s = sub.add_parser("cancel"); s.add_argument("id")
    s = sub.add_parser("artifact"); s.add_argument("id"); s.add_argument("name"); s.add_argument("out")
    sub.add_parser("selftest")
    s = sub.add_parser("submit"); s.add_argument("job")
    s = sub.add_parser("reconstruct")
    for name in ("id", "clean", "timeline", "output"):
        s.add_argument("--" + name, required=True)
    s.add_argument("--camera")
    s.add_argument("--main")
    s.add_argument("--mic-gain-db", type=float)
    s.add_argument("--quality", type=int)
    args = ap.parse_args(argv)

    if args.cmd == "start":
        return ssh("start").returncode
    if args.cmd in ("selftest", "submit", "reconstruct"):
        ssh("start")
    if args.cmd == "health":
        return ssh("health").returncode
    if args.cmd == "status":
        return ssh("status" + (" " + args.id if args.id else "")).returncode
    if args.cmd == "log":
        return ssh("log {} {}".format(args.id, int(args.lines))).returncode
    if args.cmd == "cancel":
        return ssh("cancel " + args.id).returncode
    if args.cmd == "artifact":
        result = ssh("artifact {} {}".format(args.id, args.name), binary=True)
        if result.returncode == 0:
            Path(args.out).write_bytes(result.stdout)
        else:
            sys.stderr.write(result.stdout.decode(errors="replace"))
        return result.returncode
    if args.cmd == "selftest":
        job = {"id": "selftest-" + time.strftime("%Y%m%d-%H%M%S"), "kind": "selftest"}
        return ssh("submit", json.dumps(job).encode()).returncode
    if args.cmd == "submit":
        return ssh("submit", Path(args.job).read_bytes()).returncode
    timeline = json.loads(Path(args.timeline).read_text(encoding="utf-8"))
    job = {"id": args.id, "kind": "reconstruct", "clean": args.clean, "output": args.output,
           "timeline": {"duration": timeline["duration"], "timeline": timeline["timeline"]}}
    for key in ("camera", "main", "mic_gain_db", "quality"):
        if getattr(args, key) is not None:
            job[key] = getattr(args, key)
    return ssh("submit", json.dumps(job, ensure_ascii=False).encode()).returncode


if __name__ == "__main__":
    sys.exit(main())
