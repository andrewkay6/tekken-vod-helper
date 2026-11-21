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

## Resync — 2026-11-21 (plan documents, packet 00 repair, packet 01)

Current architecture revision:
  docs/full-stack-plan.md, resynced against the current code on 2026-11-21.
  No architecture decision changed: same stack, same gates, same packet
  numbering (packets 00-25 are neither reordered nor renumbered). The only
  added document content is the refreshed repository table, the corrected
  compatibility examples, a runtime/dependency section and a non-binding
  "Stream-first option" note in docs/full-stack-packets.md.

Current runtime/library versions:
  This resync ran on CPython 3.13.5 (Linux, headless-capable host with
  tkinter/customtkinter/python-vlc present), pytest 8.4.2, Pillow 12.3.0.
  Selected backend Python: 3.13 (see docs/full-stack-plan.md, "Runtime and
  dependency configuration"); no requires-python floor is declared below it,
  and the README's Python 3.8 line stays a legacy-desktop statement only.
  The dev host's Python 3.14.8 from the packet 00 entry was not re-verified.

Prerequisites and input commits:
  New base commit: ccbab0a (the 17 commits that landed after the e0e0634 the
  plan was written against). NOTE ON ATTRIBUTION: the source copy this resync
  was performed in carries that whole history as a single squashed import
  commit, so `git log`/`git blame` cannot name the individual commits for the
  changes described below. Where a commit is named here it is named from the
  owner's handoff, and where the introducing commit could not be identified
  from history it is attributed to the code that owns the behavior instead.
  Packet 00 and its F1-F3 review fixes replayed onto this base with no
  conflicts.

What changed in the code since the plan was written (all re-read, not
assumed, and reflected in the plan's repository table):
  - app.py grew from ~5,400 to ~6,300 lines; boundary_* modules are now 24
    files (~27,500 lines) including boundary_review.py and the deliberately
    widget-free boundary_review_flow.py.
  - Export sidecars changed content (see the packet 00 repair below): match.json
    gains the review projection; the upload manifest gains held/unplaced_play/
    review_counts; each clip gains a sibling .cut-receipt.json.
  - youtube_client.py gained resumable full-VOD uploads (session URI plus a
    state file keyed on absolute path/size/mtime, 64 MiB chunks, resume from the
    server-confirmed offset).
  - overlay_server.py gained scoreboard history: one JSONL line per visible
    change in overlay-YYYY-MM-DD.jsonl, append failures swallowed.
  - discord_notify.py / discord_commands.py were added and are reached only
    from scripts/discord_announce.py and scripts/discord_bot.py, never from
    app.py; posting stays explicit.
  - scripts/archive_event_vod.py (four-way SHA-256 agreement, JSON receipt, never
    overwrites) and scripts/move_vods_to_storage.py are operator tooling.
  - prototypes/mobile-review/ is the post-event review prototype and is out of
    scope for this migration; its range-serving stdlib server.py stays useful as
    packet 06 evidence.

Packet 00 repair — golden fixtures vs the current writer
  Red before the repair:
    tests/test_migration_fixtures.py::test_legacy_controller_checks_leave_no_import_leakage
    failed inside the driver check sidecar_writers_reproduce_golden_files on
    `_assert_json_sidecar`'s `set(generated) == set(golden)` for match.json.
  Key-by-key diff of the real writer output against the checked-in goldens, for
  all five match folders:
    - ADDED `review` (in all 5 match.json files): the export plan runs the review
      panel, and ReviewStore.recompute writes its projection into the segment's
      review dict, which ReviewFlow.rows() shares by reference with MatchSegment;
      MatchSegment.to_dict() then emits it whenever it is non-empty. Value is
      independently stated, not copied from a run: every fixture row names both
      players and carries no recovery evidence, so the machine's reading of the
      sides is "observed" (it would be "unresolved" only if the row's recovery
      block asked for an orientation), and the fixture project's decision journal
      is empty, so no governing decision exists and decisions is [].
    - `recovery` was NOT added: the fixture rows are hand-marked and carry no
      recovery evidence. A recovered row does emit it (verified separately).
    - UNCHANGED: all 20 previously pinned match.json keys and values (including
      duration and the resolved ends), youtube.json in full, and title.txt /
      description.txt byte-for-byte.
  Test changes (tests/test_migration_fixtures.py): the expected key set in
  test_golden_match_metadata_payload gained "review", and that test now also
  asserts the block's value from the stated reasoning above. Nothing was deleted,
  relaxed or made permissive: the comparison is still exact key-set equality plus
  exact per-field values.
  Golden manifest (flagged in the round-1 review and repaired in round 2; the review was right and my first
  round wrong): the checked-in manifest now carries the writer's real output in
  full. I had left it stale and justified that by calling held/unplaced_play/
  review_counts "detector-derived summaries"; that rationale was false. They are
  plain arithmetic over this hand-marked fixture, and my own arithmetic error is
  why I missed it - I summed three of the four gaps and, when the total did not
  match, concluded the field was not independently derivable. The fourth gap
  (6648.895 -> 6764.938 = 116.043 s) was the one I had skipped; with it, the
  gaps sum to exactly the reported 3390.311 s. Key by key:
    - `held` = [] - every fixture row has an end after its own start, so the plan
      holds nothing and nothing is withheld from `entries`.
    - `unplaced_play` = the four stretches the five clips do not claim, walking
      the recording from 0.0 to its 8672.581 s end: 0.0-219.669 (leading),
      962.377-1129.528, 2942.378-5829.826 and 6648.895-6764.938. Clip 2 ends
      where clip 3 starts and the last clip ends at the duration, so those two
      seams contribute nothing. Sum: 3390.311 s.
    - `review_counts` = arithmetic on the same bounds: 5 segments, 5 exportable,
      0 held, 4 unplaced intervals, 3390.311 unplaced seconds, and
      8672.581 - 3390.311 = 5282.270 covered seconds by both candidates and jobs.
      `unknown_starts` is 5 and every other machine/operator counter is 0 because
      no row carries recovery evidence and the project's decision journal is empty.
  These live in tests/test_migration_fixtures.py as EXPECTED_UNPLACED_PLAY,
  EXPECTED_REVIEW_COUNTS and MANIFEST_TOP_LEVEL_FIELDS with the derivation written
  next to them, and `_assert_manifest_plan_summary` holds the golden, the generated
  manifest and the fixture to that one contract. The driver's F3 check now compares
  the COMPLETE payload against the golden (all six top-level keys, path translation
  unchanged), so the three prose fields of an unplaced row - why, what_it_is,
  how_it_would_be_known - are pinned byte-for-byte like the sidecar text, while
  every numeric field is additionally re-derived from the stated literals rather
  than trusted to the golden alone. The `set(golden) == {version, upload_directory,
  entries}` assertion is replaced by exact equality against the expanded six-key
  set on both sides.
  test_golden_manifest_lists_all_jobs_with_origin_paths and every other pre-existing
  packet 00 assertion are untouched; this is added strength, not a replacement.
  __failure_path_probe__ still fails on purpose and is still required to fail
  (test_legacy_controller_checks_leave_no_import_leakage asserts
  `not check["passed"]` for expected_failure checks), and the F3 sabotage probe
  still makes the driver exit 1. No assertion was weakened or deleted anywhere in
  packet 00.
  Post-repair: tests/test_migration_fixtures.py -> 13 passed (12 after the match.json
  repair, plus test_golden_manifest_records_the_plan_summary for the manifest
  fields). Driver run -> exit 0, clean true, no state issues, 9 behavior checks
  green, probe failed as expected. Driver with --sabotage-manifest-writer ->
  exit 1, manifest check failed as required.

Packet 01 — headless thumbnail imports and dependency boundary
Test contract first (tests/test_headless_imports.py, 39 checks): subprocess
  imports through a meta-path finder that raises ImportError for tkinter (and
  its submodules), customtkinter, vlc and PIL.ImageTk. It covers models, util,
  ffmpeg_tools, thumbnails, overlay_server, obs_client, startgg_client,
  youtube_client and every boundary_*.py (discovered from the package, so a new
  detection module cannot skip the contract), plus a self-check that the blocker
  actually works, that importing thumbnails never pulls in PIL.ImageTk, that
  make_thumbnail still writes a real 1280x720 JPEG with the GUI dependencies
  blocked, and that importing tekken_vod_helper.desktop.images without Tk fails
  with a clear ImportError naming the module and PIL.ImageTk.
  Recorded red before implementation: 6 failures for exactly the missing
  behavior (no tekken_vod_helper/desktop package, desktop.images
  ModuleNotFoundError, and thumbnails importing PIL.ImageTk), with the 33 module
  imports already passing.
Implementation:
  - thumbnails.py: dropped ImageTk from its Pillow import (PIL drawing only).
  - new tekken_vod_helper/desktop/__init__.py (GUI-free package marker) and
    desktop/images.py: photo_from_file (raises) and try_photo_from_file (None on
    failure), importing PIL.ImageTk unshielded so the module fails loudly rather
    than shipping blank previews.
  - app.py: one import change (Image/find_portrait/make_thumbnail from
    thumbnails; the desktop image module imported tolerantly next to the existing
    optional vlc/customtkinter imports, so the app's current "Install Pillow to
    show previews." and portrait/thumbnail degradation still work) plus the three
    image call sites: _thumbnail_photo_from_path, _update_preview, _portrait_photo.
    No restyling, no other app.py edit, no behavior change on a Tk host.
  - Dependency split: requirements-base.txt (Pillow, websocket-client),
    requirements-desktop-legacy.txt (base + customtkinter, python-vlc; Tk
    documented as coming from the interpreter, not a wheel),
    requirements-test.txt (base + pytest), and requirements.txt now including
    base + desktop-legacy. Verified programmatically that requirements.txt
    resolves to exactly the pre-split set (all 6 pinned entries), so the Windows
    setup script and README install path are unchanged. pyproject.toml was
    considered and deliberately not added: it would duplicate the pins with a
    second source of truth, and packaging belongs to packet 23.
  - README updated only where it names dependencies.

Targeted/affected checks and results:
  - python3 -m pytest -q tests/test_headless_imports.py -> 39 passed.
  - python3 -m pytest -q tests/test_migration_fixtures.py -> 13 passed.
  - Owner check (_sandbox_checks/fullstack_check.py, the fixed test set:
    migration fixtures, headless imports, thumbnail dual character, app export
    jobs, project recovery, overlay integration, overlay history) -> 130 passed.
  - python3 tests/_legacy_controller_subprocess.py -> exit 0; with
    --sabotage-manifest-writer -> exit 1.

Manual platform evidence:
  None required beyond the packet 00 entries' still-PENDING native Windows run
  (no Windows host here). All packet 01 evidence is fresh-interpreter import
  state and real Pillow output on this Linux host.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the 2 pre-existing test_boundary_metadata.py player-ordering
    failures on other hosts, and the tkinter collection failures for
    test_app_export_jobs.py / test_overlay_integration.py /
    test_project_recovery.py on hosts without tkinter. On this verification host
    tkinter, customtkinter and python-vlc are installed, so those three modules
    collect and run, and they pass.
  - Resolved: the packet 00 golden failure (test_legacy_controller_checks_leave_no_import_leakage).
  - New: none. Many other repository tests need ignored build/ data that is not
    in this snapshot; that is expected and was not touched.

Decisions or blockers:
  1. The golden manifest is regenerated to the writer's real output (six top-level
     keys); round 1 left it stale behind a false "detector-derived" rationale and
     round 2 corrected that. The independently specified literals plus full-payload
     comparison mean neither the golden nor the writer can drift unnoticed.
  2. pyproject.toml not created in packet 01 (single source of truth for pins;
     packaging is packet 23's decision).
  3. Backend Python stated as 3.13 (verified here); 3.11/3.12 and 3.14 are
     explicitly not claimed.
  4. The "Stream-first option" note in docs/full-stack-packets.md is an option
     for the owner, not an approved resequencing; packet order is unchanged.
  5. README's Pillow sentence corrected in round 2: an earlier edit of mine claimed
     Pillow 10.x does not support Python 3.10-3.12, which is false (it supports
     3.8-3.12). The markers now read as pin policy, with the original accurate
     Python 3.14 reason kept.

Next packet and its exact read/write scope:
  Packet 02 — minimal API application and static build routing. Reads
  docs/full-stack-plan.md ("Runtime and dependency configuration" for the
  backend Python and requirements-base.txt), tests/test_headless_imports.py (the
  import contract it must keep passing), and the packet 02 brief in
  docs/full-stack-packets.md. Packet 01 is complete and is now represented by
  tests/test_headless_imports.py plus tekken_vod_helper/desktop/images.py.

## Packet 02 — minimal API application and static build routing (2026-11-21)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. "One application, two
  deliberate modes" is now implemented as one factory with two configurations:
  with static_dir it serves the built frontend and the API, without it the same
  application is API-only. No feature routes were added.

Current runtime/library versions:
  CPython 3.13.5 (Linux), fastapi 0.165.0, starlette 1.10.0, uvicorn 0.54.0,
  pydantic 2.14.4, pytest 8.4.2, httpx2 2.16.2 (Starlette TestClient transport).
  No requirements file was touched; the owner pinned these.

Packet/subpacket:
  02 (whole packet; no subpackets).

Prerequisites and input commits:
  Packets 00, 00-F1..F3, 01 and the 2026-11-21 resync, all recorded above.
  Source copy at 5976c96 ("Imported pinned source baseline").

Test-contract commit and expected red result:
  No commit is made by this task (the owner reviews and applies).
  tests/server/test_boot.py was written first, 170 checks. Red run before
  implementation:
    ERROR tests/server/test_boot.py
    ModuleNotFoundError: No module named 'tekken_vod_helper.server'
  — i.e. it fails for the missing package, not for syntax or an unrelated import.
  First green-shaping fix: the shared error helper originally parsed a body for
  HEAD answers, which HTTP forbids; HEAD is now held to status + declared JSON
  content type, and every other method to the full ErrorBody shape.

Implementation commit:
  None made; the change is left in the working tree for the owner.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_boot.py
    -> 170 passed.
  - Owner check (_sandbox_checks/fullstack_check.py, hash-verified, fixed test
    set: tests/server plus the packet 00/01 regression modules) -> 300 passed.
  - Behavior-removal verification: 30 sabotage probes were applied one at a time
    to tekken_vod_helper/server/{app,__main__}.py (drop the /api branch of the
    fallback, remove the 405/422/500 handlers, run cleanups in order or twice or
    stop at the first failure, skip the writable/index/manifest validations,
    remove the assets mount or root it at the build directory, drop no-cache,
    return index.html for a POST, add a module-level app, add a feature route,
    re-enable /docs and /openapi.json, loosen the Health payload, import tkinter
    or tekken_vod_helper.app, bind 0.0.0.0, enable reload, workers=4, change the
    exit code, re-raise the StartupError, add --host, change the default port).
    Every probe turned at least one test red; two of them exposed real test
    weaknesses that were then fixed in the test file (the exactly-once cleanup
    check re-entered a second application instead of the same one, and the
    missing-asset check needed the "mount removed" probe to be meaningful).
    Both server modules were restored byte-identical afterwards (diff verified)
    and the suite re-run green.

Manual platform evidence:
  None required (no GUI, no media, no socket is bound by the tests: uvicorn.run is
  captured, and the only real processes started are fresh interpreters for the
  blocked-import and entry-point checks). Native Windows evidence stays PENDING
  from packets 00/01.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the 2 pre-existing tests/test_boundary_metadata.py player-ordering
    failures on other hosts, and the tkinter collection failures for
    test_app_export_jobs.py / test_overlay_integration.py /
    test_project_recovery.py on hosts without tkinter; on this host all three
    collect and pass, and the owner check includes them.
  - Unchanged: many other repository tests need ignored build/ data absent from
    this snapshot. Not touched, per the packet limits.
  - New: none. tests/test_headless_imports.py still passes (39 checks), and the
    new subpackage does not enter its boundary_*.py discovery glob.

Contract gaps and interpretations (reported, not silently designed):
  1. retryable is only pinned by the contract for internal_error (false). Chosen
     here and tested: frontend_not_built (503) is retryable, not_found,
     method_not_allowed, invalid_request and internal_error are not.
  2. The contract defines GET/HEAD on a non-/api path as index.html but says
     nothing about other methods when a build exists. Chosen and tested: JSON
     not_found 404, so no non-/api method can ever receive HTML or a 501-style gap.
  3. ErrorBody.details for invalid_request carries {"errors": [{"loc", "type"}]}
     only. Pydantic's msg is deliberately dropped because it can echo the rejected
     value; the plan forbids credentials or exception text in responses. The
     offending field location survives, which is what the UI needs.
  4. FastAPI's /docs, /redoc and /openapi.json had to be switched off: they are
     non-/api GET paths that would answer with their own HTML/schema instead of the
     contract's index.html. Recorded because it removes the interactive API docs
     until a later packet decides where they may live.
  5. A build with index.html but no assets/ directory is accepted (the startup
     contract validates only index.html); /assets/* then answers 404 rather than
     500, which needed the asset StaticFiles subclass to skip its config check.
  6. HEAD answers carry no body, so "every method returns ErrorBody" is verified
     for HEAD as status + declared application/json (never text/html).
  7. The status-to-code table owns only 404/405/422/500/503; anything else falls
     back to internal_error (>=500) or invalid_request. The contract froze no code
     for a future 409 conflict, so none was invented: packet 09 extends the table.
  8. docs/full-stack-plan.md says picking the requires-python floor "is a packet 02
     decision that needs a real run against it". The run happened (3.13.5) but
     there is no file to declare it in: packet 01 rejected pyproject.toml as a
     second source of truth, and this packet's write allowlist contains no
     packaging file. The floor is recorded here as 3.13-verified and left as an
     explicit decision for packet 23 (distribution) or an owner edit.
  9. create_app validates data_dir and never creates or writes to it; nothing uses
     it yet, which is why no runtime directory is made. No application state is
     module-global: two applications from the same settings keep separate instance
     ids, build ids and cleanup registries (tested).
  10. app.state exposes exactly add_cleanup as the contract requires; instance and
      build ids travel only in the health response, so no undeclared state surface
      was created.

Decisions or blockers:
  1. The SPA/api boundary is enforced in two places on purpose: the router's
      default handler (only reached when nothing matched, which is what keeps a
      wrong method on a real route a 405 instead of a shadowed 404) and the
      exception handlers for 404/405/422. A catch-all /api route was rejected
      because it would swallow method mismatches on real routes.
  2. Unhandled exceptions are answered by a small ASGI middleware outside
      Starlette's ExceptionMiddleware rather than an Exception handler, so the
      JSON body is guaranteed without depending on the server re-raising, while
      the traceback still reaches the log and a half-started response is left to
      the server.
  3. Path containment is delegated to Starlette StaticFiles (normalised relative
      paths, rejected absolute paths, commonpath check) rather than re-implemented,
      and the SPA fallback never joins a client path to the filesystem: index.html
      is a fixed path, so it has no traversal surface.
  4. No feature routes, no security/session handling, no jobs: all packet 03+.

Next packet and its exact read/write scope:
  Packet 03 — local session and filesystem policy. Reads this file's packet 02
  entry, tekken_vod_helper/server/app.py (the factory, the /api boundary and the
  ErrorBody contract it must keep), docs/full-stack-plan.md ("Security and
  integrations that affect the architecture"), and tests/server/test_boot.py.
  Write: tekken_vod_helper/server/security.py, tekken_vod_helper/services/files.py,
  route wiring, tests/server/test_access.py, plus this ledger. Packet 02 is
  complete and is represented by tekken_vod_helper/server/ (four files) and
  tests/server/test_boot.py.
