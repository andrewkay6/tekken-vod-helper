#!/usr/bin/env python3
"""TVH render worker for the Mac Studio (2026-12-03).

Two roles in one file:

``run``  The LaunchAgent loop, inside ak-llm's logged-in desktop session (VideoToolbox only gives the
         hardware decoder to a GUI session; from SSH it stalls). Takes one queued job at a time, draws the
         overlay with Chrome, renders with ffmpeg at low priority, and reports progress in status.json.
``ssh``  The only thing the devbox's SSH key may run (authorized_keys ``command=``). Reads
         SSH_ORIGINAL_COMMAND: ``start``, ``submit`` (job JSON on stdin), ``status [id]``, ``log ID [lines]``,
         ``cancel ID``, ``artifact ID NAME``, ``health``. Nothing else; no shell.

How it runs (2026-12-03): macOS privacy (TCC) blocks a LaunchAgent from the storage drive unless the
interpreter is granted Full Disk Access in System Settings, and there is no screen access to the Mac. A process
started over SSH inherits sshd's access, so ``start`` launches ``run`` detached from the SSH session instead.
VideoToolbox's hardware *decoder* stalls outside a desktop session, so that worker decodes in software
(benchmark: 4.86x realtime with HEVC q65); the hardware *encoder* works either way.

Jobs only name files under the Tekken storage root, never write outside ``VODs/`` and never overwrite. The
output is written as ``NAME.partial.mp4`` and renamed when complete.
"""
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

HOME = Path(os.environ.get("TVH_RENDER_HOME", Path.home() / "tvh-render"))
CONFIG = HOME / "config.json"
QUEUE, JOBS = HOME / "queue", HOME / "jobs"
HEARTBEAT = HOME / "heartbeat.json"
LOCK = HOME / "worker.lock"
# Full Chrome stalls without a desktop login (it waits on the window server), so the installer fetches Google's
# chrome-headless-shell (Chrome for Testing) here; same Blink renderer, no window server needed.
HEADLESS_SHELL = HOME / "chrome-headless-shell" / "chrome-headless-shell-mac-arm64" / "chrome-headless-shell"


def font_path():
    for path in (Path.home() / "Library" / "Fonts" / "bahnschrift.ttf", Path("/Library/Fonts/bahnschrift.ttf")):
        if path.exists():
            return str(path)
    return None


def browser_path(cfg: dict):
    if cfg.get("chromium"):
        return cfg["chromium"]
    return str(HEADLESS_SHELL) if HEADLESS_SHELL.exists() else None
DEFAULT_ROOT = "/Volumes/SharedStorage/Videos/Tekken"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
KINDS = ("reconstruct", "upscale", "selftest")
ENCODERS = ("videotoolbox_hevc", "videotoolbox", "x264")
MAX_JOB_BYTES = 8 * 1024 * 1024
STALL_SECONDS = 90


class JobError(ValueError):
    pass


#: The SSH forced command and the LaunchAgent start with a bare PATH; Homebrew lives here.
TOOL_PATH = os.pathsep.join(["/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "/usr/bin:/bin")])


def config() -> dict:
    data = {"storage_root": DEFAULT_ROOT, "ffmpeg": shutil.which("ffmpeg", path=TOOL_PATH) or "ffmpeg",
            "ffprobe": shutil.which("ffprobe", path=TOOL_PATH) or "ffprobe"}
    if CONFIG.exists():
        data.update(json.loads(CONFIG.read_text()))
    # Hardware decode only inside a desktop session (a LaunchAgent sets TVH_RENDER_GUI); it stalls over SSH.
    data.setdefault("hwaccel", bool(os.environ.get("TVH_RENDER_GUI")))
    return data


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------- jobs

def storage_path(root: Path, relative, must_exist=True, under="") -> Path:
    if not isinstance(relative, str) or not relative or relative.startswith("/") or "\\" in relative:
        raise JobError("paths must be relative to the storage root: {!r}".format(relative))
    if any(part in ("", ".", "..") for part in relative.split("/")):
        raise JobError("bad path {!r}".format(relative))
    if under and not relative.startswith(under + "/"):
        raise JobError("{!r} must be under {}/".format(relative, under))
    path = (root / relative).resolve() if must_exist else (root / relative).parent.resolve() / Path(relative).name
    if root.resolve() not in path.parents:
        raise JobError("{!r} leaves the storage root".format(relative))
    if must_exist and not path.is_file():
        raise JobError("missing input {!r}".format(relative))
    return path


def validate(job: dict, root: Path, check_files=True) -> dict:
    """Check a submitted job; returns it with defaults. Raises JobError with a reason a person can act on."""
    if not isinstance(job, dict):
        raise JobError("job must be a JSON object")
    allowed = {"id", "kind", "clean", "camera", "main", "timeline", "output", "encoder", "quality", "mic_gain_db",
               "mic_track", "camera_offset", "main_offset", "start", "duration", "camera_size", "note", "decode", "scaler", "segments", "prio_speed"}
    unknown = set(job) - allowed
    if unknown:
        raise JobError("unknown fields: {}".format(", ".join(sorted(unknown))))
    if not ID_RE.match(str(job.get("id", ""))):
        raise JobError("id must be lowercase letters, digits and dashes (max 64)")
    kind = job.get("kind", "reconstruct")
    if kind not in KINDS:
        raise JobError("kind must be one of {}".format(", ".join(KINDS)))
    out = dict(job, kind=kind)
    out.setdefault("encoder", "videotoolbox_hevc")
    if out["encoder"] not in ENCODERS:
        raise JobError("encoder must be one of {}".format(", ".join(ENCODERS)))
    if not isinstance(out.get("prio_speed", False), bool):
        raise JobError("prio_speed must be true or false")
    if not (isinstance(out.get("segments", 1), int) and 1 <= out.get("segments", 1) <= 8):
        raise JobError("segments must be an integer 1-8")
    if out.get("scaler", "lanczos") not in ("lanczos", "bicubic", "bilinear", "vt"):
        raise JobError("scaler must be lanczos, bicubic, bilinear or vt")
    if out.get("decode", "auto") not in ("auto", "hardware", "software"):
        raise JobError("decode must be auto, hardware or software")
    if "quality" in out and not (isinstance(out["quality"], int) and 1 <= out["quality"] <= 100):
        raise JobError("quality must be an integer 1-100")
    for key in ("mic_gain_db", "camera_offset", "main_offset", "start", "duration"):
        if out.get(key) is not None and not isinstance(out[key], (int, float)):
            raise JobError("{} must be a number".format(key))
    if kind == "selftest":
        return out
    check = (lambda rel: storage_path(root, rel, must_exist=check_files))
    out["_clean"] = str(check(out.get("clean")))
    if kind == "reconstruct":
        if out.get("camera") is not None:
            out["_camera"] = str(check(out["camera"]))
        timeline = out.get("timeline")
        if not isinstance(timeline, dict) or not isinstance(timeline.get("timeline"), list) or not timeline["timeline"]:
            raise JobError("reconstruct jobs need a timeline {duration, timeline:[{t, state}]}")
    elif out.get("camera") or out.get("timeline"):
        raise JobError("upscale jobs take only clean (the recording) and output")
    if out.get("main") is not None:
        out["_main"] = str(check(out["main"]))
    output = out.get("output")
    if not isinstance(output, str) or not output.endswith(".mp4"):
        raise JobError("output must be an .mp4 path")
    target = storage_path(root, output, must_exist=False, under="VODs")
    if check_files and (target.exists() or target.with_name(target.stem + ".partial.mp4").exists()):
        raise JobError("output already exists; jobs never overwrite: {!r}".format(output))
    if check_files and not target.parent.is_dir():
        raise JobError("output folder does not exist: {!r}".format(str(Path(output).parent)))
    out["_output"] = str(target)
    return out


def status_of(job_id: str) -> dict:
    path = JOBS / job_id / "status.json"
    if path.exists():
        return json.loads(path.read_text())
    if (QUEUE / (job_id + ".json")).exists():
        return {"id": job_id, "state": "queued"}
    raise JobError("no job {}".format(job_id))


# -------------------------------------------------------------------------------------------- worker

def stop(procs, grace: float = 10.0) -> None:
    """Stop ffmpeg for certain: ask, then kill whatever is still running after ``grace`` seconds.

    BB12 (2026-12-04): a cancel only asked, gave up after 30 s, and left an encoder running that held the
    next render to a third of its speed.
    """
    for proc in procs:
        if proc.poll() is None and grace:
            proc.terminate()
    deadline = time.monotonic() + grace
    for proc in procs:
        try:
            proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def kill_strays() -> None:
    """Kill any ffmpeg still writing into this worker's job folders (left by a worker that was restarted).

    Every render the worker starts carries ``-progress <JOBS>/<id>/progressN.txt``, so the job folder path
    in the command line identifies them; the worker's own command line never contains it.
    """
    subprocess.run(["pkill", "-9", "-f", str(JOBS) + "/"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def remove_own_partial(job, log) -> None:
    """A failed or cancelled job deletes its unfinished output, so the same name can be rendered again.

    Only after the job validated: validation refuses a job whose partial already exists, so the file
    removed here is always this job's own.
    """
    if not job or not job.get("_output"):
        return
    final = Path(job["_output"])
    partial = final.with_name(final.stem + ".partial.mp4")
    try:
        partial.unlink(missing_ok=True)
        log.write("removed the unfinished {}\n".format(partial.name))
    except OSError as exc:
        log.write("could not remove {}: {}\n".format(partial.name, exc))


class Worker:
    def __init__(self) -> None:
        self.cfg = config()
        self.root = Path(self.cfg["storage_root"])
        for path in (QUEUE, JOBS):
            path.mkdir(parents=True, exist_ok=True)

    def beat(self, state: str, job_id=None) -> None:
        storage = "ok"
        try:
            next(iter(os.scandir(self.root)), None)
        except OSError as exc:
            storage = "cannot read {}: {}".format(self.root, exc.strerror or exc)
        write_json(HEARTBEAT, {"at": now(), "epoch": time.time(), "state": state, "job": job_id, "pid": os.getpid(),
                               "storage": storage, "gui_session": bool(os.environ.get("TVH_RENDER_GUI"))})

    def loop(self) -> None:
        import fcntl

        self.lock = LOCK.open("w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another worker is already running
        try:
            os.nice(10)
        except OSError:
            pass
        self.sweep_partials()
        while True:
            self.beat("idle")
            queued = sorted(QUEUE.glob("*.json"), key=lambda p: p.stat().st_mtime)
            if queued:
                self.take(queued[0])
            else:
                time.sleep(3)

    def take(self, queued: Path) -> None:
        job_id = queued.stem
        folder = JOBS / job_id
        folder.mkdir(parents=True, exist_ok=True)
        os.replace(queued, folder / "job.json")
        status = {"id": job_id, "state": "running", "stage": "starting", "started": now(), "progress": 0.0}
        write_json(folder / "status.json", status)
        log = (folder / "log.txt").open("a")
        job = None
        try:
            job = validate(json.loads((folder / "job.json").read_text()), self.root)
            self.run_job(job, folder, status, log)
            status.update(state="done", finished=now(), progress=1.0)
        except Cancelled:
            status.update(state="cancelled", finished=now())
            remove_own_partial(job, log)
        except Exception as exc:  # report every failure in status.json rather than dying
            status.update(state="failed", finished=now(), error=str(exc)[:2000])
            log.write("FAILED: {}\n".format(exc))
            remove_own_partial(job, log)
        finally:
            write_json(folder / "status.json", status)
            log.close()

    def sweep_partials(self) -> None:
        """At startup: stop stray encoders, close jobs a previous worker left "running", and remove the
        unfinished outputs of every job that ended failed or cancelled."""
        kill_strays()
        for status_file in JOBS.glob("*/status.json"):
            try:
                state = json.loads(status_file.read_text())
                if state.get("state") == "running":
                    state.update(state="failed", finished=now(), error="the worker restarted during this job")
                    write_json(status_file, state)
                if state.get("state") not in ("failed", "cancelled"):
                    continue
                job = json.loads((status_file.parent / "job.json").read_text())
                target = storage_path(self.root, job["output"], must_exist=False, under="VODs")
            except (OSError, ValueError, KeyError, JobError):
                continue
            partial = target.with_name(target.stem + ".partial.mp4")
            if partial.is_file():
                partial.unlink()

    def run_job(self, job: dict, folder: Path, status: dict, log) -> None:
        from tekken_vod_helper import reconstruct as rc

        if job["kind"] == "selftest":
            job = self.selftest_inputs(job, folder, log)
        overlay = None
        if job["kind"] in ("reconstruct", "selftest"):
            status.update(stage="overlay")
            write_json(folder / "status.json", status)
            timeline = job["timeline"]
            listing = rc.OverlayRenderer(folder / "overlay", chromium=browser_path(self.cfg),
                                         font_file=font_path()).render(timeline["timeline"], float(timeline["duration"]))
            overlay = str(listing)
            log.write("overlay: {}\n".format(listing))
        clean = job["_clean"]
        start = float(job.get("start", 0.0))
        duration = job.get("duration") or (rc.probe_duration(clean, self.cfg["ffprobe"]) - start)
        camera_size = tuple(job["camera_size"]) if job.get("camera_size") else (
            rc.probe_size(job["_camera"], self.cfg["ffprobe"]) if job.get("_camera") else (1920, 1080))
        final = Path(job["_output"])
        partial = final.with_name(final.stem + ".partial.mp4")
        encoder = job["encoder"]
        decode = job.get("decode", "auto")
        want_hw = rc.HWACCEL[encoder] and (decode == "hardware" or (decode == "auto" and self.cfg["hwaccel"]))
        passes = (True,) if decode == "hardware" else ((True, False) if want_hw else (False,))
        common = dict(clean_game=clean, camera=job.get("_camera"), overlay=overlay,
                      camera_size=camera_size, camera_offset=job.get("camera_offset", 0.05),
                      main=job.get("_main"), main_offset=job.get("main_offset", 0.083),
                      mic_track=job.get("mic_track", 1), mic_gain_db=job.get("mic_gain_db"),
                      encoder=encoder, quality=job.get("quality"), scaler=job.get("scaler", "lanczos"),
                      prio_speed=job.get("prio_speed", True))  # +12% speed, same quality (2026-12-03)
        segments = job.get("segments", 1)
        if segments > 1:
            self.render_segments(job, common, segments, start, duration, final, partial, folder, status, log,
                                 hw=passes[-1])
            os.replace(partial, final)
            status.update(output=str(final), output_bytes=final.stat().st_size)
            return
        for hw in passes:
            render = rc.RenderJob(output=str(partial), duration=job.get("duration"), start=start, hwaccel=hw,
                                  **common)
            cmd = rc.render_command(render, ffmpeg=self.cfg["ffmpeg"])
            status.update(stage="render", decode="hardware" if hw else "software")
            if self.ffmpeg([cmd], folder, status, log, duration, watch_stall=hw):
                break
            if not hw:
                raise RuntimeError("ffmpeg failed; see log")
            log.write("hardware decode failed or stalled; retrying with software decode\n")
            partial.unlink(missing_ok=True)
        else:
            raise RuntimeError("hardware decode failed or stalled (decode=hardware has no software fallback)")
        os.replace(partial, final)
        status.update(output=str(final), output_bytes=final.stat().st_size)

    def render_segments(self, job, common, count, start, duration, final, partial, folder, status, log, hw):
        """Render ``count`` pieces at once (video only), then join them and add the audio in one pass."""
        from tekken_vod_helper import reconstruct as rc

        pieces, cmds = [], []
        for i, (seg_start, seg_len) in enumerate(rc.segment_bounds(start, duration, count)):
            piece = final.with_name(".{}.seg{}.mp4".format(final.stem, i))
            pieces.append(piece)
            render = rc.RenderJob(output=str(piece), start=seg_start, duration=seg_len, hwaccel=hw, audio=False,
                                  **common)
            cmds.append(rc.render_command(render, ffmpeg=self.cfg["ffmpeg"]))
        status.update(stage="render", decode="hardware" if hw else "software", segments=count)
        try:
            if not self.ffmpeg(cmds, folder, status, log, duration, watch_stall=False):
                raise RuntimeError("a segment failed; see log")
            listing = folder / "segments.ffconcat"
            listing.write_text("ffconcat version 1.0\n" + "".join(
                "file '{}'\n".format(str(p).replace("'", "'\\''")) for p in pieces))
            status.update(stage="join")
            write_json(folder / "status.json", status)
            mux = rc.mux_command(str(listing), rc.RenderJob(output=str(partial), start=start, **common), duration,
                                 ffmpeg=self.cfg["ffmpeg"])
            log.write("$ {}\n".format(" ".join(shlex.quote(c) for c in mux)))
            log.flush()
            if subprocess.run(mux, stdout=log, stderr=log, stdin=subprocess.DEVNULL).returncode != 0:
                raise RuntimeError("joining the segments failed; see log")
        finally:
            for piece in pieces:
                piece.unlink(missing_ok=True)

    def ffmpeg(self, cmds, folder: Path, status: dict, log, duration: float, watch_stall: bool) -> bool:
        """Run one or more ffmpeg commands at once; progress is the sum of their output time."""
        procs, progress_files = [], []
        for i, cmd in enumerate(cmds):
            progress = folder / "progress{}.txt".format(i)
            progress.unlink(missing_ok=True)
            progress_files.append(progress)
            cmd = cmd[:-1] + ["-progress", str(progress)] + cmd[-1:]
            log.write("$ {}\n".format(" ".join(shlex.quote(c) for c in cmd)))
            log.flush()
            procs.append(subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL))
        started = last_move = time.monotonic()
        last_time = -1.0
        while any(p.poll() is None for p in procs):
            time.sleep(2)
            if (folder / "cancel").exists():
                stop(procs)
                raise Cancelled()
            done = sum(max(_progress_seconds(f), 0.0) for f in progress_files)
            if done > last_time:
                last_time, last_move = done, time.monotonic()
                elapsed = time.monotonic() - started
                speed = done / elapsed if elapsed > 0 else 0
                status.update(progress=round(min(done / duration, 1.0), 4), speed=round(speed, 2),
                              eta_s=round((duration - done) / speed) if speed > 0 else None)
                write_json(folder / "status.json", status)
                self.beat("rendering", status["id"])
            elif watch_stall and time.monotonic() - last_move > STALL_SECONDS:
                stop(procs, grace=0)
                return False
        log.flush()
        if watch_stall and "hardware accelerator failed" in (folder / "log.txt").read_text(errors="replace")[-20000:]:
            return False
        return all(p.returncode == 0 for p in procs)

    def selftest_inputs(self, job: dict, folder: Path, log) -> dict:
        """Synthetic 20 s inputs, to check this session can decode, encode and draw the overlay."""
        ff = self.cfg["ffmpeg"]
        game, cam = folder / "game.mp4", folder / "camera.mp4"
        for path, args in ((game, ["testsrc2=s=1920x1080:r=60000/1001", "-f", "lavfi", "-i", "sine=f=440"]),
                           (cam, ["testsrc=s=2560x1440:r=30"])):
            subprocess.run([ff, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"] + args +
                           ["-t", "20", "-c:v", "hevc_videotoolbox", "-q:v", "60", "-tag:v", "hvc1"] +
                           (["-c:a", "aac"] if path == game else []) + [str(path)], check=True, stdout=log, stderr=log)
        state = {"description": "Basement Brawl #11 (CAFÉ EDITION)", "subtitle": "Winners Round 1",
                 "p1name": "Lap Sap", "p2name": "SgHen", "p1score": 0, "p2score": 0}
        timeline = {"duration": 20, "timeline": [{"t": 0, "state": state},
                                                 {"t": 10, "state": dict(state, p1score=1)}]}
        return dict(job, kind="selftest", _clean=str(game), _camera=str(cam), timeline=timeline,
                    _output=str(folder / "selftest.mp4"), encoder=job.get("encoder", "videotoolbox_hevc"))


class Cancelled(Exception):
    pass


def _progress_seconds(path: Path) -> float:
    try:
        text = path.read_text()
    except OSError:
        return -1.0
    values = re.findall(r"out_time_us=(\d+)", text)
    return int(values[-1]) / 1e6 if values else -1.0


# ------------------------------------------------------------------------------------- ssh entry point

def ssh_main(command: str, stdin, stdout) -> int:
    args = shlex.split(command or "")
    if not args:
        stdout.write("commands: start | submit | status [ID] | log ID [LINES] | cancel ID | artifact ID NAME | health\n")
        return 2
    verb, rest = args[0], args[1:]
    try:
        if verb == "start" and not rest:
            stdout.write(start_worker() + "\n")
        elif verb == "submit" and not rest:
            raw = stdin.read(MAX_JOB_BYTES + 1)
            if len(raw) > MAX_JOB_BYTES:
                raise JobError("job too large")
            job = json.loads(raw)
            validate(job, Path(config()["storage_root"]))
            QUEUE.mkdir(parents=True, exist_ok=True)
            if (QUEUE / (job["id"] + ".json")).exists() or (JOBS / job["id"]).exists():
                raise JobError("job id {} already used".format(job["id"]))
            write_json(QUEUE / (job["id"] + ".json"), job)
            stdout.write(json.dumps({"id": job["id"], "state": "queued"}) + "\n")
        elif verb == "status" and len(rest) <= 1:
            if rest:
                stdout.write(json.dumps(status_of(_job_id(rest[0])), indent=1) + "\n")
            else:
                rows = [status_of(p.stem) for p in sorted(QUEUE.glob("*.json"))]
                folders = sorted(JOBS.iterdir(), key=lambda p: p.stat().st_mtime) if JOBS.exists() else []
                rows += [status_of(p.name) for p in folders[-10:] if (p / "status.json").exists()]
                stdout.write(json.dumps(rows, indent=1) + "\n")
        elif verb == "log" and 1 <= len(rest) <= 2:
            lines = int(rest[1]) if len(rest) == 2 else 40
            path = JOBS / _job_id(rest[0]) / "log.txt"
            stdout.write("\n".join(path.read_text(errors="replace").splitlines()[-max(1, min(lines, 2000)):]) + "\n")
        elif verb == "cancel" and len(rest) == 1:
            job_id = _job_id(rest[0])
            queued = QUEUE / (job_id + ".json")
            if queued.exists():
                queued.unlink()
                stdout.write("removed from queue\n")
            elif (JOBS / job_id).is_dir():
                (JOBS / job_id / "cancel").touch()
                stdout.write("cancel requested\n")
            else:
                raise JobError("no job {}".format(job_id))
        elif verb == "artifact" and len(rest) == 2:
            folder = (JOBS / _job_id(rest[0])).resolve()
            name = rest[1]
            if not re.match(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)?$", name) or ".." in name:
                raise JobError("bad artifact name")
            path = (folder / name).resolve()
            if folder not in path.parents or not path.is_file():
                raise JobError("no artifact {}".format(name))
            with path.open("rb") as handle:
                shutil.copyfileobj(handle, stdout.buffer if hasattr(stdout, "buffer") else stdout)
        elif verb == "health" and not rest:
            cfg = config()
            beat = json.loads(HEARTBEAT.read_text()) if HEARTBEAT.exists() else None
            info = {"running": worker_running(),
                    "heartbeat_age_s": round(time.time() - beat["epoch"], 1) if beat else None, "worker": beat,
                    "queued": len(list(QUEUE.glob("*.json"))) if QUEUE.exists() else 0,
                    "storage_root": cfg["storage_root"], "ffmpeg": _first_line([cfg["ffmpeg"], "-version"])}
            try:
                from tekken_vod_helper import reconstruct as rc
                info["browser"] = browser_path(cfg) or rc.find_chromium()
            except Exception as exc:
                info["browser"] = "missing: {}".format(exc)
            stdout.write(json.dumps(info, indent=1) + "\n")
        else:
            stdout.write("refused: {}\n".format(verb))
            return 2
    except (JobError, ValueError) as exc:
        stdout.write("error: {}\n".format(exc))
        return 1
    return 0


def worker_running() -> bool:
    import fcntl

    HOME.mkdir(parents=True, exist_ok=True)
    with LOCK.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False


def start_worker() -> str:
    if worker_running():
        return "already running"
    (HOME / "logs").mkdir(parents=True, exist_ok=True)
    log = (HOME / "logs" / "worker.log").open("a")
    env = dict(os.environ, PATH=TOOL_PATH)
    env.pop("TVH_RENDER_GUI", None)
    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "run"], stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log, start_new_session=True, close_fds=True, env=env)
    return "started pid {}".format(proc.pid)


def _job_id(value: str) -> str:
    if not ID_RE.match(value):
        raise JobError("bad job id")
    return value


def _first_line(cmd) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.splitlines()[0]
    except Exception as exc:
        return "unavailable: {}".format(exc)


def main(argv) -> int:
    if argv[1:2] == ["run"]:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        Worker().loop()
        return 0
    if argv[1:2] == ["ssh"]:
        return ssh_main(os.environ.get("SSH_ORIGINAL_COMMAND", ""), sys.stdin, sys.stdout)
    sys.stderr.write("usage: tvh_render_worker.py run|ssh\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
