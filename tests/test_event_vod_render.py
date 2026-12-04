import importlib.util
import unittest
from datetime import date
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "event_vod_render", Path(__file__).resolve().parents[1] / "scripts" / "event_vod_render.py")
ev = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ev)

EVENT = "2026-12-10 Basement Brawl 12"


class PlanTests(unittest.TestCase):
    def test_pairs_by_nearest_stamp_and_names_the_archive_copies(self):
        plan = ev.build_plan(EVENT, date(2026, 12, 10),
                             ["2026-12-10 19-30-00.mkv", "2026-12-09 19-00-00.mkv"],
                             ["clean\\2026-12-10 19-30-01 clean-game.mkv", "clean\\2026-12-10 19-30-00 camera.mkv",
                              "clean\\2026-12-10 19-40-00 clean-game.mkv"],
                             ["overlay-2026-12-10.jsonl", "overlay-2026-12-11.jsonl", "overlay-2026-11-20.jsonl"])
        self.assertEqual(len(plan["parts"]), 1)
        part = plan["parts"][0]
        self.assertEqual(part["clean_game"]["source"], "clean\\2026-12-10 19-30-01 clean-game.mkv")
        self.assertEqual(part["clean_game"]["dest"],
                         "VODs/{}/recordings/2026-12-10 19-30-01 [clean-game].mkv".format(EVENT))
        self.assertEqual(part["combined"]["dest"], "VODs/{}/recordings/2026-12-10 19-30-00 [original].mkv".format(EVENT))
        self.assertEqual([h["source"] for h in plan["history"]],
                         ["tvh-overlay-history\\overlay-2026-12-10.jsonl", "tvh-overlay-history\\overlay-2026-12-11.jsonl"])
        self.assertEqual(plan["warnings"], [])
        self.assertEqual(plan["slug"], "2026-12-10-basement-brawl-12")

    def test_feeds_beside_the_combined_file_are_paired_not_treated_as_parts(self):
        plan = ev.build_plan(EVENT, date(2026, 12, 10),
                             ["2026-12-10 19-30-00.mkv", "2026-12-10 19-30-01 clean-game.mkv",
                              "2026-12-10 19-30-00 camera.mkv"], [], ["overlay-2026-12-10.jsonl"])
        self.assertEqual(len(plan["parts"]), 1)
        part = plan["parts"][0]
        self.assertEqual(part["clean_game"]["source"], "2026-12-10 19-30-01 clean-game.mkv")
        self.assertEqual(part["camera"]["dest"], "VODs/{}/recordings/2026-12-10 19-30-00 [camera].mkv".format(EVENT))
        self.assertEqual(plan["warnings"], [])

    def test_date_folder_layout_keeps_the_folder_in_the_source(self):
        plan = ev.build_plan(EVENT, date(2026, 12, 10),
                             ["2026-12-10\\2026-12-10 19-30-00.mkv", "2026-12-10\\2026-12-10 19-30-01 clean-game.mkv",
                              "2026-12-10\\2026-12-10 19-30-00 camera.mkv"], [], ["overlay-2026-12-10.jsonl"])
        part = plan["parts"][0]
        self.assertEqual(part["combined"]["source"], "2026-12-10\\2026-12-10 19-30-00.mkv")
        self.assertEqual(part["clean_game"]["source"], "2026-12-10\\2026-12-10 19-30-01 clean-game.mkv")
        self.assertEqual(part["combined"]["dest"], "VODs/{}/recordings/2026-12-10 19-30-00 [original].mkv".format(EVENT))
        self.assertEqual(plan["warnings"], [])

    def test_after_midnight_restart_is_a_second_part_and_missing_files_warn(self):
        plan = ev.build_plan(EVENT, date(2026, 12, 10), ["2026-12-10 19-30-00.mkv", "2026-12-11 00-10-00.mkv"],
                             ["2026-12-10 19-30-00 clean-game.mkv"], [])
        self.assertEqual(len(plan["parts"]), 2)
        text = " ".join(plan["warnings"])
        self.assertIn("no camera", text)
        self.assertIn("no overlay history", text)
        self.assertIn("2 recordings", text)


def match(start, end, p1, p2, games, **extra):
    return dict({"start": start, "end": end, "player1": p1, "player2": p2, "round_name": "WR1",
                 "games": [{"end": e, "winner": w} for e, w in games]}, **extra)


class ReportTests(unittest.TestCase):
    def test_score_comes_from_the_games_and_history_only_cross_checks(self):
        project = {"video_path": "x [clean-game].mkv",
                   "matches": [match(10, 300, "A", "B", [(100, 1), (200, 2), (290, 1)]),
                               match(320, 600, "C", "D", [(400, 2), (500, 2)])]}
        rows = ev.set_report(project, {1: "2-1", 2: "1-2"})
        self.assertEqual((rows[0]["final_score"], rows[0]["games"], rows[0]["flags"]), ("2-1", "1 2 1", []))
        self.assertEqual(rows[1]["final_score"], "0-2")
        self.assertEqual(rows[1]["flags"], ["live overlay showed 1-2"])

    def test_incomplete_sets_are_flagged(self):
        project = {"matches": [match(10, 300, "A", "B", []), match(320, 600, "C", "D", [(400, 1), (500, 2)]),
                               match(620, 900, "E", "F", [(700, 1)], final_score="2-0")]}
        flags = [" ".join(r["flags"]) for r in ev.set_report(project, {})]
        self.assertIn("no games", flags[0])
        self.assertIn("level at 1-1", flags[1])
        self.assertIn("final_score says 2-0", flags[2])

    def test_bracket_scores_are_oriented_and_checked_against_the_games(self):
        project = {"matches": [match(10, 300, "Lap Sap", "SgHen", [(100, 2), (200, 2)], round_name="WR1"),
                               match(320, 600, "C", "D", [(400, 1)])]}
        bracket = [{"player1": "sghen", "player2": "Lap Sap", "score1": 2, "score2": 1, "round_name": "WR1"},
                   {"player1": "C", "player2": "D", "score1": -1, "score2": 0}]
        notes = ev.scores_from_bracket(project, bracket)
        self.assertEqual(project["matches"][0]["final_score"], "1-2")
        self.assertIn("no reported start.gg result", notes[0])
        flags = " ".join(ev.set_report(project, {})[0]["flags"])
        self.assertIn("games give 0-2 but final_score says 1-2", flags)

    def test_combined_clock_projects_are_shifted(self):
        self.assertEqual(ev.project_offset({"video_path": "a [original].mkv"}), ev.CLEAN_OFFSET)
        self.assertEqual(ev.project_offset({"video_path": "a [clean-game].mkv"}), 0.0)


class ChapterTests(unittest.TestCase):
    def row(self, n, start, p1="A", p2="B", rnd="Winners Round 1"):
        return {"set": n, "start": start, "player1": p1, "player2": p2, "round": rnd}

    def test_chapters_start_at_zero_and_skip_too_close_sets(self):
        rows = [self.row(1, 4.0, "Lap Sap", "SgHen", "Losers Round 1"), self.row(2, 662.7),
                self.row(3, 668.0), self.row(4, 3945.9, "googy", "LtHusky", "Grand Final")]
        self.assertEqual(ev.chapters(rows), ["0:00 Lap Sap vs SgHen (Losers Round 1)",
                                             "11:02 A vs B (Winners Round 1)",
                                             "1:05:45 googy vs LtHusky (Grand Final)"])

    def test_late_first_set_gets_a_stream_start_and_short_lists_are_dropped(self):
        rows = [self.row(1, 300.0), self.row(2, 900.0, rnd="")]
        self.assertEqual(ev.chapters(rows), ["0:00 Stream start", "5:00 A vs B (Winners Round 1)", "15:00 A vs B"])
        self.assertEqual(ev.chapters(rows[:1]), [])
        self.assertEqual(ev.description_text(rows[:1], "Footer\n"), "Footer\n")
        self.assertTrue(ev.description_text(rows, "Footer").endswith("15:00 A vs B\n\nFooter\n"))


if __name__ == "__main__":
    unittest.main()
