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
                             ["2026-12-10 19-30-01 clean-game.mkv", "2026-12-10 19-30-00 camera.mkv",
                              "2026-12-10 19-40-00 clean-game.mkv"],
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

    def test_combined_clock_projects_are_shifted(self):
        self.assertEqual(ev.project_offset({"video_path": "a [original].mkv"}), ev.CLEAN_OFFSET)
        self.assertEqual(ev.project_offset({"video_path": "a [clean-game].mkv"}), 0.0)


if __name__ == "__main__":
    unittest.main()
