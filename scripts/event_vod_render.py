#!/usr/bin/env python3
"""Event runner for the clean-feed pipeline (2026-12-03): find, archive, check, render on the Mac.

  event_vod_render.py discover --date 2026-12-10 --event "2026-12-10 Basement Brawl 12 ..."
  event_vod_render.py archive  --plan build/work/<slug>/plan.json
  event_vod_render.py check    --plan ... --project <owner-reviewed .tvh.json> [--patches fixes.json ...]
  event_vod_render.py render   --plan ... --approved           # only after Andy has verified the check report
  event_vod_render.py status   --plan ...

Order (Andy, 2026-12-03): nothing is rendered or uploaded until the match JSON (the owner-reviewed TVH project)
is verified, because the overlay is drawn from it alone: each set's names and round, and its score from the
set's ``games`` ([{"end": s, "winner": 1|2}], the match analysis). The overlay history from the live stream, when
archived, is only a cross-check. The check report lists every set for Andy to confirm.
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


FEED_SUFFIXES = (" clean-game.mkv", " camera.mkv")


def build_plan(event: str, day: date, combined, clean, history) -> dict:
    """Pair each combined recording with its clean-game and camera files; choose archive names.

    Names are relative to Videos. `combined` lists the folders where OBS writes the combined file (feeds found
    beside it are paired, not treated as parts); `clean` holds feeds from the old Videos\\clean folder."""
    folder = PurePosixPath("VODs") / event / "recordings"
    parts, warnings = [], []
    clean = list(clean) + [n for n in combined if n.endswith(FEED_SUFFIXES)]
    for name in sorted(n for n in combined if event_day(n, day) and n.lower().endswith(".mkv")
                       and not n.endswith(FEED_SUFFIXES)):
        stamp = STAMP.search(name).group(0)
        game = nearest(name, clean, " clean-game.mkv")
        camera = nearest(name, clean, " camera.mkv")
        part = {"stamp": stamp,
                "combined": {"source": name, "dest": str(folder / "{} [original].mkv".format(stamp))}}
        for key, found in (("clean_game", game), ("camera", camera)):
            if found:
                own = STAMP.search(found).group(0)
                part[key] = {"source": found,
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


def scores_from_bracket(project: dict, bracket) -> list:
    """Set each match's ``final_score`` from start.gg (oriented to the project's player 1/2). Returns notes."""
    notes = []
    for i, match in enumerate(project.get("matches", []), 1):
        p1, p2 = match.get("player1", "").casefold(), match.get("player2", "").casefold()
        found = []
        for row in bracket:
            names = (str(row.get("player1", "")).casefold(), str(row.get("player2", "")).casefold())
            if {p1, p2} == set(names) and row.get("score1") is not None and row.get("score2") is not None \
                    and min(row["score1"], row["score2"]) >= 0:
                a, b = (row["score1"], row["score2"]) if names[0] == p1 else (row["score2"], row["score1"])
                found.append((row.get("round_name", "") == match.get("round_name", ""), "{}-{}".format(a, b)))
        if not found:
            notes.append("set {}: no reported start.gg result for {} vs {}".format(
                i, match.get("player1"), match.get("player2")))
            continue
        same_round = [score for exact, score in found if exact]
        if len(same_round) == 1 or len(found) == 1:
            match["final_score"] = (same_round or [found[0][1]])[0]
        else:
            notes.append("set {}: {} start.gg sets between these players; final score not set".format(i, len(found)))
    return notes


def final_scores_from_history(history, start_epoch: float, duration: float, project: dict) -> dict:
    """What the live overlay showed at each set's end: {set number: "a-b"} (cross-check only)."""
    raw = rc.build_timeline(history, start_epoch, duration)
    shift = project_offset(project)
    out = {}
    for i, match in enumerate(project.get("matches", []), 1):
        end = float(match["end"]) - shift
        shown = [e["state"] for e in raw if e["t"] <= end + 20]
        if shown:
            out[i] = "{}-{}".format(shown[-1]["p1score"], shown[-1]["p2score"])
    return out


def set_report(project: dict, history_scores: dict) -> list:
    """One row per reviewed set: names, round, games and final score from the project, plus flags."""
    shift = project_offset(project)
    problems = rc.project_games_problems(project)
    rows = []
    for i, match in enumerate(project.get("matches", []), 1):
        games = match.get("games") or []
        wins = [sum(1 for g in games if g.get("winner") == side) for side in (1, 2)]
        score = "{}-{}".format(*wins)
        prefix = "set {} (".format(i)
        flags = [p.split(": ", 1)[1] for p in problems if p.startswith(prefix)]
        shown = history_scores.get(i)
        if shown is not None and shown != score:
            flags.append("live overlay showed {}".format(shown))
        rows.append({"set": i, "start": round(float(match["start"]) - shift, 1),
                     "player1": match.get("player1", ""), "player2": match.get("player2", ""),
                     "round": match.get("round_name", ""), "final_score": score,
                     "games": " ".join(str(g.get("winner", "?")) for g in games), "flags": flags})
    return rows


def clock(seconds: float) -> str:
    seconds = int(seconds)
    return "{}:{:02d}:{:02d}".format(seconds // 3600, seconds % 3600 // 60, seconds % 60)


def report_markdown(plan: dict, part: dict, rows: list) -> str:
    lines = ["# Overlay check: {} ({})".format(plan["event"], part["stamp"]), "",
             "| # | Time | Players | Round | Score | Game winners | Flags |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append("| {} | {} | {} vs {} | {} | {} | {} | {} |".format(
            r["set"], clock(r["start"]), r["player1"], r["player2"], r["round"], r["final_score"],
            r["games"] or "-", "; ".join(r["flags"]) or "ok"))
    return "\n".join(lines) + "\n"


def chapter_clock(seconds: float) -> str:
    seconds = int(seconds)
    if seconds >= 3600:
        return "{}:{:02d}:{:02d}".format(seconds // 3600, seconds % 3600 // 60, seconds % 60)
    return "{}:{:02d}".format(seconds // 60, seconds % 60)


def chapters(rows: list, min_gap: float = 10.0) -> list:
    """YouTube chapter lines for the full VOD, one per set, from the reviewed match JSON (no scores: spoilers).

    YouTube only shows chapters when the list starts at 0:00, has at least three entries and each lasts at least
    10 s, so a first set that starts later gets a "Stream start" entry and one that starts within 10 s is
    moved to 0:00. Fewer than three usable entries gives an empty list (the description goes out without them).
    """
    out = []
    for r in rows:
        names = " vs ".join(n for n in (r["player1"], r["player2"]) if n) or "Set {}".format(r["set"])
        title = "{} ({})".format(names, r["round"]) if r["round"] else names
        at = max(0.0, float(r["start"]))
        if out and at - out[-1][0] < min_gap:
            continue
        if not out and at >= min_gap:
            out.append((0.0, "Stream start"))
        out.append((0.0 if not out else at, title))
    return ["{} {}".format(chapter_clock(at), title) for at, title in out] if len(out) >= 3 else []


def description_text(rows: list, footer: str) -> str:
    lines = chapters(rows)
    return ("\n".join(lines) + "\n\n" if lines else "") + footer.strip() + "\n"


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
    # OBS layout since 2026-12-03 6:30 PM: Videos\<date>\<stamp>.mkv with the feeds beside it (the folder is the
    # start date, so a session past midnight stays in the event's folder). Older layouts: Videos and Videos\clean.
    combined = pc_list(base + "*.mkv")
    for folder in (day, day + timedelta(days=1)):
        combined += [folder.isoformat() + "\\" + n for n in pc_list(base + folder.isoformat() + "\\*.mkv")]
    plan = build_plan(args.event, day, combined, ["clean\\" + n for n in pc_list(base + "clean\\*.mkv")],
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
    for path in args.patches or []:  # [{"set": n, "games": [...]}] or any match fields, by set number
        for fix in json.loads(Path(path).read_text(encoding="utf-8")):
            project["matches"][int(fix["set"]) - 1].update({k: v for k, v in fix.items() if k != "set"})
    bracket_notes = []
    if args.bracket:
        bracket_notes = scores_from_bracket(project, json.loads(Path(args.bracket).read_text(encoding="utf-8")))
        for note in bracket_notes:
            print("note:", note)
    from tekken_vod_helper import set_games
    project, deduced = set_games.apply_final_scores(project)
    for note in deduced:
        print("note:", note)
    history_paths = [RO_MOUNT.joinpath(*PurePosixPath(h["dest"]).parts[1:]) for h in plan["history"]]
    history = rc.read_history([p for p in history_paths if p.exists()])
    overlay = project.get("overlay") or {}
    style = {k: overlay[k] for k in rc.STYLE_FIELDS if k in overlay}
    flagged = 0
    for n, part in enumerate(plan["parts"], 1):
        clean = RO_MOUNT.joinpath(*PurePosixPath(part["clean_game"]["dest"]).parts[1:])
        duration = rc.probe_duration(str(clean))
        timeline = rc.timeline_from_project(project, duration, shift=project_offset(project),
                                            description=args.description, style=style)
        cross = {}
        if history:
            start = rc.recording_start_epoch(part["combined"]["source"], rc.history_utc_offset(history)) + CLEAN_OFFSET
            cross = final_scores_from_history(history, start, duration, project)
        rows = set_report(project, cross)
        out = plan_path.parent
        (out / "timeline-part{}.json".format(n)).write_text(json.dumps(
            {"duration": duration, "timeline": timeline}, indent=1, ensure_ascii=False), encoding="utf-8")
        md = report_markdown(plan, part, rows)
        (out / "check-part{}.md".format(n)).write_text(md, encoding="utf-8")
        print(md)
        footer = Path(args.footer).read_text(encoding="utf-8") if args.footer else ""
        desc = out / "description-part{}.txt".format(n)
        desc.write_text(description_text(rows, footer), encoding="utf-8")
        print("YouTube description (chapters from these sets): {}\n".format(desc))
        print(desc.read_text(encoding="utf-8"))
        blocking = rc.project_games_problems(project)
        part["check"] = {"timeline": str(out / "timeline-part{}.json".format(n)), "project": str(args.project),
                         "patches": args.patches or [], "states": len(timeline), "blocking": blocking,
                         "flagged_sets": sum(1 for r in rows if r["flags"]), "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        flagged += part["check"]["flagged_sets"]
    plan.pop("approved", None)  # a new check needs a new approval
    save_plan(plan, plan_path)
    print("{} set(s) flagged. Fix games with --patches, then Andy approves: render --approved".format(flagged))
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
    blocking = [b for p in plan["parts"] for b in p["check"].get("blocking", [])]
    if blocking:
        print("refused: the match JSON can't draw a correct scoreboard yet:\n  " + "\n  ".join(blocking))
        return 2
    plan["approved"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    many = len(plan["parts"]) > 1
    for n, part in enumerate(plan["parts"], 1):
        if "camera" not in part:
            print("note: part {} has no camera file; rendering without the camera".format(n))
        # The worker never reuses a job id, so a re-render (a fix after review, a cancelled run) gets -r2, -r3...
        attempt = int(part.get("render_attempts") or (1 if part.get("render_job") else 0)) + 1
        part["render_attempts"] = attempt
        job_id = "{}-p{}".format(plan["slug"][:52], n) + ("-r{}".format(attempt) if attempt > 1 else "")
        base = "{} [1440p]{}".format(plan["event"], " part {}".format(n) if many else "")
        # The worker never overwrites: keep the plain name unless it (or its unfinished .partial) is taken.
        taken = any((RO_MOUNT / plan["event"] / (base + ext)).exists() for ext in (".mp4", ".partial.mp4"))
        name = base + (" r{}".format(attempt) if taken else "") + ".mp4"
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
            p.add_argument("--patches", nargs="*",
                           help='fixes by set number: [{"set": 3, "games": [{"end": s, "winner": 1}, ...]}]')
            p.add_argument("--bracket", help="startgg-sets.json: fills each set's final_score to verify the games")
            p.add_argument("--description", help="scoreboard title, e.g. 'Basement Brawl #12'; default from the project")
            p.add_argument("--footer", default=str(REPO / "docs" / "full-vod-description-footer.txt"),
                           help="text under the chapters in the full VOD's YouTube description")
        if name == "render":
            p.add_argument("--approved", action="store_true", help="Andy has verified the check report")
            p.add_argument("--mic-gain-db", type=float, help="mix the mic from the combined file")
    args = ap.parse_args(argv)
    return {"discover": cmd_discover, "archive": cmd_archive, "check": cmd_check, "render": cmd_render,
            "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
