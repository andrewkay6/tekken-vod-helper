"""Put the match analysis's game winners into the project JSON the render already reads.

The render side is frozen: ``reconstruct.timeline_from_project`` and ``reconstruct.project_games_problems``
take, per set in the owner-reviewed project, ``games: [{"end": seconds, "winner": 1 | 2}, ...]`` on the
project's clock, and ``scripts/event_vod_render.py check`` compares that with start.gg's ``final_score``.
This module is the producer side: it turns a ``boundary_games.track_games`` result into those lists so the
owner only has to *verify* a scoreboard, never type one (Andy, 2026-12-03).

Two halves, deliberately separated:

* :func:`recover_games` -- the analysis half. It rebuilds the tracker's observations from readings the run
  already holds (the classified rows), runs the tracker, and optionally folds in win-dot crop answers.
  Every extra vision read it makes is charged against a caller-supplied allowance and persisted by
  ``boundary_pips`` so a re-run asks nothing it already answered.
* :func:`attach_games` -- the contract half. Pure, and the only place a ``games`` list is written:
  it never mutates its input, never invents a winner, and never maps a screen side to a person by
  assuming the broadcast pairing held.

The rule that holds the two together: **an unclear winner is ``None`` with ``needs_review`` set**, with the
reason in ``basis``. A game whose winner is not known still appears on the set (so the review queue carries
the question and the render stays blocked), and a game that belongs to no set is reported in
``games_unassigned`` rather than dropped.
"""
import copy
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import boundary_evidence
from . import boundary_games

#: Written by :func:`attach_games` on every project it produces.
GAMES_KEY = "games"
UNASSIGNED_KEY = "games_unassigned"
SOURCE_KEY = "games_source"

#: Defaults a caller can override through ``attach_games(**options)``.
DEFAULT_IDENTITY_SHARE = 0.80  # NAME_DOMINANT_SHARE: a nameplate nobody read dominantly names nobody.
DEFAULT_TOLERANCE = 2.0        # boundary_review.EDGE_TOLERANCE_SECONDS: same join tolerance.

SIDES = ("p1", "p2")
_SIDE_INDEX = {"p1": 0, "p2": 1}


def _num(value):
    # type: (Any) -> Optional[float]
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _name_key(value):
    # type: (Any) -> str
    return " ".join(str(value or "").casefold().split())


def _jsonable(value):
    # type: (Any) -> Any
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value


# --------------------------------------------------------------------------------- side -> person
#
# The tracker credits a game to a *screen side* ("p1"/"p2"). The project credits it to ``player1`` or
# ``player2``, which are people. Nothing in here may bridge that gap by position: a set whose players
# traded sides, and a set whose nameplate was never read dominantly, both have to end up in review.


def _per_game_credit(set_record, game, tolerance):
    # type: (Dict[str, Any], Dict[str, Any], float) -> Tuple[Optional[str], str]
    """The name the band credited this exact game's win to, when it credited one.

    Per-game and therefore swap-proof: ``boundary_games._attributed_wins`` only emits a credit when the
    nameplate cover over the winning side was usable for that game, so no pairing assumption is inherited
    across the set here.
    """
    attribution = set_record.get("attribution") or {}
    start = _num(game.get("start"))
    side = game.get("winner")
    for entry in attribution.get("per_game") or []:
        if not isinstance(entry, dict):
            continue
        credited = str(entry.get("credited_to") or "").strip()
        at = _num(entry.get("game_start"))
        if not credited or at is None or start is None:
            continue
        if abs(at - start) > tolerance:
            continue
        if entry.get("winner_side") not in (None, side):
            continue
        return credited, "win credited to {} by the nameplate band".format(credited)
    return None, ""


def _stable_pairing(set_record, share_floor):
    # type: (Dict[str, Any], float) -> Tuple[Optional[Dict[str, str]], str]
    """Who sat on each screen side for the whole set, or why that is not established.

    Two routes, both the tracker's own conclusions: an ``attribution.unit`` of ``persistent_players`` means
    the overlay named both sides dominantly in every game and no link contradicted it; otherwise the
    nameplate identities have to agree on both sides with nothing in the set changing them.
    """
    identities = [e for e in (set_record.get("identities") or []) if isinstance(e, dict)]
    links = [e for e in (set_record.get("links") or []) if isinstance(e, dict)]
    attribution = set_record.get("attribution") or {}
    if not identities:
        return None, "the tracker named nobody on either side of this set"

    def pair(names):
        # type: (Any) -> Optional[Tuple[str, str]]
        if not isinstance(names, (list, tuple)) or len(names) < 2:
            return None
        one, two = str(names[0] or "").strip(), str(names[1] or "").strip()
        return (one, two) if one and two else None

    changed = [entry for entry in identities if str(entry.get("verdict") or "") in ("swapped", "different")]
    changed += [entry for entry in (attribution.get("mapping_questions") or []) if isinstance(entry, dict)]
    if changed:
        kinds = ", ".join(sorted({str(e.get("identity") or e.get("kind") or "change") for e in changed}))
        return None, ("the pairing on screen changed inside this set ({}), so a side names nobody without "
                      "the band crediting each game separately".format(kinds))
    if any(str(link.get("identity") or "") in ("swapped", "different") for link in links):
        return None, "a link inside this set changed who was on which side"

    first = identities[0]
    names = pair(first.get("before")) or pair(first.get("after"))
    if not names:
        return None, "the nameplate read never named both sides of this set"
    stable = attribution.get("unit") == "persistent_players" or attribution.get("safe_to_read_as_players")
    if not stable:
        share = first.get("share") or {}
        stage = "before" if pair(first.get("before")) else "after"
        reads = share.get(stage) or {}
        low = [side for side, value in zip(SIDES, (_num(reads.get("player1")), _num(reads.get("player2"))))
               if value is None or value < share_floor]
        if low:
            return None, ("the nameplate share on {} is not dominant, so the sides name nobody with "
                          "confidence".format("/".join(low)))
    return {"p1": names[0], "p2": names[1]}, "nameplate pairing held for the whole set"


def _person_of(set_record, game, share_floor, tolerance):
    # type: (Optional[Dict[str, Any]], Dict[str, Any], float, float) -> Tuple[Optional[str], str]
    """The person the tracker says took this game's winning side, or the reason nobody does."""
    side = game.get("winner")
    if side not in SIDES:
        return None, "the tracker named no winning side"
    if not set_record:
        return None, ("the game falls inside no candidate set the tracker recovered, so its {} side names "
                      "nobody".format(side))
    credited, why = _per_game_credit(set_record, game, tolerance)
    if credited:
        return credited, why
    pairing, why = _stable_pairing(set_record, share_floor)
    if pairing:
        person = pairing.get(side) or ""
        if person:
            return person, "side {} is {} ({})".format(side, person, why)
        why = "the tracker's pairing names nobody on {}".format(side)
    return None, "{} side won and {}".format(side, why)


def _match_of(matches, game, end=None):
    # type: (Sequence[Dict[str, Any]], Dict[str, Any], Optional[float]) -> Tuple[Optional[int], str]
    """Which project set a tracked game belongs to, by overlap with its span. Exactly one, or none.

    The span ends where :func:`_game_end` says it does: a game whose conclusion was never drawn still
    happened inside one set, and matching it on a `None` end would drop a real game into
    ``games_unassigned`` for a reason that belongs in the basis string.

    A tie is reported as unassigned rather than broken by order: two sets overlapping one game means the
    boundaries disagree, and picking one would move a win onto the wrong scoreboard.
    """
    start = _num(game.get("start"))
    if start is None:
        return None, "the tracked game names no start"
    if end is None:
        end = _num(game.get("end"))
    if end is None or end < start:
        end = start
    degenerate = abs(end - start) < 1e-9
    best, best_overlap, tied = None, 0.0, 0
    for index, match in enumerate(matches):
        lo, hi = _num(match.get("start")), _num(match.get("end"))
        if lo is None:
            continue
        hi = lo if hi is None else max(hi, lo)
        if degenerate:
            overlap = 1e-6 if lo - 1e-9 <= start <= hi + 1e-9 else 0.0
        else:
            overlap = min(end, hi) - max(start, lo)
        if overlap > best_overlap + 1e-12:
            best, best_overlap, tied = index, overlap, 0
        elif abs(overlap - best_overlap) <= 1e-12 and best is not None and index != best:
            tied += 1
    if best is None or best_overlap <= 0.0:
        return None, "the game ends outside every set in the project"
    if tied:
        return None, "the game overlaps two sets equally, so neither is credited with it"
    return best, ""


def _game_end(game):
    # type: (Dict[str, Any]) -> Tuple[float, str]
    """Where the win lands on the project clock, and whether the recording actually showed it.

    ``end`` is the conclusion event the tracker publishes. When it is missing the best remaining bound is
    used and named in the basis -- a bound is not an observation, and a reviewer has to be able to tell.
    """
    for key in ("end", "conclusion_event_at", "clip_end_at"):
        value = _num(game.get(key))
        if value is not None:
            return value, ("" if key == "end" else " end taken from {}".format(key))
    value = _num(game.get("start"))
    return (value if value is not None else 0.0), " end not observed; using the game start"


# -------------------------------------------------------------------------------------------------- attach


def attach_games(project: Dict[str, Any], tracked: Dict[str, Any], **options) -> Dict[str, Any]:
    """Return a copy of ``project`` with each set's ``games`` filled from a ``track_games`` result.

    Pure: ``project`` and ``tracked`` are never modified. Every match gains a ``games`` list (``[]`` when
    the tracker recovered nothing inside it, which keeps ``event_vod_render check`` blocking the render);
    games outside every match are listed in ``games_unassigned``; provenance goes to ``games_source``.

    Each entry is ``{"end": seconds, "winner": 1 | 2 | None, "basis": str, "needs_review": bool}`` where
    ``winner`` is 1 for the match's ``player1`` and 2 for its ``player2``, decided by mapping the tracker's
    screen side through the set's identity/seat attribution. No winner, a contested game, an unmappable
    side or a name that matches neither player gives ``winner: None`` and ``needs_review: True``: nothing
    here guesses, because Andy settles these in review and a guess is invisible once it looks like data.

    Options: ``identity_share`` (nameplate dominance floor, default ``0.80``), ``aliases`` (``{tracker name:
    project name}`` for a spelling the analysis cannot match itself), ``tolerance`` (seconds of slack when
    joining a game onto a set's per-game credits, default ``2.0``), plus anything else, which is recorded
    verbatim under ``games_source["options"]`` and otherwise ignored.
    """
    share_floor = float(options.get("identity_share", DEFAULT_IDENTITY_SHARE))
    tolerance = float(options.get("tolerance", DEFAULT_TOLERANCE))
    # Normalised on the way in: the tracker's names come off a nameplate and the owner's come off start.gg,
    # so "zoe" and "Zoe " are one player and a case-sensitive alias would silently re-open their games.
    aliases = {_name_key(k): v for k, v in (options.get("aliases") or {}).items()}

    out = copy.deepcopy(project)
    matches = out.get("matches")
    if not isinstance(matches, list):
        matches = []
        out["matches"] = matches
    tracked = tracked if isinstance(tracked, dict) else {}
    tracked_games = [g for g in (tracked.get("games") or []) if isinstance(g, dict)]
    tracked_sets = [s for s in (tracked.get("sets") or []) if isinstance(s, dict)]

    def owner_set(game):
        # type: (Dict[str, Any]) -> Optional[Dict[str, Any]]
        start = _num(game.get("start"))
        for record in tracked_sets:
            lo, hi = _num(record.get("start")), _num(record.get("end"))
            if start is None or lo is None:
                continue
            hi = lo if hi is None else hi
            if lo - tolerance <= start <= hi + tolerance:
                return record
        return None

    per_match = [[] for _ in matches]  # type: List[List[Dict[str, Any]]]
    unassigned = []  # type: List[Dict[str, Any]]
    for game in tracked_games:
        end, end_note = _game_end(game)
        index, where = _match_of(matches, game, end)
        # A contested game is not a win that needs a name: the tracker already refused it, and publishing
        # the side it refused to credit would be the guess this module exists to stop.
        refused = None
        if game.get("contested"):
            reasons = [str(r) for r in (game.get("contested_reasons") or []) if r]
            refused = "the game is contested ({})".format("; ".join(reasons) or "readings disagree")
        elif game.get("winner") in SIDES and game.get("counts_toward_set") is False:
            refused = ("the tracker named {} as the winning side but refused to count the win"
                       .format(game["winner"]))
        if index is None:
            person, reason = None, (where or "no set in the project overlaps this game")
        elif refused:
            person, reason = None, refused
        else:
            person, reason = _person_of(owner_set(game), game, share_floor, tolerance)
        winner = None
        basis = reason or ""
        if index is not None and person and not refused:
            match = matches[index]
            wanted = _name_key(aliases.get(_name_key(person), person))
            sides = [(1, _name_key(match.get("player1"))), (2, _name_key(match.get("player2")))]
            taken = [side for side, key in sides if wanted and key and key == wanted]
            if len(taken) == 1:
                winner = taken[0]
                basis = "{} side won; {} -> player{}".format(game.get("winner"), reason, taken[0])
            else:
                winner = None
                basis = ("{} is on the winning side but the set lists {} vs {}, so the name matches {}".format(
                    person, match.get("player1") or "?", match.get("player2") or "?",
                    "neither player" if not taken else "both players"))
        record = {"end": round(float(end), 3), "winner": winner, "basis": basis + end_note,
                  "needs_review": winner is None or bool(end_note)}
        if index is None:
            unassigned.append(dict(record, start=_num(game.get("start")),
                                   reason=where or "outside every set"))
        else:
            per_match[index].append(record)

    assigned = sum(len(entries) for entries in per_match)
    for index, match in enumerate(matches):
        if not isinstance(match, dict):
            continue
        match[GAMES_KEY] = sorted(per_match[index], key=lambda g: g["end"])
    out[UNASSIGNED_KEY] = unassigned
    out[SOURCE_KEY] = {
        "schema": tracked.get("schema") or "unknown",
        "producer": "tekken_vod_helper/set_games.py",
        "options": {key: _jsonable(value) for key, value in sorted(options.items())},
        "format": _jsonable(tracked.get("format")),
        "tracker": {"games": len(tracked_games), "sets": len(tracked_sets),
                    "rounds": len(tracked.get("rounds") or []),
                    "unresolved": len(tracked.get("unresolved") or [])},
        "counts": {"matches": len(matches), "assigned": assigned,
                   "needs_review": sum(1 for entries in per_match for g in entries
                                       if g["needs_review"]),
                   "with_winner": sum(1 for entries in per_match for g in entries if g["winner"]),
                   "unassigned": len(unassigned)},
    }
    return out


# ------------------------------------------------------------------------------------------------- recover


def observations_from_rows(rows, runs=None, state_only=True):
    # type: (Sequence[Dict[str, Any]], Optional[Sequence[Any]], bool) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]
    """Tracker-ready observations from the readings this run already holds. No frames, no requests.

    ``runs`` names saved crop-answer directories to join on, which is how a second pass sees win dots
    without re-asking for them; with none the sequence rows alone are the evidence base, and the returned
    record says so rather than letting the two bases be quoted as one figure.
    """
    base = boundary_evidence.load(rows=[dict(r) for r in rows or []], runs=runs,
                                  state_only=state_only and not runs)
    return list(base.get("observations") or []), base


def _frames_for(frames, games, limit, max_offset=5.0):
    # type: (Sequence[Dict[str, Any]], Sequence[Dict[str, Any]], int, float) -> List[Dict[str, Any]]
    """Cache frames nearest the conclusions that named no winner, one per game, in recording order.

    Only games the tracker itself left without a side are asked about, and only where the run has a frame
    on disk near the conclusion: a read 40 s away from the end cannot name this game's winner, and paying
    for it would be presenting a guess as a purchase.
    """
    wanted = []  # type: List[Tuple[float, str]]
    for game in games:
        if game.get("winner") in SIDES or game.get("contested"):
            continue
        at = _num(game.get("conclusion_event_at")) or _num(game.get("end")) or _num(game.get("start"))
        if at is None:
            continue
        wanted.append((at, "game at {:.1f}s named no winner".format(at)))
    if not wanted:
        return []
    pool = []  # type: List[Tuple[float, str]]
    for entry in frames or []:
        if not isinstance(entry, dict):
            continue
        stamp, path = _num(entry.get("timestamp")), (entry.get("path") or entry.get("frame"))
        if stamp is None or not path:
            continue
        pool.append((stamp, str(path)))
    if not pool:
        return []
    pool.sort()
    out, used = [], set()  # type: List[Dict[str, Any]], set
    for at, why in sorted(wanted):
        stamp, path = min(pool, key=lambda item: abs(item[0] - at))
        if abs(stamp - at) > max_offset or path in used:
            continue
        used.add(path)
        out.append({"frame": path, "timestamp": stamp, "reason": why})
        if len(out) >= limit:
            break
    return out


def _track_between(run_tracker, observations, cuts, kwargs):
    # type: (Any, List[Dict[str, Any]], Sequence[float], Dict[str, Any]) -> Dict[str, Any]
    """Track each stretch between consecutive ``cuts`` on its own and join the results.

    The tracker counts rounds into games across whatever it is given, so over a whole recording the last
    game of one set can absorb the first rounds of the next (BB12: a "game" ran 13:55-19:11, across a set
    end at 15:44 and the next start at 17:55). Cutting at every published set start and end means no
    game can cross a boundary the run already published; the stretches between sets are tracked too, so
    nothing is dropped.
    """
    points = sorted({float(c) for c in cuts if c is not None})
    if not points:
        return run_tracker(observations, **kwargs)
    edges = [float("-inf")] + points + [float("inf")]
    merged = None  # type: Optional[Dict[str, Any]]
    for lo, hi in zip(edges, edges[1:]):
        part = [o for o in observations if lo <= float(o.get("timestamp") or 0.0) < hi]
        if not part:
            continue
        result = run_tracker(part, **kwargs)

        def inside(item, lo=lo, hi=hi):
            start = _num(item.get("start")) if isinstance(item, dict) else None
            return start is None or lo <= start < hi
        if merged is None:
            merged = dict(result)
            for key in ("rounds", "games", "sets", "unresolved"):
                merged[key] = [i for i in result.get(key) or [] if inside(i)]
            merged["segments"] = []
        else:
            for key in ("rounds", "games", "sets", "unresolved"):
                merged[key].extend(i for i in result.get(key) or [] if inside(i))
        merged["segments"].append({"start": part[0].get("timestamp"), "end": part[-1].get("timestamp"),
                                   "games": len(result.get("games") or []),
                                   "accounting": result.get("accounting")})
    return merged if merged is not None else run_tracker([], **kwargs)


def recover_games(rows, *, tracker=None, rounds_per_game=None, games_per_set=None,
                  crop_probe=None, extra_requests=0, out_dir=None, frames=None, cuts=None,
                  **tracker_options):
    # type: (Sequence[Dict[str, Any]], Any, Optional[int], Optional[int], Any, int, Any, Optional[Sequence[Dict[str, Any]]], Optional[Dict[str, Any]], Any) -> Dict[str, Any]
    """Run game recovery over a detect run's own readings, within a request allowance.

    ``tracker`` defaults to :func:`boundary_games.track_games` (a fake is injected in tests);
    ``crop_probe`` defaults to ``boundary_pips.persist_probe`` and is only used when ``extra_requests`` > 0,
    a frame cache is reachable through ``frames``, and some game named no winner. Each crop read is one
    request against ``extra_requests``, answers are persisted by ``boundary_pips`` and re-read on a re-run,
    and a probe that runs out of allowance leaves its games nameless -- which becomes ``needs_review`` in
    :func:`attach_games` rather than failing the run.

    ``cuts`` (the published set starts and ends) keeps every game inside one set; see :func:`_track_between`.

    Returns ``{"tracked": ..., "reads": {...}, "evidence_base": ...}``.
    """
    base_tracker = tracker or boundary_games.track_games
    cut_list = list(cuts or [])

    def run_tracker(observations, **kw):
        return _track_between(base_tracker, observations, cut_list, kw)
    kwargs = dict(tracker_options)
    if rounds_per_game is not None:
        kwargs["rounds_per_game"] = int(rounds_per_game)
    if games_per_set is not None:
        kwargs["games_per_set"] = int(games_per_set)
    observations, base = observations_from_rows(rows)
    tracked = run_tracker(observations, **kwargs)
    reads = {"allowed": int(extra_requests or 0), "used": 0, "deferred": 0,
             "games_without_winner_before": sum(1 for g in (tracked.get("games") or [])
                                                if g.get("winner") not in SIDES),
             "games_without_winner_after": 0, "crop_runs": [], "stopped": "not_asked",
             "cost": "no extra requests: the games came from the rows this run already classified"}
    if reads["games_without_winner_before"] and extra_requests and crop_probe and out_dir:
        reads["cost"] = ("up to {} win-dot crop reads, charged against the run's own request budget"
                         .format(int(extra_requests)))
        candidates = _frames_for(frames or [], tracked.get("games") or [], int(extra_requests))
        reads["asking"] = len(candidates)
        reads["deferred"] = max(0, reads["games_without_winner_before"] - len(candidates))
        if candidates:
            run_dir = Path(str(out_dir)) / "games-crops"
            store = run_dir / "crops"
            try:
                probe = crop_probe(records=[dict(entry, pips=None) for entry in candidates],
                                   out_dir=store, arm="crops", max_requests=int(extra_requests)) or {}
            except Exception as exc:  # a stage that cannot ask must not fail the run
                probe = {"stopped_reason": "crop_probe_failed", "errors": [str(exc)]}
            reads["used"] = int(probe.get("requests_sent") or 0)
            reads["answered"] = probe.get("groups_answered")
            reads["reused"] = probe.get("groups_reused")
            reads["stopped"] = probe.get("stopped_reason") or ("complete" if probe else "no_probe")
            reads["probe_errors"] = list(probe.get("errors") or [])[:5]
            if store.is_dir():
                observations, base = observations_from_rows(rows, runs=[str(run_dir)])
                tracked = run_tracker(observations, **kwargs)
                reads["crop_runs"] = [str(run_dir)]
        else:
            reads["stopped"] = "no_frame_near_a_nameless_conclusion"
    elif reads["games_without_winner_before"] and not extra_requests:
        reads["stopped"] = "extra_reads_off"
    elif not reads["games_without_winner_before"]:
        reads["stopped"] = "nothing_to_ask"
    reads["games_without_winner_after"] = sum(1 for g in (tracked.get("games") or [])
                                              if g.get("winner") not in SIDES)
    reads["budget_left_after"] = max(0, reads["allowed"] - reads["used"])
    return {"tracked": tracked, "reads": reads, "evidence_base": base.get("evidence_base"),
            "rows": base.get("rows"), "observations": len(observations)}


# ------------------------------------------------------------------------------------ start.gg deduction


def apply_final_scores(project: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """Fill the winners that a set's reported score *forces*, given the games the analysis found.

    Pure (returns a copy) and deductive only (Andy, 2026-12-03): with ``final_score`` "a-b" from start.gg and
    exactly a+b games found, the set's last game went to the set winner, and when one side has no games left
    to place every open game is the other side's (a 2-0 or 3-0 is fully known). Which of the earlier games the
    loser took is *not* forced, so those stay ``None`` / ``needs_review`` with the count in ``basis``. A game
    count that disagrees with the score, or an analysed winner that contradicts it, is reported and nothing
    is filled for that set.
    """
    out = copy.deepcopy(project)
    notes = []  # type: List[str]
    for index, match in enumerate(out.get("matches") or [], 1):
        score, games = match.get("final_score"), match.get(GAMES_KEY)
        if not score or not isinstance(games, list) or not games:
            continue
        try:
            a, b = (int(x) for x in str(score).split("-"))
        except ValueError:
            continue
        label = "set {} ({} vs {})".format(index, match.get("player1", "?"), match.get("player2", "?"))
        if a == b or len(games) != a + b:
            notes.append("{}: {} games found but start.gg says {}; nothing deduced".format(label, len(games), score))
            continue
        target = {1: a, 2: b}
        known = {side: sum(1 for g in games if g.get("winner") == side) for side in (1, 2)}
        set_winner = 1 if a > b else 2
        last = games[-1]
        if known[1] > a or known[2] > b or last.get("winner") not in (None, set_winner):
            notes.append("{}: the analysed winners contradict start.gg {}; nothing deduced".format(label, score))
            continue
        reason = "implied by start.gg {}".format(score)
        if last.get("winner") is None:
            last.update(winner=set_winner, needs_review=False,
                        basis="{} (a set ends on the winner's game)".format(reason))
            known[set_winner] += 1
        open_games = [g for g in games if g.get("winner") is None]
        left = {side: target[side] - known[side] for side in (1, 2)}
        for side, other in ((1, 2), (2, 1)):
            if open_games and left[other] == 0:
                for game in open_games:
                    game.update(winner=side, needs_review=False, basis="{} (player{} has no games left)".format(
                        reason, other))
                open_games = []
        for game in open_games:
            game["basis"] = "{}; {} of these {} games went to player1 and {} to player2 -- which ones is open".format(
                game.get("basis") or "no analysed winner", left[1], len(open_games), left[2])
    return out, notes
