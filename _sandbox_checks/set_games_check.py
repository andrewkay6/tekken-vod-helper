#!/usr/bin/env python3
"""Owner check for the set-games job (2026-12-03): game winners from the match analysis into the project JSON.

Passes when: the overlay/render consumers are untouched, the new module and its tests exist, the module meets
the contract below, the detect CLI exposes the stage, the review cards show games, and the TVH test suites pass.
"""
import hashlib
import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

# Run from the repository root (the loop exec()s this file, so there is no __file__).
ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))

FROZEN = {
    "scripts/event_vod_render.py": "36ee5c601c6c429387022bbc52c6d12e0ec88612a1730afdaa4ff7ba0dcededd",
    "tekken_vod_helper/reconstruct.py": "b6ccd3ce2b4ee6ed953ff5e24be7c4c5eaee503eb043fd27adb420f686413b39",
    "tests/test_event_vod_render.py": "595e1cc1b637c8b0ecf908f05433ef17d4af7c5483c0884d972ab399e852c72c",
    "tests/test_reconstruct.py": "1375fa3e5355c9a24e32ba20d5fac1e24f7121649052b79e474e6e648a04964a",
    "tekken_vod_helper/startgg_client.py": "b9798d4855d557f9878ca65ab8cdf1e133d7fa327bfbe79e071785cd21c75f10",
}
REQUIRED = ["tekken_vod_helper/set_games.py", "tests/test_set_games.py"]
# Suites (or single tests) that read local build/work data, which is not in the repository; they fail on a
# clean copy before any change (measured 2026-12-03), so they are left out rather than counted against the job.
NEEDS_LOCAL_DATA = ("test_boundary_header.py", "test_boundary_structure.py", "test_boundary_windows.py",
                    "test_boundary_evidence_named_runs.py")
DESELECT = ["tests/test_boundary_pips.py::test_crops_are_written_as_png_and_the_cache_is_left_alone",
            "tests/test_boundary_investigate.py::test_the_round_facts_question_never_asks_for_the_overlay",
            "tests/test_boundary_investigate.py::test_the_public_cli_stops_at_its_cap_with_the_widening_recorded"]
SUITES = ["tests/test_set_games.py", "tests/test_event_vod_render.py", "tests/test_reconstruct.py",
          "tests/test_startgg_client.py"] + sorted(
    str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_boundary_*.py") if p.name not in NEEDS_LOCAL_DATA)
failures = []


def fail(msg):
    failures.append(msg)
    print("FAIL:", msg)


for rel, digest in FROZEN.items():
    data = (ROOT / rel).read_bytes() if (ROOT / rel).exists() else b""
    if hashlib.sha256(data).hexdigest() != digest:
        fail("frozen file changed: " + rel)
for rel in REQUIRED:
    if not (ROOT / rel).is_file():
        fail("missing " + rel)

if not failures:
    sg = importlib.import_module("tekken_vod_helper.set_games")
    rc = importlib.import_module("tekken_vod_helper.reconstruct")
    project = {"matches": [{"start": 10.0, "end": 300.0, "player1": "A", "player2": "B", "round_name": "WR1"}]}
    try:
        out = sg.attach_games(project, {"games": [], "sets": [], "rounds": [], "unresolved": []})
    except Exception as exc:
        fail("attach_games on an empty tracker result raised: {!r}".format(exc))
    else:
        if project["matches"][0].get("games") is not None:
            fail("attach_games must not modify its input project")
        games = out["matches"][0].get("games")
        if games != []:
            fail("a set with no tracked games must get games == [] (got {!r})".format(games))
        if not any("no games" in p for p in rc.project_games_problems(out)):
            fail("an empty set must stay blocking for the render (project_games_problems)")
    if not callable(getattr(sg, "attach_games", None)):
        fail("set_games.attach_games missing")

help_text = subprocess.run([sys.executable, "-m", "tekken_vod_helper.boundary_cli", "detect", "--help"],
                           capture_output=True, text=True, cwd=ROOT).stdout
if "--no-games" not in help_text:
    fail("boundary_cli detect --help must offer --no-games (games are on by default)")
if "games" not in (ROOT / "scripts/build_review_cards.py").read_text(encoding="utf-8"):
    fail("scripts/build_review_cards.py does not mention games")

if not failures:
    runner = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    try:
        import pytest  # noqa: F401
    except ImportError:
        runner = None
    if runner:
        r = subprocess.run(runner + SUITES + [arg for d in DESELECT for arg in ("--deselect", d)], cwd=ROOT)
        if r.returncode != 0:
            fail("test suites failed")
    else:
        names = [s[:-3].replace("/", ".") for s in SUITES]
        r = subprocess.run([sys.executable, "-m", "unittest"] + names, cwd=ROOT)
        if r.returncode != 0:
            fail("test suites failed (unittest)")

print("set_games_check:", "PASS" if not failures else "FAIL ({})".format(len(failures)))
sys.exit(1 if failures else 0)
