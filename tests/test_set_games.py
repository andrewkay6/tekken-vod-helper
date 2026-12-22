"""Tests for set_games: game winners from the match analysis into the project JSON.

No network, no model calls, no media: the tracker and the crop probe are injected, and the frozen render
consumer (``reconstruct``) is called for real because it is the contract being satisfied.
"""
import copy
import importlib.util
import json
import sys
import unittest
from pathlib import Path

import pytest

from tekken_vod_helper import boundary_games, boundary_workflow, reconstruct, set_games

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------------------------- fixtures


def game(start, end, winner="p1", **extra):
    row = {"start": start, "end": end, "winner": winner, "contested": False,
           "counts_toward_set": winner in ("p1", "p2"), "basis": "win_dots", "status": "complete"}
    row.update(extra)
    return row


def identity(p1, p2, share=0.9, verdict="joined"):
    return {"before": [p1, p2], "after": [p1, p2], "verdict": verdict, "identity": "same",
            "approximate": True,
            "share": {"before": {"player1": share, "player2": share},
                      "after": {"player1": share, "player2": share}}}


def candidate(start, end, names, per_game=None, attribution=None, links=None, identities=None):
    attribution = dict({"unit": "persistent_players", "safe_to_read_as_players": True},
                       **(attribution or {}))
    if per_game is not None:
        attribution["per_game"] = per_game
    if identities is None:
        identities = [identity(*names)] if names else []
    return {"start": start, "end": end, "games": 2, "status": "complete", "identities": identities,
            "links": links if links is not None else [], "attribution": attribution}


def tracked(games=(), sets=()):
    return {"schema": "games-v1", "format": {"rounds_per_game": 3, "games_per_set": 3},
            "rounds": [], "games": list(games), "sets": list(sets), "unresolved": []}


def project(matches=None):
    return {"event_name": "BB13", "duration": 1000.0,
            "matches": matches if matches is not None else
            [{"start": 90.0, "end": 420.0, "player1": "Alpha", "player2": "Beth", "round_name": "WR1"}]}


# ------------------------------------------------------------------------------------------------ attach


def test_games_are_assigned_to_the_set_they_overlap():
    source = project([{"start": 90.0, "end": 420.0, "player1": "Alpha", "player2": "Beth",
                       "round_name": "WR1"},
                      {"start": 500.0, "end": 900.0, "player1": "Cy", "player2": "Dee",
                       "round_name": "WR2"}])
    out = set_games.attach_games(source, tracked(
        [game(300.0, 360.0, "p2"), game(100.0, 160.0, "p1"), game(600.0, 660.0, "p1")],
        [candidate(95.0, 410.0, ("Alpha", "Beth")), candidate(505.0, 890.0, ("Cy", "Dee"))]))
    first, second = out["matches"]
    assert [g["end"] for g in first["games"]] == [160.0, 360.0]     # play order, not input order
    assert [g["winner"] for g in first["games"]] == [1, 2]
    assert [g["winner"] for g in second["games"]] == [1]
    assert out["games_unassigned"] == []
    assert out["games_source"]["counts"] == {"matches": 2, "assigned": 3, "needs_review": 0,
                                             "with_winner": 3, "unassigned": 0}
    assert out["games_source"]["schema"] == "games-v1"


def test_a_game_outside_every_set_is_reported_not_dropped():
    out = set_games.attach_games(project(), tracked([game(900.0, 960.0, "p1")],
                                                    [candidate(95.0, 410.0, ("Alpha", "Beth"))]))
    assert out["matches"][0]["games"] == []
    assert len(out["games_unassigned"]) == 1
    row = out["games_unassigned"][0]
    assert row["start"] == 900.0 and row["winner"] is None and row["needs_review"] is True
    assert "outside every set" in row["reason"]
    assert out["games_source"]["counts"]["unassigned"] == 1


def test_a_game_two_sets_overlap_equally_belongs_to_neither():
    source = project([{"start": 90.0, "end": 420.0, "player1": "Alpha", "player2": "Beth"},
                      {"start": 100.0, "end": 430.0, "player1": "Cy", "player2": "Dee"}])
    out = set_games.attach_games(source, tracked([game(110.0, 200.0, "p1")],
                                                 [candidate(95.0, 425.0, ("Alpha", "Beth"))]))
    assert [m["games"] for m in out["matches"]] == [[], []]
    assert "two sets" in out["games_unassigned"][0]["reason"]


def test_seat_swap_between_sets_is_mapped_through_the_identities_not_by_position():
    source = project([{"start": 90.0, "end": 420.0, "player1": "Alpha", "player2": "Beth",
                       "round_name": "WR1"},
                      {"start": 500.0, "end": 900.0, "player1": "Alpha", "player2": "Beth",
                       "round_name": "WR2"}])
    out = set_games.attach_games(source, tracked(
        [game(100.0, 160.0, "p1"), game(600.0, 660.0, "p1")],
        [candidate(95.0, 410.0, ("Alpha", "Beth")), candidate(505.0, 890.0, ("Beth", "Alpha"))]))
    assert out["matches"][0]["games"][0]["winner"] == 1           # p1 was Alpha in set 1
    assert out["matches"][1]["games"][0]["winner"] == 2           # p1 was Beth in set 2
    assert "Beth" in out["matches"][1]["games"][0]["basis"]


def test_a_swap_inside_a_set_is_left_open_unless_the_band_credited_that_game():
    inside = candidate(95.0, 410.0, ("Alpha", "Beth"),
                       identities=[identity("Alpha", "Beth"),
                                   identity("Beth", "Alpha", verdict="swapped")],
                       links=[{"verdict": "joined", "at": 300.0, "identity": "swapped"}])
    out = set_games.attach_games(project(), tracked([game(100.0, 160.0, "p1"),
                                                     game(320.0, 380.0, "p1")], [inside]))
    rows = out["matches"][0]["games"]
    assert [r["winner"] for r in rows] == [None, None]
    assert all(r["needs_review"] for r in rows)
    assert "changed inside this set" in rows[0]["basis"]

    credited = copy.deepcopy(inside)
    credited["attribution"]["per_game"] = [{"game_start": 320.0, "winner_side": "p1", "credited_to": "Beth"}]
    out = set_games.attach_games(project(), tracked([game(320.0, 380.0, "p1")], [credited]))
    assert out["matches"][0]["games"][0]["winner"] == 2
    assert out["matches"][0]["games"][0]["needs_review"] is False
    assert "nameplate band" in out["matches"][0]["games"][0]["basis"]


def test_contested_no_winner_and_unmappable_games_all_go_to_review():
    anonymous = candidate(95.0, 410.0, None)
    games = [game(100.0, 160.0, "p2", contested=True, contested_reasons=["win row fell"]),
             game(200.0, 260.0, None),
             game(300.0, 360.0, "p1", counts_toward_set=False)]
    rows = set_games.attach_games(project(), tracked(games, [anonymous]))["matches"][0]["games"]
    assert [r["winner"] for r in rows] == [None, None, None]
    assert all(r["needs_review"] for r in rows)
    assert "contested" in rows[0]["basis"] and "win row fell" in rows[0]["basis"]
    assert "no winning side" in rows[1]["basis"]
    assert "refused to count" in rows[2]["basis"]
    # And a set whose nameplates named nobody cannot credit a side that did win.
    won = set_games.attach_games(project(), tracked([game(100.0, 160.0, "p1")], [anonymous]))
    assert won["matches"][0]["games"][0]["winner"] is None
    assert "named nobody" in won["matches"][0]["games"][0]["basis"]


def test_a_side_that_names_nobody_is_never_guessed():
    weak = candidate(95.0, 410.0, ("Alpha", "Beth"),
                     identities=[identity("Alpha", "Beth", share=0.4)],
                     attribution={"unit": "screen_sides_only", "safe_to_read_as_players": False})
    row = set_games.attach_games(project(), tracked([game(100.0, 160.0, "p1")], [weak]))["matches"][0]["games"][0]
    assert row["winner"] is None and row["needs_review"] is True
    assert "not dominant" in row["basis"]


def test_a_game_in_no_candidate_set_is_open_even_though_a_side_won():
    row = set_games.attach_games(project(), tracked([game(100.0, 160.0, "p1")]))["matches"][0]["games"][0]
    assert row["winner"] is None and row["needs_review"] is True
    assert "no candidate set" in row["basis"]


def test_a_name_that_matches_neither_player_stays_open_until_an_alias_names_it():
    stranger = candidate(95.0, 410.0, ("Zoe", "Beth"))
    row = set_games.attach_games(project(), tracked([game(100.0, 160.0, "p1")],
                                                    [stranger]))["matches"][0]["games"][0]
    assert row["winner"] is None and "matches neither player" in row["basis"]

    named = set_games.attach_games(project(), tracked([game(100.0, 160.0, "p1")], [stranger]),
                                   aliases={"zoe": "Alpha"})["matches"][0]["games"][0]
    assert named["winner"] == 1 and named["needs_review"] is False


def test_the_input_project_is_never_mutated():
    source = project()
    source["matches"][0]["games"] = [{"end": 1.0, "winner": 1, "basis": "stale", "needs_review": False}]
    snapshot = copy.deepcopy(source)
    result = set_games.attach_games(source, tracked([game(100.0, 160.0, "p1")],
                                                    [candidate(95.0, 410.0, ("Alpha", "Beth"))]))
    assert source == snapshot
    assert source["matches"][0]["games"][0]["basis"] == "stale"
    result["matches"][0]["games"][0]["winner"] = 2
    result["games_source"]["counts"]["assigned"] = 99
    result["games_unassigned"].append({"end": 0.0})
    assert source["matches"][0]["games"][0]["winner"] == 1        # the deep copy is not shared
    assert "games_source" not in source and "games_unassigned" not in source


def test_a_set_with_no_tracked_games_stays_blocked_for_the_render():
    out = set_games.attach_games(project(), tracked())
    assert out["matches"][0]["games"] == []
    assert any("no games" in problem for problem in reconstruct.project_games_problems(out))
    assert out["games_source"]["schema"] == "games-v1"
    assert out["games_unassigned"] == []


def test_a_missing_end_falls_back_to_a_named_bound_and_is_flagged():
    out = set_games.attach_games(project(), tracked(
        [dict(game(100.0, None), conclusion_event_at=155.0)],
        [candidate(95.0, 410.0, ("Alpha", "Beth"))]))
    row = out["matches"][0]["games"][0]
    assert row["end"] == 155.0 and row["winner"] == 1
    assert row["needs_review"] is True and "end taken from conclusion_event_at" in row["basis"]


def test_a_complete_fixture_passes_the_frozen_render_check():
    source = project([{"start": 90.0, "end": 420.0, "player1": "Alpha", "player2": "Beth",
                       "round_name": "Winners Round 1", "final_score": "2-1"}])
    out = set_games.attach_games(source, tracked(
        [game(100.0, 160.0, "p1"), game(200.0, 260.0, "p2"), game(300.0, 360.0, "p1")],
        [candidate(95.0, 410.0, ("Alpha", "Beth"))]))
    assert reconstruct.project_games_problems(out) == []
    assert [g["needs_review"] for g in out["matches"][0]["games"]] == [False, False, False]
    timeline = reconstruct.timeline_from_project(out, 600.0)
    scores = [(e["t"], e["state"]["p1score"], e["state"]["p2score"]) for e in timeline]
    assert (160.0, 1, 0) in scores and (260.0, 1, 1) in scores and (360.0, 2, 1) in scores


def test_the_render_blocks_attached_wins_that_disagree_with_startgg():
    source = project([{"start": 90.0, "end": 420.0, "player1": "Alpha", "player2": "Beth",
                       "final_score": "2-0"}])
    out = set_games.attach_games(source, tracked(
        [game(100.0, 160.0, "p1"), game(200.0, 260.0, "p2")],
        [candidate(95.0, 410.0, ("Alpha", "Beth"))]))
    assert any("final_score" in problem for problem in reconstruct.project_games_problems(out))


# ----------------------------------------------------------------------------------------------- recover


class FakeTracker:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, observations, **kwargs):
        self.calls.append((list(observations), kwargs))
        return self.result


ROWS = [{"timestamp": 100.0, "state": "gameplay", "round_clock": 20, "player1": "Alpha", "player2": "Beth"},
        {"timestamp": 160.0, "state": "gameplay", "round_clock": 5, "player1": "Alpha", "player2": "Beth"}]


class FakeProbe:
    """Stands in for ``boundary_pips.persist_probe``: writes group files, charges what it was told to."""

    def __init__(self, sent=0, stopped="complete", observations=None):
        self.sent, self.stopped = sent, stopped
        self.observations = observations or []
        self.calls = []

    def __call__(self, records, out_dir, arm="crops", max_requests=8):
        self.calls.append({"records": list(records), "out_dir": Path(str(out_dir)), "arm": arm,
                           "max_requests": max_requests})
        store = Path(str(out_dir)) / "groups"
        store.mkdir(parents=True, exist_ok=True)
        for record in records:
            (store / "crops-{}.json".format(Path(str(record["frame"])).stem)).write_text(
                json.dumps({"arm": "crops", "frame": record["frame"], "timestamp": record["timestamp"],
                            "observations": self.observations, "errors": []}))
        return {"requests_sent": self.sent, "stopped_reason": self.stopped,
                "groups_answered": len(records), "errors": []}


def test_recover_games_runs_the_tracker_on_the_rows_it_is_handed():
    tracker = FakeTracker(tracked([game(100.0, 160.0, "p1")]))
    result = set_games.recover_games(ROWS, tracker=tracker, rounds_per_game=3, games_per_set=3)
    observations, kwargs = tracker.calls[0]
    assert [o["timestamp"] for o in observations] == [100.0, 160.0]
    assert kwargs["rounds_per_game"] == 3 and kwargs["games_per_set"] == 3
    assert result["tracked"]["games"][0]["end"] == 160.0
    assert result["reads"]["used"] == 0 and result["reads"]["stopped"] == "nothing_to_ask"
    assert "no extra requests" in result["reads"]["cost"]


def test_recover_games_asks_within_the_allowance_and_leaves_the_rest_open(tmp_path):
    nameless = [game(100.0, 160.0, None), game(200.0, 260.0, None), game(300.0, 360.0, None)]
    tracker = FakeTracker(tracked(nameless))
    probe = FakeProbe(sent=1, stopped="attempt_allowance_reached")
    frames = [{"timestamp": 160.0, "path": str(tmp_path / "a.jpg")},
              {"timestamp": 260.0, "path": str(tmp_path / "b.jpg")}]
    result = set_games.recover_games(ROWS, tracker=tracker, crop_probe=probe, extra_requests=1,
                                     out_dir=str(tmp_path), frames=frames)
    call = probe.calls[0]
    assert call["max_requests"] == 1                              # never more than the caller's allowance
    assert len(call["records"]) == 1                              # and never more frames than that
    assert result["reads"]["used"] == 1 and result["reads"]["stopped"] == "attempt_allowance_reached"
    assert result["reads"]["deferred"] == 2
    rows = set_games.attach_games(project(), result["tracked"])["matches"]
    assert rows                                                   # still attached, still open
    assert result["reads"]["games_without_winner_after"] == 3


def test_recover_games_reattributes_after_a_crop_answers(tmp_path):
    answered = [{"label": "p1", "drawn": True, "lit": 3, "confidence": 0.9},
                {"label": "p2", "drawn": True, "lit": 1, "confidence": 0.9}]
    probe = FakeProbe(sent=1, observations=answered)
    tracker = FakeTracker(tracked([game(100.0, 160.0, None)]))
    frames = [{"timestamp": 160.0, "path": str(tmp_path / "a.jpg")}]
    set_games.recover_games(ROWS, tracker=tracker, crop_probe=probe, extra_requests=4,
                            out_dir=str(tmp_path), frames=frames)
    assert len(tracker.calls) == 2                                # re-tracked with the merged readings
    assert tracker.calls[1][0]                                    # and the second pass saw observations


def test_recover_games_offers_nothing_to_ask_when_no_frame_is_near(tmp_path):
    tracker = FakeTracker(tracked([game(100.0, 900.0, None)]))
    probe = FakeProbe()
    result = set_games.recover_games(ROWS, tracker=tracker, crop_probe=probe, extra_requests=4,
                                     out_dir=str(tmp_path),
                                     frames=[{"timestamp": 10.0, "path": str(tmp_path / "far.jpg")}])
    assert probe.calls == []
    assert result["reads"]["stopped"] == "no_frame_near_a_nameless_conclusion"


def test_a_broken_probe_defers_rather_than_failing_the_stage(tmp_path):
    def broken(**kwargs):
        raise RuntimeError("no such device")
    tracker = FakeTracker(tracked([game(100.0, 160.0, None)]))
    result = set_games.recover_games(ROWS, tracker=tracker, crop_probe=broken, extra_requests=2,
                                     out_dir=str(tmp_path),
                                     frames=[{"timestamp": 160.0, "path": str(tmp_path / "f.jpg")}])
    assert result["reads"]["stopped"] == "crop_probe_failed"
    assert "no such device" in result["reads"]["probe_errors"][0]
    assert result["tracked"]["games"][0]["winner"] is None


def test_extra_reads_off_means_the_rows_are_the_whole_bill():
    tracker = FakeTracker(tracked([game(100.0, 160.0, None)]))
    probe = FakeProbe()
    result = set_games.recover_games(ROWS, tracker=tracker, crop_probe=probe, extra_requests=0,
                                     out_dir="/tmp/unused", frames=[{"timestamp": 1.0, "path": "x.jpg"}])
    assert probe.calls == [] and result["reads"]["stopped"] == "extra_reads_off"


# ---------------------------------------------------------------------------------------------- games_stage


class FakeRunClient:
    def __init__(self, calls=0, max_requests=10):
        self.calls, self.max_requests = calls, max_requests


def test_games_stage_never_buys_reads_the_run_cannot_afford(tmp_path, monkeypatch):
    tracker = FakeTracker(tracked([game(100.0, 160.0, None)]))
    monkeypatch.setattr(boundary_games, "track_games", tracker)
    spent_up = FakeRunClient(calls=10, max_requests=10)
    payload = boundary_workflow.games_stage(tmp_path, ROWS, spent_up, games_requests=24, games_crops=True,
                                            rounds_per_game=3, games_per_set=3)
    assert payload["requests"] == 0 and payload["reads"]["allowed"] == 0
    assert payload["reads"]["stopped"] == "extra_reads_off"

    spare = FakeRunClient(calls=2, max_requests=10)
    payload = boundary_workflow.games_stage(tmp_path, ROWS, spare, games_requests=100, games_crops=True,
                                            rounds_per_game=3, games_per_set=3)
    assert payload["reads"]["allowed"] == 8         # capped by what --max-requests still leaves


# ------------------------------------------------------------------------------------------------- detect


def run_detect(tmp_path, monkeypatch, tracker=None, **kwargs):
    """Drive ``boundary_workflow.detect`` with a fake vision client and a fake tracker: no media, no model."""
    out = tmp_path / "detect"
    source = {"source": "yt:fake", "uri": "unused", "duration": 20.0}
    matches = [{"start": 10.0, "end": 18.0, "player1": "Alpha", "player2": "Beth", "character1": "",
                "character2": "", "round_name": "WR1", "notes": ""}]

    class FakeClient:
        def __init__(self, **init):
            self.calls = 0
            self.max_requests = init.get("max_requests", 10)
            self.usage = []

        def classify(self, frames):
            self.calls += 1
            return [{"timestamp": float(f["timestamp"]), "state": "gameplay", "confidence": 0.9,
                     "player1": "Alpha", "player2": "Beth", "character1": "Jin", "character2": "Nina"}
                    for f in frames]

    monkeypatch.setattr(boundary_workflow, "resolve_source", lambda *a, **k: source)
    monkeypatch.setattr(boundary_workflow, "sample_frames",
                        lambda source, prefix, start=0, end=None, interval=1, max_frames=None,
                        ffmpeg_path="": [{"timestamp": float(t), "path": str(tmp_path / "frame.jpg")}
                                         for t in range(0, int(end or 20), max(1, int(interval)))])
    monkeypatch.setattr(boundary_workflow, "VisionClient", FakeClient)
    monkeypatch.setattr(boundary_workflow, "propose_from_timeline", lambda refined: (matches, []))
    if tracker is not None:
        monkeypatch.setattr(boundary_games, "track_games", tracker)
    result = boundary_workflow.detect("yt:fake", str(out), interval=4, fine_step=4, max_frames=10,
                                      batch_size=4, max_requests=10, **kwargs)
    return out, result


def test_detect_writes_games_into_the_project_it_produces(tmp_path, monkeypatch):
    tracker = FakeTracker(tracked([game(12.0, 15.0, "p1"), game(16.0, 17.5, None)],
                                 [candidate(11.0, 18.0, ("Alpha", "Beth"))]))
    out, result = run_detect(tmp_path, monkeypatch, tracker)

    project_rows = json.loads((out / "project.tvh.json").read_text())
    rows = project_rows["matches"][0]["games"]
    assert [r["end"] for r in rows] == [15.0, 17.5]
    assert rows[0]["winner"] == 1 and rows[0]["needs_review"] is False
    assert rows[1]["winner"] is None and rows[1]["needs_review"] is True
    assert project_rows["games_source"]["schema"] == "games-v1"
    assert project_rows["games_source"]["counts"]["assigned"] == 2
    assert json.loads((out / "games.json").read_text())["schema"] == "games-v1"
    assert result["paths"]["games"].endswith("games.json")
    run = json.loads((out / "run.json").read_text())
    assert run["games"]["on"] is True and run["games"]["requests_used"] == 0
    assert run["games"]["games"] == 2
    review = json.loads((out / "review.json").read_text())
    assert review["games"]["crops"] is False


def test_detect_no_games_leaves_the_project_as_it_was(tmp_path, monkeypatch):
    tracker = FakeTracker(tracked([game(12.0, 15.0, "p1")], [candidate(11.0, 18.0, ("Alpha", "Beth"))]))
    out, result = run_detect(tmp_path, monkeypatch, tracker, games=False)
    project_rows = json.loads((out / "project.tvh.json").read_text())
    assert "games" not in project_rows["matches"][0]
    assert "games_source" not in project_rows
    assert not (out / "games.json").exists()
    assert tracker.calls == []                                   # the stage never ran
    assert json.loads((out / "run.json").read_text())["games"]["on"] is False


def test_detect_survives_a_tracker_that_raises(tmp_path, monkeypatch):
    def explode(observations, **kwargs):
        raise RuntimeError("no rounds at all")
    out, result = run_detect(tmp_path, monkeypatch, explode)
    assert json.loads((out / "run.json").read_text())["games"]["error"] == "no rounds at all"
    assert not (out / "games.json").exists()
    assert "games" not in json.loads((out / "project.tvh.json").read_text())["matches"][0]


def test_detect_games_budget_exhaustion_leaves_games_needs_review(tmp_path, monkeypatch):
    tracker = FakeTracker(tracked([game(12.0, 15.0, None)], [candidate(11.0, 18.0, ("Alpha", "Beth"))]))
    out, result = run_detect(tmp_path, monkeypatch, tracker, games_crops=True, games_requests=5)
    rows = json.loads((out / "project.tvh.json").read_text())["matches"][0]["games"]
    assert rows[0]["winner"] is None and rows[0]["needs_review"] is True
    # No frame cache in this fake run, so nothing was buyable and the run still finished.
    assert result["games"]["requests_used"] == 0


# --------------------------------------------------------------------------------------------- card tests


cards = None


def load_cards_module():
    global cards
    if cards is None:
        spec = importlib.util.spec_from_file_location("build_review_cards",
                                                      ROOT / "scripts" / "build_review_cards.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["build_review_cards"] = module
        spec.loader.exec_module(module)
        cards = module
    return cards


def fake_detect_dir(tmp_path):
    """A detect output dir shaped like the real thing, with the games attach_games would have written."""
    det = tmp_path / "detect"
    det.mkdir()
    rows = [{"timestamp": float(t), "state": "gameplay", "player1": "Alpha", "player2": "Beth",
             "character1": "Jin", "character2": "Nina"} for t in range(100, 140, 2)]
    project_rows = {"duration": 400.0, "matches": [
        {"start": 100.0, "end": 138.0, "player1": "Alpha", "player2": "Beth", "character1": "Jin",
         "character2": "Nina", "round_name": "Winners Round 1",
         "games": [{"end": 110.0, "winner": 1, "basis": "p1 side won", "needs_review": False},
                   {"end": 120.0, "winner": None, "basis": "the tracker named no winning side",
                    "needs_review": True}]}]}
    (det / "project.tvh.json").write_text(json.dumps(project_rows))
    (det / "review.json").write_text(json.dumps({"items": []}))
    (det / "timeline-refined.json").write_text(json.dumps(rows))
    bracket = tmp_path / "startgg-sets.json"
    bracket.write_text(json.dumps([{"round_name": "Winners Round 1", "player1": "Alpha", "player2": "Beth",
                                    "final_score": "2-0"}]))
    return det, bracket


def test_review_cards_show_the_games_and_the_final_score(tmp_path, monkeypatch):
    module = load_cards_module()
    det, bracket = fake_detect_dir(tmp_path)
    out = tmp_path / "cards"
    monkeypatch.setattr(sys, "argv", ["build_review_cards.py", "--detect", str(det), "--master", "m.mp4",
                                      "--event", "BB13", "--out", str(out), "--bracket", str(bracket)])
    module.main()
    manifest = json.loads((out / "cards.manifest.json").read_text())
    card = manifest["review_run"]["queue"][0]
    assert card["fields"]["games"] == "01:50.0=A; 02:00.0=?"
    assert [g["winner"] for g in card["games"]] == ["Alpha", ""]
    assert [g["link"] for g in card["games"]] == ["01:50.0", "02:00.0"]
    assert card["fields"]["final_score"] == "2-0"
    assert "no winner the analysis could credit" in card["observations"]
    assert card["sources"]["games"] == "analysis, verify each winner"
    assert {"at": 110.0, "label": "Game 1: Alpha"} in card["spots"]
    assert {"at": 120.0, "label": "Game 2: ? no winner"} in card["spots"]
    draft = json.loads((out / "draft.tvh.json").read_text())
    assert isinstance(draft["matches"][0]["games"], list)          # the render shape survives the round trip


def test_review_cards_flag_a_settled_scoreboard_that_disagrees_with_startgg(tmp_path, monkeypatch):
    module = load_cards_module()
    det, bracket = fake_detect_dir(tmp_path)
    data = json.loads((det / "project.tvh.json").read_text())
    data["matches"][0]["games"][1] = {"end": 120.0, "winner": 2, "basis": "p2 side won", "needs_review": False}
    (det / "project.tvh.json").write_text(json.dumps(data))
    out = tmp_path / "cards"
    monkeypatch.setattr(sys, "argv", ["build_review_cards.py", "--detect", str(det), "--master", "m.mp4",
                                      "--event", "BB13", "--out", str(out), "--bracket", str(bracket)])
    module.main()
    card = json.loads((out / "cards.manifest.json").read_text())["review_run"]["queue"][0]
    assert "games give 1-1 but start.gg says 2-0" in card["observations"]
    assert card["title"] == "Set 1 (check)"


def test_a_corrected_owner_answer_sets_the_winner(tmp_path):
    module = load_cards_module()
    draft = {"matches": [{"start": 100.0, "end": 138.0, "player1": "Alpha", "player2": "Beth",
                          "games": [{"end": 110.0, "winner": 1, "basis": "p1 side won", "needs_review": False},
                                    {"end": 120.0, "winner": None, "basis": "no winning side",
                                     "needs_review": True}]}],
             "games_source": {"schema": "games-v1"}}
    answers = {"set01-card": {"games": "01:50.0=A; 02:00.0=B; 02:10.0=A"},
               "set02-card": {"start": 1.0}}
    updated = module.apply_answers(draft, answers)
    rows = updated["matches"][0]["games"]
    assert [r["end"] for r in rows] == [110.0, 120.0, 130.0]     # removed, corrected, added
    assert [r["winner"] for r in rows] == [1, 2, 1]
    assert all(r["needs_review"] is False for r in rows)
    assert rows[1]["basis"] == "owner answer"
    assert updated["games_source"]["owner_answers"] == {
        "applied": 1, "cards": ["set01-card"], "refused": [],
        "note": updated["games_source"]["owner_answers"]["note"]}
    assert draft["matches"][0]["games"][1]["winner"] is None      # the input was not touched


def test_an_answer_can_leave_a_game_open_and_a_bad_one_is_refused(tmp_path):
    module = load_cards_module()
    draft = {"matches": [{"start": 0.0, "end": 99.0, "player1": "A", "player2": "B",
                          "games": [{"end": 10.0, "winner": 1, "basis": "x", "needs_review": False}]}]}
    open_one = module.apply_answers(draft, {"set01-card": {"games": "0:10.0=?"}})
    assert open_one["matches"][0]["games"] == [{"end": 10.0, "winner": None, "basis": "owner left it open",
                                                "needs_review": True}]
    refused = module.apply_answers(draft, {"set01-card": {"games": "0:10.0=C"}})
    assert refused["matches"][0]["games"][0]["winner"] == 1        # left exactly as it was
    report = refused["games_source"]["owner_answers"]
    assert report["applied"] == 0 and "neither" in report["refused"][0]["error"]
    untouched = module.apply_answers(draft, {"set01-card": {"start": 1.0}})
    assert untouched["matches"][0]["games"][0]["winner"] == 1
    assert untouched["games_source"]["owner_answers"]["applied"] == 0


def test_the_answer_reader_tolerates_the_shapes_the_server_has_used(tmp_path):
    module = load_cards_module()
    rows = [{"end": 10.0, "winner": 1, "basis": "x", "needs_review": False}]
    draft = {"matches": [{"player1": "A", "player2": "B", "games": list(rows)}]}
    for notes in ({"set01-card": {"games": "0:10=B"}},
                  {"answers": {"set01-card": {"fields": {"games": "0:10=B"}}}},
                  [{"id": "set01-card", "answers": {"games": "0:10=B"}}],
                  {"set01-card": {"games": "10=B"}}):
        updated = module.apply_answers(draft, notes)
        assert updated["matches"][0]["games"] == [{"end": 10.0, "winner": 2, "basis": "owner answer",
                                                   "needs_review": False}]


def test_unchanged_cards_and_answers_keep_working(tmp_path, monkeypatch):
    """A detect run with no games at all still builds cards, and answering nothing changes nothing."""
    module = load_cards_module()
    det, bracket = fake_detect_dir(tmp_path)
    data = json.loads((det / "project.tvh.json").read_text())
    for match in data["matches"]:
        match.pop("games")
    (det / "project.tvh.json").write_text(json.dumps(data))
    out = tmp_path / "cards"
    monkeypatch.setattr(sys, "argv", ["build_review_cards.py", "--detect", str(det), "--master", "m.mp4",
                                      "--event", "BB13", "--out", str(out), "--bracket", str(bracket)])
    module.main()
    card = json.loads((out / "cards.manifest.json").read_text())["review_run"]["queue"][0]
    assert card["fields"]["games"] == ""
    assert "recovered no games" in card["observations"]
    assert card["games"] == []
    draft = json.loads((out / "draft.tvh.json").read_text())
    assert draft["matches"][0]["games"] == []
    answers = tmp_path / "owner-notes.json"
    answers.write_text(json.dumps({"set01-card": {"start": 100.0, "player1": "Alpha"}}))
    before = json.loads((out / "draft.tvh.json").read_text())
    monkeypatch.setattr(sys, "argv", ["build_review_cards.py", "--apply", str(answers),
                                      "--into", str(out / "draft.tvh.json")])
    module.main()
    after = json.loads((out / "draft.tvh.json").read_text())
    assert [m for m in after["matches"] if m["player1"] == before["matches"][0]["player1"]]
    assert after["matches"][0]["games"] == []
    assert after["games_source"]["owner_answers"]["applied"] == 0


def test_the_apply_mode_runs_from_the_command_line(tmp_path):
    module = load_cards_module()
    draft = tmp_path / "draft.tvh.json"
    draft.write_text(json.dumps({"matches": [{"start": 100.0, "end": 138.0, "player1": "Alpha",
                                              "player2": "Beth",
                                              "games": [{"end": 120.0, "winner": None, "basis": "x",
                                                         "needs_review": True}]}]}))
    notes = tmp_path / "owner-notes.json"
    notes.write_text(json.dumps({"set01-card": {"games": "02:00.0=B"}}))
    argv = ["build_review_cards.py", "--apply", str(notes), "--into", str(draft)]
    old = sys.argv
    sys.argv = argv
    try:
        assert module.main() == 0
    finally:
        sys.argv = old
    written = json.loads(draft.read_text())
    assert written["matches"][0]["games"][0]["winner"] == 2
    assert written["matches"][0]["games"][0]["needs_review"] is False
    assert reconstruct.project_games_problems(written) == []      # a verified set unblocks the render


class ApplyFinalScoresTests(unittest.TestCase):
    @staticmethod
    def project(score, winners):
        return {"matches": [{"player1": "A", "player2": "B", "final_score": score,
                             "games": [{"end": 100.0 * (i + 1), "winner": w, "needs_review": w is None, "basis": ""}
                                       for i, w in enumerate(winners)]}]}

    def winners(self, out):
        return [g["winner"] for g in out["matches"][0]["games"]]

    def test_sweep_is_fully_known(self):
        from tekken_vod_helper import set_games
        out, notes = set_games.apply_final_scores(self.project("0-3", [None, None, None]))
        self.assertEqual((self.winners(out), notes), ([2, 2, 2], []))

    def test_last_game_goes_to_the_set_winner_and_the_rest_stays_open(self):
        from tekken_vod_helper import set_games
        src = self.project("3-1", [None, None, None, None])
        out, _ = set_games.apply_final_scores(src)
        self.assertEqual(self.winners(out), [None, None, None, 1])
        self.assertIn("2 of these 3 games went to player1 and 1 to player2", out["matches"][0]["games"][0]["basis"])
        self.assertEqual(self.winners(src), [None, None, None, None])  # input untouched

    def test_known_winners_complete_the_rest(self):
        from tekken_vod_helper import set_games
        out, _ = set_games.apply_final_scores(self.project("2-1", [2, None, None]))
        self.assertEqual(self.winners(out), [2, 1, 1])

    def test_disagreement_fills_nothing(self):
        from tekken_vod_helper import set_games
        out, notes = set_games.apply_final_scores(self.project("2-0", [None, None, None]))
        self.assertEqual(self.winners(out), [None, None, None])
        self.assertIn("3 games found", notes[0])
        out, notes = set_games.apply_final_scores(self.project("2-1", [None, None, 2]))
        self.assertIn("contradict", notes[0])


def test_cuts_keep_a_game_from_crossing_a_published_set_boundary():
    # BB12: tracked over the whole recording, set 2's last game ran 13:55-19:11, into set 3 (17:55).
    def one_game_per_call(observations, **kwargs):
        ts = [o["timestamp"] for o in observations]
        return {"games": [{"start": ts[0], "end": ts[-1]}], "sets": [], "rounds": [], "unresolved": []}
    rows = [{"timestamp": float(t)} for t in range(830, 1160, 5)]
    import tekken_vod_helper.set_games as sg
    obs = [dict(r) for r in rows]
    merged = sg._track_between(one_game_per_call, obs, [662.0, 945.0, 1075.0, 1382.0], {})
    assert [(g["start"], g["end"]) for g in merged["games"]] == [(830.0, 940.0), (945.0, 1070.0), (1075.0, 1155.0)]
    assert len(merged["segments"]) == 3
    assert sg._track_between(one_game_per_call, obs, [], {})["games"] == [{"start": 830.0, "end": 1155.0}]
