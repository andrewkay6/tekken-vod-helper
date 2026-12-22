"""Build the review page's set cards from a TVH detect run (the BB11 procedure, as one step).

Inputs: a `boundary_cli detect` output dir, the master to stream, and optionally the start.gg bracket.
For every set it fills in:

  * times, players and characters from the analysis (`project.tvh.json`), plus the sets two analysis windows
    disagreed on (`conflicting_candidates` in review.json), with both start options explained on the card;
  * the games the analysis recovered (`games` on each match, written by `set_games.attach_games` during
    `detect`): each one's end as a jump spot, the winner's name or "?", start.gg's `final_score` beside them,
    and the disagreement between the two called out. The Games field is the answer surface --
    `15:38.4=A; 16:12.0=B`, `?` leaves one open, `-` deletes one, and a new line adds one;
  * player names cleaned up: OCR variants are folded into the bracket's spelling (or --alias);
  * the round from the start.gg bracket, matched by player pair (a pair that met twice gets Winners first);
  * characters from `character_runs`: confident -> filled in; a clean mid-set switch -> "A / B" in play order;
    anything doubtful -> the main character plus "Check here" jump spots on the card.

    .venv/bin/python scripts/build_review_cards.py --detect build/work/bb12/detect-<date> \
        --master "/var/lib/ai-sandbox-media/<event>/<event> [1440p].mp4" --event "Basement Brawl #12" \
        --bracket build/work/bb12/startgg-sets.json --out build/work/bb12/web-review-<date>

Then serve it with prototypes/mobile-review/server.py --manifest <out>/cards.manifest.json --notes <out>/owner-notes.json.
To write the answers (game winners included) back onto the draft project:

    .venv/bin/python scripts/build_review_cards.py --apply <out>/owner-notes.json --into <out>/draft.tvh.json
"""
import argparse
import copy
import difflib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tekken_vod_helper.character_runs import set_characters  # noqa: E402

ROUNDS = ["Winners Round 1", "Winners Round 2", "Winners Quarter-Final", "Winners Semi-Final", "Winners Final",
          "Losers Round 1", "Losers Round 2", "Losers Round 3", "Losers Round 4", "Losers Quarter-Final",
          "Losers Semi-Final", "Losers Final", "Grand Final", "Grand Final Reset"]


def fmt(s):
    s = float(s)
    h, m, sec = int(s // 3600), int(s % 3600 // 60), s % 60
    return "{}:{:02d}:{:04.1f}".format(h, m, sec) if h else "{:02d}:{:04.1f}".format(m, sec)


# Rough order a double-elimination night plays its rounds in, for ranking suggestions by where a card falls.
PLAY_ORDER = {name: i for i, name in enumerate([
    "Winners Round 1", "Losers Round 1", "Winners Round 2", "Winners Quarter-Final", "Losers Round 2",
    "Losers Round 3", "Winners Semi-Final", "Losers Round 4", "Losers Quarter-Final", "Losers Semi-Final",
    "Winners Final", "Losers Final", "Grand Final", "Grand Final Reset"])}


def suggest_sets(bracket_sets, games, position, limit=4):
    """Indices of the bracket sets most likely to be this card: same score as the games read, then nearest in
    the night's round order to where the card sits (``position`` 0..1). The page hides sets already used."""
    sides = [part.rsplit("=", 1)[-1].strip().upper() for part in str(games).split(";") if "=" in part]
    wins = sorted([sides.count("A"), sides.count("B")])
    rounds = [PLAY_ORDER.get(s["round_name"], 50) for s in bracket_sets]
    top = max(rounds) or 1

    def rank(i):
        s = bracket_sets[i]
        score = sorted(int(x) for x in s["score"].split("-")) if s["score"] else None
        fit = 0 if score == wins and any(wins) else (1 if score and sum(score) and max(score) == max(wins) else 2)
        return fit, abs(rounds[i] / top - position)
    return sorted(range(len(bracket_sets)), key=rank)[:limit + 4]


def canon_names(raw_names, bracket_names, aliases):
    """Map every name the OCR produced onto one spelling (bracket spelling when it's close)."""
    out = {}
    for n in raw_names:
        if n in aliases:
            out[n] = aliases[n]
            continue
        close = difflib.get_close_matches(n.lower(), [b.lower() for b in bracket_names], n=1, cutoff=0.8)
        out[n] = next((b for b in bracket_names if b.lower() == close[0]), n) if close else n
    return out


# --------------------------------------------------------------------- games: the scoreboard to verify

def parse_time(text):
    # type: (str) -> float
    """Seconds from ``938.4``, ``15:38.4`` or ``0:15:38.4`` -- the three spellings a jump link invites."""
    parts = [p.strip() for p in str(text).strip().split(":")]
    if not parts or any(not p for p in parts):
        raise ValueError("not a time: {!r}".format(text))
    total = 0.0
    for part in parts:
        try:
            value = float(part)
        except ValueError:
            raise ValueError("not a time: {!r}".format(text))
        total = total * 60.0 + value
    return total


def game_rows(games, p1, p2):
    # type: (Sequence[Dict[str, Any]], str, str) -> List[Dict[str, Any]]
    """One row per game for the card: when to jump there and who the analysis says won it."""
    rows = []
    for i, game in enumerate(games or [], 1):
        winner = game.get("winner")
        rows.append({"number": i, "at": float(game.get("end") or 0.0), "link": fmt(game.get("end") or 0.0),
                     "winner": (p1 if winner == 1 else p2 if winner == 2 else ""),
                     "needs_review": bool(game.get("needs_review")) or winner not in (1, 2),
                     "basis": game.get("basis") or ""})
    return rows


def games_answer(games, p1, p2):
    # type: (Sequence[Dict[str, Any]], str, str) -> str
    """The editable answer for a set's games: ``15:38.4=A; 16:12.0=B``.

    ``A`` is player1 and ``B`` is player2, ``?`` leaves the game open, ``-`` deletes it. One string, because
    it travels the answers flow the other card fields already use -- no second notes file and no new control
    for the review server to learn.
    """
    entries = []
    for game in games or []:
        winner = game.get("winner")
        entries.append("{}={}".format(fmt(game.get("end") or 0.0),
                                      "?" if winner not in (1, 2) else ("A" if winner == 1 else "B")))
    return "; ".join(entries)


def parse_games_answer(text, p1, p2):
    # type: (str, str, str) -> List[Dict[str, Any]]
    """Andy's answer back into ``match["games"]`` rows: adds, deletes and re-assigns in one pass.

    The render contract is a list of ``{"end", "winner"}`` and the frozen consumer takes them in order, so
    the answer is sorted by instant. ``?`` keeps a game open (``winner`` None, ``needs_review`` True) rather
    than picking a side to make the row look finished.
    """
    rows = []  # type: List[Dict[str, Any]]
    for chunk in str(text or "").replace("\n", ";").split(";"):
        entry = chunk.strip()
        if not entry:
            continue
        stamp, _, side = entry.partition("=")
        side = side.strip().upper()
        if side in ("-", "DELETE", "REMOVE", "X"):
            continue
        at = parse_time(stamp)
        if side in ("A", "1", (p1 or "\0").upper(), "P1"):
            winner, why = 1, "owner answer"
        elif side in ("B", "2", (p2 or "\0").upper(), "P2"):
            winner, why = 2, "owner answer"
        elif side in ("", "?"):
            winner, why = None, "owner left it open"
        else:
            raise ValueError("winner {!r} is neither {} nor {}".format(side, p1 or "A", p2 or "B"))
        rows.append({"end": round(at, 3), "winner": winner, "basis": why, "needs_review": winner is None})
    return sorted(rows, key=lambda g: g["end"])


def card_answers(notes):
    # type: (Any) -> Dict[str, Dict[str, Any]]
    """Answers keyed by card id, whatever shape the notes file came in.

    The review server is not in this repository, so the reader takes the shapes it has to work with --
    ``{"set01-card": {...}}``, ``{"answers": {...}}``, or a list of ``{"id"/"card", "answers"/"fields"}`` --
    and never invents an answer for a card it cannot find one for.
    """
    if isinstance(notes, dict):
        rows = notes.get("answers") if "answers" in notes else notes
    elif isinstance(notes, list):
        rows = {str(row.get("id") or row.get("card") or ""): (row.get("answers") or row.get("fields") or row)
                for row in notes if isinstance(row, dict)}
    else:
        rows = {}
    out = {}  # type: Dict[str, Dict[str, Any]]
    for card_id, value in (rows or {}).items():
        if not isinstance(value, dict):
            continue
        fields = value.get("fields") if isinstance(value.get("fields"), dict) else value
        out[str(card_id)] = fields
    return out


def apply_answers(project, notes):
    # type: (Dict[str, Any], Any) -> Dict[str, Any]
    """Write the owner's game answers back onto a draft project (``games`` per set, and the counts).

    Card ``setNN-card`` is match ``NN-1`` of the draft, the order the cards were built in. A card whose
    answer holds no ``games`` key is left exactly as it was: an untouched field is not a re-decision, and
    unchanged answers keep round-tripping through this function.
    """
    out = copy.deepcopy(project)
    answers = card_answers(notes)
    applied, skipped = [], []
    for index, match in enumerate(out.get("matches") or [], 1):
        fields = answers.get("set{:02d}-card".format(index))
        if not fields or "games" not in fields:
            continue
        try:
            rows = parse_games_answer(fields["games"], match.get("player1") or "", match.get("player2") or "")
        except ValueError as exc:
            skipped.append({"card": "set{:02d}-card".format(index), "error": str(exc)})
            continue
        match["games"] = rows
        applied.append("set{:02d}-card".format(index))
    source = dict(out.get("games_source") or {})
    source["owner_answers"] = {"applied": len(applied), "cards": applied, "refused": skipped,
                               "note": "game winners the owner set, corrected or left open on the cards"}
    out["games_source"] = source
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--detect", type=Path, help="boundary_cli detect output dir (card building)")
    ap.add_argument("--master", help="recording the cards jump around in (card building)")
    ap.add_argument("--event", help="event name shown on the cards (card building)")
    ap.add_argument("--out", type=Path, help="where to write the cards (card building)")
    ap.add_argument("--bracket", type=Path, help="start.gg sets JSON (round_name, player1, player2)")
    ap.add_argument("--alias", action="append", default=[], help='"OCR name=Real name" (repeatable)')
    ap.add_argument("--template", type=Path, default=ROOT / "build/work/bb10/web-review-2026-11-13/bb10-cards.manifest.json",
                    help="earlier manifest supplying the character/round lists")
    ap.add_argument("--apply", type=Path, metavar="OWNER_NOTES",
                    help="apply the owner's answers (the notes file the review server wrote) to --into and "
                         "stop: no detect run and no cards are needed for this half")
    ap.add_argument("--into", type=Path, metavar="DRAFT.tvh.json",
                    help="draft project to write the answers back onto, with --apply")
    args = ap.parse_args()

    if args.apply:
        if not args.into:
            ap.error("--apply needs --into")
        draft = json.loads(args.into.read_text(encoding="utf-8"))
        notes = json.loads(args.apply.read_text(encoding="utf-8"))
        updated = apply_answers(draft, notes)
        args.into.write_text(json.dumps(updated, indent=2, ensure_ascii=False), encoding="utf-8")
        report = updated["games_source"]["owner_answers"]
        refused = "" if not report["refused"] else "; refused: " + "; ".join(
            "{}: {}".format(r["card"], r["error"]) for r in report["refused"])
        print("applied {} card answer(s){}".format(report["applied"], refused))
        for n, match in enumerate(updated.get("matches") or [], 1):
            print("{:<7} {}".format("set{:02d}".format(n),
                                    games_answer(match.get("games"), match.get("player1") or "",
                                                 match.get("player2") or "")))
        return 0
    for flag in ("detect", "master", "event", "out"):
        if getattr(args, flag) in (None, ""):
            ap.error("--{} is needed to build cards (or pass --apply with --into to write answers "
                     "back)".format(flag))
    aliases = dict(a.split("=", 1) for a in args.alias)
    args.out.mkdir(parents=True, exist_ok=True)

    det = json.loads((args.detect / "project.tvh.json").read_text())
    review = json.loads((args.detect / "review.json").read_text())
    timeline = sorted(json.loads((args.detect / "timeline-refined.json").read_text()), key=lambda e: e["timestamp"])
    bracket = json.loads(args.bracket.read_text()) if args.bracket else []
    duration = float(det.get("duration") or timeline[-1]["timestamp"])

    sets = [dict(start=m["start"], end=m["end"], player1=m["player1"], player2=m["player2"],
                 character1=m.get("character1") or "", character2=m.get("character2") or "",
                 games=[dict(g) for g in (m.get("games") or [])], notes=[])
            for m in det["matches"]]
    # Sets two windows disagreed on: neither proposal was published, so offer the earlier start and explain.
    for item in review.get("items", []):
        if item.get("type") != "conflicting_candidates":
            continue
        a, b = item["first"], item["second"]
        ids = sorted({a["start_id"], b["start_id"]}, key=lambda i: int(i.split("_")[1]))
        starts = [timeline[int(i.split("_")[1])] for i in ids]
        end = timeline[int(a["end_id"].split("_")[1])]
        lo, hi = starts[0]["timestamp"], end["timestamp"]
        # The tracker's games for a set no window published land in games_unassigned; offer the ones inside.
        own = [{k: g[k] for k in ("end", "winner", "needs_review") if k in g} | {"basis": "the tracker named no winning side"
               if g.get("winner") is None else g.get("basis", "")}
               for g in det.get("games_unassigned") or [] if lo - 2 <= float(g.get("end") or -1) <= hi + 5]
        sets.append(dict(start=lo, end=hi, player1=starts[0].get("player1") or "",
                         player2=starts[0].get("player2") or "", character1="", character2="", games=own,
                         notes=["Two analysis windows disagreed on the start: {}. The end is the last read at {}. "
                                "Pick the start in the middle of the stage select.".format(
                                    " or ".join(fmt(s["timestamp"]) for s in starts), fmt(end["timestamp"]))]))
    sets.sort(key=lambda s: s["start"])

    bracket_names = sorted({p for s in bracket for p in (s["player1"], s["player2"]) if p})
    names = canon_names({p for s in sets for p in (s["player1"], s["player2"]) if p}, bracket_names, aliases)
    reverse_alias = {}
    for raw, real in names.items():
        reverse_alias.setdefault(real, []).append(raw)
    by_pair = {}
    for s in bracket:
        by_pair.setdefault(frozenset((s["player1"].lower(), s["player2"].lower())), []).append(s)
    used_pair = {}

    def bracket_score(row):
        """start.gg's own "a-b" for this pairing, when the bracket reported one."""
        if not row:
            return ""
        if row.get("final_score"):
            return str(row["final_score"])
        one, two = row.get("score1"), row.get("score2")
        if one is None or two is None or min(int(one), int(two)) < 0:
            return ""
        return "{}-{}".format(int(one), int(two))

    queue, jobs, matches = [], [], []
    for i, s in enumerate(sets, 1):
        p1, p2 = names.get(s["player1"], s["player1"]), names.get(s["player2"], s["player2"])
        pair = frozenset((p1.lower(), p2.lower()))
        rows = sorted(by_pair.get(pair, []), key=lambda r: (str(r.get("round_name") or "").startswith("Losers"),
                                                            ROUNDS.index(r["round_name"])
                                                            if r.get("round_name") in ROUNDS else 99))
        k = used_pair.get(pair, 0)
        used_pair[pair] = k + 1
        round_name = (rows[k].get("round_name") or "") if k < len(rows) else ""
        final_score = bracket_score(rows[k] if k < len(rows) else None)
        if p1 and p2 and p1.lower() != p2.lower():
            chars = set_characters(timeline, s["start"], s["end"], p1, p2,
                                   {p1: reverse_alias.get(p1, []), p2: reverse_alias.get(p2, [])})
            c1, c2 = chars[p1], chars[p2]
        else:
            # No names yet (a run without the overlay JSON): read the characters by screen side instead, or a
            # blank name would match both sides and give each player the same character.
            sided = [dict(e, player1="left player", player2="right player") for e in timeline
                     if s["start"] <= e["timestamp"] <= s["end"]]
            chars = set_characters(sided, s["start"], s["end"], "left player", "right player")
            c1, c2 = chars["left player"], chars["right player"]
        spots, notes = [], list(s["notes"])
        for player, v in ((p1 or "left player", c1), (p2 or "right player", c2)):
            if v["kind"] == "switch":
                notes.append("{} switched characters mid-set: {} (in play order). Check the jump spots.".format(
                    player, v["character"]))
            elif v["kind"] == "unsure":
                notes.append("{}'s character isn't certain ({}). Check the jump spots.".format(
                    player, ", ".join("{} {}".format(n, c) for c, n in v["counts"].items())))
            spots += [dict(sp, label="{}: {}".format(player, sp["label"])) for sp in v["spots"]]
        # The scoreboard the render draws, put on the card to verify: the games the analysis recovered,
        # start.gg's number beside them, and any disagreement called out instead of quietly resolved.
        game_lines = game_rows(s["games"], p1 or "left player", p2 or "right player")
        wins = [sum(1 for g in s["games"] if g.get("winner") == n) for n in (1, 2)]
        open_games = sum(1 for g in s["games"] if g.get("winner") not in (1, 2))
        if not game_lines:
            notes.append("The analysis recovered no games for this set, so no scoreboard can be drawn. Add "
                         "each game in the Games field as end=A or end=B (A={}, B={}).".format(p1, p2))
        elif open_games:
            notes.append("{} of {} games have no winner the analysis could credit: jump to each and fill in "
                         "the Games field.".format(open_games, len(game_lines)))
        if final_score and not game_lines:
            notes.append("start.gg says {} for this set with nothing recovered to compare it against.".format(
                final_score))
        elif final_score and not open_games and final_score != "{}-{}".format(*wins):
            notes.append("The games give {}-{} but start.gg says {}. One of them is wrong: jump to each game "
                         "and correct the Games field.".format(wins[0], wins[1], final_score))
        spots += [dict(at=g["at"], label="Game {}: {}".format(g["number"], g["winner"] + " won" if g["winner"] else "open"))
                  for g in game_lines]
        fields = {"start": round(s["start"], 3), "end": round(s["end"], 3), "player1": p1, "player2": p2,
                  "character1": c1["character"] or s["character1"], "character2": c2["character"] or s["character2"],
                  "round_name": round_name, "final_score": final_score,
                  "games": games_answer(s["games"], p1, p2)}
        jobs.append({"number": i, "path": args.master, "requested_start": fields["start"],
                     "requested_end": fields["end"], "status": "draft"})
        # The draft project keeps the render's own shape: `games` stays a list of rows, `final_score` a
        # string. The editable answer form only exists on the card, and --apply turns it back into rows.
        draft_match = {k: v for k, v in fields.items() if k != "games"}
        draft_match["games"] = list(s["games"])
        draft_match["notes"] = ""
        matches.append(draft_match)
        queue.append({
            "id": "set{:02d}-card".format(i), "clip_id": "set{:02d}".format(i), "kind": "set",
            "title": "Set {}".format(i) + (" (check)" if notes else ""), "source_at": fields["start"],
            "range": [round(max(0, s["start"] - 15), 2), round(min(duration, s["end"] + 15), 2)],
            "question": "Check each field and fix anything that's wrong, then save. The start goes in the middle of the stage select.",
            "observations": " ".join(notes) or "No open questions: times, names and characters from the analysis, "
                                                "round from start.gg. Just confirm.",
            "fields": fields, "spots": sorted(spots, key=lambda sp: sp["at"]),
            "games": game_lines,
            "games_note": "Games field: end=A or end=B per game, ? leaves one open, - deletes it. "
                          "Add a line for a game the analysis missed.",
            "sources": {"start": "detected", "end": "detected", "players": "scoreboard, names from start.gg",
                        "round_name": "start.gg bracket" if round_name else "not known",
                        "games": "analysis, verify each winner",
                        "final_score": "start.gg bracket" if final_score else "not reported"},
            "note_prompt": "Anything else about this set (optional)"})

    gaps, t = [], 0.0
    for s in sets:
        if s["start"] - t > 60:
            gaps.append("{}–{}".format(fmt(t), fmt(s["start"])))
        t = max(t, s["end"])
    if duration - t > 60:
        gaps.append("{}–{}".format(fmt(t), fmt(duration)))
    queue.append({"id": "missing-sets", "clip_id": "", "title": "Any sets missing?", "source_at": 0,
                  "question": "These {} cards cover the gameplay the analysis found. Was any other set played on stream "
                              "that isn't here?".format(len(sets)),
                  "observations": "Unclaimed stretches over a minute: " + (", ".join(gaps) or "none") + ".",
                  "choices": [{"id": "none", "label": "No, these are all the on-stream sets"},
                              {"id": "missing", "label": "Yes, a set is missing",
                               "mark": "Pause at its start and mark it (list any others in the note)"},
                              {"id": "unsure", "label": "Not sure"}],
                  "note_prompt": "Which set(s), and roughly when?"})

    proj = copy.deepcopy(det)
    proj.update(video_path=args.master, duration=duration, matches=matches,
                players=sorted({m[k] for m in matches for k in ("player1", "player2") if m[k]}, key=str.lower))
    (args.out / "draft.tvh.json").write_text(json.dumps(proj, indent=2, ensure_ascii=False))
    lists = json.loads(args.template.read_text())["review_run"]["lists"] if args.template.exists() else {}
    # With a bracket, the players are this event's entrants only (an older event's names are just noise), and
    # each card offers the bracket's sets so one pick fills both players and the round.
    known = set(bracket_names) if bracket_names else set(lists.get("players", []))
    lists = dict(lists, players=sorted(known | set(proj["players"]), key=str.lower), rounds=lists.get("rounds", ROUNDS))
    if bracket:
        played = [r for r in bracket if r.get("player1") and r.get("player2")]
        played.sort(key=lambda r: (PLAY_ORDER.get(r.get("round_name"), 50), r["player1"].lower()))
        lists["bracket_sets"] = [
            {"label": "{} vs {}".format(r["player1"], r["player2"]), "round_name": r.get("round_name") or "",
             "score": bracket_score(r) or "", "player1": r["player1"], "player2": r["player2"]} for r in played]
        set_cards = [q for q in queue if q.get("kind") == "set"]
        for n, q in enumerate(set_cards):
            q["bracket_suggest"] = suggest_sets(lists["bracket_sets"], q["fields"].get("games") or "",
                                                n / max(1, len(set_cards) - 1))
    manifest = {"source": args.master, "project": str((args.out / "draft.tvh.json").resolve()), "provisional": True,
                "operator_accepted": False, "independently_validated": False,
                "limitations": ["Times and characters from the TVH analysis; names and rounds from start.gg."],
                "jobs": jobs,
                "review_run": {"id": args.out.name, "round": 1, "artifact_sha256": "", "candidate_applied_to_host": False,
                               "summary": "Confirm each {} set: start, end, players, characters and round.".format(args.event),
                               "followup": args.out.name,
                               "footnote": "{} draft. Nothing here changes a TVH project until you confirm.".format(args.event),
                               "notes_help": "Answer each card; answers save to a separate notes file.",
                               "lists": lists, "queue": queue}}
    (args.out / "cards.manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False))
    for q in queue[:-1]:
        f = q["fields"]
        print("{:<18} {}-{} {} ({}) vs {} ({}) | {} | games {}{}{}".format(
            q["title"], fmt(f["start"]), fmt(f["end"]), f["player1"], f["character1"], f["player2"],
            f["character2"], f["round_name"] or "?", f["games"] or "none",
            " (start.gg {})".format(f["final_score"]) if f.get("final_score") else "",
            "  [{} spots]".format(len(q["spots"])) if q["spots"] else ""))
    print("gaps:", ", ".join(gaps) or "none")
    print("wrote", args.out / "cards.manifest.json")


if __name__ == "__main__":
    sys.exit(main())
