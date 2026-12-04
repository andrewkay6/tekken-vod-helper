import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def load_worker(home: Path, root: Path):
    os.environ["TVH_RENDER_HOME"] = str(home)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps({"storage_root": str(root)}))
    sys.path.insert(0, str(REPO / "mac"))
    import tvh_render_worker
    return importlib.reload(tvh_render_worker)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "Tekken"
        (self.root / "VODs" / "BB12" / "recordings").mkdir(parents=True)
        for name in ("clean.mkv", "camera.mkv", "main.mkv"):
            (self.root / "VODs" / "BB12" / "recordings" / name).write_bytes(b"x")
        self.w = load_worker(self.tmp / "home", self.root)

    def tearDown(self):
        shutil.rmtree(self.tmp)
        os.environ.pop("TVH_RENDER_HOME", None)

    def job(self, **overrides):
        job = {"id": "bb12-test", "kind": "reconstruct", "clean": "VODs/BB12/recordings/clean.mkv",
               "camera": "VODs/BB12/recordings/camera.mkv", "output": "VODs/BB12/BB12 [1440p].mp4",
               "timeline": {"duration": 2, "timeline": [{"t": 0, "state": {"p1name": "A"}}]}}
        job.update(overrides)
        return job

    def ssh(self, command, stdin=""):
        out = io.StringIO()
        code = self.w.ssh_main(command, io.StringIO(stdin), out)
        return code, out.getvalue()


class StartTests(Base):
    def test_start_launches_one_detached_worker(self):
        calls = []

        class FakePopen:
            def __init__(self, args, **kwargs):
                calls.append((args, kwargs))
                self.pid = 4242
        real = self.w.subprocess.Popen
        self.w.subprocess.Popen = FakePopen
        try:
            self.assertEqual(self.ssh("start"), (0, "started pid 4242\n"))
        finally:
            self.w.subprocess.Popen = real
        args, kwargs = calls[0]
        self.assertEqual(args[-1], "run")
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn("TVH_RENDER_GUI", kwargs["env"])

    def test_running_worker_is_not_started_twice(self):
        import fcntl
        with self.w.LOCK.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.ssh("start"), (0, "already running\n"))

    def test_software_decode_outside_a_desktop_session(self):
        os.environ.pop("TVH_RENDER_GUI", None)
        self.assertFalse(self.w.config()["hwaccel"])


class ValidateTests(Base):
    def test_good_job_gets_defaults_and_absolute_paths(self):
        job = self.w.validate(self.job(), self.root)
        self.assertEqual(job["encoder"], "videotoolbox_hevc")
        self.assertEqual(job["_output"], str(self.root / "VODs/BB12/BB12 [1440p].mp4"))

    def test_paths_cannot_leave_the_storage_root(self):
        for bad in ("/etc/passwd", "../x.mkv", "VODs/../../x.mkv", "VODs/BB12/./clean.mkv"):
            with self.assertRaises(self.w.JobError):
                self.w.validate(self.job(clean=bad), self.root)

    def test_symlink_escape_is_refused(self):
        os.symlink("/etc", self.root / "VODs" / "BB12" / "link")
        with self.assertRaises(self.w.JobError):
            self.w.validate(self.job(clean="VODs/BB12/link/hostname"), self.root)

    def test_output_only_under_vods_and_never_overwrites(self):
        with self.assertRaises(self.w.JobError):
            self.w.validate(self.job(output="metadata/x.mp4"), self.root)
        (self.root / "VODs/BB12/BB12 [1440p].mp4").write_bytes(b"done")
        with self.assertRaises(self.w.JobError):
            self.w.validate(self.job(), self.root)

    def test_unknown_fields_and_bad_values_are_refused(self):
        for bad in (dict(shell="rm -rf /"), dict(id="Bad ID"), dict(encoder="libx265"), dict(quality=500),
                    dict(kind="other"), dict(timeline={})):
            with self.assertRaises(self.w.JobError, msg=bad):
                self.w.validate(self.job(**bad), self.root)

    def test_upscale_needs_no_timeline(self):
        job = {"id": "up", "kind": "upscale", "clean": "VODs/BB12/recordings/main.mkv", "output": "VODs/BB12/u.mp4"}
        self.assertEqual(self.w.validate(job, self.root)["kind"], "upscale")


class PartialTests(Base):
    def test_a_failed_job_removes_its_own_unfinished_output_so_it_can_be_rendered_again(self):
        partial = self.root / "VODs/BB12/BB12 [1440p].partial.mp4"

        def boom(job, folder, status, log):
            partial.write_bytes(b"half")
            raise RuntimeError("ffmpeg failed")
        self.w.Worker.run_job = boom
        self.assertEqual(self.ssh("submit", json.dumps(self.job()))[0], 0)
        self.w.Worker().take(next(self.w.QUEUE.glob("*.json")))
        self.assertEqual(json.loads(self.ssh("status bb12-test")[1])["state"], "failed")
        self.assertFalse(partial.exists())
        self.assertEqual(self.ssh("submit", json.dumps(self.job(id="bb12-test-r2")))[0], 0)

    def test_someone_elses_partial_is_refused_not_deleted(self):
        partial = self.root / "VODs/BB12/BB12 [1440p].partial.mp4"
        partial.write_bytes(b"another job's")
        self.assertNotEqual(self.ssh("submit", json.dumps(self.job()))[0], 0)
        self.assertTrue(partial.exists())

    def test_startup_sweeps_partials_of_jobs_that_already_failed(self):
        partial = self.root / "VODs/BB12/BB12 [1440p].partial.mp4"
        partial.write_bytes(b"left by an older worker")
        folder = self.w.JOBS / "old"
        folder.mkdir(parents=True)
        (folder / "job.json").write_text(json.dumps(self.job(id="old")))
        (folder / "status.json").write_text(json.dumps({"state": "failed"}))
        self.w.Worker().sweep_partials()
        self.assertFalse(partial.exists())


class StopTests(Base):
    def test_an_ffmpeg_that_ignores_terminate_is_killed(self):
        proc = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"])
        time.sleep(0.3)
        started = time.monotonic()
        self.w.stop([proc], grace=1)
        self.assertIsNotNone(proc.poll())
        self.assertLess(time.monotonic() - started, 10)

    def test_startup_closes_jobs_left_running(self):
        folder = self.w.JOBS / "lost"
        folder.mkdir(parents=True)
        (folder / "job.json").write_text(json.dumps(self.job(id="lost")))
        (folder / "status.json").write_text(json.dumps({"state": "running"}))
        self.w.kill_strays = lambda: None
        self.w.Worker().sweep_partials()
        self.assertEqual(json.loads((folder / "status.json").read_text())["state"], "failed")


class SshTests(Base):
    def test_submit_status_cancel(self):
        code, out = self.ssh("submit", json.dumps(self.job()))
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(self.ssh("status bb12-test")[1])["state"], "queued")
        self.assertEqual(self.ssh("submit", json.dumps(self.job()))[0], 1)  # id reuse refused
        self.assertIn("removed", self.ssh("cancel bb12-test")[1])

    def test_only_listed_commands_run(self):
        for command in ("bash", "submit extra", "status a b", "rm -rf /", "artifact x ../../etc/passwd"):
            self.assertNotEqual(self.ssh(command)[0], 0, command)

    def test_artifact_stays_inside_the_job(self):
        folder = self.w.JOBS / "j1"
        folder.mkdir(parents=True)
        (folder / "a.png").write_bytes(b"png")
        out = io.BytesIO()

        class Out:
            buffer = out

            def write(self, text):
                out.write(text.encode())
        self.assertEqual(self.w.ssh_main("artifact j1 a.png", io.StringIO(), Out()), 0)
        self.assertEqual(out.getvalue(), b"png")
        self.assertNotEqual(self.w.ssh_main("artifact j1 ../../config.json", io.StringIO(), Out()), 0)


@unittest.skipUnless(shutil.which("ffmpeg") and (shutil.which("chromium") or shutil.which("google-chrome")),
                     "needs ffmpeg and Chromium")
class EndToEndTests(Base):
    def test_a_queued_job_renders_and_lands_in_storage(self):
        rec = self.root / "VODs" / "BB12" / "recordings"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=60000/1001",
                        "-f", "lavfi", "-i", "sine=f=440", "-t", "2", "-c:v", "libx264", "-preset", "ultrafast",
                        "-c:a", "aac", str(rec / "clean.mkv")], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=1280x720:r=30", "-t", "2",
                        "-c:v", "libx264", "-preset", "ultrafast", str(rec / "camera.mkv")], check=True)
        code, out = self.ssh("submit", json.dumps(self.job(encoder="x264")))
        self.assertEqual(code, 0, out)
        worker = self.w.Worker()
        worker.take(next(self.w.QUEUE.glob("*.json")))
        status = json.loads(self.ssh("status bb12-test")[1])
        self.assertEqual(status["state"], "done", self.ssh("log bb12-test 60")[1])
        self.assertTrue((self.root / "VODs/BB12/BB12 [1440p].mp4").is_file())
        self.assertFalse((self.root / "VODs/BB12/BB12 [1440p].partial.mp4").exists())
        self.assertEqual(status["decode"], "software")  # x264 has no hardware decode path

    def test_parallel_segments_join_to_the_full_length_with_one_audio_track(self):
        rec = self.root / "VODs" / "BB12" / "recordings"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=60000/1001",
                        "-f", "lavfi", "-i", "sine=f=440", "-t", "3", "-c:v", "libx264", "-preset", "ultrafast",
                        "-c:a", "aac", str(rec / "clean.mkv")], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=1280x720:r=30", "-t", "3",
                        "-c:v", "libx264", "-preset", "ultrafast", str(rec / "camera.mkv")], check=True)
        timeline = {"duration": 3, "timeline": [{"t": 0, "state": {"p1name": "A", "p1score": 0}},
                                                {"t": 1.5, "state": {"p1name": "A", "p1score": 1}}]}
        self.assertEqual(self.ssh("submit", json.dumps(self.job(encoder="x264", segments=3, timeline=timeline)))[0], 0)
        self.w.Worker().take(next(self.w.QUEUE.glob("*.json")))
        status = json.loads(self.ssh("status bb12-test")[1])
        self.assertEqual(status["state"], "done", self.ssh("log bb12-test 60")[1])
        out = self.root / "VODs/BB12/BB12 [1440p].mp4"
        probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json",
                                           str(out)], capture_output=True, text=True, check=True).stdout)
        kinds = sorted(st["codec_type"] for st in probe["streams"])
        self.assertEqual(kinds, ["audio", "video"])
        video = next(st for st in probe["streams"] if st["codec_type"] == "video")
        self.assertEqual((video["width"], video["height"]), (2560, 1440))
        self.assertAlmostEqual(float(probe["format"]["duration"]), 3.0, delta=0.1)
        frames = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                                 "stream=nb_read_frames", "-of", "csv=p=0", str(out)],
                                capture_output=True, text=True, check=True).stdout.strip()
        self.assertLessEqual(abs(int(frames) - 180), 1)  # same as a single pass (clip audio runs past 3 s)
        self.assertEqual(list(out.parent.glob(".*seg*")), [])


if __name__ == "__main__":
    unittest.main()
