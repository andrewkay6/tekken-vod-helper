import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tekken_vod_helper import reconstruct as rc


def row(epoch, **fields):
    data = {"at": "2026-12-03T19:30:00.000-0500", "epoch": epoch}
    data.update(fields)
    return data


class TimelineTests(unittest.TestCase):
    def test_start_stamp_uses_the_pc_offset(self):
        start = rc.recording_start_epoch("2026-12-03 19-30-00.mkv", "-0500")
        self.assertEqual(start, 1796344200.0)
        self.assertEqual(rc.recording_start_epoch("2026-12-03 19-30-01 clean-game.mkv", "-0500"), start + 1)

    def test_offset_is_read_from_history(self):
        self.assertEqual(rc.history_utc_offset([row(1.0)]), "-0500")

    def test_state_before_recording_is_shown_from_zero(self):
        history = [row(90, p1name="A", p2name="B"), row(130, p1name="A", p2name="B", p1score=1)]
        timeline = rc.build_timeline(history, start_epoch=100, duration=60)
        self.assertEqual([e["t"] for e in timeline], [0.0, 30.0])
        self.assertEqual(timeline[0]["state"]["p1name"], "A")
        self.assertEqual(timeline[1]["state"]["p1score"], 1)

    def test_changes_after_the_end_and_repeats_are_dropped(self):
        history = [row(110, p1name="A"), row(115, p1name="A"), row(500, p1name="Z")]
        timeline = rc.build_timeline(history, start_epoch=100, duration=60)
        self.assertEqual([e["t"] for e in timeline], [0.0, 10.0])

    def test_delay_shifts_changes(self):
        timeline = rc.build_timeline([row(110, p1score=1)], 100, 60, delay=0.5)
        self.assertEqual(timeline[1]["t"], 10.5)

    def test_style_comes_from_project_and_defaults(self):
        timeline = rc.build_timeline([], 0, 10, style={"accent_color": "#00ff00"})
        self.assertEqual(timeline[0]["state"]["accent_color"], "#00ff00")
        self.assertEqual(timeline[0]["state"]["font"], "Bahnschrift")

    def test_patches_win_inside_their_window_only(self):
        history = [row(100, p1name="typo"), row(140, p1name="typo", p1score=1)]
        patches = [{"start": 20, "end": 50, "set": {"p1name": "Fixed"}}]
        timeline = rc.build_timeline(history, 100, 60, patches=patches)
        names = [(e["t"], e["state"]["p1name"], e["state"]["p1score"]) for e in timeline]
        self.assertEqual(names, [(0.0, "typo", 0), (20.0, "Fixed", 0), (40.0, "Fixed", 1), (50.0, "typo", 1)])

    def test_project_sets_become_name_patches(self):
        project = {"matches": [{"start": 10, "end": 20, "player1": "A", "player2": "B", "round_name": "WR1"}]}
        self.assertEqual(rc.patches_from_project(project),
                         [{"start": 10.0, "end": 20.0, "set": {"p1name": "A", "p2name": "B"}}])
        with_round = rc.patches_from_project(project, fields=("p1name", "subtitle"))
        self.assertEqual(with_round[0]["set"], {"p1name": "A", "subtitle": "WR1"})


class LayoutTests(unittest.TestCase):
    def test_reads_camera_placement_from_obs_scene(self):
        scene = {"sources": [{"name": "Scene", "settings": {"items": [
            {"name": "Webcam", "pos": {"x": 10.5, "y": 20}, "scale": {"x": 0.25, "y": 0.5}, "align": 5}]}}]}
        layout = rc.SceneLayout.from_obs_scene(scene)
        self.assertEqual((layout.camera_x, layout.camera_y, layout.camera_scale_x), (10.5, 20.0, 0.25))

    def test_refuses_layouts_it_cannot_reproduce(self):
        scene = {"sources": [{"name": "Scene", "settings": {"items": [
            {"name": "Webcam", "pos": {"x": 0, "y": 0}, "scale": {"x": 1, "y": 1}, "align": 5, "rot": 90}]}}]}
        with self.assertRaises(ValueError):
            rc.SceneLayout.from_obs_scene(scene)


class RenderCommandTests(unittest.TestCase):
    def job(self, **overrides):
        values = dict(clean_game="game.mkv", camera="cam.mkv", overlay="ov/overlay.ffconcat", output="out.mp4",
                      camera_size=(1920, 1080))
        values.update(overrides)
        return rc.RenderJob(**values)

    def test_camera_is_placed_as_obs_does_scaled_to_1440p(self):
        graph = rc.render_command(self.job())[rc.render_command(self.job()).index("-filter_complex") + 1]
        # 1920*0.14023*4/3 = 359 -> even 360; 1080*0.14028*4/3 = 202; x 780.5*4/3 = 1041, y 878*4/3 = 1171
        self.assertIn("scale=360:202", graph)
        self.assertIn("overlay=x=1041:y=1171", graph)
        self.assertIn("scale=2560:1440:flags=lanczos", graph)

    def test_camera_starting_late_is_delayed_not_cut(self):
        cmd = rc.render_command(self.job(camera_offset=0.05))
        self.assertIn("setpts=PTS+0.050/TB", cmd[cmd.index("-filter_complex") + 1])

    def test_audio_is_copied_without_mic_and_mixed_with_it(self):
        plain = rc.render_command(self.job())
        self.assertEqual(plain[plain.index("-c:a") + 1], "copy")
        mixed = rc.render_command(self.job(main="main.mkv", mic_gain_db=-3))
        graph = mixed[mixed.index("-filter_complex") + 1]
        self.assertIn("[3:a:1]volume=-3dB[mic]", graph)
        self.assertIn("amix=inputs=2", graph)
        self.assertEqual(mixed[mixed.index("-ss", mixed.index("cam.mkv")) + 1], "0.083")

    def test_encoders(self):
        self.assertIn("h264_nvenc", rc.render_command(self.job(encoder="nvenc")))
        self.assertIn("h264_videotoolbox", rc.render_command(self.job(encoder="videotoolbox")))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class RenderIntegrationTests(unittest.TestCase):
    def test_renders_a_short_composite(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            def gen(name, args):
                subprocess.run(["ffmpeg", "-v", "error", "-y"] + args + [str(tmp / name)], check=True)
            gen("game.mkv", ["-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=60000/1001", "-f", "lavfi",
                             "-i", "sine=f=440", "-t", "2", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac"])
            gen("cam.mkv", ["-f", "lavfi", "-i", "testsrc=s=1280x720:r=30", "-t", "2", "-c:v", "libx264",
                            "-preset", "ultrafast"])
            gen("ov.png", ["-f", "lavfi", "-i", "color=c=red@0.5:s=2560x1440,format=rgba", "-frames:v", "1"])
            (tmp / "overlay.ffconcat").write_text("ffconcat version 1.0\nfile 'ov.png'\nduration 2\nfile 'ov.png'\n")
            job = rc.RenderJob(clean_game=str(tmp / "game.mkv"), camera=str(tmp / "cam.mkv"),
                               overlay=str(tmp / "overlay.ffconcat"), output=str(tmp / "out.mp4"),
                               camera_size=(1280, 720), encoder="x264")
            subprocess.run(rc.render_command(job), check=True, capture_output=True)
            self.assertEqual(rc.probe_size(str(tmp / "out.mp4")), (2560, 1440))
            self.assertAlmostEqual(rc.probe_duration(str(tmp / "out.mp4")), 2.0, delta=0.1)
        finally:
            shutil.rmtree(tmp)




class SegmentTests(unittest.TestCase):
    def test_bounds_cover_the_range_on_whole_frames(self):
        pieces = rc.segment_bounds(10.0, 60.0, 4)
        self.assertEqual(len(pieces), 4)
        self.assertAlmostEqual(pieces[0][0], 10.0)
        self.assertAlmostEqual(sum(d for _, d in pieces), round(60 / (1001 / 60000)) * 1001 / 60000)
        for (a, da), (b, _) in zip(pieces, pieces[1:]):
            self.assertAlmostEqual(a + da, b)

    def test_mux_copies_video_and_takes_audio_once(self):
        job = rc.RenderJob(clean_game="g.mkv", camera=None, overlay=None, output="o.mp4", camera_size=(1, 1),
                           start=5.0)
        cmd = rc.mux_command("list.ffconcat", job, 60.0)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertIn("1:a:0", cmd)
        self.assertEqual(cmd[cmd.index("-t") + 1], "60.000")

    def test_video_only_segment_has_no_audio(self):
        job = rc.RenderJob(clean_game="g.mkv", camera=None, overlay=None, output="o.mp4", camera_size=(1, 1),
                           audio=False, encoder="x264")
        cmd = rc.render_command(job)
        self.assertIn("-an", cmd)
        self.assertNotIn("0:a:0", cmd)


class ProjectTimelineTests(unittest.TestCase):
    PROJECT = {"event_name": "Basement Brawl 12", "overlay": {"description": "Basement Brawl #12"},
               "matches": [{"start": 10, "end": 300, "player1": "A", "player2": "B", "round_name": "WR1",
                            "games": [{"end": 100, "winner": 1}, {"end": 200, "winner": 2},
                                      {"end": 340, "winner": 1}]},
                           {"start": 320, "end": 600, "player1": "C", "player2": "D", "round_name": "WR2",
                            "games": [{"end": 400, "winner": 2}, {"end": 500, "winner": 2}]}]}

    def test_scoreboard_follows_the_games(self):
        tl = rc.timeline_from_project(self.PROJECT, 700.0)
        show = [(e["t"], e["state"]["p1name"], e["state"]["p1score"], e["state"]["p2score"], e["state"]["subtitle"])
                for e in tl]
        self.assertEqual(show, [(0.0, "", 0, 0, ""), (10.0, "A", 0, 0, "WR1"), (100.0, "A", 1, 0, "WR1"),
                                (200.0, "A", 1, 1, "WR1"), (320.0, "C", 0, 0, "WR2"), (400.0, "C", 0, 1, "WR2"),
                                (500.0, "C", 0, 2, "WR2")])
        self.assertTrue(all(e["state"]["description"] == "Basement Brawl #12" for e in tl))

    def test_shift_and_problems(self):
        tl = rc.timeline_from_project(self.PROJECT, 700.0, shift=0.083)
        self.assertEqual(tl[1]["t"], 9.917)
        self.assertEqual(rc.project_games_problems(self.PROJECT),
                         ["set 1 (A vs B): game end 340 s is outside the set or out of order"])

    def test_a_set_starting_in_the_first_frames_shows_its_names_from_0_00(self):
        project = {"matches": [{"start": 0.021, "end": 416, "player1": "Buk", "player2": "Ariz",
                                "round_name": "Winners Round 1", "games": [{"end": 171.2, "winner": 2}]}]}
        tl = rc.timeline_from_project(project, 700.0, shift=0.083)   # BB12: 0.021 - 0.083 is below zero
        self.assertEqual((tl[0]["t"], tl[0]["state"]["p1name"], tl[0]["state"]["subtitle"]),
                         (0.0, "Buk", "Winners Round 1"))

if __name__ == "__main__":
    unittest.main()
