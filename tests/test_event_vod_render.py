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


def row(epoch, p1, p2, s1, s2, subtitle="WR1"):
    return {"epoch": epoch, "p1name": p1, "p2name": p2, "p1score": s1, "p2score": s2, "subtitle": subtitle}


class ReportTests(unittest.TestCase):
    START = 1000.0

    def report(self, history, matches, video="x [clean-game].mkv"):
        project = {"video_path": video, "matches": matches}
        return ev.set_report(project, history, self.START, 600.0)

    def test_clean_set_is_ok_and_final_score_is_read(self):
        history = [row(1005, "A", "B", 0, 0), row(1100, "A", "B", 1, 0), row(1200, "A", "B", 2, 0),
                   row(1260, "C", "D", 0, 0)]
        rows = self.report(history, [{"start": 4, "end": 250, "player1": "A", "player2": "B", "round_name": "WR1"}])
        self.assertEqual(rows[0]["final_score"], "2-0")
        self.assertEqual(rows[0]["flags"], [])

    def test_wrong_names_tied_score_and_going_down_are_flagged(self):
        history = [row(1005, "A", "Bee", 0, 0), row(1100, "A", "Bee", 1, 0), row(1150, "A", "Bee", 0, 0),
                   row(1200, "A", "Bee", 1, 1)]
        rows = self.report(history, [{"start": 4, "end": 250, "player1": "A", "player2": "B", "round_name": "WR1"}])
        flags = " ".join(rows[0]["flags"])
        self.assertIn("overlay showed A vs Bee", flags)
        self.assertIn("no winner", flags)
        self.assertIn("went down", flags)

    def test_combined_clock_projects_are_shifted(self):
        self.assertEqual(ev.project_offset({"video_path": "a [original].mkv"}), ev.CLEAN_OFFSET)
        self.assertEqual(ev.project_offset({"video_path": "a [clean-game].mkv"}), 0.0)


if __name__ == "__main__":
    unittest.main()
