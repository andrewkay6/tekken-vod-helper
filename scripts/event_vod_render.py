#!/usr/bin/env python3
"""Event runner for the clean-feed pipeline (2026-12-03): find, archive, check, render on the Mac.

  event_vod_render.py discover --date 2026-12-10 --event "2026-12-10 Basement Brawl 12 ..."
  event_vod_render.py archive  --plan build/work/<slug>/plan.json
  event_vod_render.py check    --plan ... --project <owner-reviewed .tvh.json> [--patches fixes.json ...]
  event_vod_render.py render   --plan ... --approved           # only after Andy has verified the check report
  event_vod_render.py status   --plan ...

Order (Andy, 2026-12-03): nothing is rendered or uploaded until the match JSON (the owner-reviewed TVH project)
is verified, because the overlay is re-drawn from it: set names and rounds come from the reviewed project,
scores from the overlay history, and the check report lists every set for Andy to confirm.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
from tekken_vod_helper import reconstruct as rc  # noqa: E402

PC = "kwtekken"
RO_MOUNT = Path("/var/lib/ai-sandbox-media")  # read-only view of Tekken/VODs
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
STAMP = re.compile(r"(\d{4}-\d{2}-\d{2}) (\d{2})-(\d{2})-(\d{2})")
PAIR_SECONDS = 5          # clean feeds can be stamped a second or two after the combined file
CLEAN_OFFSET = 0.083      # clean game starts this much after the combined file (2026-12-03 tests)


# --------------------------------------------------------------------------------------------- planning

def slug(event: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", event.lower())).strip("-")[:64]


def stamp_seconds(name: str):
    match = STAMP.search(name)
    if not match:
        return None
    day, h, m, s = match.groups()
    return date.fromisoformat(day).toordinal() * 86400 + int(h) * 3600 + int(m) * 60 + int(s)


def event_day(name: str, day: date) -> bool:
    """Recordings from the event date, or early the next morning (an event running past midnight)."""
    match = STAMP.search(name)
    if not match:
        return False
    when = date.fromisoformat(match.group(1))
    return when == day or (when == day + timedelta(days=1) and int(match.group(2)) < 6)


def nearest(name: str, candidates, suffix: str):
    target = stamp_seconds(name)
    best = None
    for cand in candidates:
        if not cand.endswith(suffix):
            continue
        sec = stamp_seconds(cand)
        if sec is not None and 0 <= sec - target <= PAIR_SECONDS and (best is None or sec < stamp_seconds(best)):
            best = cand
    return best


def build_plan(event: str, day: date, combined, clean, history) -> dict:
    """Pair each combined recording with its clean-game and camera files; choose archive names."""
    folder = PurePosixPath("VODs") / event / "recordings"
    parts, warnings = [], []
    for name in sorted(n for n in combined if event_day(n, day) and n.lower().endswith(".mkv")):
        stamp = STAMP.search(name).group(0)
        game = nearest(name, clean, " clean-game.mkv")
        camera = nearest(name, clean, " camera.mkv")
        part = {"stamp": stamp,
                "combined": {"source": name, "dest": str(folder / "{} [original].mkv".format(stamp))}}
        for key, found in (("clean_game", game), ("camera", camera)):
            if found:
                own = STAMP.search(found).group(0)
                part[key] = {"source": "clean\\" + found,
                             "dest": str(folder / "{} [{}].mkv".format(own, key.replace("_", "-")))}
            else:
                warnings.append("{}: no {} file within {} s".format(name, key.replace("_", " "), PAIR_SECONDS))
        parts.append(part)
    days = {day.isoformat(), (day + timedelta(days=1)).isoformat()}
    hist = [{"source": "tvh-overlay-history\\" + h, "dest": str(folder / "overlay-history" / h)}
            for h in sorted(history) if re.fullmatch(r"overlay-(\d{4}-\d{2}-\d{2})\.jsonl", h)
            and h[8:18] in days]
    if not parts:
        warnings.append("no recordings found for {}".format(day))
    if not hist:
        warnings.append("no overlay history for {}: the scoreboard cannot be rebuilt".format(day))
    if len(parts) > 1:
        warnings.append("{} recordings (OBS was restarted): each part renders separately".format(len(parts)))
    return {"event": event, "slug": slug(event), "date": day.isoformat(), "parts": parts, "history": hist,
            "warnings": warnings, "created": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def pc_list(pattern: str):
    out = subprocess.run(["ssh", *SSH_OPTS, PC, "dir /b " + pattern], capture_output=True, timeout=60)
    return [line.strip() for line in out.stdout.decode("utf-8", "replace").splitlines() if line.strip()]


def plan_files(plan: dict):
    for part in plan["parts"]:
        for key in ("combined", "clean_game", "camera"):
            if key in part:
                yield part[key]
    yield from plan["history"]


# ------------------------------------------------------------------------------------------- checking

def project_offset(project: dict) -> float:
    """Seconds to subtract from project set times to put them on the clean game file's clock."""
    return 0.0 if "clean-game" in str(project.get("video_path", "")) else CLEAN_OFFSET


def set_report(project: dict, history, start_epoch: float, duration: float) -> list:
    """One row per reviewed set: what the reviewed project says, what the live overlay showed, and flags."""
    raw = rc.build_timeline(history, start_epoch, duration)  # history only, no corrections
    shift = project_offset(project)
    rows = []
    for i, match in enumerate(project.get("matches", []), 1):
        start, end = float(match["start"]) - shift, float(match["end"]) - shift
        before = [e for e in raw if e["t"] <= start + 5]
        shown = (before[-1] if before else raw[0])["state"]
        names = (shown["p1name"], shown["p2name"])
        # Score updates for this set: same names on the overlay, until shortly after the set ends.
        same_entries = [e for e in raw if start <= e["t"] < end + 20
                        and (e["state"]["p1name"], e["state"]["p2name"]) == names]
        same = [e["state"] for e in same_entries]
        final = same[-1] if same else shown
        p1, p2 = match.get("player1", ""), match.get("player2", "")
        flags = []
        if names != (p1, p2):
            flags.append("overlay showed {} vs {}; render uses the reviewed names".format(names[0] or "-",
                                                                                     names[1] or "-"))
        if shown.get("subtitle", "") != match.get("round_name", ""):
            flags.append("overlay round {!r}; render uses {!r}".format(shown.get("subtitle", ""),
                                                                       match.get("round_name", "")))
        if final["p1score"] == final["p2score"]:
            flags.append("CHECK SCORE: no winner shown")
        # A reset to 0-0 after the set's end is the next set (e.g. a grand final reset); before it, it's a mistake.
        scored = [(start, (shown["p1score"], shown["p2score"]))] + \
            [(e["t"], (e["state"]["p1score"], e["state"]["p2score"])) for e in same_entries]
        if any(b[0] < a[0] or b[1] < a[1] for (_, a), (t, b) in zip(scored, scored[1:]) if b != (0, 0) or t < end):
            flags.append("CHECK SCORE: a score went down during the set")
        rows.append({"set": i, "start": round(start, 1), "end": round(end, 1), "player1": p1, "player2": p2,
                     "round": match.get("round_name", ""),
                     "final_score": "{}-{}".format(final["p1score"], final["p2score"]), "flags": flags})
    return rows


def clock(seconds: float) -> str:
    seconds = int(seconds)
    return "{}:{:02d}:{:02d}".format(seconds // 3600, seconds % 3600 // 60, seconds % 60)


def report_markdown(plan: dict, part: dict, rows: list) -> str:
    lines = ["# Overlay check: {} ({})".format(plan["event"], part["stamp"]), "",
             "| # | Time | Players | Round | Final score | Flags |", "|---|---|---|---|---|---|"]
    for r in rows:
        lines.append("| {} | {} | {} vs {} | {} | {} | {} |".format(
            r["set"], clock(r["start"]), r["player1"], r["player2"], r["round"], r["final_score"],
            "; ".join(r["flags"]) or "ok"))
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------------------- commands

def load_plan(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_plan(plan: dict, path: Path) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def cmd_discover(args) -> int:
    day = date.fromisoformat(args.date)
    base = "C:\\Users\\KWTekken\\Videos\\"
    plan = build_plan(args.event, day, pc_list(base + "*.mkv"), pc_list(base + "clean\\*.mkv"),
                      pc_list(base + "tvh-overlay-history\\overlay-*.jsonl"))
    out = Path(args.out_dir or REPO / "build" / "work" / plan["slug"]) / "plan.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    save_plan(plan, out)
    for f in plan_files(plan):
        print("  {}  ->  {}".format(f["source"], f["dest"]))
    for w in plan["warnings"]:
        print("WARNING:", w)
    print(out)
    return 0


def cmd_archive(args) -> int:
    plan = load_plan(args.plan)
    failed = 0
    for f in plan_files(plan):
        r = subprocess.run([sys.executable, str(REPO / "scripts" / "archive_event_vod.py"),
                            "--source", f["source"], "--dest", f["dest"]])
        failed += r.returncode != 0
    print("archive: {} failed".format(failed) if failed else "archive: every file verified")
    return 1 if failed else 0


def cmd_check(args) -> int:
    plan_path = Path(args.plan)
    plan = load_plan(args.plan)
    project = json.loads(Path(args.project).read_text(encoding="utf-8"))
    history = rc.read_history([RO_MOUNT.joinpath(*PurePosixPath(h["dest"]).parts[1:]) for h in plan["history"]])
    extra = []
    for path in args.patches or []:
        extra += json.loads(Path(path).read_text(encoding="utf-8"))
    overlay = project.get("overlay") or {}
    style = {k: overlay[k] for k in rc.STYLE_FIELDS if k in overlay}
    flagged = 0
    for n, part in enumerate(plan["parts"], 1):
        clean = RO_MOUNT.joinpath(*PurePosixPath(part["clean_game"]["dest"]).parts[1:])
        start = rc.recording_start_epoch(part["combined"]["source"], rc.history_utc_offset(history)) + CLEAN_OFFSET
        duration = rc.probe_duration(str(clean))
        shift = project_offset(project)
        patches = [dict(p, start=p["start"] - shift, end=p["end"] - shift)
                   for p in rc.patches_from_project(project, fields=("p1name", "p2name", "subtitle"))]
        timeline = rc.build_timeline(history, start, duration, style=style, patches=patches + extra)
        rows = set_report(project, history, start, duration)
        out = plan_path.parent
        (out / "timeline-part{}.json".format(n)).write_text(json.dumps(
            {"duration": duration, "start_epoch": start, "timeline": timeline}, indent=1, ensure_ascii=False),
            encoding="utf-8")
        md = report_markdown(plan, part, rows)
        (out / "check-part{}.md".format(n)).write_text(md, encoding="utf-8")
        print(md)
        part["check"] = {"timeline": str(out / "timeline-part{}.json".format(n)), "project": str(args.project),
                         "patches": args.patches or [], "states": len(timeline),
                         "flagged_sets": sum(1 for r in rows if r["flags"]), "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        flagged += part["check"]["flagged_sets"]
    plan.pop("approved", None)  # a new check needs a new approval
    save_plan(plan, plan_path)
    print("{} set(s) flagged. Fix scores with --patches, then Andy approves: render --approved".format(flagged))
    return 0


def mac(args_list, stdin=None) -> int:
    return subprocess.run([sys.executable, str(REPO / "scripts" / "mac_render.py")] + args_list, input=stdin).returncode


def cmd_render(args) -> int:
    plan_path = Path(args.plan)
    plan = load_plan(args.plan)
    if not args.approved:
        print("refused: Andy must verify the check report first (render --approved)")
        return 2
    if any("check" not in p for p in plan["parts"]):
        print("refused: run check first")
        return 2
    plan["approved"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    many = len(plan["parts"]) > 1
    for n, part in enumerate(plan["parts"], 1):
        if "camera" not in part:
            print("note: part {} has no camera file; rendering without the camera".format(n))
        job_id = "{}-p{}".format(plan["slug"][:56], n)
        name = "{} [1440p]{}.mp4".format(plan["event"], " part {}".format(n) if many else "")
        cmd = ["reconstruct", "--id", job_id, "--clean", part["clean_game"]["dest"],
               "--timeline", part["check"]["timeline"],
               "--output", str(PurePosixPath("VODs") / plan["event"] / name)]
        if "camera" in part:
            cmd += ["--camera", part["camera"]["dest"]]
        if args.mic_gain_db is not None:
            cmd += ["--main", part["combined"]["dest"], "--mic-gain-db", str(args.mic_gain_db)]
        if mac(cmd) != 0:
            return 1
        part["render_job"] = job_id
    save_plan(plan, plan_path)
    return 0


def cmd_status(args) -> int:
    plan = load_plan(args.plan)
    for part in plan["parts"]:
        if part.get("render_job"):
            mac(["status", part["render_job"]])
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover")
    d.add_argument("--date", required=True)
    d.add_argument("--event", required=True, help="event folder name under VODs/")
    d.add_argument("--out-dir")
    for name in ("archive", "check", "render", "status"):
        p = sub.add_parser(name)
        p.add_argument("--plan", required=True)
        if name == "check":
            p.add_argument("--project", required=True, help="owner-reviewed .tvh.json")
            p.add_argument("--patches", nargs="*", help='[{"start": s, "end": s, "set": {"p1score": 2}}] (clean clock)')
        if name == "render":
            p.add_argument("--approved", action="store_true", help="Andy has verified the check report")
            p.add_argument("--mic-gain-db", type=float, help="mix the mic from the combined file")
    args = ap.parse_args(argv)
    return {"discover": cmd_discover, "archive": cmd_archive, "check": cmd_check, "render": cmd_render,
            "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
