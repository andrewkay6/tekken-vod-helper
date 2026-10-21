# Full stack migration progress ledger

Updated 2026-10-21 after packet 00.

## Packet 00 — behavior fixtures and baseline

Current architecture revision:
  docs/full-stack-plan.md (proposed plan, created 2026-10-21). Packet 00 made
  no architecture changes.

Current runtime/library versions:
  Dev host: Bazzite 44 (ostree Fedora 44), Python 3.14.8 in the project
  `.venv`; pytest 9.1.1, Pillow 12.3.0, customtkinter 5.2.2,
  python-vlc 3.0.21203, websocket-client 1.9.2. tkinter is NOT installed
  (headless). New-backend runtime/library selection is packet 01's decision;
  nothing is pinned yet.

Packet/subpacket:
  00 (whole packet; no subpackets).

Prerequisites and input commits:
  Branch plan/full-stack-single-app at 3f141cb (based on main c7428d3).
  Planning documents (docs/full-stack-*.md) still untracked.

Test-contract commit and expected red result:
  cc59d3e "Add migration behavior fixtures and baseline tests" (28 files:
  tests/fixtures/migration/ + tests/test_migration_fixtures.py).
  Packet 00 is characterization, not a feature: with no fixtures present the
  new module fails on missing files, and after golden generation it is green
  against the legacy code. No missing-behavior red is expected because packet
  00 adds no production behavior.

Implementation commit:
  None — packet 00 is test-only by contract ("No production changes").

Targeted/affected checks and results:
  - .venv/bin/python -m pytest tests/test_migration_fixtures.py -v
    → 17 passed.
  - Full baseline with the 3 tkinter-blocked modules ignored
    (--ignore test_app_export_jobs.py --ignore test_overlay_integration.py
    --ignore test_project_recovery.py):
    2 failed, 192 passed, 1 skipped, 2 xfailed, 11 subtests passed.
    This equals the prior baseline (175 passed, 2 failed, 1 skipped,
    2 xfailed) plus the 17 new tests; no regressions.

Manual platform evidence:
  Not required for packet 00 (no GUI or media changes). Goldens were
  generated on this Linux host with the legacy controller imported through
  the minimal headless stub (see decision 2).

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: 2 pre-existing player-ordering failures in
    tests/test_boundary_metadata.py on this machine/Python (also fail on the
    untouched tree). Tracked separately; detector behavior was not touched.
  - Unchanged: tkinter collection failures for
    test_app_export_jobs.py, test_overlay_integration.py,
    test_project_recovery.py (still excluded from the baseline run).
  - New: none.

Decisions or blockers:
  1. tests/fixtures/migration/golden_export/ is a metadata-only export
     produced once from the legacy controller (_build_export_jobs,
     _write_match_metadata, _write_upload_sidecars,
     _write_youtube_manifest) against the canonical origin root
     C:/exports/basement-brawl-7, so every embedded path is a virtual origin
     path. The tree is therefore portable and simultaneously captures the
     "relocated export" state that _read_upload_queue_entries must resolve:
     the manifest's paths point at the origin machine and do not exist on
     the host. Placeholder thumbnail.jpg files stand in for the
     FFmpeg/Pillow artifact; clip .mp4 files are intentionally absent
     (metadata-only). Clips belong in _youtube_uploads/, never in match
     folders — the code's actual layout. Do not regenerate or edit the
     golden tree without a reviewed decision recorded here.
  2. tests/test_migration_fixtures.py imports the legacy controller only
     inside a module-scoped fixture that installs minimal
     tkinter/customtkinter stand-ins on hosts without tkinter (import-time
     placeholders only; no test constructs widgets) and restores the prior
     sys.modules state afterwards, so the three tkinter test modules keep
     their baseline collection behavior. Note: app.py selects
     AppWindow = ctk.CTk (lowercase t — the real customtkinter export); any
     headless stub must provide that exact attribute name.
  3. scripts/qwen_work_packet.py's Python 3.8/stdlib guidance is untouched,
     per the handoff; its update is a separate reviewed tooling change after
     packet 01 picks the runtime versions.

## Packet 00 — review fixes F1–F3 (per docs/qwen-packet-00-review-fixes.md)

Reviewed 2026-10-21 at ebb6a15. Three small test-first subpackets (F1, F2,
F3) revising the packet 00 tests only. No production code, dependencies,
cutting policy, or checked-in goldens were modified. The fixed upload IDs,
titles, project schema, and sidecar values are preserved. Subpacket commits
are recorded in the "Commits" line below as the later entries land.

Commits: F1 pending record, F2 pending record, F3 pending record.

### F1 — writer tests contained in tmp_path with portable comparisons

Findings (review-verified, confirmed here):
- The sidecar writer test passed the fixture origin root
  (VIRTUAL_ROOT = C:/exports/basement-brawl-7) to _build_export_jobs and
  relied on os.chdir(tmp_path) to contain the writes. That root is
  relative on POSIX but absolute under the platform-independent Windows
  path parser, so on the primary release platform the same test would
  create or overwrite files outside tmp_path (or fail with permissions),
  and later relocation tests could find those generated origin files.
- The generated-vs-golden byte comparisons and the "origin path must not
  exist on the host" assertions depended on Linux path and newline
  conventions.

Red regression (recorded):
- New test_sidecar_writer_targets_stay_under_tmp_path first asserted that
  the export root used by the writer procedure is not absolute under
  PureWindowsPath, while recording every file target the writers open.
  Pre-fix result:
  FAILED tests/test_migration_fixtures.py::test_sidecar_writer_targets_stay_under_tmp_path
  AssertionError: C:/exports/basement-brawl-7
  (PureWindowsPath('C:/exports/basement-brawl-7').is_absolute() is True)

Changes (tests/test_migration_fixtures.py only):
- _sidecar_write_procedure takes a real export root under tmp_path; no
  writer receives the virtual origin root and the process cwd is never
  changed.
- test_legacy_sidecar_writers_reproduce_golden_files compares generated
  JSON semantically against the fixed goldens: only the known path fields
  (match.json: clip_path; youtube.json: video_path, thumbnail_path) are
  translated from the temporary output root to the canonical fixture root,
  with separator normalization in those fields only. Path ownership
  (generated value rooted in the temporary export root) is asserted
  separately before translation. Every other field must match exactly.
  Text sidecars are compared after universal-newline decoding, preserving
  exact text and the single trailing newline.
- test_relocated_golden_manifest_resolves_sidecars_by_match_folder copies
  the golden tree into tmp_path and rewrites the temporary manifest's
  origin references to a guaranteed-missing root under tmp_path; asserts
  fallback resolution reads each copied sidecar (content equality), not
  origin content.
- test_golden_manifest_lists_all_jobs_with_origin_paths no longer asserts
  whether the fixed origin path exists on this host (host state, not
  behavior); the virtual paths remain fixture data.
- test_golden_sidecar_titles_are_specified_literals adds the static
  fixture byte check (LF endings, exactly one trailing newline).
- test_sidecar_writer_targets_stay_under_tmp_path (final) records every
  file target the writers open (builtins.open and Path.write_text) and
  asserts all targets stay under tmp_path and none embeds the origin
  fixture path, which stays data only.

Targeted/affected checks:
- .venv/bin/python -m pytest tests/test_migration_fixtures.py -q
  -> 18 passed (was 17; +1 regression).
- Baseline (3 tkinter-blocked modules ignored):
  2 failed, 193 passed, 1 skipped, 2 xfailed, 11 subtests passed.
- git diff --check -> clean.

Manual platform evidence:
- Native Windows validation PENDING (no Windows host available). Verified
  here by path semantics with platform-independent parsers and by
  containing every write target under tmp_path.

Decisions:
- test_legacy_export_planning_reproduces_golden_plan still passes
  VIRTUAL_ROOT to _build_export_jobs: planning performs no I/O and the
  plan values contain no absolute paths (clip_name is a basename). F1
  forbids passing the virtual root to writers only; virtual fixture
  paths stay data.
- Goldens not regenerated; production code untouched.

### F2 — headless stub import isolation (subprocess driver)

Findings (review-confirmed, reproduced here in a fresh interpreter):
- The module-scoped legacy_app fixture's teardown removed only the
  selected sys.modules entries. After the 17 packet 00 tests finished,
  the fresh-process probe found the controller left behind as the
  tekken_vod_helper.app package attribute, tekken_vod_helper.thumbnails
  and every transitive import (PIL.*, vlc, stdlib, all
  tekken_vod_helper submodules) still cached in sys.modules, and
  PIL.ImageTk still referencing the stub tkinter after the stub was
  popped from sys.modules. On Tk-capable hosts the teardown also
  unconditionally removed a pre-existing real controller entry instead
  of restoring prior state. These effects make later imports/tests
  order-dependent and can conceal the headless-import problem packet 01
  is supposed to expose.

Red regression (recorded):
- New test_legacy_controller_checks_leave_no_import_leakage drove the
  fixture setup/teardown logic in a fresh interpreter, snapshotting
  sys.modules identities, the tekken_vod_helper.app package attribute,
  and PIL.ImageTk's tkinter reference before and after (happy path and
  a failure path where the behavior check raises).
  Pre-fix result:
  FAILED tests/test_migration_fixtures.py::test_legacy_controller_checks_leave_no_import_leakage
  report["clean"] was false; happy_path issues:
  - modules left behind: PIL, PIL.ExifTags, PIL.GimpGradientFile,
    PIL.GimpPaletteFile, PIL.Image, PIL.ImageColor, PIL.ImageDraw,
    PIL.ImageFile, PIL.ImageFont, PIL.ImageMode, PIL.ImageOps,
    PIL.ImagePalette, PIL.ImageText, PIL.ImageTk, PIL.PaletteFile,
    PIL.TiffTags, PIL._binary, PIL._deprecate, PIL._imaging,
    PIL._imagingft, PIL._typing, PIL._util, PIL._version, _ctypes,
    _heapq, _queue, _socket, _ssl, array, base64, ctypes,
    ctypes._endian, ctypes._layout, ctypes.util, ctypes.wintypes,
    difflib, email.*, heapq, http, http.client, http.server,
    ipaddress, mimetypes, queue, quopri, socket, socketserver, ssl,
    sysconfig, tekken_vod_helper.ffmpeg_tools,
    tekken_vod_helper.obs_client, tekken_vod_helper.overlay_server,
    tekken_vod_helper.startgg_client,
    tekken_vod_helper.thumbnails, tekken_vod_helper.util,
    tekken_vod_helper.windows_credentials,
    tekken_vod_helper.youtube_client, urllib, urllib.*, vlc
  - package attribute tekken_vod_helper.app left behind
  - PIL.ImageTk now references a tkinter module that was absent before
  (failure_path issues were relative to the already-dirty state left
  by the first scenario, so they listed no new residue.)

Changes:
- New tests/_legacy_controller_subprocess.py: dedicated subprocess
  driver (leading underscore, so ordinary pytest never collects it; the
  controller is imported only at driver run time, never at module
  import time in the parent process). It runs all legacy controller
  behavior checks (export planning, sidecar writers, F1 write-target
  regression, relocation resolution, the four recovery checks),
  installs GUI stubs only on hosts without tkinter, snapshots the
  relevant import/package-attribute state before and after (including a
  deliberate failure-path probe that runs first and must fail without
  skipping the restore), restores every module and package attribute it
  touched (pre-existing identities preserved), and prints a JSON report;
  exit code 0 iff clean.
- tests/test_migration_fixtures.py: the in-process legacy_app fixture,
  stub installer, _make_controller, _recovery_app, RECOVERY_CONTENT,
  and all eight controller tests (including the F1 regression) moved
  into the driver; pure model/fixture tests stay in the ordinary pytest
  process. The F2 regression test now launches the driver and asserts
  the report is clean (no state residue), every behavior check passed,
  and the failure-path probe failed as expected. No global Tk stub in
  conftest; the three tkinter-blocked modules keep their baseline
  collection failures.

Targeted/affected checks:
- .venv/bin/python tests/_legacy_controller_subprocess.py
  -> exit 0; report clean, state_issues empty, 8 behavior checks
  passed, probe failed as expected.
- .venv/bin/python -m pytest tests/test_migration_fixtures.py -v
  -> 11 passed (10 pure fixture/model tests + 1 subprocess driver test).
- Baseline (3 tkinter-blocked modules ignored):
  2 failed, 186 passed, 1 skipped, 2 xfailed, 11 subtests passed.
  (193 - 8 controller tests moved to the driver + 1 driver test.)
- git diff --check -> clean.
- pytest --collect-only over tests/ does not collect the driver.

Manual platform evidence:
- On this headless host the driver uses the stubs and the snapshots
  prove no residue; on a Tk-capable host the driver would use the real
  modules and the same snapshot logic preserves pre-existing
  identities. No native Windows run (pending, as F1).

Decisions:
- Subprocess isolation was chosen over full in-process restore (the
  review's recommendation): the controller's transitive graph (PIL,
  vlc, stdlib, all submodules) is easy to miss, and the parent process
  now never imports the controller at all.
- This supplies test isolation only; it does not claim headless
  production support (that is packet 01's scope).
- The driver file is the single new helper under tests/ allowed by the
  review write allowlist; the focused regression test lives in
  tests/test_migration_fixtures.py.

### F3 — actual manifest writer golden-output coverage

Findings (review-confirmed, reproduced here):
- The packet 00 suite validated the stored manifest and invoked the
  live sidecar writers, but never invoked _write_youtube_manifest. A
  regression in the actual manifest writer was invisible: replacing
  it with a no-op (review probe, then the F3 sabotage probe below)
  left all characterization tests green.

Red regression (recorded):
- New test_manifest_writer_characterization_catches_sabotage ran the
  isolated driver with --sabotage-manifest-writer and required a
  manifest_writer_reproduces_golden_manifest check that fails under
  the sabotage.
  Pre-fix result:
  FAILED tests/test_migration_fixtures.py::test_manifest_writer_characterization_catches_sabotage
  assert None is not None — the driver report contained no manifest
  writer characterization check (the driver ignored the unknown flag
  and exited clean), so a no-op writer would go undetected.

Changes:
- tests/_legacy_controller_subprocess.py:
  - New manifest_writer_reproduces_golden_manifest check: invokes the
    real _write_youtube_manifest with jobs rooted in the temporary
    workdir and compares its complete JSON output against the fixed
    golden manifest using the same narrowly scoped path translation as
    the sidecar checks (only the known path fields are translated from
    the temporary root to the canonical fixture root, with ownership
    asserted separately; every other field must match exactly).
    Asserts version, upload root, entry order/count, upload IDs,
    filenames, folders, and every sidecar reference; IDs/filenames/
    folders are additionally checked against the independently
    specified EXPECTED_JOBS literals.
  - New --sabotage-manifest-writer flag: replaces
    TekkenVodHelperApp._write_youtube_manifest with a no-op in the
    driver process only (F3 acceptance probe); the manifest check must
    then fail and the driver exits 1.
- tests/test_migration_fixtures.py: the F3 regression (above) now
  asserts the check exists, fails under the sabotage, and the driver
  exits 1.

Targeted/affected checks:
- .venv/bin/python tests/_legacy_controller_subprocess.py
  --sabotage-manifest-writer -> exit 1, clean false, manifest check
  failed with FileNotFoundError (no-op writer wrote no manifest.json) —
  the new check catches the sabotaged writer.
- .venv/bin/python tests/_legacy_controller_subprocess.py
  -> exit 0, clean true, state_issues empty, manifest check passed,
  all 9 behavior checks green, probe failed as expected.
- .venv/bin/python -m pytest tests/test_migration_fixtures.py -q
  -> 12 passed (10 pure + driver + sabotage regression).
- Baseline (3 tkinter-blocked modules ignored):
  2 failed, 187 passed, 1 skipped, 2 xfailed, 11 subtests passed.
  (186 + 1 new F3 regression.)
- git diff --check -> clean.
- Golden values untouched: the check compares against the checked-in
  golden manifest; no expectation was weakened.

Manual platform evidence:
- None required beyond F1's pending native Windows validation.

Decisions:
- The no-op replacement (one of the two probes named in the review)
  was codified as the driver flag so the acceptance is re-runnable;
  the patch lives only in the driver process and is restored with it.

Commits: F1 = 37c1149, F2 = 4fd1b99, F3 = this entry's commit.

Baseline after all three fix subpackets (revised):
  2 failed (unchanged pre-existing test_boundary_metadata.py
  player-ordering failures), 187 passed, 1 skipped, 2 xfailed,
  11 subtests passed. The 3 tkinter-blocked modules remain excluded
  from the baseline run.

Windows validation (F1/F2 scope): PENDING — no native Windows host on
this machine. F1 is verified by platform-independent path semantics
and write-target containment; F2 by fresh-process import-state
snapshots. A Windows run of the baseline command is still required to
close F1 fully.

Next packet and its exact read/write scope (revised next step):
  Packet 01 — headless thumbnail imports and dependency boundary.
  (Unchanged from the packet 00 entry below; the review fixes do not
  alter packet 01's scope, and packet 01 must not be started by this
  fix task.)
  Read: tekken_vod_helper/thumbnails.py (whole), tekken_vod_helper/app.py
  (import header plus Image/ImageTk use sites: _update_preview,
  _write_export_artifacts, the Image-is-None guards in export_clips /
  generate_metadata_only), requirements.txt, make_thumbnail monkeypatch
  usage in tests/test_app_export_jobs.py.
  Write (test contract first, separate commit): tests/test_headless_imports.py
  — subprocess imports with Tk/VLC/customtkinter explicitly blocked; Pillow
  generation must still work.
  Production allowlist (implementation commit):
  tekken_vod_helper/thumbnails.py (ImageTk split), new
  tekken_vod_helper/desktop/images.py (desktop image adapters), and the
  related app.py import updates only (no restyling).
  Also in packet 01: runtime/build configuration distinguishing base,
  desktop-shell, legacy and test dependencies, and selecting/pinning
  supported Python/library versions for the new backend while keeping the
  legacy app as the rollback path.
