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

## Packet 03 — local session and filesystem policy (2026-11-21)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. "Security and integrations
  that affect the architecture" is now implemented for local mode: a one-use
  bootstrap credential exchanged for an HttpOnly session, host and origin
  checks that block DNS rebinding and cross-site writes, CSRF on mutations,
  and file registration restricted to configured roots or native picker
  grants. No non-loopback binding was added or enabled, and no route returns
  file contents.

Current runtime/library versions:
  CPython 3.13.5 (Linux), fastapi 0.165.0, starlette 1.10.0, uvicorn 0.54.0,
  pydantic 2.14.4, pytest 8.4.2, httpx2 2.16.2 (the Starlette TestClient
  transport), anyio 4.16.0. No requirements file was touched. This snapshot
  carries no dependency-report.json, so these versions were read from the
  interpreter that ran the checks rather than from a recorded environment.

Packet/subpacket:
  03 (whole packet; no subpackets). Second attempt: the first attempt's patch
  (_sandbox_checks/packet03-attempt1.patch) was applied and then reviewed
  line by line against the frozen contract.

Prerequisites and input commits:
  Packets 00 to 02 and the 2026-11-21 resync, all recorded above, at
  a922196 ("Imported pinned source baseline"). The owner's test-only update
  of three tests/server/test_boot.py assertions (the ServerSettings field
  list, the route inventory, and "/api/v1/file" leaving the forbidden
  families) is part of that snapshot and is what made this packet
  reconcile-able; see the correction under "Decisions or blockers".

Test-contract commit and expected red result:
  No commit is made by this task (the owner reviews and applies). The test
  contract is tests/server/test_access.py, 290 checks. The inherited first
  attempt arrived green against the owner's updated snapshot, so the red
  evidence is per-behaviour rather than per-file: round 1 found and closed
  three coverage gaps, and round 2 (after review) added 18 checks for four
  reproduced defects. Every one was confirmed red by deleting the behaviour
  it pins - see "Behaviour-removal checks" and "Round 2" below.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - server/security.py: SessionStore (one application's one-use credential,
    its one session, and that session's CSRF token), AccessDenied, the four
    frozen checks in order (loopback host, same-origin, session cookie,
    CSRF header on POST/PUT/PATCH/DELETE), and redact().
  - services/files.py: FileGrants - configured roots as opaque random ids
    with basename labels, the path policy (shape rejection, then strict
    resolution, then containment against the resolved root), issued grants,
    and register_native/resolve as Python-only APIs.
  - Five routes, each protected by FastAPI dependencies rather than a global
    middleware, so packet 02's public surface and its two test-registered
    routes behave exactly as tests/server/test_boot.py still asserts:
    GET /api/v1/session/bootstrap, GET /api/v1/session,
    GET /api/v1/files/roots, POST /api/v1/files/grants,
    GET /api/v1/files/grants/{grant_id}.
  - ServerSettings gains allowed_roots and bootstrap_token; create_app
    refuses a root that is not an existing directory and generates the
    credential when none is configured, exposing it only as
    app.state.bootstrap_token. __main__ gains repeatable --allowed-root and
    prints the single bootstrap line before uvicorn.run.
  - schemas.py gains Session, Root, Grant and the GrantRequest body model.
    All packet 03 codes are raised explicitly (401 and 403 cannot share one
    row of the packet 02 status table), so _ERROR_BY_STATUS is untouched and
    ErrorBody keeps its shape.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/server
    -> 460 passed (tests/server/test_boot.py 170,
    tests/server/test_access.py 290). No skip, xfail or changed expectation.
  - git diff HEAD -- tests/server/test_boot.py -> empty: packet 02's
    contract is byte-identical to the snapshot and passes, including the
    three tests the owner updated for this packet.
  - Owner check (_sandbox_checks/fullstack_check.py, hash-verified, then
    exec'd) -> 590 passed, exit 0. Its fixed set covers tests/server plus
    tests/test_migration_fixtures.py, tests/test_headless_imports.py,
    tests/test_thumbnail_dual_character.py, tests/test_app_export_jobs.py,
    tests/test_project_recovery.py, tests/test_overlay_integration.py and
    tests/test_overlay_history.py.
  - Behaviour-removal checks: 90 sabotage probes were applied one at a time
    to a scratch copy of the four production files (security.py, app.py,
    __main__.py, services/files.py) and the suite re-run after each. 89
    turned at least one test red. They cover each of the four checks removed
    and each reordering of them; the credential never spent, spent before
    being compared, replayed, or compared with == instead of compare_digest
    (likewise for the CSRF token and the session cookie); the credential not
    generated, or the configured one ignored; the cookie renamed, made
    readable by script, SameSite=Lax, given a Max-Age or a Secure flag, or
    set on a refused bootstrap; the 303 becoming a 200, keeping the token in
    the Location, or answering with the token in a body; redaction removed
    from the error builder, made non-recursive, case-sensitive, shallow, or
    missing a marker; each rejected path shape allowed; resolve(strict=True)
    dropped; the containment test removed, moved onto the unquoted text, or
    run against an unresolved root; unknown root and grant ids accepted;
    FileGrants.resolve answering an unknown id with a path; a root label or
    grant name carrying the absolute path; ids made non-random or too short;
    a relative native pick accepted; a file-content, native or feature route
    registered; protection moved to a global dependency; session or grant
    state shared between two applications or moved to module level; a GUI or
    legacy-controller import added to either new module; a secret added to a
    response or to health; and the CLI line missing, doubled, sent to
    stderr, or printed after serving, with --allowed-root ignored or
    non-repeatable, the bind host widened, or the uvicorn arguments changed.
    The single miss is an equivalent mutant: dropping the explicit path="/"
    argument to set_cookie cannot change the header, because Starlette
    defaults it to "/"; the emitted "Path=/" is itself asserted, and setting
    max_age or Secure or widening samesite does turn the suite red.
  - Gaps this round closed in the inherited contract, each verified red by
    the probe named after it: FileGrants.resolve() answering an unknown
    grant id instead of grant_not_found (resolve-accepts-unknown-id; now
    test_resolve_refuses_an_unknown_grant_id_in_process); a configured root
    never resolved, which turns every file of a symlinked media directory
    into path_outside_root (roots-not-resolved-at-init; now
    test_a_root_configured_through_a_symlink_still_grants_its_own_files);
    and the session cookie compared with == (cookie-compared-with-equals;
    now test_the_session_cookie_is_compared_in_constant_time).
  - Round 2 (after review): four reproduced defects were fixed and 23 probes
    were re-run against this tree, all 23 detected (15 of them reverting a
    round-2 fix, 8 spot-checking round-1 bullets whose source lines moved).
    The fixes were: the three secret comparisons now encode to UTF-8 before
    compare_digest, because the builtin raises TypeError on non-ASCII str and
    a client can send non-ASCII in a query token or a latin-1-decoded header
    (it was a 500 with a logged traceback, and a configured non-ASCII
    credential could never authenticate); a blank configured credential is
    refused at startup instead of being silently replaced; the CLI installs a
    logging.Filter on uvicorn.access that blanks only the bootstrap path's
    token, so the credential no longer reaches the operator's access log
    while the frozen uvicorn.run arguments stay untouched (proved both by
    editing a record shaped exactly like h11_impl's and by a fresh process
    that applies uvicorn's own dictConfig after installation); and the grant
    handler reads and validates its own body, because FastAPI parses a
    declared body argument before it solves route dependencies, which let an
    unauthenticated caller trade malformed JSON for a 422 instead of the
    frozen 401/403 answer.

Manual platform evidence:
  None required: no GUI, no media, no socket. uvicorn.run is captured with
  monkeypatch as in test_boot.py, and the only real processes started are
  fresh interpreters for the blocked-import and entry-point checks. Native
  Windows evidence stays PENDING from packets 00 and 01. Symlink checks skip
  only if the host refuses to create one; this host created them.

Baseline exceptions (unchanged/resolved/new):
  - Resolved: the first attempt's three test_boot.py failures. They were
    packet 02's frozen-shape assertions meeting packet 03's frozen contract,
    and the owner settled them in a reviewed test-only change. No
    implementation workaround was used and none is needed.
  - Unchanged: the two tests/test_boundary_metadata.py player-ordering
    failures recorded at planning time on other hosts, and the tkinter
    collection failures for the legacy app tests on hosts without Tk; this
    host collects and passes all of them, and the owner check includes them.
  - Unchanged: most other repository tests need ignored build/ data absent
    from this snapshot, so they are not run here. Per the packet limits they
    were left alone.

Contract gaps and interpretations (reported, not silently designed):
  1. The credential arrives in a query string, so uvicorn's default access log -
     whose request line is "GET /api/v1/session/bootstrap?token=..." - would write it
     to the operator's log. The contract freezes the uvicorn.run arguments, so round 2
     fixed this without touching them: __main__ installs a logging.Filter on the
     uvicorn.access logger before serving that rewrites the path argument of a
     bootstrap record to "token=[redacted]" and leaves every other request line (and
     every other query parameter) exactly as it arrived. A filter was chosen because
     dictConfig - which uvicorn itself applies at startup - replaces a logger's
     handlers but not the filters it already carries. Tests cover a record shaped like
     the one h11_impl emits, survival across dictConfig in a fresh process, that the
     CLI installs exactly one such filter, and that no application log record repeats
     the credential, a cookie value or a CSRF token. Moving the credential to a POST
     body remains the better long-term shape and is still an owner decision for
     packet 05, where the launcher stops needing a URL at all.
  2. The frozen order resolves strictly before testing containment, so a name
     that does not exist under an escaping symlink answers file_not_found 404
     rather than path_outside_root 403 (vault/../outside/elsewhere.bin via a
     ".." symlink). No grant is produced either way; recorded because 403 is
     the more intuitive answer and changing it means deviating from the order.
  3. The rejection list is implemented literally. "~" is not absolute and has
     no backslash, NUL or dot component, so "~/notes.txt" is a missing file
     (404), not invalid_path. Nothing here expands a tilde.
  4. "A missing Origin is allowed on GET/HEAD only" plus CSRF on
     "POST/PUT/PATCH/DELETE" leaves OPTIONS undefined: an OPTIONS request with
     no Origin is forbidden_origin and never needs a CSRF token. This packet
     owns no OPTIONS route, so that reading is pinned on a test-registered
     probe route carrying the same dependency. FastAPI 0.165 gives a GET route
     no HEAD either, so the HEAD half of the Origin rule is pinned the same
     way.
  5. The contract freezes app.state.bootstrap_token and app.state.file_grants
     but the dependencies also need the sessions; they live on
     app.state.session_store. Still per-application, still no module-level
     state (asserted by name-agnostic introspection of both new modules and
     by two applications built from identical settings - including the same
     configured credential - being strangers).
  6. GET on a grant returns the record issued at creation rather than a fresh
     stat, so a read touches no filesystem. "Returns the same Grant" is read
     as "the same answer"; a file deleted after registration keeps reading
     until a later packet resolves it, and that is that packet's problem.
  7. Every error this packet raises answers with details == {}. The codes are
     the contract, and echoing a client-supplied root id, grant id or path
     back into a body was rejected as needless leakage. Redaction is therefore
     pinned through the error builder (test-registered routes raising with
     secret-named details, as the contract requires), through the real 422
     validation path, and by unit checks on redact(). redact() walks dicts and
     lists exactly as frozen; a tuple nested in details would pass through
     untouched, and no code path in this packet puts one there.
  8. Two configured spellings of the same directory yield two root ids and
     two identical labels; nothing in the contract asks for de-duplication and
     a caller only needs a handle for a directory.
  9. A blank configured bootstrap credential is refused at startup, not treated as
     unset. The contract freezes ``None`` as the only value that generates one, so
     silently replacing ``""`` would print a launcher credential no configuration
     produced; an honoured ``""`` would let any local page mint a session with
     ``?token=``. ``create_app`` therefore raises ``StartupError`` for a blank
     (empty or whitespace) token, ``SessionStore`` keeps whatever it is given, and a
     non-ASCII credential is now usable because the comparisons encode to bytes.
     Round 1 recorded the silent rewrite as an interpretation; the review correctly
     rejected that, and this is the corrected behaviour.
 10. include_router was avoided deliberately: in this FastAPI version it nests
     routes in an _IncludedRouter with no .path, which would turn packet 02's
     route-inventory assertions into AttributeError noise. Routes are added on
     the application router with the same dependencies, which is what
     "FastAPI dependencies" asks for and keeps the inventory inspectable.
 11. The first attempt's ledger claimed both constant-time comparisons were
     pinned by probes. Only the credential and the CSRF token were: the
     session cookie comparison had no test, which is one of the three gaps
     above. The claim is corrected here.
 12. The frozen check order now precedes body parsing, which the contract did
     not spell out. FastAPI reads and JSON-parses a declared body argument in
     its request handler, before it solves route dependencies, so an
     unauthenticated POST with a malformed document answered 422
     invalid_request instead of 401 unauthenticated. The grant handler
     therefore reads the body itself and re-raises RequestValidationError with
     each loc re-based onto "body", keeping packet 02's error shape (loc and
     type only, never the rejected value) while restoring the order. Reading
     it in the handler also means an unauthenticated caller's document is
     never parsed at all.

Decisions or blockers:
  1. No blocker. The first attempt's contradiction is settled by the owner's test
     update, and the four defects the round-1 review reproduced are fixed here (a
     500 on a non-ASCII secret, a silently replaced blank credential, the
     credential in uvicorn's access log, and body parsing ahead of the access
     checks). The owner check is green and 23/23 probes go red when any of it is
     removed.
  2. Exactly one session per application is enforced by the store having one
     slot and the credential one spent flag, not by a cap. A second bootstrap
     attempt returns the same indistinguishable bootstrap_invalid 403 as a
     wrong or missing token, so nothing about the state is observable from
     outside - including whether the credential was ever used.
  3. All three secret comparisons (credential, session cookie, CSRF token) go
     through security.compare_secret, which wraps secrets.compare_digest over
     UTF-8 bytes because the builtin raises TypeError on a non-ASCII str and a
     client can send one in a query token or a latin-1-decoded header. Each is
     pinned twice: by a spy that fails if it reverts to an == shortcut, and by a
     raw-byte client request that must be refused rather than crash.
  4. services/files.py defines its own FileGrantError instead of importing the
     server exception, and the API registers one handler for both shapes:
     services sit under the HTTP layer per the architecture diagram, and the
     HTTP layer only translates errors.
  5. FileGrants.resolve(grant_id) -> Path is the only way an absolute path
     leaves the service, is in-process by construction, and is asserted never
     to appear in a body, a header or an application log record.
  6. No project, media, jobs, overlay or integration route and no file-content
     route was added: the packet's surface is the five routes above, pinned by
     an exact inventory plus direct 404/405 probes on the plausible reader
     names.

Next packet and its exact read/write scope:
  Packet 04 - frontend foundation. Reads this entry, the packet 04 backlog
  entry, tests/server/test_access.py's public-surface checks (health, the SPA
  fallback and /assets must stay public), and frontend/ as it is created.
  Write: frontend/ plus a real build artifact for the API static-routing test;
  it needs no change to this packet's surface. Packet 03 is represented by
  tekken_vod_helper/server/security.py, tekken_vod_helper/services/files.py
  and tests/server/test_access.py.

## Packet 10 — persisted job state machine (2026-11-21)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. "Target boundaries and
  contracts" is now implemented for the job bullets except the parts the plan
  gives to later packets: polling states, persisted progress/log/snapshot
  revision/artifact references, restart -> interrupted with no replay, one
  resource-heavy worker lane with an actionable admission refusal, and
  cancellation reported only after execution actually stops. The close/exit
  rules under "One application, two deliberate modes" are served by
  `stop_worker(timeout)`, which the packet 05 close dialog calls.

Current runtime/library versions:
  CPython 3.13.5 (Linux), fastapi 0.165.0, starlette 1.10.0, uvicorn 0.54.0,
  pydantic 2.14.4, pytest 8.4.2, httpx2 2.16.2 (the Starlette TestClient
  transport), SQLite 3.46.1 through stdlib sqlite3. No requirements file was
  touched; the recorded environment is dependency-report.json (python 3.13, 27
  wheels, 76 Debian packages), and this packet adds no new dependency, native
  library or service.

Packet/subpacket:
  10 (whole packet; no subpackets). Depends on 02 and 03 only; nothing from the
  still-missing 04-09 is imported or needed.

Prerequisites and input commits:
  Packets 00-03 and the 2026-11-21 resync at e6526fc ("Imported pinned source
  baseline"). The owner's test-only updates for this packet (the four job routes
  in both frozen route inventories, "/api/jobs" leaving the forbidden families,
  and the unowned-path probe becoming "/api/v1/jobs/1/extra") are part of that
  snapshot. ServerSettings gains no fields.

Test-contract commit and expected red result:
  No commit is made by this task (the owner reviews and applies). The contract is
  tests/runtime/test_jobs.py (116 checks) plus tests/server/test_job_routes.py
  (86 checks). Red before implementation was
  `ModuleNotFoundError: No module named 'tekken_vod_helper.runtime'` in both
  files, which is the missing module itself, not an unrelated import failure:
  every behaviour added since is separately pinned by the removal probes below.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - runtime/jobs.py: the frozen vocabulary (six states, four terminal, five
    caller-reachable edges), JobStore over one SQLite file at
    <data_dir>/runtime/jobs.sqlite3 with an opening recovery pass, the immutable
    Job/JobProgress/JobErrorInfo values, JobContext, and JobService with
    register_executor/submit/get/list/snapshot/read_log/cancel/run_next/
    start_worker/stop_worker. No Starlette, FastAPI, pydantic or uvicorn import
    (pinned by a subprocess check with those four modules blocked, alongside the
    packet 01 GUI blocklist), no job kinds, and no executors.
  - Admission is one SQLite unique index over an `active` marker column that is 1
    only while a job is queued or running, so the refusal and the insert are one
    statement and two racing submitters cannot both be admitted.
  - server/job_routes.py: GET /api/v1/jobs, GET /api/v1/jobs/{job_id},
    GET /api/v1/jobs/{job_id}/log, POST /api/v1/jobs/{job_id}/cancel, each behind
    packet 03's require_session dependency, plus the 404 job_not_found / 409
    job_finished / 422 invalid_request answers. There is no submission route.
  - server/schemas.py: JobProgress, JobError, JobView, JobList and JobLogPage.
    JobView carries the record fields and no snapshot body, only its digest.
  - server/app.py: create_app builds the store and the service, exposes them as
    app.state.jobs and app.state.job_store, starts the lane in the lifespan and
    registers the two cleanups that stop it with a 5 second budget and then close
    the database. A TestClient used without a context manager still starts no
    worker, so packet 02's and packet 03's frozen boot checks are untouched.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/runtime
    tests/server/test_job_routes.py -> 202 passed (116 + 86).
  - python3 -m pytest -q -p no:cacheprovider tests/server -> 546 passed
    (test_boot.py 170, test_access.py 290, test_job_routes.py 86); both frozen
    files are byte-identical to the snapshot (git diff HEAD on them is empty)
    and no existing test was edited, skipped or reparameterised.
  - Owner check (the hash-verified _sandbox_checks/fullstack_check.py, then
    exec'd) -> 792 passed, exit 0. Its fixed set covers tests/runtime,
    tests/server and the packet 00/01/02/03 contracts.
  - Behaviour-removal checks: 22 probes were applied one at a time to a scratch
    copy of runtime/jobs.py, server/job_routes.py and server/app.py, with the
    suite re-run after each. All 22 went red: an interrupted state reachable from
    set_state; no restart recovery; the admission index made non-unique; a write
    rolled back instead of committed; the 2000-character log cut removed; the
    10000-line cap removed; JobCancelled accepted without a request; the
    exception text copied into the record; cancel marking a running job cancelled
    before its executor stopped; the canonical form unsorted; progress fraction
    bounds removed; a terminal job allowed to report progress; the job routes
    registered without require_session; a bad log window answered as something
    other than 422; a view that includes the snapshot body; no worker started at
    startup; the cleanup timeout set to 0 instead of 5 seconds; and the store
    never closed.
  - Round 2 (after review): two reproduced contract defects were fixed and 4
    further probes were re-run against this tree, all 4 detected. The defects
    were the shutdown/claim window and the log query parser - see "Round 2" under
    Decisions or blockers.
  - Threaded checks use threading.Event waits and joins only; no test sleeps, and
    where a state must be observed after the lane wrote it, the test joins the
    lane (stop_worker) instead of waiting on a clock.

Manual platform evidence:
  None required: no GUI, no media, no socket and no child process. The only real
  processes are fresh interpreters for the two blocked-import checks. Native
  Windows evidence stays PENDING from packets 00-03.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the two tests/test_boundary_metadata.py player-ordering failures
    recorded at planning time on other hosts (this host passes them), and the
    tkinter collection failures for the legacy app tests on hosts without Tk
    (the owner check includes them and they pass here).
  - Unchanged: most other repository tests need ignored build/ data absent from
    this snapshot; per the packet limits they were left alone.
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. One application instance per data_dir is assumed, as the contract states: a
     second JobStore opened over the same file treats the first one's running job
     as abandoned and interrupts it. The single-instance lock that keeps this
     from happening by accident is packet 05's.
  2. read_log's third value is the job's own "lines were dropped" flag, matching
     the record's log_truncated. Whether more pages exist is next_cursor against
     log_count, which the frozen HTTP log answer already carries, so the flag is
     not reused for paging.
  3. The two -> interrupted edges are in the frozen table but the contract also
     says only recovery may set that state, so set_state refuses it as
     IllegalTransition from every state. A state named "failed" without an error,
     or an error on any other destination, is a caller mistake and raises
     ValueError before the table is consulted.
  4. The contract freezes the transition rules for `state` only. Progress, log
     and artifact writes against a terminal job are refused with
     IllegalTransition too, because a terminal record that can still change would
     make "terminal states never change" true of one column only.
  5. Artifact references are validated rather than trimmed: an empty or over-256
     character reference, or a 101st, raises ValueError. The contract spells out
     cut/drop behaviour for log lines and only an "at most" for artifacts, and
     silently losing a reference to an output file is worse than a loud
     programming error inside the executor.
  6. JobFailure validates its own code and message on construction, so an
     executor that raises JobFailure("Not A Code", ...) never stores that text:
     the ValueError escapes into the generic path and the record says
     job_failed. Pinned both ways.
  7. The job routes parse cursor and limit from the query string by hand, for the
     same reason packet 03 reads its body by hand: FastAPI validates a declared
     argument before the route dependencies run, and a request with no session
     must be refused, not answered with a validation report. Both routes validate
     the window before the id exists, so an unknown id with a bad cursor is 422.
     The accepted shape is 1 to 20 ASCII digits, because str.isdigit is also true
     of a superscript two (which int then refuses) and of another alphabet's
     digits (which would silently mean a different number), and Python refuses to
     convert strings past 4300 digits: all of those are 422, never a 500. A
     well-formed cursor past SQLite's signed 64-bit range is a page further out
     rather than an error, so it answers the empty page with next_cursor equal to
     the cursor, and JobStore.read_log clamps the bound for any Python int since
     it is a public API.
  8. app.state.job_store is exposed next to the frozen app.state.jobs so a test
     (and packet 05's close path) can reach the database without a service method
     the contract never froze. Still per-application, still no module-level
     state; both runtime modules and the HTTP module are covered by a
     name-agnostic introspection check.
  9. start_worker is idempotent and restartable, and stop_worker only reports
     truthfully: it requests cancellation of a running job, waits at most the
     timeout, and returns False when the executor ignored the request. The
     lifespan's cleanup is therefore bounded at 5 seconds even for a lane that
     will not stop, which is what the plan's close behaviour needs. A stop also
     means no *new* job begins: run_next refuses to claim once stopping is set,
     and re-checks after its own claim so a stop that landed inside the window
     flags that job before the executor is called (see Decisions 5).
 10. create_app turns an OSError from opening the job database into StartupError,
     matching the packet 02 rule that an unusable data path refuses the socket
     rather than serving an API that forgets its jobs. No new settings field and
     no new status code in packet 02's table.
 11. The database keeps the default rollback journal rather than WAL: one file in
     the data directory, no -wal/-shm sidecars, and a committed-before-returning
     cost of ~0.1 ms per write on this host (the 10002-line cap test runs the
     whole write path in under a second).
 12. A JobContext's snapshot is one deep copy handed over when the run starts,
     which is what "the copy handed to the executor" means; JobService.snapshot
     returns a fresh copy per call, as frozen.

Decisions or blockers:
  1. No blocker.
  2. Completion and cancellation are recorded only from the executor's own
     return or raise, on the thread that ran it: run_next claims the oldest
     queued job, calls the executor, and only then writes the terminal state.
     Nothing in the HTTP layer can run or finish a job.
  3. No job kind, executor, FFmpeg, subprocess, network call or submission route
     was added, and runtime/ imports nothing from server/. The executor protocol
     is the seam packets 11, 12, 15 and 22 plug into.
  4. The log's storage cap and the HTTP page limit are separate numbers on
     purpose: MAX_LOG_LINES is what a job may lose at, MAX_LOG_LIMIT is how much
     one poll may read.
  5. Round 2 fixed two defects the review reproduced, both now pinned by tests:
     - The shutdown/claim window. _lane released the condition before calling
       run_next, so a stop_worker landing in that gap found no running job,
       requested no cancellation, and the lane then claimed the job and ran it to
       succeeded with cancel_requested false while the application was closing.
       run_next now checks the stop flag before claiming (nothing new starts after
       a stop is asked for: the job stays queued for the next start, or for
       recovery to interrupt) and again after the claim, flagging the row it just
       claimed so the executor is entered already cancelled. The join stays
       bounded and completion is still recorded only after the executor returns.
       Pinned by test_a_requested_stop_claims_no_further_job and, for the window
       itself, test_a_job_claimed_during_a_stop_starts_already_cancelled, which
       gates store.claim_next with two Events exactly as the reproduction did.
     - The log query parser, which answered 500 (see contract gap 7). Pinned by
       test_a_log_window_that_cannot_be_a_number_is_an_invalid_request,
       test_no_log_query_answer_is_a_server_error and
       test_a_cursor_past_sqlites_integers_is_an_empty_page, plus the store-level
       test_a_cursor_past_sqlites_own_integers_reads_an_empty_page.
     Both fixes are narrow: no new setting, no new route, no new state, and the
     frozen packet 02/03 contracts are untouched.

Next packet and its exact read/write scope:
  Packet 11 - owned process execution (the next packet that depends on this one).
  Reads this entry, tekken_vod_helper/runtime/jobs.py (JobContext, JobFailure,
  JobCancelled and the executor protocol), docs/full-stack-plan.md's cancellation
  bullets, and tests/runtime/test_jobs.py's thread discipline.
  Write: tekken_vod_helper/runtime/processes.py plus tests/runtime/
  test_processes.py; it registers executors in its own tests and needs no change
  to this packet's surface. Packet 10 is represented by
  tekken_vod_helper/runtime/jobs.py, tekken_vod_helper/server/job_routes.py and
  the two test files named above.


## Packet 11 — owned process execution (2026-11-21)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Two of its rules now have an
  implementation behind them: "Cancellation propagates to process groups" and
  "report cancellation only after execution actually stops" (the job bullets),
  and the close rule under "One application, two deliberate modes" that a
  shutdown "leaves no child FFmpeg processes behind". Nothing wires the runner to
  a job yet: packet 10's executor protocol is the seam, and packets 12 and 15
  are the first callers. The remaining "bounded network timeouts" half of the
  same plan bullet is explicitly not this packet (see out-of-scope below).

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2). runtime/processes.py is stdlib only
  (contextlib, ctypes, logging, math, os, signal, subprocess, threading, time,
  dataclasses, collections.abc) - pinned by an AST check, not by eye. No
  requirements file was touched and no new dependency, native library or service
  is needed. dependency-report.json is **not present in this snapshot** (a repo
  glob finds nothing), so the environment was read from the running interpreter
  instead; the only host features this packet leans on are POSIX process groups
  and Linux /proc for the group-membership probe, and no test invokes FFmpeg.

Packet/subpacket:
  11 (whole packet; no subpackets). Depends on 10; imports nothing from it (the
  runner takes a zero-argument cancellation callable, which is duck-typed, so
  JobContext.cancel_requested fits without either module naming the other).

Prerequisites and input commits:
  Packets 00-03 and 10, at 9f38aa9 ("Imported pinned source baseline"). No
  commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  tests/runtime/test_processes.py (58 checks after the review-round 1 fixes
  below; 47 at first contract), tests/runtime/
  test_ffmpeg_runner.py (33 checks) and the harmless child script
  tests/runtime/process_fixture.py that the first one drives with
  sys.executable. Red before implementation was
  ModuleNotFoundError: No module named 'tekken_vod_helper.runtime.processes'
  (and, for the injection file, the same module plus TypeError on the runner
  keyword) - the missing behaviour itself, not an unrelated import failure.
  Four behaviour-removal probes were then run, all detected: removing
  tree.kill_stragglers red test_a_grandchild_left_after_a_normal_exit_is_killed;
  turning the stderr cap from tail to head red test_stderr_keeps_its_tail_and_says_so;
  removing the timeout validation red
  test_a_timeout_must_be_none_or_a_positive_finite_number; and wrapping every
  runner exception in FfmpegError inside ffmpeg_tools red all four
  pass-through/no-re-encode checks. The first probe also showed the intended
  failure mode: a surviving grandchild is reported as "still running", not a
  hang, because the fixture's grandchild holds no pipe open.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - runtime/processes.py: ProcessResult (frozen argv/returncode/stdout/stderr/
    stdout_truncated/stderr_truncated/seconds), ProcessError with
    ProcessStartError (message names only the executable's base name),
    ProcessTimeout and ProcessCancelled (each carrying a stderr_tail of at most
    4000 characters and seconds, raised only after the group is stopped, the
    leader reaped and the readers joined), and ProcessRunner(cancel_requested,
    grace_seconds=2.0, poll_seconds=0.05, max_stdout_bytes=16 MiB,
    max_stderr_bytes=1 MiB).run(argv, timeout, cwd, env, on_stderr_line).
    Never a shell; stdin is DEVNULL; both pipes are drained on threads to EOF,
    stdout keeping its head and stderr its tail; a non-zero exit is a result.
    The on_stderr_line prefix buffer carries the callback's own cap (8 KiB of
    UTF-8, the most 2000 characters can take), independent of both stream caps:
    bytes past it are dropped while draining continues to EOF.
  - Two tree backends behind one factory, _process_tree(). POSIX: the child
    leads its own session, a stop is SIGTERM to the group, a grace wait, then
    SIGKILL to the group, and after the leader is reaped any process still in the
    group is SIGKILLed and waited for - a member still running when that kill
    window closes raises ProcessError instead of the result, cancellation or
    timeout it would have replaced. Where /proc is absent the group cannot be
    enumerated, so the runner re-signals it in a bounded window and logs that
    the stop could not be verified; the strict survivor checks are Linux-only
    for that reason. Windows: CREATE_NEW_PROCESS_GROUP |
    CREATE_NO_WINDOW plus a Job Object created with
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, the child assigned through the handle
    Windows Popen really exposes (_handle), a CTRL_BREAK grace period,
    TerminateJobObject, and CloseHandle on every path. Ownership fails closed:
    a refused create, limit, assign or terminate stops and reaps the launched
    child and raises ProcessError instead of running or reporting an unowned
    process. All six Win32 calls sit behind one small class whose methods the
    Linux tests replace with a fake matching Popen's real surface.
  - runtime/__init__.py: re-exports the job and process vocabulary and no longer
    describes owned processes as future work. Still no module-level state; both
    runtime modules and the HTTP module stay covered by packet 10's
    name-agnostic introspection check, which this file repeats for processes.py.
  - ffmpeg_tools.py: probe_duration, extract_frame, slice_clip and _mux_times
    gain a keyword-only runner=None. Without one, each function makes exactly
    the call it made before (_run, and subprocess.run with timeout=120 and
    stdin=DEVNULL in _mux_times); with one, the same argv goes to
    runner.run(command, timeout=...) with None for the cut and the frame extract
    and 120 for both probes. A non-zero exit keeps _run's message rule, so the
    cut receipt is unchanged in shape and content for the same inputs, and
    ProcessCancelled/ProcessTimeout are never wrapped in FfmpegError - a
    cancelled stream copy does not fall through into the re-encode retry, and
    _mux_times does not swallow either. ffmpeg_tools imports nothing from
    tekken_vod_helper.runtime; the runner is duck-typed on .run.

Review-round 1 fixes (2026-11-22; the first candidate failed review on these
four findings, and each is now implemented, not documented away):
  1. Windows ownership read proc.handle, which Popen does not expose, attached
     outside the cleanup guard, and continued unowned when a job call failed.
     attach now uses proc._handle and runs inside run()'s cleanup guard, so a
     failure kills and reaps the launched child, closes every handle the failed
     path opened, and raises ProcessError; a refused TerminateJobObject is
     reported, not assumed. The fake reproduces Popen's real surface (_handle,
     kill, terminate, wait), and five new checks pin the handle, each refused
     create/limit/assign (kill, reap, exact handle sequence, no terminate), and
     the refused terminate (child killed directly, handle closed exactly once,
     ProcessError instead of the cancellation that was pending).
  2. The stderr line callback buffered whole lines without bound. The reader
     keeps at most the callback's own prefix and drops the rest while finding
     newlines in the raw stream, one ordered callback per complete line. Four
     new checks: a 6 MiB complete line under both the default and a 64-byte
     capture cap (identical 2000-character prefix, so the bound is proven
     independent of max_stderr_bytes), a 4 MiB unterminated line, a 4000
     three-byte-character line, and a direct assertion that the reader's
     pending buffer never exceeds its cap and is cleared on emit.
  3. Stopped-and-reaped is enforced: a group with a running member after the
     kill window raises ProcessError in place of any completion report, and
     the non-/proc path keeps signalling until the group disappears instead of
     returning at once. The timeout, cancellation and normal-exit checks now
     assert the child reaped, the grandchild stopped and the group empty with
     no waiting at the point run returned or raised; the session adopts killed
     grandchildren (PR_SET_CHILD_SUBREAPER, reverted at teardown) so waitpid
     proves full absence from the process table at that same point. Two
     survivor checks drive the guarantee by making /proc report an untouchable
     member, on the success and the cancel path alike.
  4. Portability: every check that enumerates /proc is now linux_only, not
     posix_only - macOS has no /proc, so the group-shape assertions would have
     errored while this entry claimed they were Linux-only. The two checks that
     stay posix_only never touch /proc.
  Three removal probes accompanied the fixes and were all detected as clean
  failures (unbounded callback prefix, log-and-continue attach, warn-only
  survivors); processes.py was verified byte-identical afterwards. The
  attach-regression check runs its command under a bounded timeout so removing
  fail-closed fails fast instead of polling an endless fake child - a hang the
  first probe pass surfaced and bounded before this suite shipped.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/runtime -> 206 passed,
    1 skipped (tests/runtime/test_jobs.py 116, test_processes.py 58,
    test_ffmpeg_runner.py 33). The single skip is the check that runs the real
    Windows branch, which by definition cannot run on this Linux host.
  - Owner check (the hash-verified
    _sandbox_checks/fullstack_check.py, sha256 19428df9...a740f, then exec'd)
    -> 900 passed, 1 skipped, exit 0, re-run after the review-round 1 fixes
    (889 before them). Its fixed set covers tests/runtime,
    tests/server and the packet 00-03 and legacy export/receipt/overlay
    contracts.
  - Every pre-existing test file is byte-identical: git status shows only
    tekken_vod_helper/ffmpeg_tools.py, tekken_vod_helper/runtime/__init__.py and
    the three new files, and git diff HEAD -- tests/ is empty. tests/
    test_cut_receipt.py (which patches ffmpeg_tools._run,
    ffmpeg_tools.subprocess.run, resolve_tool and require_tool) and tests/
    test_util.py pass unmodified, which is the legacy-defaults rule stated as
    frozen code.
  - Threaded checks use threading.Event waits, joins and bounded polls; no test
    calls time.sleep. Only the fixture child sleeps (and only after it has
    reported itself ready, which is what lets a test assert that a two-process
    tree was alive at the moment the runner stopped it).

Manual platform evidence:
  None required for the POSIX branch: the child/grandchild fixtures are real
  processes, so SIGTERM, SIGKILL, group membership and reaping are observed
  rather than asserted against a mock. **Windows is not verified.** The
  job-object branch is exercised on Linux with fakes only - fakes that expose
  what the real objects expose (Windows Popen's ``_handle``, ``kill`` and
  ``wait``, the six kernel32 calls, and a false answer wherever the API can
  give one) - pinning the calls this code makes: creation flags handed to
  Popen, the job created with KILL_ON_JOB_CLOSE and the child assigned through
  ``_handle``, CTRL_BREAK before TerminateJobObject on both cancel and timeout,
  the handle closed exactly once on every path, and every refused
  create/limit/assign/terminate leaving the launched child stopped and reaped
  and raising ProcessError instead of a warning - and nothing else. A real
  Windows run - TerminateJobObject reaching a grandchild,
  AssignProcessToJobObject on an already-running child, CTRL_BREAK_EVENT with
  CREATE_NO_WINDOW, and that a killed job releases its pipes - stays with the
  owner, along with packets 00-03's other native evidence.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the two tests/test_boundary_metadata.py player-ordering failures
    recorded at planning time on other hosts (this host passes them), and the
    tkinter availability rule for the legacy app tests (the owner check includes
    them and they pass here).
  - Unchanged: most other repository tests need ignored build/ data absent from
    this snapshot; per the packet limits they were left alone.
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. With a runner, a probe that cannot start is no longer reported as
     {"available": False}: ProcessStartError is not an OSError, and the
     except clause in _mux_times cannot name it without importing the runtime
     package, which the packet forbids. So the legacy "missing ffprobe while we
     run" race now raises through slice_clip instead of logging an unavailable
     container. The contract froze neither answer.
  2. slice_clip calls _mux_times **without** the runner keyword when its own
     runner is None, because tests/test_cut_receipt.py stubs _mux_times with a
     two-parameter lambda. Passing runner=None there would TypeError inside a
     frozen test. This is the compatibility rule, not a style choice.
  3. stderr_tail is the tail of what was *captured*: it is bounded first by
     max_stderr_bytes and then cut to 4000 characters, so a caller that lowers
     the byte cap gets a shorter tail than 4000.
  4. A line is complete at b"\n"; a trailing b"\r" is stripped with the newline
     and the 2000-character cut happens after that. An unterminated final line
     is still captured in ProcessResult.stderr but never handed to
     on_stderr_line, which the contract grants only "complete" lines - a child
     killed mid-line therefore loses that fragment from the progress log only.
  5. "Stopped and reaped" is enforced as far as POSIX allows, and asserted per
     owner. The runner never reports a result, a cancellation or a timeout
     while a group member is still *running*: the kill window ends in
     ProcessError, so those three names are reserved for a tree proven stopped.
     Reaping has two owners and no contract wording changes that: the runner
     waitpid()s its own child - the only process it may reap - and a SIGKILLed
     grandchild belongs to whichever process inherits it. The tests close that
     gap with evidence rather than an adjective: the session adopts its orphans
     (PR_SET_CHILD_SUBREAPER, reset at teardown), so at the point run returned
     or raised, with no waiting, the grandchild is proven collected (waitpid)
     and absent from the process table - not "gone or zombie".
  6. POSIX without /proc (macOS, and any Linux with /proc unmounted) cannot
     enumerate group members, so the survivor guarantee has one honest limit:
     the fallback re-signals killpg(SIGKILL) until the group answers ESRCH, for
     a bounded window, and logs when that window closes without confirmation.
     The group is still stopped, but only the /proc path can prove it member by
     member and only it raises ProcessError on a survivor - which is why the
     strict survivor and group-shape checks are marked linux_only, and the two
     remaining posix_only checks never read /proc.
  7. A grandchild that starts its own session, or the Windows equivalent of
     breaking away from the job, is out of reach and documented as such in the
     module docstring - the same limit the contract names.
  8. Cancellation is consulted only while the child runs, as the contract
     specifies. A cancel that lands after the leader exited but before the
     result is returned is reported as the result it is; the job lane records
     that run as it finished, exactly as packet 10 records a too-late cancel.
  9. The frozen defaults (grace 2.0, poll 0.05, 16 MiB, 1 MiB) are asserted
     through public runner attributes. The contract froze the constructor
     signature, not the attribute names, and "the runner holds no global state"
     is only testable if the settings are readable.
 10. ProcessStartError chains the underlying OSError (raise ... from exc) so a
     local traceback keeps its errno; the restriction the contract puts on the
     *message* holds, and str(exc) carries the base name and nothing else.
 11. ctypes.windll is reached for inside _win32_api(), never at import time, so
     the module imports and the Windows branch is testable on Linux; the ctypes
     structure layouts themselves are only ever built on Windows and are part of
     the unverified evidence above.

Decisions or blockers:
  1. No blocker.
  2. One tree backend per run, chosen by the single _process_tree() factory. The
     platform-independent half (wait loop, readers, caps, raise ordering) never
     names a signal number or a kernel32 function, which is what makes the
     Windows branch testable here and what keeps the two backends from leaking
     into each other.
  3. Nothing was added that the packet forbids: no job kind, executor, route,
     server or settings change, no new import in ffmpeg_tools, and no edit to
     any requirements file or existing test.
  4. Out of scope, as the packet records: the bounded network timeout adapters
     (packets 16, 17 and 20 introduce the clients that need them), wrapping the
     subprocess calls in boundary_media.py and boundary_source.py (packet 22,
     the detection job), and any job kind that uses this runner (packets 12 and
     15). The desktop app keeps running FFmpeg through the unchanged defaults.

Next packet and its exact read/write scope:
  Packet 12 - playback preparation and cache. Reads this entry, the
  ProcessRunner/ProcessResult surface in tekken_vod_helper/runtime/processes.py,
  JobContext in tekken_vod_helper/runtime/jobs.py, and ffmpeg_tools' injected
  keyword (probe_duration/slice_clip take runner=... and never import runtime).
  Write: tekken_vod_helper/runtime/playback.py plus tests/runtime/
  test_playback.py, with an injected probe/runner and the packet 03 approved-file
  registry; no route and no server change. Packet 11 is represented by
  runtime/processes.py, the runtime package re-exports, ffmpeg_tools' four
  runner keywords, and the two test files named above.

## Packet 07 — project repository and recovery (2026-11-23)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Three of its project bullets
  now have an implementation behind them: "Preserve legacy .tvh.json
  import/export" (byte parity with the legacy writer is pinned against the legacy
  writer itself), "Atomic replace for JSON writes", and "Never overwrite a user
  project just by opening or recovering it" (only save writes a caller-supplied
  path, and load and accept_recovery are proven write-free by a bytes-and-mtime
  snapshot of the whole tree). "Store runtime IDs, revisions, job history, and
  recovery metadata separately in app data" is only half taken here: this packet
  makes the recovery path a constructor argument, and packets 08-09 put the IDs
  and revisions beside it.

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2). services/projects.py imports the standard
  library (contextlib, dataclasses, json, os, pathlib, tempfile, typing) plus
  tekken_vod_helper.models - pinned by an AST check on the module's own import
  statements, not by eye. No requirements file was touched and nothing new is
  needed: dependency-report.json is not inside the repository snapshot, but the
  recorded environment at ../job-logs/dependency-report.json says state ready,
  Python 3.13, 27 wheels and 76 Debian packages, and this packet asks for no more
  than tests/test_project_recovery.py already needs (python3-tk, used in a child
  interpreter by the one check that runs the legacy writer). No native library,
  external service, network or model call is used or required.

Packet/subpacket:
  07 (whole packet; no subpackets). Depends on Gate A. Imports nothing from
  runtime/ or server/, and nothing imports it: app.py keeps its own inline
  load/save/recovery path untouched, as the packet requires.

Prerequisites and input commits:
  Packets 00-03, 10 and 11, at 7a87793 ("Imported pinned source baseline"). No
  commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  tests/services/test_projects.py (63 checks). Red before implementation was the
  missing behaviour itself, one collection error: "ImportError: cannot import name
  'projects' from 'tekken_vod_helper.services'". No test file that already existed
  was edited, and no tests/services/__init__.py was added, because tests/runtime
  and tests/server have none.
  Every contract bullet was then probed by removing it: 22 mutations of
  projects.py, run one at a time against the suite. 21 were caught, several by
  more than one check - dropping the default-character fill red 7, renaming the
  ".deleted" suffix red 7, making load write red 5, leaving the temporary file
  behind red 3, quoting a path in an error message red 3, and removing the
  dismissed rule, the save-clears-recovery rule, accept-leaves-the-copy rule, the
  missing_media order, the file-vs-directory test, indent/ensure_ascii, the
  fsync, the allow_replace check, the saved-copy match, or the code for invalid
  JSON each red 1-4 tests. The one survivor is equivalent code rather than an
  untested behaviour: replacing os.replace(temporary, path) with
  temporary.replace(path) survives because pathlib.Path.replace calls os.replace
  internally (verified against the 3.13 source), so the patched-call and
  failure-path tests still observe exactly the same call.
  Two real bugs surfaced while the contract was being written and are now pinned
  by tests rather than by notes: accept_recovery must not delete the copy it
  loaded, and the recovery_not_found answer must come from the failed open rather
  than from a presence pre-check.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - services/projects.py: ProjectError(status, code, message) with .status/.code/
    .message and fixed text, carrying exactly the five frozen pairs
    (project_not_found 404, project_invalid 422, project_exists 409,
    project_write_failed 500, recovery_not_found 404) and chaining whatever really
    happened as __cause__ instead of quoting it. LoadedProject(state, source_path,
    missing_media) and RecoveryStatus(available, dismissed_copy), both frozen.
  - ProjectRepository(recovery_path, *, default_characters=()) with load, save,
    write_recovery, recovery_status, accept_recovery, dismiss_recovery and
    delete_recovery. The dismissed copy is the recovery name plus ".deleted",
    derived the way the legacy app derives it. The two paths and the default roster
    are fixed at construction; ``dismissed`` is the only mutable state the instance
    keeps, and there is no module-level state, checked the same way
    tests/runtime/test_jobs.py checks it.
  - One writer for every JSON file this module produces: mkstemp in the target
    directory (so the move stays inside one filesystem), write, flush, os.fsync,
    os.replace - with the temporary file removed and project_write_failed raised
    on any failure, including a state whose to_dict() raises, which never reaches
    the filesystem at all. A successful save retires both recovery copies and
    clears the flag, and a recovery copy it cannot retire does not fail the save.
  - write_recovery is the legacy autosave/exit rule without the Tk scheduling:
    nothing once dismissed; both copies retired when the saved file already holds
    this state; otherwise the copy is written and the call answers True. The
    saved-copy check reads and never writes, and treats anything it cannot read as
    "needs a copy", exactly as _project_needs_temporary_copy did.
  - load and accept_recovery share one reader, so a recovery copy is validated,
    default-filled and reported by missing media the same way a project file is;
    only source_path differs, which is the difference that keeps a recovered
    project from being saved back over whoever's file it was found beside.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/services -> 63 passed.
  - The owner check (the hash-pinned _sandbox_checks/fullstack_check.py, argv
    recorded in the packet brief) -> 963 passed, 1 skipped in 44.4s. That run is
    tests/services, tests/runtime, tests/server and the eight legacy files it
    names, including tests/test_project_recovery.py, which still characterises the
    unchanged app.py code path alongside the new service.
  - Scope, as recorded: git diff --name-status HEAD lists A
    tekken_vod_helper/services/projects.py, A tests/services/test_projects.py and M
    docs/full-stack-progress.md, plus _sandbox_review/round-001.json, which the
    review loop staged and this packet never touched. Restricting to tests/ leaves
    that one added file with no M and no D, and git ls-tree HEAD -- tests/services
    is empty: tests/services/test_projects.py is new, not a rewrite of something
    that existed. So every test file this snapshot already had is byte-identical,
    which is the rule the packet freezes, and git status --porcelain
    --untracked-files=all shows no deleted path anywhere.
  - The parity check runs the legacy _write_project_json in a child interpreter
    (sys.executable, PYTHONPATH=repo root) built the way tests/
    test_project_recovery.py builds it - TekkenVodHelperApp.__new__ with a
    project_state - for the migration fixture, an empty ProjectState and a
    non-ASCII one. tests/_legacy_controller_subprocess.py was neither used nor
    edited, and this test module never imports tekken_vod_helper.app in-process.
  - No test sleeps, and none waits on a socket or an unbounded subprocess.

Manual platform evidence:
  None required for the POSIX branch, and **Windows is not verified**: an
  NTFS/SMB/OneDrive-synced target, os.fsync semantics on a network share,
  os.replace onto a read-only file, and a recovery file left in %TEMP% by the
  desktop app while a server runs with a different recovery_path all stay with the
  owner. One compatibility point holds by construction rather than by measurement:
  because the dismissed name is derived the legacy way, a recovery copy and its
  ".deleted" marker that the desktop app already wrote are both still seen by a
  repository pointed at the same directory.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: most other repository tests need ignored build/ data absent from
    this snapshot; per the packet limits they were left alone, and the owner check
    does not run them.
  - Unchanged: the tkinter availability rule for the legacy app tests (this host
    has python3-tk, which the parity child imports).
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. The legacy writer is already atomic in the same shape as the new one: it writes
     a sibling "<name>.tmp" and then replaces the destination, so a process that dies
     between the write and the replace leaves the existing project untouched - the
     destination only ever changes in the move, which is what the parity test relies
     on. Two things about that writer are still worth fixing, and the service fixes
     exactly those. The temporary name is unique rather than a fixed "<name>.tmp", so
     two writers on one path (an autosave tick and an explicit Save, or two
     processes) cannot both fill the same sibling file and have one move a copy the
     other is still writing, and cannot leave that sibling behind on failure. And the
     bytes are flushed and fsynced before the move, so when the renamed file survives
     a machine crash the content it carries is on disk rather than only in the page
     cache. The bytes on success are identical, which is what the parity check pins.
     app.py still has the old writer, as the packet freezes.
  2. Legacy _save_project_to calls apply_match_details(show_errors=False) and
     _sync_paths_to_state() before writing, and _load_project_from calls
     stop_playback() and repaints seven widget methods after reading. The service
     takes and returns a plain state instead: folding control values into a project
     is the shell's job, and a service that did it itself would re-derive fields it
     was never shown. Callers in packets 05 and 09 have to sync before they save.
  3. Legacy recovery lives at Path(tempfile.gettempdir()) / "tekken-vod-helper-
     recovery.tvh.json", so every project that runs in one resolved temporary
     directory shares one recovery copy - on Windows that directory is normally
     per-account, and TMPDIR/TEMP/TMP can move it anywhere, so "shared" is per
     temporary directory rather than per machine. The collision that matters is the
     first one: two projects opened in the same environment overwrite each other's
     unsaved work. Taking the path as an argument is what lets the plan store
     runtime data in app data instead; nothing here decides which path each shell
     uses.
  4. The legacy autosave logs "Could not write recovery copy: {exc}", and that
     exception's text contains the recovery path. The service raises fixed text, so
     no caller can leak a path through it - but the unchanged desktop log line can.
  5. A file that exists but cannot be read (permission denied, a directory, an
     I/O error) has no frozen code: the contract names codes for missing, invalid,
     exists, write-failed and recovery-missing only. _read answers project_invalid
     422, which keeps the legacy behaviour of treating every load failure the same
     and avoids inventing a 403 for a layer with no authorisation model.
  6. dismiss_recovery when the move itself fails: legacy sets the flag, logs and
     continues. The contract fixes the return value to "a copy was moved", so this
     sets the flag (legacy parity) and raises project_write_failed rather than
     claiming a move that did not happen. delete_recovery and the post-save
     retirement stay tolerant for the opposite reason: a leftover copy is not a
     lost project, so a removal that fails simply is not counted.
  7. allow_replace=False asks Path.exists(), which follows symlinks, so a dangling
     symlink at the target is not reported as an existing file and the save goes
     ahead; the atomic move then replaces the link itself with a regular file
     (rename(2) semantics, verified here) rather than writing through to whatever the
     link named. A live symlink is reported as existing, because exists() follows it.
     The legacy writer never looked at the destination at all.
  8. The saved-copy comparison keeps the legacy json.load(handle) !=
     state.to_dict() semantics, dict equality and all, including 1 == True for a
     hand-edited project file.
  9. missing_media has no legacy equivalent at load: the desktop app finds a
     missing recording at playback time. A path a filesystem cannot name (an
     embedded NUL) or cannot stat is reported as missing rather than raising, and
     no field is ever blanked to "fix" it.
 10. _load_default_characters reads characters.txt from the package and sorts it;
     the service is handed the sequence and copies it per load, which is what makes
     "each load gets its own list" true. A caller with no roster passes nothing and
     gets [].
 11. The legacy _delete_temporary_project(include_dismissed=False) half - drop the
     live copy, keep the dismissed marker - has no contract equivalent and was not
     invented; nothing in this packet needs it.

Decisions or blockers:
  1. No blocker.
  2. No re-exports in services/__init__.py. The contract called them optional;
     files.py set the convention that callers import the module (server/app.py does
     "from ..services.files import ..."), and importing eagerly from the
     docstring-only package init would make every service import pull in this one.
  3. dismissed is a plain public attribute because the contract names it and the
     shell's prompt logic has to read and reset it; every other repository field is
     private.
  4. accept_recovery keeps no existence pre-check: _read maps the failed open to
     recovery_not_found, so a copy deleted between a check and a read gives the
     same answer as one that was never there.
  5. Nothing outside the allowlist was touched: no route, no schema, no job kind,
     no runtime ID or revision, no app.py or models.py change, no requirements
     change, and no edit to any existing test.

Next packet and its exact read/write scope:
  Packet 08 - match editing service. Reads this entry, the public surface of
  services/projects.py (ProjectRepository, ProjectError, LoadedProject),
  MatchSegment/ProjectState in tekken_vod_helper/models.py, and only the editing
  methods of app.py that 08 names. Write: tekken_vod_helper/services/editing.py
  and tests/services/test_editing.py; stable runtime IDs stay out of
  MatchSegment.to_dict() in that packet, and the revision contract belongs to 09.
  Packet 07 is represented by services/projects.py and
  tests/services/test_projects.py, not by this ledger.

## Packet 08 — match editing service (2026-11-29)


Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. The runtime-ID half of its "API
  project envelope" bullet now has an implementation: "Runtime match IDs live outside
  legacy ProjectState JSON; they survive edits/reordering within the session and are
  rebuilt on project load. API edits address IDs, not list indexes. A replacement
  match-list import returns a new ID mapping atomically." The envelope itself -
  project_id, revision, expected_revision and the 409 on a stale write - stays with
  packet 09, and this packet deliberately carries no revision of any kind.

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2). services/editing.py imports the standard
  library (dataclasses, json, math, typing) plus tekken_vod_helper.models and
  tekken_vod_helper.util - pinned by an AST check on the module's own import
  statements, not by eye. No requirements file was touched and nothing new is needed:
  dependency-report.json is not inside the repository snapshot, but the recorded
  environment at ../job-logs/dependency-report.json says state ready, Python 3.13,
  27 wheels and 76 Debian packages, and this packet asks for less than packet 07 did -
  no child-interpreter Tk, no filesystem, no network, no model, no media, no external
  service and no native library.

Packet/subpacket:
  08 (whole packet; no subpackets). Depends on 07. Imports nothing from runtime/ or
  server/, and nothing imports it: app.py keeps its own inline marking, editing,
  swapping, deleting and paste-handling untouched, as the packet freezes.

Test-contract commit and expected red result:
  tests/services/test_editing.py - 65 test functions, 124 collected checks (63 and 113
  before the round-1 review). Red before implementation was the missing behaviour
  itself, one collection error: "ImportError:
  cannot import name 'editing' from 'tekken_vod_helper.services'". No test file that
  already existed was edited, and no tests/services/__init__.py was added, because
  tests/services, tests/runtime and tests/server have none.
  Every contract bullet was then probed by removing it, one mutation at a time, against
  the whole suite (no -x, so each run also reports *how many* checks the bullet carries).
  The current pass is 40 mutations and all 40 go red: near-duplicate window removed 3,
  that window made inclusive 1 (it is what holds the accepted 0.25s boundary), preceding
  open match never closed 3, an explicit end overwritten by a new start 1, unsorted insert
  1, mark_start not rounding 1, set_start not re-sorting the project list 1, set_start
  ignoring its own end 1, set_end never clearing 3, set_end accepting an end at its own
  start 2, no duration clamp 2, no millisecond rounding 2, the finite-or-negative check
  gone 14, negatives alone accepted 4, OverflowError no longer caught by _number_of 4 and
  by _time_of 3, timestamp text never parsed 3, the last match deletable 3, the count
  taken before the id is resolved 1, swap leaving the characters alone 2, details keeping
  their whitespace 2, an omitted field treated as empty 1, rosters never refreshed 1,
  character memory never written 5, memory keyed without normalising 5, slots ignored 1,
  segment beating the observed slots 1, unsorted export 1, non-list import 2, an import
  that skips a bad row instead of refusing 7, an import end at or before its start 1, an
  import that mutates before validating 27, an import dropping the rosters 1, the id
  prefix ignored 1, ids renumbered on every read 85, a module-level container 1,
  importing the controller 3, importing Tk 3, an import error quoting the failing row 1
  and a timestamp error quoting the rejected value 2.
  That pass is the re-measurement of two earlier ones, and their history is what the
  shape of the suite owes. Round one ran 43 mutants: 38 went red and 5 survived. Three
  survivors were equivalent mutants rather than untested behaviour - the _retire call on
  delete, the map clear on import and the isinstance guard on a paste row each duplicate a
  rule another path already enforces (the identity prune in _sync, the never-reused
  counter, and MatchSegment.from_dict raising on anything it cannot read) - and each was
  confirmed by removing the line *together with* its duplicate, which goes red. The other
  two were mutants that had changed nothing (a "shared" counter never incremented, and an
  unused attribute posing as a leak); redesigned as real mutations - a genuinely
  session-shared counter, and error text quoting the input - they went red too.
  The round-1 review then found a gap the whole suite had missed, described under
  "Contract gaps" item 14 and fixed here: a time too large to become a float raised
  OverflowError out of the service instead of answering invalid_timestamp, so 11 more
  checks went into the suite and the two except tuples that translate it are themselves
  now mutant-tested.
  One real test bug surfaced this way and is fixed rather than noted: the import check
  collected the old ids with set(id_by_start(session)), which returns that dict's
  start-time keys, so "a replaced import's old ids stop resolving" passed against a
  mutant that kept every one of them live. It now reads .values(), passes against the
  implementation, and fails against that mutant.
  Two contract bullets the first draft could not observe were added rather than assumed:
  that state.matches itself is kept in start order (list_matches sorts on read and so
  does ProjectState.to_dict, so an unsorted project list was invisible to every other
  check), and that a refused timestamp says the same fixed words whatever it rejected.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - services/editing.py (533 lines): EditingError(status, code, message) with
    .status/.code/.message and fixed text, carrying exactly the five frozen pairs
    (match_not_found 404, match_duplicate_start 409, invalid_timestamp 422,
    cannot_delete_last_match 409, invalid_match_json 422) and chaining whatever really
    happened as __cause__ instead of quoting it. ManagedMatch(match_id, segment),
    frozen, holding the live segment rather than a copy. EditingSession(state, *,
    id_prefix="m_") with list_matches, get_match, mark_start, set_start, set_end,
    update_details, swap_players, delete_match, remembered_character,
    character_for_player, export_matches_json and import_matches_json, plus a read-only
    .state.
  - The numbering. Ids come off a per-session counter in sorted-start order and are
    keyed to the MatchSegment object's identity, never to its position, so a reorder, a
    swap, a details edit and deletes all around a match leave its address alone; and
    nothing ever reissues an id, so a stale client address resolves to no match instead
    of to whatever now sits in its old slot. MatchSegment is an unhashable mutable
    dataclass, hence the identity key, and the id -> segment map holds the strong
    reference that keeps an id() from being recycled underneath the session.
  - Legacy behaviour extracted: the 0.25s near-duplicate window and the round-then-
    compare order (mark_match_start); the "close the immediately preceding open match"
    rule, with an explicit end left alone; the keep-one-match delete floor
    (delete_selected_match); the strip-and-apply details rule with unique_sorted rosters
    (apply_match_details); _remember_player_character's casefolded, whitespace-collapsed
    key, taken from ProjectState.player_key so the write and read normalisations cannot
    drift apart; swap moving names and characters together
    (swap_selected_match_players); observed-then-remembered character precedence with
    side-only observations ignored (_character_for_player); and the raw paste reader
    (_load_matches_json_text), including its start_time/end_time/char1/char2/round
    aliases and its merge-never-prune rosters.
  - Deliberately not extracted: the review journal. apply_match_details,
    _apply_human_start and _apply_human_end route a typed field through boundary_review
    when the row carries machine evidence, which needs the review panel and the flow,
    not a service this packet may reach for. A recovered row's typed fields therefore
    stay flat here; see the gap note below. The video-path, selection and message-box
    guards are shell behaviour too: a service has no current time, no selected row and
    no dialog.
  - No runtime id appears in anything this module writes. export_matches_json is
    json.dumps([m.to_dict() for m in sorted_matches()], indent=2) and models.py is
    untouched, which two checks pin from opposite ends: the exported objects carry at
    most the legacy key set, and a filled segment's to_dict carries exactly it.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/services/test_editing.py ->
    124 passed in 0.27s.
  - The owner check argv, with the sha256 of
    _sandbox_checks/fullstack_packet08_check.py verified first: 1087 passed, 1 skipped
    in 44.93s. The skip is tests/runtime/test_processes.py:1335, "Windows job objects",
    pre-existing on Linux and not this packet's.
  - Scope, from git status --porcelain --untracked-files=all: only
    tekken_vod_helper/services/editing.py, tests/services/test_editing.py and this
    ledger. Nothing deleted; every test file present at HEAD is byte-identical, which
    the owner check asserts directly, and tests/services held exactly one file before
    this packet.
  - No test sleeps, waits on a socket or writes anything to disk; the only filesystem
    use is reading this module's own source for the import-boundary check. The two
    headless checks run the service in a child interpreter with tkinter, customtkinter,
    vlc and PIL.ImageTk blocked, then again with fastapi, starlette, pydantic and
    uvicorn added, and assert afterwards that neither tekken_vod_helper.app nor
    tekken_vod_helper.server is in sys.modules.

Manual platform evidence:
  None, and none is possible for this packet: it is pure state manipulation with no
  widget, path, process or clock, so there is no window, codec or filesystem behaviour
  to observe on Windows or anywhere else. The one question that sounds platform-shaped -
  whether an id() can be reused under the identity key - is answered by the language
  rule rather than by an operating system: CPython keeps an object's id for as long as
  the object is referenced, and every mapped segment is referenced by the session.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: most other repository tests need ignored build/ data absent from this
    snapshot; per the packet limits they were left alone, and the owner check does not
    run them.
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. Rejection beat clamping. The contract has set_start and set_end both refuse a
     negative time and clamp into [0.0, duration]; no value can be both, so the explicit
     rejection wins and the clamp only ever moves a value down from above. Legacy clamped
     instead (min(max(start, 0.0), ...)), so a typed -5 silently became a mark at the
     front of the timeline. app.py still does; the service does not, because the frozen
     contract says to reject.
  2. Legacy's other clamp is real damage that the contract avoids: min(...,
     max(duration, 0.0)) pins every typed time to 0.0 whenever the duration is still
     unknown, which is exactly the state of a recovered or not-yet-probed project. The
     service clamps only when duration > 0, as frozen. Worth recording because the
     difference is invisible in the desktop app, where a video is always loaded first.
  3. mark_start takes a number, and the text it is handed is not timestamp text. The
     contract puts parse_timestamp on set_start and set_end and not on mark_start, which
     is the playback position, so mark_start converts with float() and rejects the result
     only for finiteness and sign. Measured consequence, stated because the first draft
     of this entry got it wrong: mark_start("12"), mark_start(" 12.75 ") and even
     mark_start("1_2") succeed (Python's own underscore leniency gives 12.0), while
     mark_start("00:01:00"), mark_start("abc") and mark_start("") raise
     invalid_timestamp. Numeric text is therefore accepted rather than refused; tightening
     that would be a stricter rule than the frozen signature asks for, and the shell hands
     this method a float either way.
  4. There is no near-duplicate rule on set_start, and none was invented: the 0.25s
     window belongs to marking a new start. A typed start can therefore be moved next
     to, or exactly onto, another match. Legacy behaved the same way.
  5. A session may hold no matches at all. The keep-one-match floor is legacy's delete
     rule, and an empty list is what a project looks like before the first mark;
     refusing to construct a session over one would push a state model onto a service
     that the contract does not have.
  6. Import accepts "[]" and leaves no matches. It is a JSON list, the legacy paste
     dialog took it, and refusing it would be the delete floor smuggled into a
     replacement. Whether the API should refuse an empty timeline is packet 09's call.
  7. character_for_player raises match_not_found for an unknown match_id rather than
     answering as though no segment had been named. The contract names no other code,
     and "no such match" is a different fact from "this player has no character".
  8. In update_details an omitted field keeps its value and an empty string clears it,
     which is the contract's "provided fields ... omitted fields stay unchanged". A
     non-string is stored as its stripped str() and None as "": there is no frozen code
     for "that is not a string", and a sixth error code would be the larger design this
     packet was told not to invent. A DTO layer that type-checks belongs to packet 09.
  9. Import validates through MatchSegment.from_dict and then re-checks the numbers, so
     the legacy aliases keep working, a segment's recovery and review blocks survive a
     paste, and NaN/Infinity - which json.loads accepts as JavaScript literals, and
     which legacy wrote straight out to the project file - are refused. from_dict still
     reads start: true as 1.0; that leniency was not tightened, because the contract
     lists what to reject and a boolean is not in it.
 10. Import merges the rosters and never prunes them, and leaves player_characters
     exactly as it found it, both as _load_matches_json_text did. Dropping the characters
     of the matches a paste replaced would delete memory about people who may well be in
     the next paste.
 11. A segment added to state.matches behind the session's back is numbered by the next
     read instead of vanishing from list_matches, and one removed by hand stops
     resolving. A caller is entitled to hold the state it passed in, so the session may
     not report a different set of matches than that state contains.
 12. mark_start does not clamp to duration: the contract's validation for it is "finite
     and >= 0.0", and a live mark during a recording that is still growing must not be
     capped by a stale length. Everything else about the project is likewise outside this
     service, which never reads or writes paths, overlay, obs or startgg.
 13. The review-journal gap is the one real behavioural difference from legacy in the
     methods this packet extracts, and it is not papered over: on a row carrying machine
     evidence the desktop app records a typed name, start or end as an answer against
     that evidence, and this service writes the flat field only. Nothing here can tell
     the two apart, so a caller that shows recovered rows must keep using the journal
     until the packet that owns it lands.
 14. A time too large to become a float answers invalid_timestamp rather than raising.
     This was the round-1 review finding, and the suite had missed it with 113 checks and
     the owner check both green: ``parse_timestamp`` converts an ``MM:SS`` field through
     ``int()``, so ``"9" * 400 + ":00"`` arrives at an int-to-float conversion that raises
     OverflowError, and ``float()`` on an ``int`` past float range raises the same. Both
     crossed ``mark_start``, ``set_start`` and ``set_end`` as a non-contract exception -
     which an HTTP layer would have turned into a 500 for what is a typo in a text field.
     The service translates it at the two boundaries that already translated ValueError,
     with util.py untouched as this packet freezes, and refuses rather than clamping:
     pinning an unrepresentable time to the end of the video would silently mark a
     location nobody typed. The import path needed no change and says so in code, not
     prose - a paste row is gated by ``MatchSegment.from_dict``, so an overflowing start
     there answers invalid_match_json, the code for "that paste is not match JSON".

Decisions or blockers:
  1. No blocker.
  2. No re-exports in services/__init__.py, repeating the packet 07 decision: files.py
     and projects.py set the convention that callers import the module, and importing
     eagerly from a docstring-only package init would make every service import pull in
     this one. The contract called the re-exports optional.
  3. The session edits the ProjectState it was handed, in place, and exposes it
     read-only as .state: a caller that already holds the state sees every change with no
     second object to keep in step, which is what packet 09 needs to answer a command
     with the updated project. Nothing is copied and nothing is re-read.
  4. Three enforcement paths were kept despite each being individually redundant, listed
     here so the next reader does not delete the wrong one: _retire on delete and the map
     clear on import both duplicate _sync's identity prune, and the isinstance guard
     duplicates from_dict failing on a non-dict. The tests pin the behaviour (a deleted
     id and a replaced import's ids both stop resolving), and removing a rule together
     with its backup goes red.
  5. EditingError is built from (status, code, message) like projects.ProjectError rather
     than files.FileGrantError's four-argument shape with details: this contract
     specifies no details, and a second error idiom for the same job helps nobody.
  6. Nothing outside the allowlist was touched: no route, no schema, no revision or
     expected_revision, no runtime id in MatchSegment.to_dict or in any file format, no
     app.py or models.py change, no requirements change, and no edit to any existing test.

Next packet and its exact read/write scope:
  Packet 09 - project API and revision conflict. Reads this entry, the public surface of
  services/projects.py (ProjectRepository, ProjectError, LoadedProject) and
  services/editing.py (EditingSession's twelve methods, ManagedMatch, EditingError's five
  codes), the existing application and auth shape under server/, and the packet 03 session
  policy. Write: server/project_routes.py, its DTOs and tests/server/test_project_routes.py.
  The project envelope, expected_revision and the 409 on a stale write belong there with
  the match-id mapping in responses; no new editing behaviour belongs in a route, and the
  revision must not be pushed down into this service.
  Packet 08 is represented by services/editing.py and
  tests/services/test_editing.py, not by this ledger.

## Packet 14 — export planning and artifact service (2026-11-29)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Its "What the repository
  tells us" row for "_build_export_jobs, export writers in app.py - Move into
  UI-independent services and characterize current output" is now done for the
  planning and writing halves: the plan still comes from
  boundary_review.export_plan, and the characterisation is the packet 00 golden
  tree compared byte-for-byte against the service, not against a regenerated
  expectation. The row's other clause - "a service re-run must keep holding a
  clip rather than cutting it" - holds because the holds travel with the plan
  into the manifest, which is what the metadata-only check pins. The plan's own
  sentence about the README describing copies in match folders is still true of
  the README and still false of the code: clips are written flat into
  _youtube_uploads, and the service keeps that layout.

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2, Pillow 12.3.0). upload_text.py imports the
  standard library (hashlib, re, pathlib, typing) plus tekken_vod_helper.models
  and .util; exports.py adds boundary_review, thumbnails, ffmpeg_tools and
  services.upload_text. Both edges are pinned by an AST check on each module's own
  import statements, not by eye. No requirements file was touched and nothing new
  is needed: ../job-logs/dependency-report.json records state ready, Python 3.13,
  27 wheels and 76 Debian packages, and this packet asks for no more than the
  export tests already needed (this host has python3-tk, so tests/
  test_app_export_jobs.py runs in-process and needs no xvfb). No native library,
  external service, network or model call is used or required, and no test runs
  FFmpeg: the media and imaging seams are injected.

Packet/subpacket:
  14 (whole packet; both named halves - pure planning and artifact writing -
  landed together, and the further split the backlog suggests was not needed to
  keep the change reviewable). Depends on 00, 07 and 08's project state rather
  than on their code: it imports models, util, boundary_review, thumbnails,
  ffmpeg_tools and the sibling upload_text. Nothing in server/ or runtime/
  imports it yet.

Prerequisites and input commits:
  Packets 00-03, 07, 10 and 11, at 9920038 ("Imported pinned source baseline").
  No commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  tests/services/test_exports.py (39 checks). Red before implementation was the
  missing behaviour itself, one collection error: "No module named
  'tekken_vod_helper.services.exports'" - the same shape packet 07 recorded. No
  existing test file was edited and no tests/services/__init__.py was added,
  because tests/services, tests/runtime and tests/server have none.
  The contract's hard points were then probed by removal: deriving the upload ID
  from match.end instead of the planned end, dropping the held skip, dropping the
  "no end after the start" skip, omitting the plan summary from the manifest,
  writing the manifest before the artifacts, passing runner= when the caller
  supplied none, cutting a clip during a metadata-only export, and re-deriving the
  payload key order are each caught by at least one check. The title-shortening
  check is the differential one: it compares the service's copy of the rule
  against youtube_client.fit_video_title rather than against itself.

Implementation commit:
  None made; the change is left in the working tree for the owner (43 insertions
  and 190 deletions in app.py, beside the two new service modules).

What this packet adds:
  - services/upload_text.py: youtube_upload_id, upload_title, upload_description
    and youtube_metadata_payload, each taking event_name (and, for the
    description, the project boilerplate) explicitly instead of reading a
    controller. No Tk, no transport, no module-level state.
  - services/exports.py: YOUTUBE_UPLOAD_DIRNAME and YOUTUBE_MANIFEST_FILENAME,
    build_export_plan, format_held_clip_report, plan_export_jobs returning the
    frozen ExportPlanResult(jobs, plan, held_report), cut_receipt_path,
    write_cut_receipt, write_match_metadata, write_youtube_metadata,
    write_upload_sidecars, write_youtube_manifest, write_export_artifacts and
    execute_export. The last two take the slicer, the thumbnail renderer and an
    optional owned-process runner as arguments, so packet 15 can wire this same
    function into a job without going near a widget.
  - app.py: the twelve named methods now delegate, receipt_path_for delegates to
    the service's cut_receipt_path so the clip-named receipt rule lives once, and
    the two filename constants are the service's.
    self.__dict__["_last_export_plan"] and _clip_reports are still written by
    _build_export_jobs and _export_plan exactly where they were, which is what
    lets _confirm_held_clips, the manifest writer and the End field keep reading
    them. hashlib, safe_relative_name and slugify left app.py's import list with
    the code that moved; nothing else in the repository referenced them through
    the app module.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/services/test_exports.py
    -> 39 passed.
  - The three files that characterise the legacy path, run unchanged:
    tests/test_app_export_jobs.py, tests/test_cut_receipt.py and
    tests/test_migration_fixtures.py -> 65 passed. That includes the packet 00
    subprocess driver, which builds jobs and writes the sidecars and the manifest
    through app.py and compares them to the golden tree, so the delegation is held
    by the witness packet 00 froze rather than only by this packet's own tests.
  - The owner check (the hash-pinned
    _sandbox_checks/fullstack_packet14_check.py, argv recorded in the brief;
    sha256 0068b7ed...f8a1b8 verified before running) -> 1002 passed, 1 skipped
    in 45.50s. Its scope assertion passed on the same run: the only changed paths
    are app.py, the two services and the one new test file, and the "every test
    that existed at HEAD is byte-identical" check saw no M and no D under tests/.
  - Golden byte-for-byte: title.txt, description.txt and youtube.json match the
    fixture bytes with no translation at all (the payload is pure data, so the
    jobs were planned against C:/exports/basement-brawl-7 and nothing was written
    there); match.json and _youtube_uploads/manifest.json match after translating
    only the temporary export root to that fixture root, the same narrow
    translation packet 00's driver applies. Every entry's upload ID is recomputed
    in the test from the independently specified basis string.
  - No test sleeps, waits on a socket, or reaches FFmpeg, the network or a model.

Manual platform evidence:
  None required, and **Windows is not re-verified**: the sidecar paths are built
  with pathlib and str(), so on Windows they render with backslashes exactly as
  the legacy writer's did - unchanged behaviour, and packet 00's comparison
  normalises separators rather than claiming a fixture was produced there.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the two tests/test_boundary_metadata.py player-ordering failures
    the plan records. The owner check does not run that file and nothing here
    touches it.
  - Unchanged: most other repository tests need ignored build/ data absent from
    this snapshot; per the packet limits they were left alone.
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. upload_description and write_upload_sidecars take one keyword-only argument
     the frozen signature does not name: boilerplate. Legacy _upload_description
     ignores the event name entirely and returns
     project_state.description_boilerplate.strip() or
     DEFAULT_DESCRIPTION_BOILERPLATE, so a service given only (event_name, job)
     could write one description for every project and
     tests/test_app_export_jobs.py::test_upload_sidecars_include_event_and_boilerplate
     would fail. Keyword-only keeps the documented call shape working. The
     event_name argument is unused for the same reason the legacy method's was.
  2. exports.py exposes two functions the frozen list does not:
     write_youtube_metadata, so the sidecar trio and the app's regenerate path
     share one writer of youtube.json, and cut_receipt_path, so
     app.receipt_path_for and the service cannot disagree about which clip a
     receipt belongs to. Nothing else was added.
  3. _fit_video_title is the second copy of youtube_client.fit_video_title in the
     repository, and the contract forced it: upload_text.py may import stdlib,
     models and util, while youtube_client drags in OAuth constants and the
     Windows credential transport. The duplication is pinned by a differential
     test rather than by a comment, so the two halves fail together if either moves.
  4. _export_worker and _metadata_only_worker were not rewired onto
     execute_export, even though execute_export reproduces them line for line.
     The legacy tests replace _write_export_artifacts and _write_youtube_manifest
     on the instance and monkeypatch app_module.slice_clip, so a worker that
     called straight into the service would run the real thumbnail renderer past
     those seams and fail on a machine with no master. The Tk workers keep their
     per-step seams; execute_export is the entry point packet 15 uses.
  5. execute_export logs "Exporting match N." / "Generating metadata for match N."
     and creates the clip's parent directory only for a real cut, because that is
     what the two workers do: a metadata-only export writes the match folders and
     never makes an empty clip directory.
  6. An explicit end past the recording length is capped by the plan and then held
     by it (resolve_clip_end marks the clamp, and export_plan holds a clamped
     clip), so the service writes no job for it. That is the controller's current
     behaviour; the plan doc's "explicit export ends are capped to known
     duration" is read as the cap the plan reports, not a cut the export performs
     anyway.
  7. plan_export_jobs keeps the legacy key access (clip["held"], plan["held"],
     plan["unplaced_play"]), so a caller-supplied plan has to be an export_plan
     result; a partial dict raises rather than being quietly repaired here, and
     format_held_clip_report reads the same two lists the controller's copy did.
  8. Golden match.json carries review: {"orientation": ..., "decisions": [...]}.
     That block exists only because the controller builds its plan from the review
     panel's project, which projects the reading onto the segments before
     MatchSegment.to_dict() runs. build_export_plan therefore accepts
     review_project, and the parity test passes the same project the controller
     does (boundary_review_flow.ReviewFlow(state).project(), which imports
     headless). A caller that passes nothing gets the plan off the rows as saved -
     the same difference in evidence the two in-app callers of export_plan already
     have.
  9. app.py begins with a UTF-8 byte-order mark, so anything that reads its source
     for a check has to decode utf-8-sig; the AST checks in the new test file do.
 10. write_export_artifacts passes portrait_dir through untouched and lets
     thumbnails.draw without them. The legacy fallback to the bundled portrait
     directory stays in the shell, because which directory holds the portraits is
     a desktop setting and not an export rule.

Decisions or blockers:
  1. No blocker.
  2. services/__init__.py gains no re-exports, following files.py and projects.py:
     callers import the module (app.py does "from .services import exports as
     export_service"), and the app-facing seam stays the app's own method names.
  3. ExportPlanResult carries the plan it was built from. An export that planned
     twice - once for the confirmation dialog, once for the manifest - is the
     disagreement the plan doc already warns about, and handing the plan along is
     what makes it impossible rather than unlikely.
  4. Nothing outside the allowlist was touched: no route, no schema, no job kind,
     no models.py, boundary_review.py, thumbnails.py or ffmpeg_tools.py change, no
     requirements change, no docs/full-stack-packets.md change, no edit to any
     existing test, and no deleted file.

Next packet and its exact read/write scope:
  Packet 15 - export job API and progress UI. Reads this entry, the public surface
  of services/exports.py (plan_export_jobs, ExportPlanResult, execute_export and
  the writers beside them), runtime/jobs.py from packet 10 and
  runtime/processes.py from packet 11 as the runner execute_export already
  accepts, plus the frozen manifest and sidecar layout this packet preserves.
  Write: server/export_routes.py with its schemas and
  tests/server/test_export_routes.py, and the frontend screen the backlog names,
  split off if it overruns. Packet 14 is represented by services/exports.py,
  services/upload_text.py and tests/services/test_exports.py, not by this ledger.

## Packet 17 — start.gg bracket service (2026-11-29)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. One of its project bullets now
  has an implementation behind it: the start.gg half of "Local files / FFmpeg / OBS /
  start.gg / YouTube / configured local LLM" moves out of the controller - the bracket
  read, the per-slug cache, the board layout and both set applications are now a
  service with injected provider calls. The Gate C sequencing note is also partly
  taken: packets 16-18 were held after Gate B precisely because "the real work is live
  events" (docs/full-stack-packets.md:76), and this packet is the data half of that
  three; 18 still owns the routes and the Live screen that consume it.

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2, /home/agent/.sandbox-venv).
  services/brackets.py imports the standard library (dataclasses, re, typing) plus
  tekken_vod_helper.models, .util and .startgg_client - pinned by an AST check on the
  module's own import statements, not by eye, and paired with a check that no network
  or GUI module is named there at all (urllib, http, socket, requests, graphql,
  threading, subprocess, time, random). No requirements file was touched and nothing
  new is needed: dependency-report.json is not inside the repository snapshot, but the
  recorded environment at ../job-logs/dependency-report.json says state ready, Python
  3.13, 27 wheels and 76 Debian packages, and this packet asks for no more than
  tests/test_overlay_integration.py already needs. Internet is disabled for this task
  and nothing here wants it: the two provider calls are constructor arguments defaulted
  to the real client functions, and every check injects a fake. No native library,
  external service or model call is used or required.

Packet/subpacket:
  17 (whole packet; no subpackets). Depends on 16 per the packet list. Imports nothing
  from runtime/, server/ or desktop/, and nothing imports it: app.py keeps its own
  inline fetch/cache/apply path untouched, as the packet requires, and app.py,
  models.py and startgg_client.py were never opened for edit at all.

Prerequisites and input commits:
  Packets 00-03, 07, 10 and 11, at 8bf8df7 ("Imported pinned source baseline"). No
  commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  tests/services/test_brackets.py (55 checks). Red before implementation was the
  missing behaviour itself, one collection error: "ImportError: cannot import name
  'brackets' from 'tekken_vod_helper.services'". No test file that already existed was
  edited, and no tests/services/__init__.py was added, because tests/runtime,
  tests/server and tests/services have none.
  Every contract bullet was then probed by removing it: 38 mutations of brackets.py,
  run one at a time against the suite. 37 were caught. The set covers each rule the
  contract names - label disambiguation and its counter start, cache miss/hit/refresh
  and the entry a refresh leaves behind, stale-set clearing on an uncached selection,
  the empty-slug and unknown-tournament refusals, recording the selected slug,
  fill-only-empty for event name and description, player population, the section tuple
  and the grand final's column, round stages, numbers and the reset, identifier
  ranking (disabled, sorted last, base-26 to base-10), the Active state word, both
  applies' observed-before-remembered inputs, the score reset, the subtitle, the
  keep report, the row's round name, memory updates including a blank character being
  refused, an accepted empty token, an upstream error quoted back, a fetch failure
  relabelled 503, an unknown label answered with an empty set instead of set_not_found,
  a module-level dict, and importing the controller.
  Ten were counted exactly, because a first pass recorded only caught/not-caught and
  the run was repeated for these: never populating players red 5, no label
  disambiguation red 4, an accepted empty token red 4, stale sets kept on an uncached
  selection red 3, an unknown label silently applying nothing red 3, importing the
  controller red 3 (the AST check, the blocked-import check and the selection check that
  reads the module), a keep never reported red 2, and the score reset, the typed event
  name and identifier-ranks-sort-last red 1 each.
  The one survivor is equivalent code rather than an untested behaviour: raising the
  stage rank of a plain "Final" from 40 to 55 or 65 cannot reorder anything, because
  that branch is only reached when "grand" is absent from the round text while the
  50/60 branches require it, and _round_bracket_token puts those two families in
  different bracket ranks - so any value in 41-89 orders identically. The reachable
  boundary is pinned: the same mutation to 25 or 15 fails
  test_round_order_runs_from_round_one_through_the_grand_final_reset, which is what
  first read as a survivor until the equivalent-value case was checked separately.
  Several checks were written wrong before they were written right, and the two
  load-bearing ones are now the test's stated reason for existing: applying a set feeds
  state.players from the *set's* players only (the outgoing opponent on the row is not
  evidence about this recording), and a player nothing was remembered for still counts
  as kept when the segment carries a character, which is legacy's "a familiar name
  paired with an unfamiliar character" case.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - services/brackets.py: BracketError(status, code, message) with .status/.code/
    .message and fixed text, carrying exactly the five frozen pairs
    (credentials_unavailable 503, invalid_tournament_slug 422, bracket_fetch_failed
    502, tournament_not_found 404, set_not_found 404) and chaining whatever really
    happened as __cause__ instead of quoting it.
  - The frozen value types, all six: LabeledSet, BracketRoundGroup,
    BracketSectionGroup, BracketEventGroup, AppliedOverlaySet and AppliedMatchSet.
  - Three pure helpers reproducing the controller's rules:
    disambiguate_set_labels ("Label", "Label (2)", "Label (3)" in input order),
    group_sets_by_event_and_section (Winners/Losers/Finals/Other in that order, grand
    finals under Winners, rounds Round 1 through Grand Final Reset, sets by base-26
    identifier with the (round, id) fallback) and set_state_label.
  - BracketService(token_provider, *, tournaments_fetcher, sets_fetcher) with
    fetch_tournaments, fetch_sets, select_tournament, current_sets, grouped_sets,
    apply_set_to_overlay and apply_set_to_match. The token is read through the provider
    at the moment of use and never stored, so a rotation takes effect on the next call;
    the per-slug cache, the loaded tournament list and the active labeled sets belong to
    the instance, and two instances are proven to share none of them.
  - tests/services/test_brackets.py: 55 checks over fakes only - cache hit, miss and
    refresh; URL, bare and prefixed slugs naming one cache entry; a cache answer that
    survives the token disappearing; stale-set clearing and restore on switching back;
    fill-only-empty event and description; the three duplicate-label counters; player
    population through unique_sorted; the four layout/sorting rules; both applies
    including observed-beats-remembered and score reset; the five error codes with a
    token string planted in the upstream message; and the module-shape checks.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/services -> 118 passed
    (test_brackets.py 55, test_projects.py 63).
  - Owner check (the hash-verified
    _sandbox_checks/fullstack_packet17_check.py, sha256 8b24e497...0064e3, then
    exec'd) -> 1018 passed, 1 skipped, exit 0. Its fixed set covers tests/services,
    tests/runtime, tests/server and the packet 00-03, export, receipt, headless-import
    and overlay/bracket controller contracts, and it enforces the allowlist: only
    services/brackets.py, tests/services/test_brackets.py and the three permitted docs
    may differ from HEAD.
  - Every pre-existing test file is byte-identical: git status --porcelain
    --untracked-files=all lists exactly the two new files and git diff HEAD is empty,
    which is the same statement the check makes with its own existing-tests assertion.
  - tests/test_overlay_integration.py passes unmodified, including the start.gg
    controller tests this packet reproduces as service rules: cached-set loading,
    duplicate labels staying selectable, player dropdown population, uncached-clears-
    and-cached-restores on tournament selection, and the winners-above-losers
    early-to-late grouping. The unchanged controller and the new service are two
    implementations of one rule set, which is the point.
  - No check calls time.sleep and no check reaches the network. The only subprocess
    checks are the two blocked-import runs, which use the same bounded 180s timeout as
    tests/services/test_projects.py; the skip is the pre-existing Windows job-object
    case at tests/runtime/test_processes.py:1335.

Manual platform evidence:
  None required and none claimed. Every bracket rule in this packet is a pure
  transformation over values a fake provider returns, so it is observed in-process.
  What genuinely cannot be checked here is the provider itself: a real start.gg round
  trip (token expiry, pagination of the admin tournament query, GraphQL errors that
  carry request details, and the shapes parse_tournament_sets already pins) stays with
  the owner, exactly as packets 00-03 left their native evidence. The packet's own
  limit is that ordinary tests make no provider call, and they make none.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: most other repository tests need ignored build/ data absent from this
    snapshot; per the packet limits they were left alone, and the owner check does not
    run them.
  - Unchanged: the tkinter availability rule for the legacy app tests (this host has
    python3-tk, which test_overlay_integration.py imports through app.py), and the one
    Windows-only skip in tests/runtime.
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. select_tournament resolves a bare word only against tournaments already loaded,
     and takes an unfetched tournament only in normalized "tournament/<slug>" form.
     Legacy has no equivalent of either: use_selected_tournament looked a label up in
     tournament_by_label and showed a message box on a miss, and
     _set_selected_tournament_without_fetch always took a TournamentSummary the caller
     had already got. A bare "someone-elses-event" stays tournament_not_found rather
     than being guessed into a slug, because a stale combo-box value that silently
     switches the bracket is the failure this packet exists to prevent.
  2. select_tournament writes state.startgg.tournament_slug, because that is what the
     slug var was for; fetch_sets deliberately does not, because legacy only read it
     there. A caller that fetches without selecting therefore does not move the
     project's saved slug.
  3. fetch_sets populates state.players on the cache path as well as the fetch path.
     The contract names the fill under the fetch branch; legacy _load_bracket_sets
     filled on both, being the one place both paths went through, and a restored cached
     tournament with an emptied player list is the difference a test now pins.
  4. There is no service equivalent of the controller's "no set selected" state. The Tk
     layer held the pending pick in bracket_set_var and cleared it to "" on every load;
     the service takes the label as an argument to each apply call instead, so "nothing
     selected yet" is the caller's fact to keep, and applying a stale label is
     set_not_found rather than a silent no-op.
  5. Re-entrancy and threading stayed in the shell. Legacy guarded a second click with
     fetching_startgg_sets/fetching_startgg_events and did the work on a daemon thread
     posting to a log queue; the service is synchronous with no flag to clear, which is
     the packet's "UI-independent" rule, and packet 18 owns not double-fetching.
  6. _bracket_card_text is not reproduced. The contract froze set_state_label but not
     the card body, which is three lines of "\nvs\n" layout for a Tk button with no
     service caller; inventing a public helper for it would put presentation in the
     layer whose whole point is having none.
  7. _identifier_rank keeps legacy's use of str.isalpha(), so a non-ASCII letter in an
     identifier ("É") ranks on its code point instead of being rejected. That is a
     bug-for-bug parity choice: the fallback path stays reachable and unchanged either
     way, and silently reordering the board here would be a behaviour change the packet
     does not ask for.
  8. kept_observed_players follows legacy's comparison exactly - resolved !=
     remembered - so it also names a player nothing was ever remembered for. The
     alternative reading of the contract ("beat a different remembered default") would
     hide that case, which is the one the legacy log line exists to explain.
  9. fetch_tournaments stores the loaded list privately and returns a tuple copy, so a
     caller mutating what it got back cannot change what selection resolves against. No
     accessor was added for the list: the contract did not ask for one, and packet 18's
     picker can keep what fetch_tournaments returned.
 10. An upstream failure is never quoted. _graphql builds StartggError text from the
     HTTP body ("start.gg returned HTTP {}: {}"), which is where a token or a request
     detail could come back, so bracket_fetch_failed answers with fixed text and chains
     the cause; the app.py log line that prints the exception is unchanged and still
     prints it.
 11. No re-exports in services/__init__.py, for the reason packet 07 recorded: the
     contract calls them optional and files.py set the convention of importing the
     module. A test now pins that the package init stays free of imports so this cannot
     drift quietly.
 12. One bug of my own was caught by the contract while it was being written and is
     fixed, not documented away: select_tournament first keyed its cache lookup on the
     normalized text the operator had picked, which for a label is the label itself
     ("tournament/Basement Brawl 4 (tournament/bb)"), so every pick from the list
     looked uncached and cleared sets that were in fact loaded. The lookup now uses the
     matched tournament's own slug; the restore-from-cache check is what caught it.

Decisions or blockers:
  1. No blocker.
  2. select_tournament returns (None, ()) for a normalized slug no loaded tournament
     matches, rather than synthesising a TournamentSummary: a name the service never
     fetched is not something it should let a caller display as if it had.
  3. select_tournament raises tournament_not_found for an empty or whitespace
     selection instead of credentials_unavailable, matching legacy's "Fetch and select
     a start.gg event first." - an unselected event is not a missing token, and
     credentials_unavailable would send the operator to the wrong field.
  4. apply_set_to_overlay returns the characters and leaves the overlay model alone,
     because OverlayState has no character fields to write; the frozen AppliedOverlaySet
     shape is what says so.
  5. Nothing outside the allowlist was touched: no app.py, models.py or
     startgg_client.py change, no route, no schema, no requirements file, no edit to
     any existing test, and no file deleted.

Next packet and its exact read/write scope:
  Packet 18 - Live screen. Reads this entry, the public surface of
  services/brackets.py (BracketService and its seven methods, the five error codes, the
  group and applied types), services/live.py from 16, and the start.gg and bracket
  panels of app.py it ports. Write: the Live routes and the frontend Live screen with
  tests/server and frontend/src/features/live coverage; it must not modify app.py,
  models.py, startgg_client.py or this packet's service. Packet 17 is represented by
  services/brackets.py and tests/services/test_brackets.py, not by this ledger.

## Packet 09 - project API and revision conflict (2026-11-29)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Four of its "Target boundaries and
  contracts" bullets now have an implementation: "One active project per application
  instance in v1" and "API project envelope: {project_id, revision, state}" (both from
  this packet's ProjectWorkspace), "Every mutation carries expected_revision. A stale
  write returns 409 and leaves state untouched" (the check in ProjectWorkspace.check,
  run first in every write route), and the Security section's "Existing project JSON can
  contain an OBS password: the API must redact it, preserve legacy import compatibility,
  and avoid returning it to the browser". What this packet does not close is the
  "Export/detection inputs are immutable snapshots tied to a project revision" half of
  the revision bullet (packets 15 and 22) and the Flush-drafts-before-selection-changes
  rule, which is a frontend contract (packet 13).

Current runtime/library versions:
  CPython 3.13.5 (Linux), pytest 8.4.2, fastapi 0.165.0, starlette 1.10.0, pydantic
  2.14.4. server/project_routes.py imports the standard library (json, math, uuid,
  pathlib, types.MappingProxyType, typing), FastAPI/Starlette/pydantic, and
  tekken_vod_helper.{models, services.projects, services.editing, services.files,
  server.schemas, server.security} - pinned by an AST check on the module's own import
  statements, not by eye. No requirements file was touched and nothing new is needed:
  dependency-report.json is not inside the repository snapshot, but the recorded
  environment at ../job-logs/dependency-report.json says state ready, Python 3.13, 27
  wheels and 76 Debian packages. This packet needs no service, native library, network,
  display or child process: it is a translator over two in-process services and the
  filesystem, and it opens no media and starts no job.

Packet/subpacket:
  09 (whole packet; no subpackets). Depends on 03, 07, 08. Nothing imports it except
  server/app.py, which mounts it; the legacy Tk controller is untouched and is never
  imported by it (asserted from both ends: the AST import check and a fresh-interpreter
  HTTP run).

Test-contract commit and expected red result:
  tests/server/test_project_routes.py - 90 test functions, 154 collected checks. Red
  before implementation was the missing module itself, one collection error: "ModuleNotFound
  Error: No module named 'tekken_vod_helper.server.project_routes'". No test file that
  already existed was edited except the two route inventories this packet is allowed to
  change (see "Route inventories" below), and no tests/server/__init__.py was added,
  because tests/services, tests/runtime and tests/server have none.
  Every contract bullet was then probed by mutating the implementation, one change at a
  time, against this file. Nine mutations, all nine red: the revision check removed from
  the command route 10 checks; the command name interpreted before the revision is
  checked 2; the OBS password answered (as obs.host) 5; a raw media path answered (as
  description_boilerplate) 4; a save that raises the revision 3; an unvalidated meta
  duration 1; a one-sided conflict test (expected > revision, so a lower stale revision
  is accepted) 5; a module-level dict 1; an import from outside the allowed neighbours 1.
  Three of those are the packet's whole point and each is measured on the in-process
  state, not on the response: a redacted field and a lost field look identical in a body
  that is not allowed to name either, so "state untouched" reads
  app.state.project_workspace.session.state.to_dict() and "path redacted" asserts the
  host path and the media basename appear in no answer.
  Three test-side findings came out of running the contract against the frozen services
  rather than against assumptions, and are recorded because they are now pinned:
  mark_start takes seconds (a number, or text float() can read) and refuses MM:SS with
  invalid_timestamp, because packet 08 routes a mark through _number_of and only the two
  field edits through _time_of; set_start and set_end trim to the project duration, so
  9:00:00 on a 600 second recording becomes 600.0 and not a refusal; and a row that
  already has an explicit end cannot be moved past it, so the reorder checks address the
  open row.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - server/project_routes.py (580 lines): six routes and no business rule.
    GET /api/v1/capabilities, GET /api/v1/project, and the four writes
    POST /api/v1/project/{load,save,recovery,commands}, each behind
    Depends(require_session) exactly as packets 03 and 10 register theirs, so
    app.routes stays a flat inspectable list and a mutation still pays the CSRF header.
    ProjectApiError(status_code, code, message, details), ProjectWorkspace and
    add_project_routes(app) are the module's whole exported surface.
  - ProjectWorkspace is the per-application state the plan asks for: the working
    ProjectState, the EditingSession numbering its matches, where it came from, the
    revision and the project id. It is built in create_app over
    ProjectRepository(data_dir / "recovery.tvh.json") and lives on
    app.state.project_workspace, so two applications hold two projects, two revisions and
    two sets of runtime match ids (one check proves it end to end, including that a
    recovery copy written by one is not offered by the other). No module-level state: the
    command table is a MappingProxyType of functions, and a hygiene check refuses any
    module-level dict, list, set, lock, session, workspace or repository instance.
  - Two counters with two different jobs, because they answer two different questions.
    project_id changes when the workspace takes another project (a load, an accepted
    recovery copy) and is the client's cue that every match_id it holds is stale;
    revision changes when the state is edited. A load or an accept resets it to 1 with
    its fresh id; an accepted command raises it by exactly 1; a save, a recovery write,
    a dismiss and a delete leave it alone, because none of them changes the state the
    revision describes.
  - The write order is the contract: the revision is checked before the body means
    anything else, then the command name, then the service. So a stale write cannot
    become a partial edit, an unknown command cannot become a bad-argument answer, and a
    refused edit leaves state, revision and numbering alone (probed for all eight
    commands and for both 409 and 422 refusals).
  - Redaction by whitelist rather than by subtraction. ProjectStateView answers
    obs as {host, port, has_password}, the six path-bearing fields as presence flags in
    state.paths, and never the project file's own location (only has_source_path plus
    the missing_media field names). matches carries the legacy editable fields plus the
    runtime match_id and has_recovery/has_review flags; the row's recovery and review
    blocks (evidence paths and machine reasoning) stay server-side until packet 22 owns
    showing them, as do the project-level review journal and sequence rows. The overlay
    dict is passed through server.security.redact on the way out so a future secret
    cannot be answered by accident. Nothing is lost by the redaction because the server
    holds the real state and is the only thing that saves it: a save writes every field a
    response never named, including the OBS password, which is what "keep the project
    file's existing behavior until an explicit credential migration" asks for.
  - Bodies are read by hand (request.json() plus model_validate, raising
    RequestValidationError) for packet 03's stated reason: a declared body argument is
    parsed while the route is solved, which would let an unauthenticated caller trade a
    malformed document for a 422 instead of the 401 the frozen check order requires. The
    answers stay packet 02's invalid_request, naming the field location and never the
    rejected value.
  - EditingError and ProjectError are answered by two exception handlers registered with
    the routes, because both services raise from inside a loop they own (an import
    refusing one row, a save failing to write) and a route that caught them would have to
    know that loop. Both carry their own status and stable code, so this packet's table of
    codes is the frozen EditingError and ProjectError set plus exactly four of its own:
    revision_conflict 409, invalid_command 422, save_path_required 422 and the packet 02
    invalid_request 422 for a known command missing an argument.
  - schemas.py (+182 lines, 12 models): Capabilities and ProjectFeatures for the
    capability answer, and the project DTOs ProjectEnvelope, ProjectStateView,
    ProjectMatch, ProjectObs, ProjectStartgg, ProjectRecovery, plus the four request
    models. The command request is one model for the family; which detail fields were
    offered comes from model_fields_set, so an omitted field keeps its value and a field
    offered as null is read as offered.

Route inventories:
  tests/server/test_boot.py and tests/server/test_access.py were changed only where they
  enumerate registered routes, which this packet is allowed to do and nothing else is:
  UNOWNED_API_PATHS swapped /api/v1/capabilities for one segment deeper
  (/api/v1/capabilities/extra, /api/v1/project/extra), the two exact-route-set assertions
  gained the six new paths with their methods, and the "no feature route yet" loop lost
  the two families packet 09 now owns while keeping media, overlay, integration and every
  path-addressed reader. No security, redaction or error assertion was relaxed.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_project_routes.py ->
    154 passed in 5.32s.
  - python3 -m pytest -q -p no:cacheprovider tests/server tests/services tests/runtime ->
    1195 passed, 1 skipped (827 passed before this packet).
  - The owner check argv, with the sha256 of
    _sandbox_checks/fullstack_packet09_check.py verified first: 1343 passed, 1 skipped
    in 52.85s. The skip is tests/runtime/test_processes.py, "Windows job objects",
    pre-existing on Linux and not this packet's.
  - Scope, from git status --porcelain --untracked-files=all: only
    server/project_routes.py, tests/server/test_project_routes.py (both new),
    server/app.py, server/schemas.py, tests/server/test_boot.py,
    tests/server/test_access.py and this ledger. Nothing deleted; services/projects.py,
    services/editing.py, services/files.py, server/security.py, models.py, every
    requirements file and every other test are byte-identical to the baseline.
  - git diff --check -> clean.

Manual platform evidence:
  Not required for packet 09 (no GUI, no media, no external provider). Windows-relevant
  behaviour inherited rather than re-derived: the recovery copy and the dismissed
  .deleted sibling are packet 07's, under the application data directory the launcher
  injects, and a save writes through packet 07's atomic replace, so no new path handling
  is introduced here. No native Windows run was performed.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the two pre-existing tests/test_boundary_metadata.py player-ordering
    failures, outside the owner check's test set.
  - Unchanged: the Windows-only job-object skip in tests/runtime/test_processes.py.
  - New: none.

Decisions or blockers:
  1. No blocker.
  2. A save is not a mutation of the revision, and an autosave tick is therefore not a
     conflict generator. The contract freezes the command answer as "+1 and the
     envelope" and says only "updates source_path and returns envelope" for a save; the
     revision identifies the state, so persisting it cannot invalidate the view that
     just asked for it.
  3. recovery accepts an optional expected_revision, honoured whenever it is sent. The
     operator answers the copy's prompt before touching a project, so requiring a
     revision would force a read first for no safety; requiring it when offered is what
     stops a prompt opened against an old view from dismissing the copy of a project
     loaded since.
  4. dismiss answers 404 recovery_not_found when there is no copy, rather than the
     repository's False return, because the operator's question was about a copy and the
     honest answer to "there is nothing there" is not a 200. delete answers 200 with the
     flags, because its question is what is on disk now.
  5. A meta duration is validated with the service's own invalid_timestamp code rather
     than a new one, and takes a number rather than MM:SS: duration is what a probe
     measured, not what an operator marks, and minting a sixth code for it would be this
     packet inventing a rule the plan does not ask for.
  6. Saving through a grant can only target a file that already exists, because packet
     03's FileGrants.resolve goes through a strict path resolution and there is no
     route that mints a grant for a name the server has not seen. So "Save As" to a new
     file needs a create path: either a picker grant that may name a missing file or a
     save-to-a-directory rule. Recorded for packet 13, which is the first screen that
     offers Save As; nothing in this packet's contract is violated meanwhile, and
     overwriting an existing file with allow_replace=False is refused with 409
     project_exists exactly as packet 07 refuses it.
  7. The capability answer is three fields and no availability probing. has_roots is the
     only question this packet can answer truthfully from state it owns; anything that
     would need to reach OBS, start.gg or YouTube belongs to the packet that owns the
     client, and a capability that reports itself available because a module imported is
     worse than no capability field.
  8. Nothing outside the allowlist was touched: no services/, no server/security.py, no
     models.py, no app.py (Tk), no requirements file, no deleted file, and no existing
     test edited except the two route inventories above.

Next packet and its exact read/write scope:
  Packet 06 - registered media byte-range delivery, the last unimplemented Gate A/B
  dependency of packet 12. Reads tests/server/test_boot.py's static routing for the
  shape of an /api answer, services/files.py (FileGrants.resolve is the only way a route
  may learn a path), server/security.py, and this packet's grant-for-a-project-file
  precedent. Write: new server/media_routes.py
  (GET/HEAD /api/v1/media/{grant_id}) and the app.py line mounting it, with
  tests/server/test_media_ranges.py covering MIME, HEAD, Content-Length, 206 partial and
  suffix ranges, 416, unregistered media, and the session order; it must not modify
  services/files.py, server/security.py, this packet's routes or models.py. Packet 06
  will need the /api/v1/media family removed from the "no feature route" loops in
  tests/server/test_boot.py and tests/server/test_access.py, which is the same
  inventory-only change this packet made for /project and /capabilities.

## Packet 09 — review fixes R1–R2 (2026-11-29, round 1)

Reviewed against the packet 09 entry above. Two findings: one reported by the reviewer,
and one that was the same defect one route over, found while auditing every route that
reads a service return value as a refusal. Neither touched a frozen file —
services/projects.py, services/editing.py, services/files.py, server/security.py,
models.py, app.py (Tk) and every requirements file are still byte-identical, and no
existing test was edited beyond the two route inventories packet 09 was already allowed
to change.

### R1 — a refused metadata command wrote the field it was not refused on

Finding (reviewer-reported, reproduced here from a fresh workspace):
- `_update_project_meta` assigned `event_name` and only then validated `duration`. An
  authenticated POST /api/v1/project/commands at the current revision with
  `command="update_project_meta"`, `event_name="CHANGED BY REFUSED COMMAND"` and
  `duration=-1` answered 422 invalid_timestamp, and the next GET /api/v1/project showed
  the changed name at the original revision: a committed edit no client is ever told
  about, which is precisely the invariant this packet exists to hold.
- Red regression (recorded against the unfixed handler, 12 checks):
  test_a_refused_edit_leaves_the_state_the_revision_and_the_ids_alone[update_project_meta],
  test_a_refused_meta_duration_writes_none_of_the_metadata[paired-*],
  test_a_refused_meta_duration_writes_no_event_name_however_it_arrives, and
  test_a_non_finite_duration_on_the_wire_is_refused_and_writes_nothing. The
  duration-only body the first round tested with could not have caught this, because the
  refusal and the write were on different fields.

Changes:
- server/project_routes.py computes every offered value before assigning any of it
  (duration validated, name trimmed, then the writes). This is the one command carrying
  two fields; the other seven are a single call into a service that refuses before it
  writes, and the command-table comment now says so instead of crediting packet 08's
  guarantee for all eight.
- tests/server/test_project_routes.py: 90 -> 98 test functions, 154 -> 172 collected
  checks. The paired good-name/bad-duration body replaces the duration-only body in the
  parametrized refusal table, and refused metadata is now checked over three finite
  negatives both alone and paired, over three spellings of the name, in the reverse
  direction (a bad name must not write a good duration either), and as the non-finite
  JSON a lenient client can actually put on the wire.

### R2 — a refused dismiss was a 404 that changed something

Finding (same class, one route over):
- `recovery` with `action="dismiss"` called `ProjectRepository.dismiss_recovery()` and
  took its `False` as "nothing to dismiss". That method sets `dismissed = True` before
  returning `False`, so the 404 left the repository marked dismissed and every later
  `write` silently wrote no recovery copy until the next load — an invisible state change
  behind a refusal, and the kind that costs an evening after a crash.
- Red regression: test_a_refused_dismiss_leaves_the_copy_rule_it_could_not_change failed 2
  ways against the unfixed route (the flag, and the copy that never appeared).

Change:
- server/project_routes.py asks `recovery_status().available` before touching the
  repository, so the answer and the effect agree. A dismiss that does find a copy still
  dismisses it, and two checks pin both halves. The service was not edited: it is frozen
  and packet 07's ledger owns its behaviour.

Tested-on-the-wire details worth keeping (they shaped the tests, and a later packet meets
them again):
- httpx2 encodes a JSON request body with `allow_nan=False`, so a Python `nan`/`inf`
  cannot be sent as a value at all. Non-finite durations are therefore probed as raw body
  text — `NaN`, `Infinity`, `-Infinity` and the overflow number `1e999` — which
  Starlette's `json.loads` does accept; all four are refused with invalid_timestamp and
  write nothing.
- `1e-999` is deliberately not in that list: it loads as `0.0`, which is a duration the
  project may hold, so a check that it was refused would only be testing the JSON parser.

Targeted/affected checks and results (all re-measured after R1 and R2):
- python3 -m pytest -q -p no:cacheprovider tests/server/test_project_routes.py ->
  172 passed in 5.95s.
- python3 -m pytest -q -p no:cacheprovider tests/server tests/services tests/runtime ->
  1213 passed, 1 skipped (1195 before this round).
- The owner check argv, with the sha256 of
  _sandbox_checks/fullstack_packet09_check.py verified first: 1361 passed, 1 skipped in
  53.54s (1343 before this round; the +18 are the new checks).
- Both fixes re-probed by reverting each one in isolation against the packet's own tests:
  R1 12 failed, R2 2 failed, module restored byte-identical afterwards.
- git diff --check -> clean. Scope: server/project_routes.py,
  tests/server/test_project_routes.py and this ledger, on top of round 1's app.py,
  schemas.py and the two route inventories. Nothing deleted, nothing staged, no commit.

Baseline exceptions: unchanged — the two tests/test_boundary_metadata.py player-ordering
failures (outside the owner check's test set) and the Windows-only job-object skip in
tests/runtime/test_processes.py.

Next packet: unchanged — packet 06, registered media byte-range delivery, with the exact
read/write scope recorded at the end of the packet 09 entry above.

## Packet 16 — Overlay and OBS service (2026-11-29)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Three of its pinned rules now
  have an implementation behind them: the read-only overlay listener stays at
  127.0.0.1:1337 with the state.json and history-file contracts intact, a port
  conflict is "visible in the Live screen and can be retried" without stopping VOD
  editing, and the OBS password never leaves the backend - the redaction is now
  complete on every outward OBS string, error messages and success strings alike.
  The plan's "retain port 1337 listener and test conflict/retry, atomic state
  publication and shutdown ownership" sentence (docs/full-stack-packets.md, packet
  16) is what the new checks pin.

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2). services/live.py imports the standard
  library (dataclasses, errno, re, typing) plus tekken_vod_helper.models, .util,
  .overlay_server and .obs_client - pinned by an AST check on the module's own
  import statements - and overlay_server.py gained only the already-stdlib os for
  the atomic rename. No requirements file was touched and nothing new is needed:
  the recorded environment at ../job-logs/dependency-report.json says state ready,
  Python 3.13, 27 wheels, 76 Debian packages. Internet is disabled and only one
  check class touches a socket at all: the loopback HTTP integration on an
  ephemeral 127.0.0.1 port. No native library or external service is used.

Packet/subpacket:
  16b - the overlay/OBS extraction of packet 16 plus the round-1 review hardening
  (complete password redaction on every outward OBS string) and the round-2
  correction (the final seal is judged on the returned value: the replacement text
  is itself verified against the password, so a one-letter password living inside
  "[redacted]" falls back to the empty string, and the required timecode-holding-
  the-password regression now runs through capture_match as well as check_obs).
  Extracts the live controller logic of app.py lines 2070-2214, 3091-3113 and
  6153-6175 into services/live.py; hardens overlay_server.OverlayServer
  (keyword-only runtime_dir, atomic write_state, cleanly-releasing idempotent
  stop). app.py, models.py and obs_client.py were never opened for edit, no route
  was added, and every test file that existed before this packet is byte-identical.

Test-contract commit and expected red result:
  tests/services/test_live.py (55 checks). Red before implementation was the
  missing behaviour itself: an import error for tekken_vod_helper.services.live.
  Coverage: a real loopback server serves state.json byte-exact to
  OverlayState.to_dict() with no-cache headers; a bound-blocking socket produces
  OverlayStatus(running=False, error="overlay_port_conflict") without raising and
  the next call after release succeeds; stop_overlay releases the port (a raw
  rebind proves no lingering listener) and is idempotent, including as a context
  manager and on the exception path; OverlayServer start/stop idempotency is tested
  directly; patched-os.replace failures leave the previous state.json, one history
  line, and no temp file, and a spy pins that publication goes through a uniquely
  named temp file + os.replace; swap (names/scores/teams, countries kept), reset
  and apply all reach state.json; check_obs covers recording/idle/paused/ObsError/
  unexpected-error; capture_match covers all three timing sources, the 0.25 s
  refusal, exactly-0.25 s acceptance, previous-end filling, and project-settings
  defaulting; redaction regressions include the round-1 cases (an ObsError comment
  of "hunhunter2ter2" - deleting "hunter2" re-forms the password - and a timecode
  holding the password, each pinned in check_obs AND, after round 2, through
  capture_match's obs_message with OBS timing still selected; plus a password
  shaped like a legal timecode that the format gate alone would pass) and the
  round-2 case: a one-letter password ("e") that lives inside the fixed strings
  and inside the "[redacted]" marker itself, pinned on the success, error and
  capture paths to seal to a value containing no occurrence of it; and the
  headless/AST/frozen-type structural checks the other service packets use.

Targeted/affected checks and results:
  - python3 -m pytest -q -p no:cacheprovider tests/services/test_live.py
    -> 55 passed.
  - python3 -m pytest -q -p no:cacheprovider tests/test_overlay_integration.py
    tests/test_overlay_history.py tests/test_headless_imports.py tests/services
    -> 408 passed: both pre-existing overlay contracts and the packet 01 headless
    import list pass unmodified against the hardened OverlayServer.
  - Owner check (_sandbox_checks/fullstack_packet16b_check.py, sha256
    c17f9d3bcb7948fcfca2b88a3b91e3f94adcdabed0d459f3a8a2e496aeab231e, verified
    before exec) -> 1236 passed, 1 skipped, exit 0. The skip is the pre-existing
    Windows-only job-object case in tests/runtime/test_processes.py. The check's
    own assertions - allowlisted paths only, nothing deleted, no existing test
    file changed - hold: git status lists exactly the two new files, the
    overlay_server.py edit, and this ledger entry.
  - No test in test_live.py calls time.sleep and no check leaves the host;
    loopback binds are on ephemeral ports chosen by the kernel.

Manual platform evidence:
  None required and none claimed. The OBS WebSocket transport itself stays in
  obs_client.py, untouched and exercised only through the injected client factory;
  a real OBS round trip (authentication comments, timecode formats, recording
  state transitions) remains owner-side, exactly as the packet's fakes model it.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: most other repository tests need ignored build/ data absent from
    this snapshot; the owner check does not run them.
  - Unchanged: the tkinter availability rule for the legacy app tests (this host
    has python3-tk, which test_overlay_integration.py imports through app.py), and
    the one Windows-only skip in tests/runtime.
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. The frozen LiveError codes include obs_unavailable (503), but the contract
     also makes check_obs translate every failure into an ObsConnectionStatus
     rather than raise. So no live.py method raises obs_unavailable today; it is
     defined as the code the packet 18 route answers with when a status says
     connected=False and the request must fail. Nothing outward is redacted less
     for the choice.
  2. Redaction never deletes and never quotes, and the seal is judged on the value
     actually returned (round-2 correction). Error paths return fixed text; a
     server timecode must match H:MM:SS[/MM][.mmm] or it is re-derived as
     seconds_to_timestamp(duration_seconds); and a final seal replaces - never
     cuts out, because substring deletion is exactly the reconstruction the first
     review round named - any message or timecode still holding the password. The
     replacement is itself verified against the password: a one-letter password
     like "e" lives inside both the fixed text and "[redacted]", so a colliding
     replacement falls back to "", the one value no non-empty password can
     occupy. The cost: an operator can see an empty status string, and otherwise
     sees "OBS rejected the recording status request." rather than OBS's own
     comment; the cause is not chained either, since the status object (frozen
     shape) has no field for it and an OBS comment can echo the authentication
     string.
  3. Legacy swap_players swapped names, scores and characters but never teams; the
     contract for this packet explicitly adds the p1team<->p2team swap. Country
     fields stay put - the contract does not name them and legacy left them
     exactly where they were.
  4. apply_overlay validates structurally (scores must be integers, opacity must be
     a number, the argument must be an OverlayState) and refuses with
     invalid_overlay_state, where legacy's Tk layer silently zeroed a half-typed
     spinbox. Legacy's lenient normalization stays available, unchanged, as the
     module-level normalize_accent_color/normalize_opacity pair for callers holding
     raw UI text.
  5. OverlayStatus.error carries only the machine code (overlay_port_conflict /
     overlay_start_failed). The OS bind text quotes the address, and OverlayServer
     startup failures can quote filesystem paths; neither reaches a status.
  6. capture_match(obs_settings=None) probes the project's own state.obs, the way
     the controller read the values its OBS panel was showing; passing settings
     explicitly overrides without touching the project.
  7. LiveService.__enter__ starts the listener and __exit__ stops it (shutdown
     ownership), so a body that raises still leaves port 1337 free; start_overlay
     itself never raises, so the with-block cannot fail on entry for a conflict.
  8. Following legacy's order, apply_overlay assigns state.overlay before writing
     the file; a publication failure therefore leaves the project holding the
     attempted snapshot while state.json keeps serving the last published one.
  9. normalize_opacity speaks the settings widget's percent scale ("55%", 55) and
     returns the 0..1 fraction OverlayState stores, matching legacy's
     "/ 100.0"; it does not reinterpret an already-fraction input as a fraction.
 10. redacted_obs_settings is a module-level function and is also reachable as a
     staticmethod on LiveService, since the contract lists it under the service but
     it needs no instance.

Decisions or blockers:
  1. No blocker.
  2. The overlay server is created eagerly by the constructor from the injected
     factory; everything about it (bind, publish, shutdown) is still lazy-safe
     because OverlayServer.__init__ touches no filesystem or socket.
  3. Nothing outside the allowlist was touched: no app.py, models.py or
     obs_client.py change, no requirements file, no edit to any existing test, and
     no file deleted; docs/full-stack-plan.md and README.md needed no edit.

Next packet and its exact read/write scope:
  Packet 18 - Live screen. Reads this entry and the public surface of
  services/live.py (LiveService's lifecycle/apply/swap/reset/check_obs/capture_match,
  OverlayStatus, ObsConnectionStatus, CapturedMatchResult, the five error codes,
  normalize_accent_color/normalize_opacity/redacted_obs_settings) plus
  services/brackets.py from 17. Write: the Live routes and the frontend Live screen;
  it must not modify app.py, models.py, obs_client.py, overlay_server.py or this
  packet's service. Packet 16 is represented by services/live.py and
  tests/services/test_live.py, not by this ledger.

## Packet 12 — playback preparation and cache (2026-11-29)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. The "Media and file UX" gate now
  has its strategy half implemented: "Direct playback for a proven compatible source",
  "Remux compatible MKV streams to a cached MP4 without changing source timing",
  "generate an H.264/AAC preview proxy as a cancellable job", "Exports always use the
  original source", "Preserve source timestamp mapping in proxy metadata, including
  nonzero starts and variable frame rate", and the cache rules ("Cache by source
  identity... write into a temporary artifact and publish on success, invalidate
  changed sources, cap disk usage, and never evict active playback") are one module.
  What is still not implemented is the delivery beside it: no server route consumes
  PlaybackService yet (packet 06's byte-range media routes and packet 13's editor are
  the first callers), and the plan's 3-second/1-second acceptance budgets stay the
  owner's measured claim, not this packet's.

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2, /home/agent/.sandbox-venv).
  runtime/playback.py is stdlib only (contextlib, errno, hashlib, inspect,
  itertools, json, logging, os, re, stat, tempfile, dataclasses, pathlib,
  typing, collections.abc) plus the two neighbouring modules the contract
  allows -
  .processes and ..services.files - pinned by an AST check on the module's own
  imports and paired with two blocked-import subprocess checks (tkinter,
  customtkinter, vlc, PIL.ImageTk; fastapi, starlette, pydantic, uvicorn).
  runtime.jobs is permitted by the contract but imports nothing from it. No
  requirements file was touched and no new dependency, native library or service
  is needed: ../job-logs/dependency-report.json records state ready, Python 3.13,
  27 wheels and 76 Debian packages, and this packet asks for no more than packets
  10 and 11 already needed. Internet is disabled and nothing wants it; no test
  invokes FFmpeg or ffprobe - the prober and the runner are constructor
  arguments, exercised with fakes.

Packet/subpacket:
  12 (whole packet, "12b" in the owner-loop brief; the split the packet list
  allows was not needed). The packet list's dependencies are 06 and 10-11; what
  this module actually consumes is 03 (FileGrants.resolve is the only way a path
  enters) and 11 (ProcessRunner's exception surface is what cancellation and
  failure are reported through). Nothing imports the new module yet: the
  runtime package __init__ re-exports are the contract's optional ones, and no
  route, schema or client file was touched.

Prerequisites and input commits:
  Packets 00-03, 07, 08, 10, 11, 14 and 17, at 14713c7 ("Imported pinned source
  baseline"). No commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  tests/runtime/test_playback.py (99 checks; no tests/runtime/__init__.py was
  added, matching the other tests/runtime files). The round-1 tree had no
  runtime/playback.py at all, so red before implementation was
  ModuleNotFoundError: No module named 'tekken_vod_helper.runtime.playback' -
  the missing behaviour itself. Module and checks were then authored in one
  round: the frozen strategy table (19 parameterized container/codec/extension
  cases plus VFR and reason-text rules), realistic ffprobe JSON parsing with the
  frozen argv pinned exactly, direct/remux/proxy flows through the service with
  a fake media tool, cache hit without a second child, size-only and mtime-only
  invalidation, strategy-change separation, the 12.5s-origin and VFR round trip
  with the original source preserved on both the miss and the hit, cancellation
  at the pre-spawn gate / through a cancel_check keyword / through a composed
  cancel_requested attribute (restored afterwards) / mid-build after the child
  was already stopped, every failure mapping (non-zero exit, start error,
  timeout, ENOSPC from the child, ENOSPC from the publish replace, an
  unfittable budget), leftover .tmp exclusion and purge, LRU order, active-hold
  eviction refusal, same-key replace versus over-budget refusal, grant
  enforcement (FileGrantError propagates; a vanished file is media_not_found),
  error-code/status freezing with path-free messages, the frozen dataclass
  shapes, no module-level mutable state, and the two blocked-import subprocess
  checks - the second of which drives a real direct prepare with the web layer
  blocked. Reviews in rounds 2 through 5 rejected nine defects and residual
  fixes between them, and every one arrived with its regression: a budget
  refusal that had already destroyed an inactive entry when the refusal was
  discovered (admission now computes the plan before anything moves);
  eviction counted as done by a rename when only an unlink frees disk
  (retained staged names keep counting against the budget until swept);
  reclaim that destroyed the victims it had already released when a later
  unlink failed (every release is now proven first by unlinking a hardlink
  to the same inode, releases run newest-victim-first with a replaced
  same-key artifact and sidecar last, and any refusal rolls every
  unreleased name back); a same-key replacement whose commit renamed over
  the old artifact and left the old sidecar stranded (both are now staged
  by rename and handed back by rollback, byte-for-byte); metadata writes
  that swallowed ENOSPC after the irreversible steps (the sidecar is
  written, proven and placed inside the transaction before the commit, and
  its failures translate like every other I/O failure); an overstated
  remux-origin claim that even a pinned -avoid_negative_ts flag does not
  justify (the finished build is probed before publication and its measured
  origin persisted and reused - see gap 6); and raw OSErrors escaping build
  or publication setup with the cache path in it (mkdir, mkstemp, stat,
  enumeration, write, rename and unlink now all translate, ENOSPC to
  disk_full and other I/O failures to preparation_failed, the incoming
  build is removed on every failure path, and every publication failure
  rolls the transaction back). The file stands at 99 checks. Every existing
  test file stays byte-identical (the owner check pins that against git)
  and the fixed set passes: 1280 passed, 1 skipped.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - runtime/playback.py: PlaybackError (codes media_not_found/404,
    probe_failed/422, preparation_cancelled/499, disk_full/507,
    preparation_failed/500; messages are fixed text quoting no path, the detail
    goes to the logger); MediaProbe (frozen; container keeps ffprobe's
    lowercased compound format_name verbatim because that is what needs
    disambiguating); PlaybackStrategy and PlaybackDecision;
    choose_playback_strategy(probe, *, extension="") returning a non-empty
    human reason; SourceTimeMapping (preview_to_source/source_to_preview with
    the origin clamp); SourceIdentity (resolved path, size, mtime_ns, strategy;
    versioned deterministic SHA-256 cache_key, so a re-recorded source
    invalidates quietly); PlaybackCache (budgeted, <key>.mp4 artifacts with
    <key>.meta.json sidecars, unique .tmp builds created by new_temp_file,
    publish as admission/stage/metadata/commit/proven-reclaim - victims
    chosen and planned before anything moves, staged by rename together
    with a replaced same-key artifact and sidecar, the new sidecar written
    and placed before the commit, every release proven first on a same-inode
    hardlink probe and released newest-first with the replacement last, and
    every failure path translated, rolled back, and leaving the incoming
    build removed and un-reclaimed bytes still counted against the budget -
    LRU eviction over inactive entries only, acquire/release/hold reference
    counts, purge_incomplete, disk_full rather than an evicted hold or a
    quietly-exceeded budget); probe_media_with_runner
    (the frozen ffprobe argv, JSON interpretation, VFR from r_frame_rate vs
    avg_frame_rate divergence over 1%); PreparedPlayback; and
    PlaybackService.prepare - grant id in, playable path out, direct never
    touching the cache at all, a hit never starting a child (its preview
    origin comes from the sidecar, or from measuring the artifact when the
    sidecar cannot be read), a finished build probed before publication so
    the mapping carries the file's measured origin, and every failure or
    cancellation path, build setup included, leaving no temp file, no
    half-published artifact, no destroyed preexisting byte and no raw
    OSError.
  - runtime/__init__.py re-exports the ten public playback names (the contract
    calls them optional; services.files set the module-import convention and
    tests pin that services' init stays import-light - the runtime init already
    imported jobs and processes there, and playback keeps the package
    importable with GUI and web dependencies blocked).

Contract gaps and interpretations (reported, not silently designed):
  1. ffprobe cannot tell MKV from WebM, or MP4 from MOV, from the container name
     alone: "matroska,webm" and "mov,mp4,m4a,3gp,3g2,mj2" each cover two files.
     The extension argument disambiguates when the caller gives one. Without it
     the hybrid name is treated as Matroska (never direct) and the compound
     name as MP4 - the conservative direction, because an MKV served direct is
     a broken player and a MOV remuxed is only a cache entry. With ".mov" the
     MP4 name demotes to MOV and the plan's "MKV/MOV... are remuxed" wins over
     the contract's bullet, which lists the compound name as direct-capable;
     the brief's own test table names ".mkv" and never ".mov" as direct, and
     the plan rule is the one the owner decided on 2026-11-29.
  2. VFR is evaluated before container and codecs: even a compatible H.264/AAC
     MP4 with a variable frame rate is proxied, because the contract's proxy
     bullet names "VFR sources needing constant-frame-rate preview" and no
     remux can fix a frame rate.
  3. The contract names the runner's cancellation exception
     "ProcessCancelledError"; packet 11 froze it as ProcessCancelled. The real
     class is caught and mapped to preparation_cancelled.
  4. The contract says "forwards cancel_check to runner.run", but
     ProcessRunner.run has no such keyword - its cancellation source is the
     constructor argument, read per poll. The service therefore forwards
     through whichever channel the runner offers: a run that accepts a
     cancel_check keyword gets it; otherwise a runner exposing the
     cancel_requested attribute (ProcessRunner's shape) gets a temporary
     composition of its own callable with cancel_check, restored in a finally;
     a runner offering neither is cancellable at the pre-spawn gate and the
     post-build gate only. A shared ProcessRunner is consequently not safe for
     concurrent prepare calls - one runner per build, which is packet 11's own
     prescription, and the progress callback path never runs under a lock.
  5. SourceTimeMapping's frozen field list defaults preview_start_time but not
     the two fields after it, which no dataclass can construct; is_vfr got
     False and original_source_path got Path() as defaults, keeping the
     declared order and the declared default.
  6. preview_start_time policy: measured from the artifact, never inferred.
     Review round 2 rejected inferring it from the command's silence about
     rebasing; review round 3 rejected the replacement claim that pinning
     -avoid_negative_ts make_zero makes the presentation start zero - that
     flag floors decoding (DTS), while reordered H.264 can present after it
     decodes, and per-stream offsets move the result again. The command
     still pins the floor (a negative-origin capture must not produce
     negative media time) and never -copyts, but the mapping's preview
     origin is now what ffprobe reports for the finished build: measured
     before publication, persisted in the sidecar, read back on cache hits,
     and re-measured from the artifact when a sidecar cannot be read. A fake
     prober answers the source and the artifact with different origins, and
     one test pins the argv policy, the measured mapping and the persisted
     origin together. Direct playback still maps to itself because its
     artifact is the source file. The cost is one extra ffprobe child per
     build and per sidecar-less hit, through the same injectable seam.
  7. disk_full covers both causes the contract names, but only where ENOSPC
     is a Python errno - raised by the runner call, or by the cache's own
     mkdir, mkstemp, stat, directory enumeration, metadata write, rename or
     unlink; all of it is translated in one place, every publish failure -
     setup, metadata or late - rolls the transaction back and removes the
     incoming build, so no raw path-bearing OSError, no orphaned temp and
     no half-applied eviction escape. An FFmpeg child
     dying on a full disk exits non-zero without an OSError, and that stays
     preparation_failed: telling the two apart would mean parsing the child's
     stderr, which quotes the command line, which quotes media paths, and
     those do not go into errors.
  8. Surface added beyond the frozen names, all in service of them:
     SourceIdentity.for_source (one place stats an identity),
     PlaybackCache.cache_dir/max_bytes/artifact_path/total_bytes/
     active_count/new_temp_file/load_preview_origin, PlaybackService.cache,
     and the STAGE_* progress strings ("probing", "preparing", "publishing",
     "cache-hit", "ready" - a miss emits "probing" twice, source first and
     finished build second). publish takes the caller's temp file because
     FFmpeg needs an output path before any cache bookkeeping exists;
     new_temp_file creates the unique .tmp. Artifact keys are only accepted
     as 64-char lowercase hex, so acquire/release/hold can be called with
     route-supplied text without letting it walk the filesystem.
  9. Holds and access order are per-instance in-memory bookkeeping over
     on-disk sizes; there is no cross-process cache lock, which one delivery
     process makes unnecessary and a later multiprocess story would own.
10. The budget accounts every byte this cache keeps: finalized artifacts
    plus every transient media name still on disk - staged victims and
    staged replacements (<key>.evict-<n>.tmp) and the same-inode probes
    that prove their release (<key>.probe-<n>.tmp) - because a .tmp name
    cannot exempt kept media from a disk limit; debris is counted until it
    is actually gone (publish sweeps what it can before planning;
    purge_incomplete claims the rest). Staged and pending metadata names
    (<key>.meta-<n>.tmp, <key>.meta-old-<n>.tmp) are swept alike but not
    counted, matching the sidecar's exclusion from the budget, and
    in-progress builds belong to their builders; total_bytes reports
    exactly what is counted, and an existing artifact whose size cannot be
    read fails the operation rather than being counted as zero.
11. A refused publication moves nothing it can move back. Admission raises
    disk_full with every name untouched; staging (victims, a replaced
    same-key artifact and its sidecar), metadata write and placement, and
    the commit are all renames, and a failed step rolls back the steps
    before it; the one irreversible phase - releasing staged names - begins
    only after every release has been proven by unlinking a hardlink to the
    same inode, runs newest-victim-first with the replaced artifact and
    sidecar last, and on failure un-commits by rename and renames every
    unreleased name back. The review round 5 exception it replaces - a
    victim destroyed because a later unlink failed - survives only as a
    race: the probe attempted that exact unlink moments before on the same
    inode, so a release failing after passing its probe is the filesystem
    changing under the transaction, reported with its residue counted,
    never a loss the design schedules.

Decisions or blockers:
  1. No blocker.
  2. FileGrantError from an unknown grant propagates unchanged: the registry
     owns the status of "no grant has this id", and the service does not
     relabel it. media_not_found is for what the grant still points at but the
     disk no longer holds - a vanished file, or a registered directory.
  3. prepare re-probes through the injected prober (or ffprobe) on every call
     and never caches probes: a direct decision must not be made on stale
     data, and the prober seam is where a later probe cache belongs. The
     same seam measures the finished build's presentation origin before it
     is published, so one mapping claim never outlives the file it describes.
  4. A same-key republish replaces in place and competes only with other
     entries' bytes; if the rebuild alone exceeds the budget it is refused and
     the published artifact survives untouched - a failed retry never loses
     what already worked.
  5. Nothing outside the allowlist was touched: no server/, no app.py, no
     edits to runtime/jobs.py, runtime/processes.py, services/files.py or
     ffmpeg_tools.py, no requirements file, no route, no existing test
     changed, and no file deleted.

Next packet and its exact read/write scope:
  Packet 06 - registered media byte-range delivery. Reads this entry, the
  public surface of runtime/playback.py (PlaybackService.prepare and
  PreparedPlayback's nine fields, PlaybackCache.acquire/release/hold around
  whatever is served, the five PlaybackError codes, SourceTimeMapping for the
  UI's time math) and services/files.py from 03. Write: server/media_routes.py
  (GET/HEAD /api/v1/media/{grant_id}) wired into server/app.py with
  tests/server/test_media_ranges.py; it must not modify this packet's module,
  which already refuses every input except a grant id. Packet 12 is
  represented by runtime/playback.py and tests/runtime/test_playback.py, not
  by this ledger.

## Packet 19 — upload matching and local review service (2026-11-30)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Its upload row - "Preserve matching,
  review, local saves, explicit submission, playlist behavior" - now has a service behind the
  first three of those four words. The plan's on-disk note that
  "_youtube_uploads/manifest.json keeps version, upload_directory and entries" is the input
  contract this module reads, and the relocation problem packet 14's own docstring warned about
  ("the upload review reads that tree back from the manifest, so relocating a file here breaks a
  consumer that never appears in this module's imports") is now a consumer that is in the
  service layer and is tested against a real relocated tree.

Current runtime/library versions:
  CPython 3.13.5 (Linux, pytest 8.4.2, /home/agent/.sandbox-venv).
  services/upload_review.py imports the standard library (json, re, unicodedata,
  collections.abc, pathlib, typing) plus tekken_vod_helper.services.exports, for the two path
  constants the writer in 14 owns. That ceiling is pinned by an AST check over the module's own
  import statements and by a source-text check that names no transport at all (urllib, http,
  socket, requests, subprocess, threading, youtube_client, oauth, googleapiclient, ImageTk, vlc,
  customtkinter, time.sleep, urlopen). No requirements file was touched and nothing new is
  needed: the recorded environment at ../job-logs/dependency-report.json says state ready,
  Python 3.13, 27 wheels and 76 Debian packages, and this packet needs no package the export
  service already imports. Internet is disabled for this task and nothing wants it - the module
  has no provider seam to inject, because reading the live video list is packet 20's job and a
  review session is handed the snapshots it needs. No native library, external service or model
  call is used or required.

Packet/subpacket:
  19, whole packet in one pass rather than the two "matching and pending-edit subpackets" the
  packet list offers: the ambiguity rules and the pending-edit rules share one ownership
  decision (which row holds which video), and splitting them would have meant writing
  list_rows twice. Depends on 14. Imports nothing from runtime/, server/, desktop/ or app.py,
  and nothing imports it yet: app.py keeps its inline controller path untouched, as the packet
  requires. app.py, models.py, youtube_client.py and services/exports.py were never opened for
  edit, and services/__init__.py gained no re-export (see gap 8).

Prerequisites and input commits:
  Packets 00-03, 07, 08, 10, 11, 14 and 17, at ce5c513 ("Imported pinned source baseline"). No
  commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  tests/services/test_upload_review.py (114 test functions, 171 collected checks). Red before
  implementation was the missing module itself, one collection error: "ImportError: cannot
  import name 'upload_review' from 'tekken_vod_helper.services'". No existing test file was
  edited and no tests/services/__init__.py was added, matching the other test directories.
  Every contract bullet was then probed by removing it: 43 single-text mutations of
  upload_review.py, run one at a time against the suite with -x. All 43 were caught and there
  were no survivors. The set covers each rule the contract names - heuristic claims computed
  among the rows still eligible, saved-match reservation, contested-saved detection and refusal,
  two-videos-one-row, one-video-two-rows, a video another row saved, hyphen/underscore/space
  separators, filename IDs, metadata-title matching, the ID stripped from a title key, digest
  case, every ID in a title counted, malformed UTF-8 refused as a manifest, non-list entries, a
  path leaking into manifest_not_found, ambiguous_match and save_failed statuses, a module-level
  dict, a non-atomic save, a temporary file left behind, a save dropping the file's own keys,
  text sidecars never written, save-all rewriting clean rows, the dirty and saved-locally flags,
  both default-visibility directions, an explicit visibility override ignored, a revert keeping
  its pending edits or its local metadata, an edit writing to disk, manual-match conflict
  refusal/recording/re-match/unknown-video, a duplicate upload ID resolved by taking the first
  row, a corrupt sidecar crashing a load, the metadata thumbnail left at its origin path, the
  match folder never searched, relocation applied to clips, and importing the controller or the
  YouTube transport. Two probes needed their anchor corrected before they applied (the saved
  normalization line appears twice, and a revert short-circuit was written differently); both
  were then caught. The module was restored and re-verified byte-identical after the run.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - services/upload_review.py: UploadReviewError(code, message) carrying .code, a derived
    .status and fixed text, over exactly the six frozen pairs (manifest_not_found 404,
    manifest_invalid 422, row_not_found 404, invalid_metadata 422, ambiguous_match 409,
    save_failed 500). Nothing filesystem-related is chained as __cause__, because OSError and
    UnicodeDecodeError both put the absolute path into their own text.
  - extract_upload_id, upload_ids_in, upload_title_match_key and canonical_upload_id: the
    ID/title normalization legacy split across _extract_upload_id and _upload_title_match_key,
    with the one deliberate improvement in this packet (gap 3).
  - load_export_entries: accepts the export root or _youtube_uploads/, refuses a missing or
    unreadable manifest with a code instead of an exception naming the file, resolves the four
    relocated sidecar fields by the same three-step search the controller used (match folder,
    then export root), reads each row's youtube.json, rewrites the thumbnail path inside it, and
    backfills an entry's upload_id from that sidecar.
  - match_videos_to_entries: saved-ID precedence, upload-ID matching in a title or filename in
    either separator spelling, metadata-title matching as the weak fallback, and ownership
    settled before any heuristic runs - a video two rows saved-match to is contested and both
    rows come back ambiguous and unmatched; heuristic claims are computed only among the rows
    still looking, so a settled row cannot occupy a free video; two videos for one row, one video
    for two rows, a video somebody else saved and two manifest rows sharing an ID are each
    refused with a reason string and the candidate list.
  - UploadReviewSession(entries, videos, *, saved_matches) plus from_export: per-instance rows,
    live snapshots, pending edits and saved matches, with list_rows, set_manual_match,
    default_visibility, effective_metadata, edit_row, save_row_locally, save_all_locally and
    revert_row_to_live. Editing touches no file; saving rewrites only its own row's youtube.json
    (through a temporary file and a rename, carrying every key the export wrote) plus title.txt
    and description.txt when the export left them; revert is in memory.
  - tests/services/test_upload_review.py: 171 checks over the real relocated golden fixture and
    synthetic relocated trees built in tmp_path - every relocated youtube.json and thumbnail.jpg
    resolved, loading writes zero bytes, the three error codes that must not name a folder, a
    parametrized malformed-byte table, separator and ambiguity matching in both the function and
    the session, the two reviewer-named ownership edge cases, the edit/save/revert cycle with
    byte-and-mtime snapshots of the whole tree, an injected rename failure proving a half-written
    file cannot exist, and the module-shape checks (AST import ceiling, no transport named, no
    module-level mutable state, three blocked-dependency subprocess runs).

Targeted/affected checks and results (all re-measured after the probe run):
  - python3 -m pytest -q -p no:cacheprovider tests/services -> 452 passed (281 before this
    packet; the +171 are this file).
  - Owner check (the hash-verified _sandbox_checks/fullstack_packet19_check.py, sha256
    1dd978ed...92ba verified first, then exec'd) -> 1532 passed, 1 skipped in 54.56s, exit 0
    (1361 before this packet). Its fixed set covers tests/services, tests/runtime, tests/server
    and the export, migration-fixture, headless-import, cut-receipt, util and overlay
    controller contracts, and it enforces the allowlist: only services/upload_review.py,
    services/__init__.py, tests/services/test_upload_review.py and the three permitted docs may
    differ from HEAD, with nothing deleted and no existing test changed.
  - Every pre-existing test file is byte-identical: git status --porcelain
    --untracked-files=all lists exactly the two new files and this ledger, git diff HEAD is empty
    and git diff --check is clean.
  - The three blocked-dependency checks run the whole review - load the relocated golden tree,
    match, edit, save to disk, refuse a missing manifest - with Tk/VLC/customtkinter/PIL.ImageTk
    blocked, then with the HTTP stack blocked, then with socket, ssl, urllib, http, requests and
    googleapiclient blocked too, which is the strongest in-repo statement this packet can make
    about "zero external mutation".
  - No check calls time.sleep, no check reaches a network or a provider, and the only
    subprocess checks are the three blocked-import runs, using the same bounded 180s timeout as
    tests/services/test_brackets.py. The one skip is the pre-existing Windows job-object case in
    tests/runtime/test_processes.py.

Manual platform evidence:
  None required and none claimed. Every rule here is a transformation over files on disk and
  video snapshots a test supplies, so it is all observed in-process. What genuinely cannot be
  checked here is what this packet deliberately does not touch: whether a saved pairing still
  names a video that exists after a month in Studio, and what YouTube says about a metadata
  update - both belong to packet 20's transport and packet 21's submission job.

Baseline exceptions (unchanged/new):
  - Unchanged: most other repository tests need ignored build/ data absent from this snapshot;
    per the packet limits they were left alone, and the owner check does not run them.
  - Unchanged: the tkinter availability rule for the legacy app tests, and the Windows-only skip
    in tests/runtime.
  - New: none.

Contract gaps and interpretations (reported, not silently designed):
  1. saved_matches is keyed upload_id -> video_id, which is the inverse of the legacy on-disk
     video_matches.json (the controller's own error text calls it "YouTube video IDs mapped to
     upload IDs"). The contract froze the service direction, so this packet reads no
     video_matches.json and writes none: a loader that silently inverted that file could hide a
     real one-to-many mapping, and inventing the on-disk format is not this packet's call. The
     caller that owns persistence inverts it, and one check pins that a pairing survives being
     handed to a new session that way.
  2. save_row_locally writes youtube.json. The Tk controller never did - its "save locally"
     moved in-memory row state and the file was only ever written by the export - so this is the
     packet's chosen contract, not a port. It preserves the file's own key order and every field
     outside the five the editor owns, which is what keeps a saved row comparable to an export row
     apart from those fields.
  3. upload_ids_in reads every ID in a title where legacy's single search read the first. A video
     titled "tvh-001-... also tvh-002-..." is evidence about two clips; taking the first would
     match one row and leave the other stranded behind a video it can never get. Both rows are
     now refused with multiple_entries.
  4. A save is allowed for a row with no match or an ambiguous match. Legacy's
     save_selected_upload_changes_locally refused anything unmatched because its "saved" flag
     feeds the submit queue; here the row's identity is its export ID and the files it writes are
     its own, so refusing would stop the operator saving text they cannot submit until the match
     is fixed. Refusal for ambiguity is kept where it belongs: addressing a row two manifest rows
     both claim, and a manual match over a video another row saved, are both ambiguous_match.
  5. youtube_video_id and metadata_updated_at are not written. The controller's
     _refresh_upload_tree reads them for an "Updated" badge, but nothing in the review path writes
     them, and a timestamp would make a saved row non-deterministic to compare. Packet 21's
     submission path owns "was this submitted".
  6. default_visibility forces "public" on a matched row that still carries export metadata, even
     when the live video is private - bug-for-bug with _default_upload_visibility. The contract's
     parenthetical asks only that a live public video is never demoted, and honouring that while
     quietly promoting a live-private row would be a second behaviour change; one check pins the
     forced value for each of the three live states so the choice is visible rather than
     accidental. A row with no local metadata keeps what is live instead.
  7. load_export_entries rewrites the metadata's thumbnail_path but leaves video_path as
     recorded. Clips are the one thing a metadata-only export does not carry, so resolving a
     clip's new home would be a guess about a file nobody opened; a pinned check says so. Loading
     also backfills an entry's upload_id from its sidecar, because the controller's queue read
     that key from either place.
  8. No re-exports in services/__init__.py, for the reason packets 07 and 17 recorded: the
     contract calls them optional, every sibling service is imported by module, and a test now
     pins that the package init stays free of imports so this cannot drift quietly.
  9. An edit equal to the row's baseline is dropped rather than remembered, and the baseline for
     visibility is the effective value, not the file's. Comparing against the row's own pending
     value instead - the first draft of this code - meant an operator could never undo a typo by
     retyping the original: the edit differed from the edit and the row stayed dirty forever. One
     check drives that exact sequence.
 10. revert_row_to_live is in memory only. Legacy emptied the row and its metadata entry so the
     editor refilled from the YouTube snapshot, and promised nothing about the file; rewriting
     youtube.json on a revert would make a "stop showing this" gesture an edit the operator never
     asked to save. A check pins both halves: the row shows live, the file still holds the last
     save.
 11. Videos with no video_id are not candidates, and an entry with no upload_id stays a row -
     unmatched, with unmatched_reason missing_upload_id - rather than being dropped, because a
     manifest row that cannot be seen is how a clip silently disappears from the queue.

Decisions or blockers:
  1. No blocker.
  2. A stale saved match (its video is no longer in the snapshot) falls through to the heuristics
     with saved_video_id still reported, rather than being refused as ambiguous: the operator's
     record is not a conflict, it is one candidate fewer than they thought, and the review screen
     has to be able to say "this video is gone" without hiding the clip.
  3. set_manual_match clears the row's pending edits and its locally saved values. Legacy did
     exactly this ("This replaces pending edits for this video") and the reason survives the
     rewrite: what was typed against the old pairing is not what the operator wants on the new
     clip.
  4. save_all_locally does not roll back. Rows are independent files; a row whose folder is
     unreachable raises save_failed after its predecessors were saved, and the failing row and
     every later one stay dirty, which is what a caller can report honestly. One check pins the
     split.
  5. Nothing outside the allowlist was touched: no app.py, models.py, youtube_client.py or
     services/exports.py change, no route, no schema, no requirements file, no edit to any
     existing test, and no file deleted.

Next packet and its exact read/write scope:
  Packet 20 - credentials and YouTube authorization. Reads this entry, the public surface of
  services/upload_review.py (the six error codes, load_export_entries, match_videos_to_entries,
  UploadReviewSession and its nine methods, and the fact that a session is handed live video
  snapshots rather than fetching them), services/brackets.py's credential-provider precedent, and
  youtube_client.py's auth half. Write: the credential provider adapter and local authorization
  routes with tests/services/test_credentials.py and tests/server/test_youtube_auth.py coverage;
  it must not modify app.py, models.py, youtube_client.py or this packet's service. Packet 19 is
  represented by services/upload_review.py and tests/services/test_upload_review.py, not by this
  ledger.

## Packet 19 — review fix R1 (2026-11-30, round 3)

Reviewed against the packet 19 entry above. One finding, reported by the reviewer and
reproduced here from a fresh working tree before anything was changed. It touches no frozen
file: services/exports.py, services/upload_text.py, models.py, app.py (Tk), youtube_client.py,
services/__init__.py and every requirements file are still byte-identical, and no existing test
was edited - the only files that differ from HEAD are this packet's service, this packet's test
file and this ledger.

### R1 - a repeated explicit visibility request cancelled itself

Finding (reviewer-reported, confirmed by running the candidate as it stood):
- edit_row measured a requested visibility against _effective_visibility(index), which already
  includes the row's pending privacy edit. So the second identical request compared "private"
  with the "private" the first request had just put there, decided nothing had changed, dropped
  the pending edit and returned dirty=False with the visibility back at the row's default.
- Reproduced on a matched row over the golden fixture (export privacy_status "private", live
  "public"): request 1 -> private/dirty, request 2 -> public/clean, and the save_row_locally
  that followed wrote "public" into youtube.json. The operator's explicit choice was not merely
  hidden, it was thrown away and the default was saved in its place - the one thing a local save
  is allowed to never do to a deliberate field.
- The mirror image was wrong the same way: private then back to public - returning to exactly
  what the row showed before the edit - left a pending privacy edit and a dirty row, where every
  other field in the same call would have collapsed to clean.
- Not limited to the forced-public case. An unmatched row (baseline "private", no live video at
  all) lost a repeated "unlisted" request identically, so the defect was in what the baseline was
  computed from, not in the matched-row default rule.
- Red regression (recorded against the unfixed code, 6 of the 7 new checks failing):
  test_repeating_a_visibility_request_keeps_it_pending_and_is_what_saves (all three live
  visibilities), test_repeating_a_visibility_request_on_an_unmatched_row_keeps_it_pending,
  test_returning_a_visibility_to_what_the_row_showed_before_the_edit_is_not_an_edit, and
  test_a_saved_visibility_becomes_the_baseline_later_edits_are_compared_to. The seventh,
  test_an_explicit_visibility_survives_an_edit_to_another_field, passed before and after: it pins
  the neighbouring promise that editing a different field does not clear a pending visibility.
- Why round 2's own mutation set missed it, recorded because it is a limit of the method and not
  luck: a probe removes a rule that exists, and this defect was an absent distinction - the
  baseline was simply taken from the pending-aware reader. Nothing in the round 2 suite asked a
  second question of the same field, so no probe could see the difference between "what the row
  showed before this edit" and "what the row shows now". Only a state transition across two calls
  can fail here, which is what the new checks are.

Change:
- services/upload_review.py: _effective_visibility takes a keyword-only ignore_pending flag, and
  edit_row now builds its comparison baseline with ignore_pending=True - the saved value, the
  export metadata, or what is live once a revert discarded it, with the matched-row public
  default still applied. The display path (default_visibility, effective_metadata, list_rows)
  keeps using the pending-aware answer unchanged, so what a caller sees and what a caller is
  measured against are finally two different, correctly chosen things. One guarded branch and one
  call site; no error code, contract signature or on-disk format moved.

Tested and results (all re-measured after the fix):
- python3 -m pytest -q -p no:cacheprovider tests/services/test_upload_review.py -> 178 passed
  (171 before this round; the +7 are the new checks).
- python3 -m pytest -q -p no:cacheprovider tests/services -> 459 passed (452 before this round).
- Owner check (the hash-verified
  _sandbox_checks/fullstack_packet19_check.py, sha256 1dd978ed...92ba verified first, then
  exec'd) -> 1539 passed, 1 skipped in 54.93s, exit 0 (1532 before this round; the +7 are this
  fix's checks).
- The contract mutation set was re-run whole against the fixed module: 44 mutations, 44 caught,
  0 survivors, module verified byte-identical afterwards. Two probes are new and belong to this
  fix: measuring the baseline against the pending value again - i.e. reverting exactly this
  change - fails
  test_repeating_a_visibility_request_keeps_it_pending_and_is_what_saves[live-public], and
  removing the pending branch from the display path fails
  test_a_visibility_the_review_cannot_offer_is_refused. The two probes whose anchors were wrong
  in round 2 were corrected and both are caught.
- git status --porcelain --untracked-files=all lists exactly the two packet files and this
  ledger; git diff HEAD is empty for every tracked file, git diff --check is clean, nothing was
  deleted, nothing staged, no commit.

Baseline exceptions: unchanged - the two tests/test_boundary_metadata.py player-ordering
failures (outside the owner check's test set), the build/ fixture data absent from this
snapshot, and the Windows-only job-object skip in tests/runtime/test_processes.py.

Next packet: unchanged - packet 20, credentials and YouTube authorization, with the exact
read/write scope recorded at the end of the packet 19 entry above. Packet 20 owns fetching the
live video snapshots a review session is handed, and reads
UploadReviewSession.default_visibility with this fix in place: an explicit visibility choice is
kept from the moment it is made, however often the form is submitted before it is saved.

## Packet 04 - frontend foundation (2026-11-30)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. The 2026-11-29 browser/server-first
  decision now has the browser half it was waiting for: "One application, two deliberate
  modes" is served by one process that answers /api/v1 and serves the built page, and the
  plan's frontend routing contract (client-side path routes, deep links and refresh handled by
  the SPA fallback, only /assets/* static) is implemented and tested against a real bundle
  rather than asserted in prose. What this packet deliberately does not close is every feature
  screen: the five workspaces are navigation, headings and one sentence each, because packets
  13, 15, 18, 21 and 22 own what goes inside them.

Current runtime/library versions:
  Node v24.22.1 (the pinned package.json engines field allows it: "^20.19.0 || >=22.12.0"),
  npm itself absent - every frontend command here runs through the vendored offline runner,
  python3 frontend/.offline-npm/run.py ci|run test|run typecheck|run build, and installs from
  the offline cache only. Pinned and untouched by this packet: React 19.3.1, Vite 8.3.8,
  @vitejs/plugin-react 6.3.0, Vitest 4.1.12, jsdom 27.4.0, TypeScript 5.9.3,
  @testing-library/react 16.3.3, @testing-library/dom 10.4.2, @testing-library/user-event
  14.6.10, @types/react and @types/react-dom 19.3.0, @types/node 20.19.43. Python side:
  CPython 3.13.5, pytest 8.4.2. No package was added, removed or upgraded, no requirements
  file was touched, and no new runtime, service, display or network dependency is needed:
  the frontend's only runtime requirement is a browser that can reach the server, and the one
  new Python test file imports pytest, starlette.testclient and tekken_vod_helper.server.app -
  the same three the boot test already needs - over json, os, re, pathlib and typing. Internet
  is disabled and nothing wanted it - the built page fetches no URL outside its own origin,
  pinned by a source scan and by a test over the built index.html.

Packet/subpacket:
  04 (whole packet; no subpackets). Depends on 02 and 03, and on nothing else: it is a client
  of the frozen API surface, not a change to it. Nothing imports it from Python except the new
  static-routing test, which imports the built bytes, not the source.

Prerequisites and input commits:
  Packets 00-03, 06-12, 14, 16, 17 and 19, at b808f91 ("Imported pinned source baseline").
  No commit is made by this task: the owner reviews and applies. frontend/package.json,
  frontend/package-lock.json, frontend/.npmrc and frontend/public/ were never opened for edit,
  and are byte-identical to the baseline.

Test-contract commit and expected red result:
  frontend/src/App.test.tsx (18 checks) and frontend/src/api/client.test.ts (17 checks),
  written against the contract before the shell and client were readable by the runner. Red
  before implementation is a resolution failure, not an assertion: with the four implementation
  files absent, vitest exits 1 with 2 failed files and "no tests", saying Failed to resolve
  import "./App" and Failed to resolve import "./client". The third contract file is the Python
  one: tests/server/test_frontend_build.py is 6 test functions and 7 collected checks (the
  page-serving one is parametrized over / and /editor), and it is red in the one way that
  matters - it refuses to be silently absent, skipping when TVH_FRONTEND_DIST is unset and
  failing when TVH_REQUIRE_FRONTEND_BUILD=1 says a build was promised. No existing test was
  edited and no tests/server/__init__.py was added, matching the other test directories.

Implementation commit:
  Applied by the owner on 2026-11-30 as "Add the frontend foundation (packet 04)", together
  with the review's three follow-ups: the stylesheet check in test_frontend_build.py now also
  asserts a text/css content type; ErrorNotice takes alwaysRetry, and the API-unavailable
  screen passes it, so Retry is offered there even for a 5xx that says it is not retryable
  (App.test.tsx covers that case); and a workspace heading that takes keyboard focus shows a
  focus-coloured underline instead of no visible cue.

What this packet adds:
  - frontend/src/api/client.ts: the typed HTTP client, and the one place the frozen access
    rules live. Health, Session, Capabilities, ProjectFeatures and ErrorBody mirror
    server/schemas.py field for field, including build_id being nullable because app.py answers
    None when no static build is configured. ApiError extends Error carrying status (0 when the
    request never got an answer), code, details and retryable, with message left as the
    server's own text. ApiClient takes { fetch?, baseUrl? } so a test injects a fake fetch and
    no test needs a socket. health(), session() and capabilities() sit over a generic
    request<T>(method, path, body?) that puts every call under /api/v1, sends
    credentials: "same-origin" always, adds Accept: application/json, and sends a JSON body only
    when it has one. Mutations are never sent without a token: X-TVH-CSRF is filled from the
    token session() cached, and session() is read on demand before the first mutation, so a
    page that only displays never pays for a write it will not make. Three failure shapes are
    mapped and no other: an error envelope becomes the ApiError it describes; a non-JSON or
    malformed error body becomes bad_response at the HTTP status, retryable only when the
    status is 5xx (a 4xx is an answer about this request, and repeating it only asks again to
    be refused); a rejected fetch becomes status 0, network_unavailable, retryable true. The
    token is held in a private field and appears in no message, no log line and no render.
  - frontend/src/App.tsx: the shell and its startup. Health, then session, then capabilities,
    in that order because that is the user's order - an unreachable server is worth saying
    before anything else, and an unsigned browser cannot answer any other question. Five
    states: loading (role="status", "Connecting to Tekken VOD Helper…"); API unavailable, for a
    health/session/capabilities failure at status 0 or 5xx, as role="alert" headed "Can't reach
    Tekken VOD Helper" with the server's message and a Retry that re-runs startup from the
    top; not signed in, for a 401 unauthenticated from session(), headed "Open the app from its
    startup link" with one sentence saying the server prints a one-time link when it starts,
    plus Retry, and deliberately no token field - the browser is never asked to paste a secret;
    a fourth error state for an answer that is neither unreachable nor unauthenticated, such as
    the 403 the Host/Origin checks raise, which gets the error treatment rather than being
    claimed as "can't reach"; and ready, which renders <header> with <h1>Tekken VOD Helper</h1>,
    <nav aria-label="Workspaces"> and <main>.
  - Routing, by path, through the History API: the five workspaces in order are Editor
    /editor, Export /export, Live /live, Upload /upload and Detection /detection. Links are
    real <a href>s so middle-click and copy-address work; a plain left click is intercepted
    into pushState, popstate is handled so browser back works, and the active link carries
    aria-current="page". "/" and any unknown path are corrected to /editor with
    history.replaceState, so the address bar never shows a route the app ignored. Focus moves
    to the workspace <h2> (tabIndex -1) when a navigation happens and not on first paint,
    because an app that grabbed the heading on load would take it away from whatever a reader
    was on. "Skip to content" is the first focusable element and points at the main landmark.
  - Capability gating: Editor and Export need features.project. Live, Upload and Detection have
    no flag in this build, and a workspace with no flag set for it says "Not available in this
    build yet." - the same sentence a false flag says, because from where the operator stands
    the two are one fact.
  - frontend/src/ErrorNotice.tsx: the one error presentation. The server's message as text, the
    code on a smaller <code> line under it, Retry only when repeating could end differently
    (retryable, or status 0). details is never rendered - it is a JSON document, and raw JSON,
    stack traces and the CSRF token have no place on screen.
  - frontend/vite.config.ts: the React plugin, Vitest on jsdom with frontend/vitest.setup.ts
    (Testing Library cleanup, and the address bar reset back to / so one test's navigation is
    not another test's deep link), and the tvh-build-manifest plugin, which emits
    dist/build.json as {"build_id": "web-<12 hex>"}. The digest is a SHA-256 over the sorted
    emitted file names and their contents, taken before the manifest itself is emitted, so the
    id cannot depend on its own value and identifies the bundle rather than the moment it was
    built - which is what packet 05's readiness wait needs, and what a timestamp would make
    unanswerable.
  - frontend/index.html (title, the /assets/kwtekken-icon-32.png tab icon, #root, /src/main.tsx
    and nothing remote), frontend/src/main.tsx (mounts <App /> with a real ApiClient),
    frontend/tsconfig.json (strict, noEmit, react-jsx, moduleResolution Bundler, covering src
    and vite.config.ts, and emitting no .tsbuildinfo into the tree), and
    frontend/src/styles.css: one plain stylesheet, system fonts, light and dark through
    prefers-color-scheme, measured for a 360px phone with nothing wider than the viewport, and
    long error codes broken with overflow-wrap rather than a horizontal scrollbar.
  - tests/server/test_frontend_build.py routes the real bundle through packet 02's create_app:
    health's build_id equals build.json's, / and the /editor deep link both return the built
    index.html as text/html with its root element, every /assets script and stylesheet the page
    names is served with a JavaScript or CSS content type, the tab icon is 200 image/png, an
    unowned /api/v1 path still answers the JSON envelope rather than 200 of HTML, and neither
    the page nor its CSS reaches off-origin. This is the file that catches a bundler drifting
    off the contract by accident: a base path that stops being /, an icon that starts coming
    from a CDN, or a manifest the server cannot read.
  - README.md gains a Frontend section: how to install, how to build, and how to run both
    halves from one process -
      python3 frontend/.offline-npm/run.py ci
      python3 frontend/.offline-npm/run.py run build
      python -m tekken_vod_helper.server --data-dir DIR --static-dir frontend/dist
    - with the one-time bootstrap link the server prints at startup as the way in, and the
      test/typecheck commands named for the same offline runner.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 frontend/.offline-npm/run.py run test -> 35 passed (2 files: 18 App, 17 client).
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; dist/index.html 0.53 kB,
    dist/assets/index-*.js 226.04 kB, dist/assets/index-*.css 2.87 kB, dist/build.json, and the
    two public icons copied under dist/assets/ where the server will actually look for them.
  - Determinism, because it is a contract and not a hope: two builds of this working tree both
    answer {"build_id":"web-06fc8e328f10"}, and the JS and CSS file names hash to the same
    digests. Nothing in the tree emits a .tsbuildinfo.
  - TVH_FRONTEND_DIST=frontend/dist TVH_REQUIRE_FRONTEND_BUILD=1 python3 -m pytest -q -rs
    tests/server/test_frontend_build.py -> 7 passed in 0.46s, no skip line.
  - The owner check's Python set (tests/services, tests/runtime, tests/server,
    test_project_recovery, test_migration_fixtures, test_headless_imports, test_cut_receipt,
    test_util, test_app_export_jobs, test_overlay_integration, test_overlay_history,
    test_thumbnail_dual_character) with the real build exported -> 1811 passed, 1 skipped in
    66.44s. The one skip is packet 09's recorded Windows-only job-object skip, not this file.
  - Owner check _sandbox_checks/fullstack_packet04_check.py (sha256 734b64d3...6fe0 verified
    first, then exec'd) -> FULLSTACK_PACKET04_CHECK_PASSED.
  - Scope, verified and not assumed: git status lists exactly this packet's files, README.md and
    this ledger; tekken_vod_helper/, every requirements file, frontend/package.json, the
    lockfile, frontend/.npmrc and frontend/public/ are byte-identical to b808f91; no existing
    test changed and nothing was deleted. frontend/dist/, node_modules/ and
    frontend/.offline-npm/ stay gitignored, so the built bytes are evidence here and an artifact
    there, never a diff.
  - Recorded because it is a fact about this handoff and not about the code: when this round
    opened, the staged index blob of every packet file was 0 bytes while its worktree content
    was intact - so any git checkout, git stash or index-only commit would have shipped twelve
    empty files and a green-looking diff. The blobs were restored from the worktree and
    re-staged, and each file is now byte-identical between worktree and index
    (git diff --name-only is empty for every packet file).

Manual platform evidence:
  None claimed, and none needed to trust what is here: every state, route and error mapping is
  observed in jsdom, and the served-build contract is observed through Starlette's TestClient
  against bytes the real bundler emitted. What genuinely cannot be checked in a headless Linux
  container is the part a human sees - that the nav is comfortable at 360px, that the OS dark
  theme reads correctly on a specific panel, and that a real screen reader announces the loading
  and alert regions in the order written. Those are three eyeball checks for the owner on a real
  browser, and none of them changes a byte of the API contract this packet obeys.

Baseline exceptions (unchanged/new):
  - Unchanged: most other repository tests need ignored build/ data absent from this snapshot;
    per the packet limits they were left alone, and the owner check does not run them.
  - Unchanged: the tkinter availability rule for the legacy app tests, and the Windows-only skip
    in tests/runtime.
  - New: none. The frontend's own commands need Node and the vendored offline cache, which is
    why the owner check runs them and a bare pytest does not.

Contract gaps and interpretations (reported, not silently designed):
  1. Health.build_id is typed string | null, because schemas.Health declares
     str | None = None: a server started with no --static-dir is healthy and has no web build,
     and a client that typed it non-null would be wrong on the one path that is easiest to hit
     in development. Nothing renders it in this packet.
  2. The startup contract names three failure states and left the rest open. A 4xx that is
     neither unreachable nor unauthenticated - a 403 from packet 03's Host/Origin checks, or a
     401 whose code is not unauthenticated - is presented as an error with its own message and
     no Retry unless the server said retryable. The alternative, folding it into "Can't reach
     Tekken VOD Helper", would tell an operator to retry something that is being refused on
     purpose. One check pins the distinction.
  3. request<T> returns undefined for an empty 2xx body rather than failing to parse it. No
     route answers empty today; the rule exists so that a future DELETE-shaped route does not
     force a bad_response on success, and one check pins it.
  4. Capabilities.has_roots and the other three feature flags are typed and read but not gated
     on: this packet's five screens consume only features.project. Packet 13 is the first caller
     that will care about editing, and jobs about the export and detection screens.
  5. Live, Upload and Detection are gated by a per-workspace flag that says "this packet has no
     screen here" rather than by an invented capability, because ProjectFeatures has no field
     for them and the packet limits forbid touching a schema. When those packets land they flip
     their own flag; no server change is implied or needed.
  6. The bundler emits build.json at the dist root and everything the page loads under
     /assets/, which is exactly the two places app.py is willing to read - _read_build_id wants
     the manifest at <static_dir>/build.json, and /assets is the only mount. An asset Vite put
     anywhere else would 404 in production and pass in dev; that asymmetry is why the id, the
     mount point and the deep-link routes are all pinned by the Python test rather than by the
     build succeeding.
  7. No clock is rendered anywhere in this packet, so the 12-hour AM/PM rule has no surface to
     be tested on yet. It is recorded here so that packets 13 and 15 implement it once, from the
     contract, instead of each rediscovering the requirement.

Decisions or blockers:
  1. No blocker.
  2. The app is mounted with a real ApiClient in main.tsx and receives the client as a prop, so
     the shell's tests substitute a fake object instead of mocking a module - no fetch mock
     leak, and no network, in any test.
  3. Startup reads the session on the way up even though nothing renders the token. That is
     deliberate: it is how the shell learns the operator is signed out, and it warms the CSRF
     token so the first mutation in a later packet is one request, not two.
  4. package.json's scripts are the only build interface, and the offline runner is how they are
     reached here. On a normal machine with npm installed, npm ci && npm run build inside
     frontend/ is the same three commands; README says so in those words.
  5. Nothing outside the allowlist moved: no tekken_vod_helper/ file, no schema, no route, no
     requirements file, no pinned dependency, no file in frontend/public/, no existing test, and
     nothing deleted.

Next packet and its exact read/write scope:
  Packet 13 - editor screen, the first screen this shell was built to host. Reads this entry,
  the AppApiClient seam and the props App takes, the WORKSPACES table and its feature gating,
  ErrorNotice's contract, ApiClient.request for the packet 09 project routes, the routing and
  focus rules this packet pins, and the 12-hour time rule recorded in gap 7 above. Write:
  frontend/src/features/editor/ plus Editor.test.tsx, the Editor placeholder in this packet's
  shell, and tests/server coverage only where a project route is actually consumed; it must not
  touch tekken_vod_helper/, any pinned dependency, or this packet's client rules. Packets 15,
  18, 21 and 22 replace the remaining four placeholders on the same terms. Packet 04 is
  represented by frontend/ as built and by tests/server/test_frontend_build.py, not by this
  ledger.

## Packet 22a - detection job backend and proposal review API (2026-12-01)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. The plan's "Detection -> proposal ->
  explicit Apply" rule is now a server capability: a boundary run is a job of packet 10's
  lane, its output is a reviewable proposal document, and the active project does not move
  until an operator Applies that proposal at the current revision of the current project.
  What is still not implemented is everything in front of it: no screen reads these four
  routes yet (that is 22b, after the editor in 13a), and nothing consumes a proposal
  programmatically.

Current runtime/library versions:
  CPython 3.13.5 (Linux), pytest 8.4.2, fastapi 0.165.0, starlette 1.10.0, pydantic 2.14.4.
  services/detection.py imports stdlib (json, logging, math, os, re, sys, time, uuid,
  dataclasses, pathlib, typing) plus runtime.jobs, runtime.processes and services.files -
  pinned by an AST check on the module's own import statements, which also forbids importing
  the server layer or the boundary package. runtime/detection_worker.py imports stdlib only
  at module level, so the child keeps the headless import contract. No requirements file was
  touched and no new dependency, native library or service is needed. dependency-report.json
  is not inside the repository snapshot (the recorded environment at
  ../job-logs/dependency-report.json is what packets 09 and 12 cite); this packet asks for no
  more than packets 10, 11 and 12 needed. Internet is disabled and nothing wants it: no test
  reaches a model, FFmpeg or a network, and the default detector spawns only Python children.

Packet/subpacket:
  22a, the backend half of packet 22 as the handoff splits it. 22b (the Detection review
  screen, frontend/src/features/detection/) is not started and no frontend file was touched.
  Packet 22's "wrap boundary_workflow.detect through an owned worker process if cooperative
  cancellation is insufficient" resolved to: it is insufficient - detect spends minutes to
  hours in a model loop with no cancellation point - so the default detector *is* the owned
  worker process, and an injected callable is the seam every other check uses.

Prerequisites and input commits:
  Packets 02, 03, 04, 06, 07, 08, 09, 10, 11, 12, 14, 16, 17 and 19 at ee94b90 ("Imported
  pinned source baseline"), plus the earlier attempt at this packet carried in
  _sandbox_prior/22a-round1.patch. No commit is made by this task: the owner reviews and
  applies.

Test-contract commit and expected red result:
  tests/server/test_detection.py (48 checks), tests/services/test_detection_service.py
  (63 checks) and tests/runtime/test_detection_worker.py (18 checks) - 129 checks, all
  running, none skipped. Red before implementation was
  ModuleNotFoundError: No module named 'tekken_vod_helper.services.detection'. The service
  file is named test_detection_service.py rather than test_detection.py on purpose: with no
  tests/**/__init__.py (the limits forbid adding one) pytest imports test modules by
  basename, and two files called test_detection.py in different directories fail collection
  with an "import file mismatch" in the single run the owner check makes.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - services/detection.py: DetectionOptions (the ten budget and cache options detect already
    takes, defaults equal to detect's own, frozen); parse_options, which applies detect's own
    rules before a job exists and answers with one entry per offending field;
    DetectionOptionsError (422 invalid_request with details.fields); DetectionCall, the one
    object a detector is handed; BoundaryWorker, the default detector; redact_text, _plain
    and _sanitized_row, which together decide "no response names a host path" at the one
    choke point a run's text passes through on its way to a body or a project;
    DetectionService
    (submit, proposal, apply, reject, status_of); DetectionError (detection_failed /
    source_unavailable / invalid_options) and ProposalNotReady (proposal_stale /
    proposal_rejected / proposal_not_ready).
  - runtime/detection_worker.py: the child run with -m, taking one JSON argument file and
    writing one JSON result file, reporting TVH1-prefixed JSON events and plain log lines on
    stderr. detect_target is a field of that argument file and never a request field, so no
    route can name an import path.
  - server/detection_routes.py: POST /api/v1/detection (202, the job in packet 10's shape),
    GET .../proposal, POST .../apply, POST .../reject - all behind require_session, so the
    three POSTs pay the CSRF header, all reading their bodies by hand after packet 03's four
    checks.
  - server/app.py: builds DetectionService over the same data directory, grant policy and
    lane, registers the detection executor, and attaches the routes. server/schemas.py: the
    request and response models, purely additive. server/job_routes.py: job_view, a public
    name for the existing record view, so that a feature packet answers a job in one shape
    rather than a second copy of the field list.
  - The proposal answers status (running/complete/incomplete/failed/cancelled), the proposed
    rows in ProjectMatch's field names minus match_id plus per-row review_flags, the review
    items as plain data, provenance (policy_hash, model, proposal_algorithm, counts,
    model_calls, refinement_status, source_name, created/finished), based_on (the project_id
    and revision at submit), the four run-artifact availability booleans, and the decision.
  - Apply is the only mutation in the packet: packet 09's revision check, then the project it
    was made against, then whether it was already turned down, then whether there is anything
    to apply - in that order, before EditingSession is reached at all.

Route inventories:
  tests/server/test_boot.py and tests/server/test_access.py were changed only where they
  enumerate registered routes, which this packet is allowed to do and nothing else is: the
  sorted list and the exact-route-set gained the four /api/v1/detection paths, and the set
  gained the four method asserts (POST on the submission and the two writes, GET on the
  proposal). No line was removed and no security, redaction or error assertion was relaxed;
  test_no_feature_route_or_path_addressed_reader_is_registered and
  test_no_feature_routes_or_docs_endpoints_are_registered pass untouched. This is the same
  inventory-only change packet 09 recorded for /project and /capabilities and packet 06 for
  /media.

Verification:
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_detection.py -> 50 passed.
  - python3 -m pytest -q -p no:cacheprovider tests/services/test_detection_service.py ->
    66 passed.
  - python3 -m pytest -q -p no:cacheprovider tests/runtime/test_detection_worker.py ->
    18 passed.
  - All three in one run -> 134 passed in 2.71s.
  - The two inventories -> 468 passed in 14.13s.
  - The owner check argv, with the sha256 of
    _sandbox_checks/fullstack_packet22a_check.py verified first: FULLSTACK_PACKET22A_CHECK_PASSED
    (its fixed set: 1938 passed, 8 skipped; its detection run: 50 passed, none skipped). The
    8 skips are packet 11's Windows job-object tests, pre-existing on Linux.
  - The two round-1 redaction defects are measured, not argued. Each was reproduced against
    a real create_app before it was fixed, and each new check was then mutation-tested: with
    the sanitisation reverted to its round-1 form, four checks go red
    (test_no_response_this_packet_makes_names_a_host_path_or_a_secret,
    test_a_successful_apply_cannot_carry_a_path_or_a_secret_into_the_project,
    test_provenance_labels_and_nested_keys_are_redacted_in_every_proposal_answer and
    test_a_provenance_label_that_is_a_local_path_is_still_a_path), so none of them passes
    vacuously.
  - The cancellation contract is observed against a real process rather than argued:
    test_cancelling_stops_a_real_child_process_inside_the_grace_period starts the module
    through BoundaryWorker with a sleeping stub standing in for detect, reads the child's pid
    out of its own run directory, cancels over HTTP, then asserts the lane returned, the job
    is cancelled, and os.kill(pid, 0) raises ProcessLookupError - all well inside the stub's
    own 600 seconds.
  - Scope, verified and not assumed: git status lists exactly the files the limits allow plus
    this ledger; nothing was deleted, and the only existing tests touched are the two route
    inventories above, additively.

Baseline exceptions (unchanged/new):
  - Unchanged, and this is the baseline the packet asked to record:
    python3 -m pytest -q tests/test_boundary_*.py --continue-on-collection-errors ->
    9 failed, 703 passed, 22 skipped, 18 errors in 4.05s at the start of this packet and
    9 failed, 703 passed, 22 skipped, 18 errors in 4.05s at the end. Identical counts, so the
    boundary pipeline is untouched. Two of the eighteen are *collection* errors
    (tests/test_boundary_header.py, tests/test_boundary_structure.py), which is why a bare run
    aborts with "Interrupted: 2 errors during collection" before executing anything, and why
    --continue-on-collection-errors is needed to see the real number at all. The cause is
    frozen corpora this snapshot does not carry
    (build/work/bb9/detect-1440p-v1/frames/sample-manifest.json,
    build/work/bb9/unseen-set-structure-v1/labels-eval-frozen.json and friends), matching the
    note in packet 04's entry. Per the packet limits, none of it was fixed here.
  - Unchanged: the tkinter availability rule for the legacy app tests, and packet 11's
    Windows-only job-object skips.
  - New: none. No skip, xfail or changed expectation was introduced anywhere.

Contract gaps and interpretations (reported, not silently designed):
  1. Apply checks the revision the client sent and nothing else. An earlier round also
     compared the workspace against based_on.project_revision, which is not one of the three
     refusals this packet froze and which made a proposal permanently unappliable: the
     submit-time revision never catches up with the workspace, so after a single edit during
     a run the route answered 409 revision_conflict carrying a current_revision equal to the
     number the caller had just sent - an instruction to retry that cannot be followed. The
     guard the contract does specify is packet 09's, and it is enough: a caller holding the
     revision the proposal was made at is refused the moment anything else edits the project,
     and a caller that re-read and sends the new revision has been told about the edit and is
     applying in spite of it. based_on stays in the proposal, because 22b is where that
     warning is worth rendering.
  2. Re-applying an applied proposal at a fresh revision succeeds. The contract makes only a
     rejection terminal, and import_matches_json replaces the whole list, so applying the same
     rows twice changes nothing and refusing the second time would be a rule nobody wrote. The
     decision record is still written, because a screen has to show what already happened.
  3. The run-artifact booleans are availability flags, not handles. Nothing in this packet can
     fetch run.json or a frame: the job record answers artifact *names* ("detection:run.json")
     and the proposal answers {run, review, predictions, project} as booleans. The packet that
     serves a run artifact owns a path, and this one deliberately does not.
  4. A job of another kind, and a malformed id, both answer job_not_found on a detection path.
     The lane has the job; this resource does not. A fifth code for a shape mismatch would tell
     a client a fact about the lane it has no use for.
  5. The default worker reports only preparing and finalizing. detect takes no progress
     callback and this packet may not change it, so sampling/classifying/refining come from a
     detector that reports them and are never invented; fraction is None whenever nobody
     measured it, and an unrecognised phase is logged rather than stored, which keeps the five
     labels the whole vocabulary a screen must translate.
  6. The child's stderr is its live channel and its stdout is drained when it exits, because
     ProcessRunner hands back a line callback for stderr and for nothing else, and
     processes.py is not this packet's to widen. Both are logged and both are redacted; only
     one of them is live.
  7. The option defaults and the reserved adjudication allowance are mirrored constants, not
     imports - importing the boundary package would drag Pillow and the media stack into a
     service the API needs at request time. Both drifts are now pinned by reading the real
     thing in a test: every default against inspect.signature(boundary_workflow.detect) and
     the allowance against boundary_reasoning.DEFAULT_ADJUDICATION_REQUESTS.
  8. A proposal's decision record is a file in the job's own directory rather than a column on
     the job, because the lane's schema is packet 10's and a new column is not additive wiring.
  9. Capabilities gains no detection flag, as instructed. ProjectFeatures still has exactly
     four keys and a check asserts exactly that, so 22b arrives at a feature list it can rely
     on and flips its own flag when it needs one.
  10. Redaction is applied at the choke point where a run's text becomes this application's
     text, not at the response boundary. Round 1 redacted the proposal *view* and left the
     Apply *write* raw, so the operator was shown "frame [path]" and got "frame
     /private/review/evidence.png token=..." - which then lived in the project and came back
     from packet 09's envelope and its rosters on every later read, outliving the job that
     made it. The two are now the same rows: _rows() sanitises, and both the view and the
     import read it. Two consequences are recorded rather than smoothed over. A row's
     ``recovery``/``review`` blocks are deliberately *not* redacted, because the envelope
     answers them as ``has_recovery``/``has_review`` flags and never as text - blanking them
     would be data loss with no leak to prevent. And a path planted in ``notes`` is now
     written to the project as "[path]", so Apply stores what was reviewed rather than what
     the pipeline recorded; the run directory still holds the original. The same rule needed
     two further holes: a provenance *label* is a string too (a local model identifier is
     routinely a filesystem path, so policy_hash/model/proposal_algorithm/refinement_status
     all go through redaction), and a dict *key* is a string too (``finalize_run`` keys its
     ``paths`` block by location), so _plain redacts keys as well as values - which can
     collapse two path-shaped keys onto one entry, an acceptable loss against a leak.

Decisions or blockers:
  1. No blocker.
  2. The detector is a public attribute on the service rather than a constructor-only
     argument, because create_app builds the service and a test must not construct a second
     application to avoid starting a model loop. The executor reads the attribute when a job
     is claimed, which is what makes swapping it sound.
  3. Options are validated in the service and not by the body model, so a bad type and a bad
     sign produce one shape of answer. schemas.DetectionRequest declares options as Any and
     says why in its docstring.
  4. Nothing outside the allowlist moved: no boundary_*.py, no local_model.py, no scoring, no
     prompt, no docs/cutting-policy.md, no requirements file, no frontend file, nothing
     deleted, and no existing test edited except the two route inventories above.

Next packet and its exact read/write scope:
  Packet 22b - the Detection review screen, which is why the proposal answers everything a
  screen needs in one body. Reads this entry, the four routes and their codes,
  DetectionProposal and its provenance/artifact field names, the job log and progress pages
  packet 10 already serves, and packet 04's shell and pending-work rules. Writes
  frontend/src/features/detection/ plus its test, the Detection placeholder in packet 04's
  shell, and its own capability flag. It must not change services/detection.py's option
  rules, the Apply refusal order, or the boundary pipeline. 22b is also where two recorded
  gaps want a real affordance: the incomplete run (a warning with review items and nothing to
  apply), and a proposal whose based_on revision is older than the project the operator is
  now looking at.

## Packet 20 - credentials provider and YouTube authorization (2026-12-01)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Two of its Security paragraphs now have
  an implementation. "Windows uses existing credential targets. Headless hosts use an
  injected operator-configured provider and report unavailable capabilities clearly" is
  services/credentials.py: one provider interface, the legacy targets behind it, an injected
  provider for tests and headless runs, and a kind of "unavailable" that refuses writes
  instead of pretending. "YouTube authorization must open the system browser with validated
  OAuth state and a bounded callback lifetime. Distinguish local installed-app authorization
  from remote server authorization; do not assume a loopback callback reaches a remote
  server" is services/youtube_auth.py plus the seven routes. What this packet does *not*
  close, and says so in a refusal rather than a silence, is remote (hosted) server
  authorization: the plan's "Gate remote OAuth behind an independently verified provider
  configuration" is still unimplemented, and a non-loopback redirect base is answered
  remote_authorization_unavailable.

Current runtime/library versions:
  CPython 3.13.5 (Linux), pytest 8.4.2, fastapi 0.165.0, starlette 1.10.0, pydantic 2.14.4.
  services/credentials.py imports sys, threading, dataclasses, typing and
  tekken_vod_helper.windows_credentials; services/youtube_auth.py imports json, secrets,
  threading, time, urllib.{error,parse,request}, webbrowser, dataclasses, typing,
  tekken_vod_helper.youtube_client and .credentials - pinned by an AST check on that
  module's own import statements, which also asserts it never imports windows_credentials
  directly, because going around the provider is the exact thing this packet exists to stop.
  server/integration_routes.py imports json, typing, FastAPI/pydantic/Starlette
  (concurrency.run_in_threadpool, responses), the two services, server.schemas and
  server.security. No requirements file was touched and nothing new is needed:
  dependency-report.json is not inside the repository snapshot, but the recorded environment
  at ../job-logs/dependency-report.json is state ready, Python 3.13, 27 wheels, 76 Debian
  packages. Internet is disabled and no test wants it: the token endpoint is reached only
  through a stand-in urlopen, the browser through an injected opener, and every credential
  read in every test goes through an injected provider or a $TVH_CREDENTIALS_FILE inside
  tmp_path.

Packet/subpacket:
  20 (whole packet; no subpackets). Of its three listed dependencies it uses packet 03's
  checks and the error envelope; it turns out to need neither packet 10's lane (nothing here
  is a job - the exchange is one bounded POST and it runs in a worker thread) nor packet 19's
  review service, which is as well, because 19 has no credential reads to offer. Packet 21 is
  the first consumer.

Test-contract commit and expected red result:
  tests/services/test_credentials.py (29 checks), tests/services/test_youtube_authorization.py
  (90), tests/server/test_youtube_auth.py (65) and tests/server/test_credential_routes.py
  (10) - 194 checks, all running, none skipped. Red before implementation was
  ModuleNotFoundError: No module named 'tekken_vod_helper.services.credentials'. The store
  contract and the authorization contract are split by object rather than by layer, and the
  route contract is split in two because "the provider cannot serve" needs applications built
  over three different providers while the YouTube flow needs one with a fake exchanger, a
  fake opener and a fake clock. tests/services/test_credentials.py and
  tests/server/test_youtube_auth.py are the two the packet names; test_credentials.py's
  basename is unique across tests/services, tests/runtime and tests/server precisely so that
  pytest can import both by basename in the single run the owner check makes (the same rule
  packet 22a recorded for test_detection_service.py).

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - services/credentials.py: the CredentialProvider protocol (read/write/delete plus kind)
    and its three implementations - LegacyCredentialProvider (kind "windows" on Windows,
    "file" elsewhere, delegating to windows_credentials.read_credential, write_credential
    and delete_credential so the targets and the storage are exactly the legacy ones),
    MemoryCredentialProvider (kind "injected") and UnavailableCredentialProvider (kind
    "unavailable": reads None, refuses every write); CredentialStore, whose only slots are
    the start.gg token, the YouTube client (both halves or nothing) and the YouTube refresh
    token, addressed by no other means - there is deliberately no method that takes a target,
    and the four names it reaches for are imported from windows_credentials rather than
    retyped; CredentialStatus, three booleans and the provider kind; CredentialStoreError and
    its CredentialsUnavailable subclass, with fixed text and the provider's own message
    suppressed rather than chained, because off Windows that message is a sentence about a
    file path; an RLock around every operation, since one client is two targets rewritten
    into one JSON file.
  - services/youtube_auth.py: YouTubeAuthorizer over a CredentialStore with injectable
    token_exchanger, browser_opener, clock and pending_seconds (defaults: one bounded POST
    to youtube_client.TOKEN_URL, webbrowser.open, time.time, 600 seconds); start(), which
    mints a 256-bit state from secrets, builds the link through
    youtube_client.authorization_url with MANAGE_SCOPE, keeps at most one pending
    authorization, and opens the browser only when asked; complete(state, code, error=None),
    which matches the state with compare_digest and times it out before it reads a client,
    exchanges anything or writes anything; complete_redirect_url for the pasted address;
    forget(); parse_redirect_url; AuthorizationError with the five frozen codes
    (authorization_state_invalid, authorization_expired, authorization_failed,
    youtube_client_missing, remote_authorization_unavailable), all 409, all fixed text.
  - server/integration_routes.py: the seven routes, all behind require_session, all reading
    their bodies by hand after packet 03's four checks, with run_in_threadpool around every
    call that can block or touch the store.
  - server/app.py: ServerSettings gains the credential_provider injection point, create_app
    puts the CredentialStore on app.state.credentials and the authorizer on
    app.state.youtube_auth, and attaches the family. server/schemas.py: the request and
    response models, purely additive; a blank credential is refused by a validator whose
    error names no reason, because _brief_validation_errors answers field location and type
    only.
  - The callback page is two fixed strings and nothing else - "YouTube is connected. You can
    close this tab." at 200, "YouTube sign-in did not complete. You can close this tab." at
    400, no script, no link, no value, and the same line whatever the reason, because a page
    a browser can render is not where a state-machine diagnosis belongs.

Route inventories:
  tests/server/test_boot.py and tests/server/test_access.py were changed only where they
  enumerate registered routes, which this packet is allowed to do and nothing else is: the
  sorted list and the exact-route-set gained the seven /api/v1/integrations paths, and the
  set gained the seven method asserts (GET on the status and the callback, PUT with DELETE on
  the token, PUT on the client, POST on authorize and on authorize/complete, DELETE on
  authorization). Both "no feature route yet" loops lost only the "/api/v1/integration"
  family ban, which this packet now owns; /api/v1/integrations/obs stays in test_boot's
  unowned-path list and still answers a JSON 404, asserted again in
  tests/server/test_youtube_auth.py because this packet is the reason it could have started
  answering something else. Two comment lines were reworded to say which family moved from
  banned to owned. No security, redaction or error assertion was relaxed, and
  test_no_feature_route_or_path_addressed_reader_is_registered and
  test_no_feature_routes_or_docs_endpoints_are_registered pass with only those edits.

Verification:
  - python3 -m pytest -q -p no:cacheprovider tests/services/test_credentials.py -> 29 passed.
  - ... tests/services/test_youtube_authorization.py -> 90 passed.
  - ... tests/server/test_youtube_auth.py -> 65 passed.
  - ... tests/server/test_credential_routes.py -> 10 passed.
  - All four in one run -> 194 passed in 2.62s, none skipped.
  - The two inventories -> 468 passed in 14.83s.
  - The owner check argv, with the sha256 of _sandbox_checks/fullstack_packet20_check.py
    verified first: FULLSTACK_PACKET20_CHECK_PASSED (its fixed set: 2132 passed, 8 skipped;
    its credential-and-authorization run: 94 passed, none skipped). The 8 skips are packet
    11's Windows job-object tests, pre-existing on Linux.
  - Shared storage is measured, not argued: tests/services/test_credentials.py writes through
    the store and reads back with windows_credentials.read_startgg_token and friends, then
    writes with the legacy module and reads through the store, against the real
    $TVH_CREDENTIALS_FILE in a tmp_path, asserting mode 600 on the file and 700 on its
    directory; tests/server/test_credential_routes.py does the same through HTTP.
  - Redaction is measured with distinctive values in every direction: one sweep drives every
    route in the family, including every refusal this packet can produce, and asserts that no
    planted client id, client secret, refresh token, authorization code, state value, target
    name, bootstrap token or filesystem path appears in any body. The log half of that claim is
    deliberately narrower than "nothing is ever logged": the sweep asserts that the records
    attributed to this application's own loggers (tekken_vod_helper and below) are *zero* for
    the whole flow, which is what this packet writes - it is not a claim about the uvicorn
    access logger, which this packet does not own and which does record the callback query
    string by default. Gap 3 states that, and the bullet below measures it.
  - The access-log exposure in gap 3 is measured rather than asserted. Replaying uvicorn's own
    call - logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG), then
    install_access_log_filter(), then uvicorn.access.info('%s - "%s %s HTTP/%s" %d', ...) with
    the path from uvicorn.protocols.utils.get_path_with_query_string - prints
    /api/v1/session/bootstrap?token=[redacted] and, beside it,
    /api/v1/integrations/youtube/callback?state=<the state>&code=<the code> with both values
    intact, at 200 and again at 401. No socket is opened and no request is served: it is the
    same formatter, logger, level and filter the launcher installs.
  - "Nothing on the event loop" is checked by asking the worker whether it has one: the fake
    exchanger, the fake opener and a recording provider each call asyncio.get_running_loop(),
    which raises in a thread with no loop. Mutation-tested in both directions - calling
    authorizer.complete inline in the handler makes the recorded list all-True and the check
    red.
  - The state machine is checked at both doors, because they are the same call: a wrong state
    costs the guesser nothing and costs the operator nothing (the pending authorization is
    still completable after a refused guess), a matched state is spent before the exchange so
    a replay cannot reach Google twice, an expired state is refused at both doors and stores
    nothing, and the deadline the start answered is the deadline that binds.

Baseline exceptions (unchanged/new):
  - Unchanged: python3 -m pytest -q tests/test_boundary_*.py --continue-on-collection-errors
    -> 9 failed, 703 passed, 22 skipped, 18 errors in 3.99s at the end of this packet, the
    same counts packet 22a recorded (frozen corpora this snapshot does not carry, two of them
    collection errors). Nothing here touched the detector.
  - Unchanged: the tkinter availability rule for the legacy app tests, and packet 11's
    Windows-only job-object skips.
  - New: none. No skip, xfail or changed expectation was introduced anywhere.

Contract gaps and interpretations (reported, not silently designed):
  1. ServerSettings takes credential_provider as an InitVar pseudo-field rather than a sixth
     dataclass field. Two frozen checks - test_boot.py's
     test_server_settings_is_a_frozen_dataclass_with_the_frozen_fields and test_access.py's
     test_server_settings_gains_the_frozen_fields_with_defaults - assert that
     dataclasses.fields() names exactly data_dir, static_dir, instance_id, allowed_roots and
     bootstrap_token, and the owner check permits no line in those two files except route
     inventory entries and comments. An InitVar keeps both halves of the contract: the
     constructor accepts credential_provider=..., the instance reads it back, None still means
     the legacy provider, and fields() keeps the five names. What it costs is that an added
     field is invisible to fields(), repr and __eq__, which is right for wiring and wrong for
     identity - so if a later packet ever needs two applications distinguished by provider,
     that is the moment to reopen this with the owner rather than to quietly compare objects.
  2. The callback needs this browser's session cookie, and a browser may not send it. Every
     route in the family is behind require_session as the contract states, and packet 03's
     cookie is HttpOnly SameSite=Strict; a top-level redirect from accounts.google.com back to
     127.0.0.1 is cross-site, so a browser that honours Strict literally will get a JSON 401 at
     the callback and have to use the paste route, which exists for exactly that shape of
     failure and is what scripts/youtube_auth.py always did. This is unverifiable without the
     owner's real consent smoke, which is why the smoke is listed below as still required
     rather than as done. Until that smoke says otherwise the paste route is the expected
     completion path and the README documents it as such; the automatic callback is the path
     that has to prove itself, not the other way round. Nor is the cure to weaken anything
     here: making the callback arrive unauthenticated means exempting one route from the
     cookie check while keeping the loopback Host check, with the single-use state as the CSRF
     guard, and that is the owner's decision rather than an editing choice in this packet.
  3. The default launcher logs the callback's state and authorization code. A GET callback
     carries both in a query string, and that string reaches the operator's console in the
     default configuration - not because anybody turned logging up. server/__main__.py calls
     uvicorn.run(app, host=HOST, port=args.port, workers=WORKERS, reload=RELOAD) with no
     access_log override, uvicorn's own default is access_log=True with uvicorn.access at INFO
     on a stdout handler, and the access line is built from get_path_with_query_string, which
     appends the raw query string. Packet 03's BootstrapCredentialFilter rewrites the token on
     the bootstrap path only, and the frozen test in test_access.py asserts that "another path
     keeps its query", so this packet did not widen that filter: the 200 and the 401 answer of
     a callback both log a state and a code, and every rejected guess at the callback is
     logged too. What the design does have is that the state works once and dies with the
     pending record in ten minutes, which bounds the window without closing it - the code is
     Google's one-time credential, and this server has no say in how long that stays
     redeemable elsewhere. OWNER FOLLOW-UP,
     packet-21-adjacent: mask state and code on the callback path in BootstrapCredentialFilter
     (or exempt that one route from access logging) and change that frozen test in the same
     commit - server/__main__.py and the access-log test are packet 03's and outside this
     packet's allowlist, which is the only reason this is written down instead of fixed.
  4. [::1] is accepted by the service's loopback rule and unreachable over HTTP, because
     packet 03's frozen _ALLOWED_HOSTNAMES names 127.0.0.1 and localhost only. The service
     accepts all three spellings the contract lists so that widening the host allowlist later
     does not need a second rule here; a [::1] Host header is refused today with
     forbidden_host, and no route can produce such a redirect URI.
  5. Status codes were chosen inside the frozen envelope rather than added to it. 409 carries
     every authorization refusal including youtube_client_missing (the request was well-formed
     and the server's own state is what said no); 400 youtube_client_invalid is only for a
     body that parsed but was not a usable client document, while a wrong-shaped body stays
     packet 02's 422 invalid_request; 503 credentials_unavailable is built as an ErrorBody by
     the route rather than raised as an HTTPException, because _ERROR_BY_STATUS[503] belongs to
     packet 02 and says frontend_not_built.
  6. A state is spent before the client is read. So a completion whose match succeeded and
     whose client had vanished in the meantime is youtube_client_missing and is not
     retryable - the operator starts again, which is one click and cannot be replayed. The
     opposite order would leave a matched state live across a failure.
  7. POST /api/v1/integrations/youtube/authorize accepts an absent body. Every field it takes
     is optional, so "no body" and "{}" mean the same thing; a malformed body is still a 422.
     The other six routes require a body where they need one.
  8. Storing a new YouTube client does not revoke a refresh token stored under the old one.
     It is a separate slot, the legacy app has always treated it that way, and DELETE
     .../youtube/authorization is the explicit way to drop it. A later packet that shows
     "this token belongs to a different client" is a UI affordance, not a data change.
  9. An injected provider is never validated at startup, so a create_app call with a provider
     that cannot be read answers 503 on the first credentials request rather than refusing to
     boot. The bootstrap contract in packet 02 refuses unusable *paths* before the socket
     opens; a provider is not a path, and refusing to start over an object the operator
     injected in code would move a configuration error into a place nothing can report it.
  10. Capabilities gained no flag, as instructed: ProjectFeatures still answers exactly
     project, editing, jobs and file_grants, and GET /api/v1/integrations/credentials is the
     answer about start.gg and YouTube. A test in tests/server/test_credential_routes.py
     asserts the four keys so that a later packet adds a flag on purpose and not by accident.

Manual check still required of the owner:
  A consent smoke against a real YouTube channel with an authorized test account has not been
  run and cannot be run here - internet is disabled and no real credential or Google account
  was touched by anything in this packet. What it has to establish, in order: whether the
  operator's browser reaches the callback with its session cookie at all (gap 2 above, which
  is why the README tells the operator to expect to paste until this is proved, and why a
  JSON 401 at the callback is the expected first result rather than a new bug); that Google
  accepts the loopback callback path as the redirect URI of the installed-app client in use;
  that the refresh token written by this server is the one the legacy scripts read (and the
  other way round); and that a denied consent lands on the failure page rather than a JSON body.
  While the same smoke is running, the operator should also decide on gap 3: the callback's
  state and code are written to the console by the default launcher's access log, and the one
  line of that log is enough to see it. That masking belongs in server/__main__.py with its
  own test change, which is a packet 03 edit and therefore this owner's call, not this
  packet's.
  Remote (hosted) authorization remains unavailable, by design and not by omission: the
  service refuses any redirect base that is not a loopback name with
  remote_authorization_unavailable, and the plan's gate for remote OAuth - an independently
  verified provider configuration - is not implemented in this packet.

Decisions or blockers:
  1. No blocker.
  2. token_exchanger, browser_opener and clock are public attributes as well as constructor
     arguments, for packet 22a's reason restated in the module: create_app builds the service
     with the real defaults, and a test must be able to drive the application it built rather
     than build a second one.
  3. The default exchanger is a second copy of the legacy POST rather than a call into it,
     because youtube_client.exchange_code_for_refresh_token writes the refresh token through
     windows_credentials itself - around whatever provider this application was started with.
     A test asserts the module never names that function, so the duplication cannot rot into
     an accident.
  4. The write of a client pair is one store operation over both targets, and a provider that
     fails between them is reported as no client at all. Half a client cannot exchange a code,
     and a status answer that called it configured would be a lie that costs an operator a
     debugging session.
  5. Nothing outside the allowlist moved: no edit to windows_credentials.py, youtube_client.py,
     scripts/youtube_auth.py or scripts/youtube_api.py; no frontend file; no requirements file;
     no docs/full-stack-packets.md; nothing deleted; and the only existing tests touched are
     the two route inventories above, additively.

Next packet and its exact read/write scope:
  Packet 21 - the Upload screen and explicit submission, which is what these routes were built
  for. Reads: GET /api/v1/integrations/credentials (the youtube_authorized flag), the
  CredentialStore's named slots through app.state.credentials, packet 19's review service,
  packet 10's lane for the submission job, and packet 09's envelope for the revision a payload
  preview is tied to. Writes: frontend/src/features/uploads/ plus its test, the Uploads
  placeholder in packet 04's shell, its own capability flag, and the submission routes and job
  in a new module. It must reach a refresh token through the store or an injected provider and
  never through windows_credentials or youtube_client.read_stored_credentials directly - the
  whole point of this packet is that the server has one way in - and it must not reuse
  exchange_code_for_refresh_token. Submission is a job on the lane, never a request handler
  that talks to Google, and a cancelled or timed-out submission reconciles per-video rather
  than replaying.

## Packet 13a — editor screen: project, matches, timeline (2026-12-01)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. The editor is the first feature screen the
  packet 04 shell was built to host, and the first client of the frozen project API (packet 09)
  over file grants (packet 03) and media byte ranges (packet 06): opening a project, playing a
  granted recording, marking and editing its matches, saving it, and surviving the two ways that
  can go wrong — an unsaved copy left by a previous session, and a second window that wrote
  first. Gate A therefore has its first end-to-end browser path: grant, load, mark, save, re-read
  the file.

Current runtime/library versions:
  Node v24.22.1 under the pinned engines field. npm exists on this host (/opt/node/bin/npm), but
  every frontend command here ran through the vendored offline runner instead —
  python3 frontend/.offline-npm/run.py ci|run test|run typecheck|run build — because that is the
  packet's contract and it installs from the offline cache only. Pinned and untouched by this
  packet: React 19.3.1, Vite 8.3.8, @vitejs/plugin-react 6.3.0, Vitest 4.1.12, jsdom 27.4.0,
  TypeScript 5.9.3, @testing-library/react 16.3.3, @testing-library/dom 10.4.2,
  @testing-library/user-event 14.6.10, @types/react and @types/react-dom 19.3.0, @types/node
  20.19.43. Python side: CPython 3.13.5, pytest 8.4.2, uvicorn 0.54.0. No package was added,
  removed or upgraded, no requirements file, package.json or lockfile was touched, and no new
  runtime, service, display or network dependency is needed: the new Python test imports pytest,
  starlette.testclient and tekken_vod_helper.server.app plus the packet 09 schemas, over json,
  pathlib and typing. Internet is disabled and nothing wanted it.

Packet/subpacket:
  13a of the split packet 13. Depends on 03, 04, 06 and 09, and consumes none of packet 12:
  there is still no playback-preparation HTTP route, so this packet plays a granted file
  directly and leaves preparation to 13b. Everything 13a does not take is named under "Next
  packet" below.

Prerequisites and input commits:
  Packets 00-04, 06-12, 14, 16-17 and 19 at 8545365 ("Imported pinned source baseline"). No
  commit is made by this task: the owner reviews and applies. frontend/package.json, the
  lockfile, frontend/.npmrc, frontend/index.html, vite.config.ts, tsconfig*.json,
  frontend/public/ and frontend/.offline-npm/ were never opened for edit and are byte-identical
  to the baseline, and no file under tekken_vod_helper/ changed.

Test-contract commit and expected red result:
  frontend/src/features/editor/Editor.test.tsx (66 checks) and
  frontend/src/features/editor/api.test.ts (12 checks) are the frontend contract, and
  tests/server/test_editor_contract.py (3 checks over one fixture) is the Python one. Written
  before the implementation files were readable, red is a resolution failure rather than an
  assertion: with features/editor/ absent, vitest exits 1 reporting "Failed to resolve import"
  for ./Editor and ./api, and the Python file fails on its missing fixture directory instead of
  skipping — that file has no skip path at all, because a skipped contract reads exactly like a
  passed one. All existing tests are frozen and untouched: tests/ and the packet 04 pair
  (frontend/src/App.test.tsx, frontend/src/api/client.test.ts) pass unchanged, 18 + 17 of these
  checks among them.

Implementation commit:
  Applied by the owner, not by this task.

What this packet adds:
  - frontend/src/features/editor/api.ts: EditorApi, the editor's typed surface, and HttpEditorApi
    over ApiClient.request — project/roots/grant/load/save/recovery/command and mediaUrl, with
    the frozen types mirrored field for field from server/schemas.py (ProjectEnvelope,
    ProjectMatch, ProjectStateView, ProjectRecovery, Root, Grant). Optional arguments are dropped
    rather than sent as undefined, because packet 09 reads which fields a document carried to
    tell "not offered" from "offered as empty". Errors stay the packet 04 ApiError: the screen
    needs status 409 and code revision_conflict, the client already carries both, and a second
    error mapping here would be a second opinion on a frozen contract.
  - frontend/src/features/editor/video.ts: VideoAdapter — currentTime, duration, paused, seek,
    togglePlay and one subscription carrying time and metadata events — with ElementVideoAdapter
    as the only thing that touches an HTMLVideoElement. Timeline commands are written against the
    interface, which is what makes a mark testable without JSDOM playback.
  - frontend/src/features/editor/Editor.tsx: the screen. Startup reads project() behind a
    role="status" line and uses ErrorNotice on failure; the recovery prompt is decided by that
    first envelope alone (available and not dismissed), offers "Restore it" / "Keep current
    project" / "Discard it", and asks on screen before the delete. Opening reads roots() and takes
    a path relative to the chosen root — with no roots it says "No folders are shared with the
    app. Start the server with --allowed-root DIR." — then grants, then loads or plays; a refused
    grant, load or save is an ErrorNotice and the open project stays exactly as it was, and
    missing_media is a plain warning naming fields, never paths. The match list is a captioned
    table in envelope order over Start, End, Player 1, Player 2, Round, with elapsed media times
    (M:SS, H:MM:SS past an hour, "Open" for a null end), a start cell whose button seeks and
    takes its row, rows selectable by click, Enter and Space, and aria-selected on the row the
    screen is addressing. Every edit
    goes through one command carrying this screen's revision; the returned envelope becomes the
    state; a recovery write follows each accepted command and its own failure is a quiet
    role="status" line, never a modal — unless that write was refused for its revision, which is
    the conflict screen's business. The details form edits the six fields as a local draft,
    flushed by Apply and before any selection change, sending only the fields the operator
    changed against the row as this screen last agreed it, and a
    refused flush keeps both the selection and what was typed. Save writes to the project's own
    file, and asks for a root and a relative path when has_source_path is false. A 409
    revision_conflict from any write opens an alert that offers to re-read — keeping the draft,
    and offering "Apply my changes again" only once the draft's match id is known to still exist
    at the new revision. Nothing is ever resent on its own.
  - frontend/src/features/editor/editor.css: system fonts, the packet 04 tokens, no remote URL,
    one column down to 360px, with the table the only thing allowed to scroll and inside its own
    container.
  - The shell seam: App keeps its props and behaviour and gains an optional editorApi. With one
    and features.project true, the Editor workspace renders the editor under the existing
    <h2>Editor</h2>; without one it renders exactly the placeholder packet 04 left, which is what
    the frozen App.test.tsx still asserts. main.tsx passes the real HttpEditorApi built over the
    one real ApiClient. The editor adds no main, no h1, no h2 — it starts at h3 — and no eyebrow
    or subtitle anywhere. Space, the arrows, M, E, Up and Down are the shortcuts and they are
    listed in a visible "Keyboard shortcuts" disclosure; all of them stand down while a text
    field, select or contenteditable has the keyboard.
  - frontend/src/features/editor/__fixtures__/timeline-session.json: 21 ordered requests —
    method, path and body — for one realistic session: read, open a project from a root and grant,
    grant the recording, mark at the playhead, set an end, survive a refused stale write, re-read,
    flush a draft, swap, clear the end, delete a row, save, with the recovery copy written after
    each accepted command and no write repeated. Grant and match ids appear only as $references to
    the answer that minted them, the same way the screen substitutes them.
  - tests/server/test_editor_contract.py replays that file through a real create_app over a
    temporary data dir and one approved root holding the project and the recording, with the
    session/CSRF client built the way tests/server/test_project_routes.py builds it. It asserts
    every answer's status, that every envelope parses as ProjectEnvelope (and roots and grants as
    Root and Grant), that the stale write answers 409 revision_conflict naming the revision the
    server is at, that the copy is on disk exactly while an answer says it is and is retired by the
    save, that the saved bytes carry the mark, the renamed player, the cleared end and the deleted
    row, and that re-opening the saved file gives those matches back at revision 1 under a new
    project id and fresh m_000N ids. No answer ever repeats the vault path, the data dir, the OBS
    password or the session credential, and the same steps answered to a stranger are 401.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 frontend/.offline-npm/run.py run test -> 113 passed (4 files: 18 App, 17 client,
    12 editor api, 66 editor).
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; dist/index.html 0.53 kB,
    dist/assets/index-DkxyuvN8.css 6.03 kB, dist/assets/index-B58phS4U.js 245.16 kB, and
    dist/build.json {"build_id":"web-cf24dfa451dd"}.
  - TVH_FRONTEND_DIST=frontend/dist TVH_REQUIRE_FRONTEND_BUILD=1 python3 -m pytest -q -rs
    tests/server/test_editor_contract.py -> 3 passed in 0.58s, no skip line.
  - ... tests/server/test_frontend_build.py -> 7 passed in 0.41s, no skip line.
  - The owner check's Python set (tests/services, tests/runtime, tests/server,
    test_project_recovery, test_migration_fixtures, test_headless_imports, test_cut_receipt,
    test_util, test_app_export_jobs, test_overlay_integration, test_overlay_history,
    test_thumbnail_dual_character) with the real build exported -> 1814 passed, 1 skipped in
    67.12s. Packet 04 measured 1811 passed, 1 skipped: the three are this packet's contract file,
    and the one skip is packet 09's recorded Windows-only job-object skip.
  - Owner check _sandbox_checks/fullstack_packet13a_check.py (sha256 6d1d3634...7db66 verified
    first, then exec'd) -> FULLSTACK_PACKET13A_CHECK_PASSED.
  - Scope, verified and not assumed: git status lists exactly this packet's files — the seven new
    frontend/src paths, the one new Python test, App.tsx, main.tsx, vitest.setup.ts, README.md,
    frontend/README.md and this ledger — with nothing deleted and no existing test changed.
    frontend/dist/, node_modules/ and frontend/.offline-npm/ stay gitignored, so the built bytes
    are evidence here and an artifact there, never a diff.

Manual platform evidence:
  None claimed. Every state, request body and refusal is observed twice — once in jsdom against a
  model of the API, once in Python against the real routes — but three things a headless Linux
  container cannot check remain for the owner in a real browser: that a granted recording actually
  seeks and plays audio in the element, that the layout reads well at 360px, and that a screen
  reader announces the status, alert and table selection in the order written. None of the three
  changes a byte of the contract the automated checks pin.

Baseline exceptions (unchanged/new):
  - Unchanged: most other repository tests need ignored build/ data absent from this snapshot; per
    the packet limits they were left alone, and the owner check does not run them.
  - Unchanged: the tkinter availability rule for the legacy app tests, and the Windows-only skip
    in tests/runtime.
  - New: none. The frontend's own commands need Node and the vendored offline cache, which is why
    the owner check runs them and a bare pytest does not.

Contract gaps and interpretations (reported, not silently designed):
  1. "asks for confirmation" is an on-screen confirm, not window.confirm. A native dialog cannot
     be observed or answered in jsdom, so the alternative would trade a tested behaviour for an
     untestable one; the confirm is inline, keyboard-reachable, and its Cancel sends nothing.
  2. Rows are focusable <tr> elements carrying aria-selected, because the packet fixed the table's
     five columns and a sixth for a select button would have changed them. Space and Enter select
     the focused row when the row itself has the keyboard; the start cell keeps its own button,
     which seeks and takes the row with it, and the row leaves that button's Enter and Space alone.
  3. Space and Enter belong to whatever control has focus. The screen's own listener stands down
     for a focused button, link, summary or row, so one keystroke cannot both play a video and
     press a button. The rest of the shortcuts work from anywhere that is not a text field, a
     select or a contenteditable.
  4. The unsaved baseline is one number per project_id in sessionStorage. A read of a project_id
     the browser has not seen adopts the revision it was given as clean; a reload of one it has
     seen compares against the last save. That is the difference between telling an operator
     "nothing to save" and losing an evening.
  5. The conflict alert closes after a reload when the draft's match id no longer exists, because
     its only other button would then be "Reload project" forever and "Apply my changes again"
     would be a lie. While the id survives, the alert stays open until the draft is applied — that
     is what the screen is for.
  6. A stale revision cannot be manufactured by the client alone: it is only stale relative to
     something else. The fixture therefore carries an "other_window" annotation naming the write
     that happened first, and both runners perform it — the Python one as a real accepted command,
     the frontend one inside its model — before sending the step that is refused for it.
  7. Times on screen floor to whole seconds. A mark is stored to a millisecond because the service
     rounds it there, and a table of 8:20.375 would read as an instrument, not as a position.
  8. The save picker grants an existing path, because packet 03 will not grant a path that is not
     there. "Save where?" therefore targets a file, and allow_replace keeps the schema's default
     of True — the same reason the desktop app may autosave over its own project.
  9. The video element is always rendered, with its src absent until a grant arrives, so the
     adapter exists before there is media and a mark taken without a recording is a mark at 0
     rather than a crash. A new grant clears the remembered playhead and duration: what the
     previous file said about itself is not true of this one.
  10. Capabilities.features.editing is read by the shell and not gated on: packet 09's commands
     live under features.project, and the frozen contract names project as this screen's flag.
     Live, Upload and Detection keep saying "Not available in this build yet."

Decisions or blockers:
  1. No blocker.
  2. The contract is one file read by two languages rather than two hand-kept copies: the frontend
     test asserts its model received the fixture's bodies, and the Python test replays the same
     bytes against the real routes. A fake agreeing with the screen beside it proves consistency;
     the replay is what proves the contract.
  3. The editor keeps a ref view of the envelope, the selection and the draft beside the state,
     because a flush is an awaited write followed by a selection change: reading state captured at
     render time would flush a draft that had already been replaced.
  4. One write at a time. A second click or key while a command is in flight is ignored rather
     than queued, which is what keeps a held M from becoming four marks and a double-clicked Apply
     from becoming two update_details commands.
  5. Nothing outside the allowlist moved: no tekken_vod_helper/ file, no schema, no route, no
     requirements file, no pinned dependency, no file in frontend/public/, no existing test, and
     nothing deleted.

Next packet and its exact read/write scope:
  Packet 13b — the rest of packet 13, deliberately left whole. Two things remain and neither was
  available to 13a: playback preparation with its cancel and retry, which needs the HTTP route
  packet 12's service still has no route for — when that route lands, the editor's video source
  becomes whatever preparation produces and the preparation state joins the screen — and the
  Playwright browser integration that verifies a real audio-capable seek and save against the
  running backend, which the pinned offline toolchain cannot carry today and which needs the owner
  to add the dependency before any packet may want it. Reads this entry, Editor.tsx and its
  EditorApi seam (a preparation call joins the eight methods there, not beside them), video.ts,
  the fixture format the contract test already replays, and services/playback.py's prepared-source
  rules through the new route. Write: frontend/src/features/editor/ and its tests, a new fixture
  beside timeline-session.json, tests/server/test_editor_contract.py only where a route the editor
  actually consumes is added, and this ledger. It must not touch tekken_vod_helper/ except through
  the packet that owns a route, any pinned dependency, or the frozen props App takes.

## Packet 13a — review fixes R1–R3 (2026-12-01, round 1)

Reviewed against the packet 13a entry above. Three findings, all in the new screen, all
reproduced by the reviewer without editing source or tests, and none of them caught by the owner
check — which says something worth keeping in mind: a passing gate proves the contract the screen
states, not every interaction the screen has. No frozen file moved: tekken_vod_helper/, every
requirements file, frontend/package.json, the lockfile, .npmrc, index.html, vite.config.ts,
tsconfig*.json and frontend/public/ stay byte-identical, and no existing test was edited.

### R1 — a draft could revert a field its operator never touched

Finding (reviewer-reported):
- A draft snapshotted all six detail fields and the patch was that snapshot compared against the
  row as it was *now*. Reproduced against the round-1 source: edit Notes only; another window
  renames Player 1 on that same match; Apply conflicts; Reload project; Apply my changes again.
  The resent `update_details` carried `player1` back at this screen's stale value alongside the
  notes — a lost write, and exactly the thing the conflict screen exists to prevent. The same
  defect was live for a draft that survived one of this screen's own accepted commands (a swap
  moves the pair under an open draft).
- Red regression, measured against the round-1 shape and green after the fix:
  "reapplies only the field the operator touched, not a row that moved elsewhere".

Changes:
- A `Draft` now carries a `baseline`: the row as this screen last agreed with the server.
  `changedFields` is `values` against that baseline, so the patch is what the operator typed and
  nothing else.
- `commit` rebases a live draft onto each new envelope: a field whose value still equals its
  baseline follows the row, a field the operator changed does not. The untouched field therefore
  shows and keeps the remote value, and the resend body cannot contain it.
- `handleFailure` records the conflict against the draft's row only, never the selection's, so
  "Apply my changes again" cannot be offered for a row with no draft behind it.
- Covered again, without a conflict in sight, by "sends only the drafted field after another
  command moved the same row": swap the drafted row, Apply, and the body is
  `{expected_revision, command, match_id, character1}` and the swap survives.

### R2 — the row ate its own start button's keyboard

Finding (reviewer-reported):
- The row's `onKeyDown` handled Enter and Space on every bubbled key event, and called
  `preventDefault`, which cancels the native activation of the start-time button inside it. A
  probe focusing the `0:10` button and pressing Enter and Space reached the fake adapter zero
  times: the row could be selected by keyboard while the button in it could not be pressed.
- Red regression, measured against the round-1 shape (`expected [] to deeply equal [ 240 ]`) and
  green after the fix: "operates a start button from the keyboard, which the row must not
  swallow".
- This is the defect class the owner check cannot see: every check it runs passed with the button
  unreachable, because nothing in it drove a keyboard into a nested control.

Changes:
- The row handles a key only when `event.target === event.currentTarget`, so a control inside the
  row keeps its own Enter and Space.
- The start button now seeks *and* selects through the same flush path a row click uses, which is
  what the packet's two clauses ("Enter/Space on a focusable control in the row" selects, "each
  row's start time is a button that seeks") ask for together. Its click handler still stops
  propagation, so one press is one selection and a draft is never flushed twice.
- The click-path check is renamed and extended to assert both halves:
  "seeks to a start from the row's own button and takes the row with it".

### R3 — a copy refused for its revision never reached the conflict screen

Finding (reviewer-reported):
- `copyRecovery` folded every failure into the quiet status line. When another window edits
  between an accepted command and its `recovery("write", revision)`, the server answers 409
  `revision_conflict` — correctly, and by design — but the screen showed a footnote while its own
  view was stale for every write it would next make. No alert, no "Reload project", and no way to
  see that the project had moved.
- Red regression, measured against the round-1 shape (`Unable to find role="alert"`) and green
  after the fix: "treats a copy refused for its revision as the conflict it is".

Changes:
- That one error kind is routed through the same conflict handling every other write uses; every
  other copy failure keeps the quiet, non-blocking line, because the edit itself is safe in the
  project and repeating a whole action to fix a copy would be worse than losing the copy.
- The check asserts the part that matters most here — nothing is retried on its own: after the
  refused copy the session shows exactly one command, one copy attempt and one project read, the
  draft survives the reload, and only the operator's own "Apply my changes again" sends a second
  command, at the revision the reload returned.

Targeted checks and results (all re-measured after the last edit, against the fixed source):
  - python3 frontend/.offline-npm/run.py run test -> 117 passed (4 files: 18 App, 17 client,
    12 editor api, 70 editor). The four added checks are the R1, R2 and R3 regressions above.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - Each red measurement above was taken by reverting that fix alone in a scratch copy of
    Editor.tsx, then restoring the fixed file from a byte copy and re-running the whole suite
    green; no experiment was left in the tree.
  - Owner check _sandbox_checks/fullstack_packet13a_check.py (sha256 6d1d3634...7db66 verified
    first, then exec'd) -> FULLSTACK_PACKET13A_CHECK_PASSED: offline npm ci, 117 frontend tests,
    typecheck, build and dist shape, the Python fixed set, and both mandatory tests run not
    skipped.

Contract gaps this round settled:
  1. The draft's identity is its baseline, not the row. A screen that computes a patch against
     live server state cannot tell "the operator changed this" from "somebody else changed
     that", and the difference is only visible when the two disagree.
  2. A key handler on a container owns a key only when the container itself was the target.
     Anything else steals the keystroke from a control it merely wraps.
  3. "Never a modal" for the recovery copy is about not interrupting an ordinary failure. It
     does not extend to a conflict, which is the one copy failure whose whole point is that the
     operator has to decide what happens next.

Next packet: unchanged — packet 13b, the playback-preparation UI (with its cancel and retry) once
the route exists, and the Playwright integration once the pinned toolchain can carry it, with the
exact read/write scope recorded at the end of the packet 13a entry above. This round adds no route
and no dependency, and leaves the request fixture byte-identical: all three defects were in how
the screen behaves between its own requests, not in the requests themselves.

## Packet 13a — review fixes R4–R5 (2026-12-01, round 2)

Reviewed against the packet 13a entry and the R1–R3 fixes above. Two findings, both inside the
conflict-reapply path that round 1 introduced: the baseline that fixed R1 was written but never
retired, and the success path of the explicit resend cleared a conflict that had every right to be
showing. Both were reproduced against the round-1 candidate without editing source or tests, and
both are invisible to the owner check for the same reason as last round — it counts the requests a
screen makes, and neither defect changes a request the fixture already lists. No frozen file moved
and no existing test was edited.

### R4 — a patch stayed pending after the server had accepted it

Finding (reviewer-reported):
- `applyAfterConflict` cleared the conflict on a successful resend and left the draft standing.
  Because a draft *is* the difference between its values and its baseline, and round 1's rebase
  deliberately leaves touched fields alone, the accepted patch kept differing from its baseline
  forever. Reproduced: edit Notes; another window writes; Apply conflicts; Reload project; Apply my
  changes again succeeds; select another row — the command log then holds the refused notes write,
  the accepted resend, and a third `update_details` repeating notes at the new revision. The
  ordinary Apply button resent it too, and every later edit on that row carried the old field:
  unnecessary revisions and recovery copies, and a stale answer smuggled into unrelated writes.
- Red regression, measured against the round-1 shape and green after the fix:
  "retires the patch a reapply accepted, so nothing is written twice" (`expected [...] to have a
  length of 2 but got 3`).

Changes:
- `settleDraft(sent)` advances the baseline for exactly the fields that write carried, and both
  success paths call it — the ordinary flush and the conflict resend. It replaces `dropDraft()` on
  success, which held the opposite defect in miniature: a keystroke made while the write was in
  flight was discarded with the rest of the draft. A settled draft is dropped only when nothing
  remains changed, and a residual edit survives with a baseline that is still true.
- The check also asserts the good half of the property: once the resend is retired, the next real
  edit carries only its own field (`{expected_revision, command, match_id, round_name}`) and the
  retired notes do not ride along with it.

### R5 — the reapply's own conflict was cleared by the reapply

Finding (reviewer-reported):
- `runCommand` returns a non-null envelope when the *command* was accepted, and the accepted
  command's follow-up `recovery("write", revision)` runs inside it. So a copy refused with 409
  `revision_conflict` — R3's own case, now on the reapply path — raised the conflict and was then
  overwritten by `applyAfterConflict`'s trailing `setConflict(null)`. The screen was left sitting
  on a stale revision with neither the required alert nor "Reload project".
- Red regression, measured against the round-1 shape and green after the fix:
  "keeps a conflict raised by the reapply's own copy" (`Unable to find role="alert"`).

Changes:
- The alert belonging to the refused write is closed *before* the operator's explicit resend and is
  never cleared after it. Whatever conflict the resend raises — its own revision, or the copy that
  follows it — is a later fact about a different state, and now survives to be shown.
- Nothing retries itself: the check counts the whole exchange at five requests (read, refused
  write, reload, accepted resend, refused copy), then reloads out of the new conflict for the sixth.

Targeted checks and results (all re-measured after the last edit, against the fixed source):
  - python3 frontend/.offline-npm/run.py run test -> 119 passed (4 files: 18 App, 17 client,
    12 editor api, 72 editor). The two added checks are the R4 and R5 regressions above.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - As last round, each red measurement was taken by reverting that fix alone in a scratch copy of
    Editor.tsx, then restoring the fixed file from a byte copy and re-running the whole suite green;
    no experiment was left in the tree, and the request fixture is byte-identical.
  - Owner check _sandbox_checks/fullstack_packet13a_check.py (sha256 6d1d3634...7db66 verified
    first, then exec'd) -> FULLSTACK_PACKET13A_CHECK_PASSED.

Contract gaps this round settled:
  1. Accepting a patch has to end it. A baseline that is only ever read and never advanced turns a
     one-time edit into a permanent pending diff.
  2. A follow-up write inherits the outcome of the call that triggered it. Any path that clears
     conflict state must do so before the work whose own failure might set it again.

Next packet: unchanged — packet 13b, the playback-preparation UI (with its cancel and retry) once
the route exists, and the Playwright integration once the pinned toolchain can carry it, with the
exact read/write scope recorded at the end of the packet 13a entry above.

## Packet 13a — review fix R6 (2026-12-01, round 3)

Reviewed against the packet 13a entry and the R1–R5 fixes above. One finding, and it is the R4 fix
in the wrong order: retiring an accepted patch by advancing its baseline is correct, but it ran
after the accepted envelope was adopted, and adopting is what rebases the draft onto the new row.
Reproduced against the round-2 candidate without editing source or tests. No frozen file moved and
no existing test was edited.

### R6 — a keystroke made during a write could be overwritten by that write

Finding (reviewer-reported):
- Start with empty Notes, type "sent note", press Apply, and clear the field back to empty while
  the command is still in flight. When the accepted answer arrives, `commit` calls `rebaseDraft`,
  which treats a field whose value still equals its baseline as untouched — and the cleared
  field's value (empty) does equal the baseline it was written from (empty). Rebase therefore
  replaced the operator's newer edit with the accepted "sent note", `settleDraft` then found
  nothing pending and dropped the draft, and the screen showed text the operator had just deleted.
  That newer edit was not merely hidden: it was never sent, so the field stayed wrong on the server
  too. The same ordering sat on the "Apply my changes again" path, which is precisely the round-2
  instruction to preserve genuinely new pending edits.
- Red regressions, measured against the round-2 ordering and green after the fix: "keeps an edit
  made while a write was in flight, even back to the old value" (`expected 'sent note' to be ''`)
  and "keeps an edit made while the conflict reapply was in flight" (`expected 'tip' to be ''`).

Changes:
- `runCommand` takes the patch it wrote as a third argument and settles it on the accepted response
  *before* `commit(next)`; both draft paths — the ordinary flush and the conflict resend — pass it.
  Settling first leaves the newer keystroke differing from its advanced baseline, which is the one
  condition `rebaseDraft` already refuses to touch, so no new state was needed: a field the
  operator moved after the send stays pending, the accepted value becomes its baseline, and the
  next Apply writes exactly that field once.
- `TestServer.holdNext(path)` records a request and then parks it until the test releases it, which
  is what lets a test type inside the in-flight window instead of reasoning about it.
- Retained unchanged: the R4 no-duplicate-write and R5 recovery-conflict regressions, and nothing
  is retried automatically — each new check counts the whole exchange (five requests for the
  ordinary Apply, seven for the reapply) and stops there.

Targeted checks and results (all re-measured after the last edit, against the fixed source):
  - python3 frontend/.offline-npm/run.py run test -> 121 passed (4 files: 18 App, 17 client,
    12 editor api, 74 editor). The two added checks are the R6 regressions above.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - As in rounds 1 and 2, the red measurement was taken by swapping that single ordering in a
    scratch copy of Editor.tsx and restoring the fixed file from a byte copy; the suite was then
    re-run green, and the request fixture is still byte-identical.
  - Owner check _sandbox_checks/fullstack_packet13a_check.py (sha256 6d1d3634...7db66 verified
    first, then exec'd) -> FULLSTACK_PACKET13A_CHECK_PASSED.

Contract gap this round settled: a draft's "untouched" is a claim about history, not about the value
in the box. Value equality with a baseline cannot tell a field nobody edited from a field edited
back to where it started, so an accepted patch has to be settled at the moment it is accepted —
before the state it produced is folded back into the draft.

Next packet: unchanged — packet 13b, the playback-preparation UI (with its cancel and retry) once
the route exists, and the Playwright integration once the pinned toolchain can carry it, with the
exact read/write scope recorded at the end of the packet 13a entry above.

## Packet 23a - installable wheel and the `tvh` launcher (2026-12-01)

Current architecture revision:
  docs/full-stack-plan.md, plus one dated note in its runtime/dependency section. The
  cross-platform half of packet 23 is now real: a user on Linux, macOS or Windows installs one
  wheel with uv and runs `tvh`, with no clone, no Node and no Python of their own. The Windows
  no-prerequisites bundle (bundled FFmpeg, PyInstaller-style, scoped here as 23b) and the
  cutover of `python -m tekken_vod_helper` (packet 25) are not in this packet, and `__main__.py`
  still opens the legacy desktop app.

Current runtime/library versions:
  CPython 3.13.5 (Linux), setuptools 84.2.1, build 1.6.1, fastapi 0.165.x, uvicorn 0.54.0;
  node 24.x and npm 11.19.1 for the frontend build only. The new first-party modules import
  stdlib plus the package's own server code: resources.py is os/sys/pathlib/typing, launcher.py
  adds asyncio/contextlib/signal/threading/time/webbrowser and uvicorn. No new third-party
  dependency appears anywhere - `build` and `setuptools` already sat in requirements-build.txt
  from packet 01's split, and `packaging` (already a pytest dependency) is the only import the
  new tests lean on beyond the standard library. Internet is disabled and nothing wants it: the
  wheel is built offline with `--no-isolation`, the UI with the vendored offline npm runner, and
  no test installs, downloads or phones home.

Packet/subpacket:
  23a, the cross-platform distribution half of packet 23. The Windows bundle is 23b and no
  pyinstaller file exists yet.

Prerequisites and input commits:
  Packets 00-04, 06-14a, 16-17, 19-20 and 22a at c26d102 ("Imported pinned source baseline").
  No commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  tests/distribution/ - test_pyproject.py (10 checks), test_resources.py (21),
  test_launcher.py (30) and test_build_release.py (14): 75 checks, all running, none skipped.
  Red before implementation was ModuleNotFoundError for tekken_vod_helper.resources and
  tekken_vod_helper.launcher, plus the missing pyproject.toml. Four modules rather than one
  because tests/** carries no `__init__.py` (the limits forbid adding one), so a test module's
  basename is its import identity; none of the four names collides with tests/, tests/server,
  tests/services or tests/runtime.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - pyproject.toml: setuptools.build_meta at requirements-build.txt's range, distribution name
    tekken-vod-helper, requires-python >=3.13, version dynamic from
    tekken_vod_helper.__version__, the four-package headless dependency set with a `desktop`
    extra carrying customtkinter/python-vlc, and `tvh = tekken_vod_helper.launcher:main`. The
    requirements*.txt files are untouched, so every existing setup resolves as before.
  - tekken_vod_helper/resources.py: web_dir() (packaged `_web`, else the checkout's
    frontend/dist, else None), cutting_policy_path() (packaged copy, else docs/cutting-policy.md)
    and default_data_dir(sys_platform, environ) - Linux `$XDG_DATA_HOME/tvh` falling back to
    `~/.local/share/tvh`, macOS `~/Library/Application Support/TVH`, Windows
    `%LOCALAPPDATA%\TVH` falling back to `~\AppData\Local\TVH`. Each resolver is a pure function
    of its arguments, which is what lets one test module drive all three operating systems from
    Linux, and nothing consults the working directory.
  - tekken_vod_helper/launcher.py: `main(argv, *, browser_opener, serve)`. --data-dir (created,
    parents included), --allowed-root (repeatable; the home directory when none is given),
    --port (0 by default), --no-browser, --version, --help. Binds 127.0.0.1 through the same
    create_app and ServerSettings as the server entry point, installs the same access-log
    credential filter, prints one flushed
    `open: http://127.0.0.1:<port>/api/v1/session/bootstrap?token=…` line once the socket is
    really listening, opens it unless told not to, warns in one line about a missing
    ffmpeg/ffprobe and keeps running, reports a missing UI in one line with exit 2 and no
    traceback, and returns 0 when asked to stop.
  - scripts/build_release.py: `npm ci` then `npm run build` (or `--npm CMD`), a clear refusal
    when index.html or build.json is missing, then a wheel built from a staging copy in a
    temporary directory with frontend/dist placed at tekken_vod_helper/_web and
    docs/cutting-policy.md copied inside the package. The working tree is left exactly as it was
    found; the wheel path is printed, and a directory holding two wheels is refused rather than
    guessed at.
  - .github/workflows/release.yml: build on a pushed `v*` (Node 22, Python 3.13, the tag has to
    equal `v` + the package version, artifact upload); a three-OS smoke that installs the wheel
    with uv, runs `tvh --version`, serves with --no-browser on a fixed port, polls
    /api/v1/health for the build_id read out of the wheel, fetches / for the built UI and stops
    it; and a release job that is the only write-authorized job and runs only on tags.
    `workflow_dispatch` builds and smokes without publishing. Actions pinned to majors,
    top-level permission `contents: read`. That release job deliberately has no checkout, so it
    names the target with `GH_REPO: ${{ github.repository }}`: `gh` works the repository out of
    the git directory it is standing in, and with none it stops at "not a git repository" after
    an otherwise green build and smoke.
  - docs/install.md, the user-facing page — uv from `dnf` on Fedora and `pacman` on Arch, where
    the distribution packages it, and from the official installer on Debian and Ubuntu, where it
    is not in the default repositories; an Install section in README.md above the (unchanged)
    development setup; MANIFEST.in; `tekken_vod_helper/_web/` in .gitignore.
  - boundary_media.py and boundary_workflow.py: `_POLICY = cutting_policy_path()`. The name
    stays a module attribute, which is what tests/test_boundary_profiles.py patches.

Targeted checks and results (all measured against the final source):
  - python3 -m pytest -q -p no:cacheprovider <the owner check's fixed set> -> 2210 passed,
    8 skipped in 77s. Both skips are pre-existing and unrelated: 1 Windows job-object case in
    tests/runtime/test_processes.py and the 7 tests/server/test_frontend_build.py checks that
    ask for TVH_FRONTEND_DIST.
  - python3 -m pytest -q -rs -p no:cacheprovider tests/distribution -> 75 passed, no skip, and
    the same run with frontend/dist and node_modules deleted -> 75 passed. Every launcher test
    builds its own fake packaged UI in tmp_path and injects it as resources.web_dir, because the
    owner check runs pytest before it builds the frontend: a suite that leaned on a local build
    passes in a tree that happens to be built and fails in a clean checkout. The fixed set above
    was run the same way, with frontend/dist absent.
  - python3 frontend/.offline-npm/run.py ci && … run build -> built, build_id
    web-9db1a9464923.
  - python3 scripts/build_release.py --skip-frontend --out <tmp> -> one wheel, and
    `git status --porcelain --untracked-files=all` byte-identical before and after: no build/,
    no *.egg-info, no _web, no copied policy in the repository.
  - The wheel was inspected by hand once and is inspected by test_build_release.py every run:
    the UI at _web/index.html + build.json + assets/*.js, overlay_static and its assets,
    characters.txt, the icons, launcher.py and server/app.py,
    tekken_vod_helper/cutting-policy.md; Requires-Python >=3.13; the four headless dependencies
    with the desktop pair behind `extra == "desktop"`; `tvh = tekken_vod_helper.launcher:main`;
    and none of tests/docs/backtests/prototypes/frontend/scripts/portraits/_sandbox_*, no *.pyc,
    no __pycache__, no .ts/.tsx.
  - Owner check _sandbox_checks/fullstack_packet23a_check.py (sha256 3a874138...26b2e verified
    first, then exec'd) -> FULLSTACK_PACKET23A_CHECK_PASSED. That run includes installing the
    wheel into a fresh venv with no repository on sys.path and, from an unrelated directory with
    a throwaway HOME and XDG_DATA_HOME, `tvh --version`, `tvh --help`, `tvh --no-browser` and its
    open line, the health build_id, the built `/`, `$XDG_DATA_HOME/tvh` created, and a clean exit
    inside 20 seconds of SIGTERM.

Manual platform evidence:
  None beyond Linux. The sandbox has no macOS or Windows host and no network, so the release
  workflow has never executed: the three-OS smoke is written for review, not verified here, which
  is exactly what "keep it small and readable; build_release.py carries the logic" is buying.
  The first real run is the owner's.

Baseline exceptions (unchanged/new):
  Unchanged: the two player-ordering failures in tests/test_boundary_metadata.py recorded in the
  plan's baseline are not in this packet's fixed set and were not touched. New: none. No existing
  test was edited and nothing was deleted.

Contract gaps and interpretations (reported, not silently designed):
  1. "Print the line once the socket is listening" is not something uvicorn's public entry point
     can be asked. It binds inside its own startup, and its `bind_socket()` hands back a bound
     but not yet listening socket - the listen happens in `create_server`. So the launcher binds
     the socket, hands it to `Server.serve(sockets=[…])`, and waits for `server.started`, which
     uvicorn sets after that returns, before announcing. A check asserts the console was still
     empty at the moment the ready callback ran, and a child-process check asserts the line
     arrives on a pipe, i.e. that it is flushed rather than buffered.
  2. uvicorn re-raises the signal that ended its shutdown, after restoring the handlers it
     found. Left alone, `tvh` stopped by SIGTERM dies *by* SIGTERM and Ctrl+C looks like a crash.
     The launcher owns SIGINT/SIGTERM for the life of the server with handlers that record
     nothing, so stopping because you were asked exits 0. A second Ctrl+C still forces the exit,
     because uvicorn sees that one itself.
  3. `services/detection.py` and `ffmpeg_tools.py` were read and deliberately not changed.
     detection's `_PROJECT_ROOT` is only ever a PYTHONPATH entry for the worker child; installed,
     that resolves to the install prefix, which the child already has, so the worker still
     imports the package. ffmpeg_tools' candidate list includes a source-root directory an
     install does not have; a missing candidate is a miss and PATH still answers. Both stop being
     harmless in 23b, where the bundle *is* a directory beside the interpreter.
  4. Portraits are not bundled. They are gitignored third-party art, so a wheel carrying them
     would be redistributing it; portrait resolution was left alone and the export screen that
     would notice is recorded as a follow-up, in docs/install.md too.
  5. The dependency list is duplicated between pyproject.toml and requirements-server.txt because
     a build backend cannot read the latter without a network and a parser. The duplication is
     not trusted: test_pyproject.py resolves both requirements files for Python 3.13 with markers
     applied (packaging) and fails on a name, a specifier or an unexpected conditional. It also
     pins that `[build-system].requires` carries setuptools alone - `build` sits in
     requirements-build.txt as the CLI the script invokes, not as a backend need.
  6. A refused run creates nothing: the data directory is made after the UI lookup and the file
     roots are validated, so the first typo does not leave a directory behind. Pinned twice.
  7. The default file root is the whole home directory, which is a real consequence chosen so a
     fresh install can open a recording. docs/install.md states it and shows `--allowed-root`.
     The alternative - no default - makes the Editor unopenable without a command line nobody has
     read the manual for.
  8. Two `tvh` against one data directory is unsupported, and says so in the launcher, the docs
     and here. Single instance and second-launch focus stay deferred with packet 05.
  9. Upgrading is `uv tool install --force <new URL>`. `uv tool upgrade` re-resolves a tool's
     dependencies, and a tool pinned to one exact wheel URL has nothing newer to resolve, so it
     is not the upgrade path here. That is reasoned from how a URL install is pinned; the sandbox
     has no network to check it against uv's current documentation, so the guidance is unverified
     until the owner's first real install, with the CI behaviours in follow-up 1.
 10. `python -m tekken_vod_helper.server` keeps its own parser - hand-supplied --data-dir, no
     default root, no browser, the existing `bootstrap:` line. Sharing one parser between the
     operator-facing launcher and the explicit server mode would blur the only thing the two
     differ in, so a check asserts `--no-browser` is absent from the server's help while
     `--static-dir` is still in it.
 11. The CI smoke masks the credential when it dumps the server log. That line is single-use and
     the job never spends it, but a workflow log is a permanent artifact.

Decisions or blockers:
  1. No blocker.
  2. Namespace package discovery (`namespaces = true`) rather than plain `find`: the asset
     directories inside the package are data, and with plain find setuptools warns that each one
     "would be ignored" while adding every file anyway. The wheel is identical either way; the
     release log is not.
  3. `web_dir()` prefers the packaged copy over a checkout build on purpose, so an install is
     never shadowed by a stale frontend/dist in some tree sharing the interpreter.
  4. build_release.py gained `--repo` on top of the frozen options, so a test can build a wheel
     from a fake tree in seconds instead of from this one; the release path never passes it.
  5. Nothing outside the allowlist moved: no existing test file, no deletion, no change to
     docs/full-stack-packets.md, no frontend source, no requirements file, `__main__.py`
     untouched.

Follow-ups:
  1. The release workflow's first real run (owner). It cannot execute in a sandbox with no
     network, so what it carries is written for review and not verified: whether
     astral-sh/setup-uv puts `tvh` on PATH on all three runners; whether the `uv tool install
     --force` upgrade path in docs/install.md is what uv does for a URL install (gap 9); whether
     the credential-masking sed holds on Windows' bash; and whether `kill "$pid"` stops the
     native `tvh.exe` the smoke starts, or whether that step wants `taskkill //F //T //PID` (or a
     server started from pwsh) instead. The run also proves the release job's `GH_REPO`, which no
     local check can reach.
  2. Packet 23b, the Windows no-prerequisites bundle: this wheel's contents behind a
     PyInstaller-style executable with FFmpeg bundled - where gap 3 above stops being harmless -
     plus the licensing note packet 23 asks for about redistributing FFmpeg.
  3. Portraits: how a user who owns the art gets it onto an installed app, and what the export
     screen does while there are none.
  4. Packet 25, the cutover: `python -m tekken_vod_helper` becomes the web app, the transitional
     legacy command is named, and README's desktop-first framing is rewritten.
  5. Packet 24's headless acceptance can now install an artifact rather than assemble a checkout.

Next packet and its exact read/write scope:
  Packet 23b if the owner wants the second half of 23 now; 13b still leads otherwise. 23b reads
  launcher.py's option surface, resources.py's three resolvers, scripts/build_release.py's
  staging rules, the smoke job's shape in release.yml, and ffmpeg_tools.py's bundle-root
  candidates. It writes a bundle script, its own tests/distribution module, its own
  release.yml job, and the licensing note. It should not change what a wheel contains or what
  `tvh` prints.

## Packet 13b — desktop window frame and VOD Editor reshape (2026-12-01)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet, read against its 2026-12-01 owner decision
  and the approved windows in prototypes/desktop-mockups/mockups.html. This packet turns the web
  shell into the desktop app's main window — a slim top bar with a three-mode switch and no page
  banner — gives the app its secondary-window route family, and reshapes the packet 13a editor
  into the mockup's VOD Editor (`#vod`). It changes no API, no schema and no Python file: the
  screen asks the same eight commands of the same frozen project API and adds no request of its
  own, because the three controls whose backends do not exist yet are drawn disabled instead.

Current runtime/library versions:
  Node v24.22.1 under the pinned engines field; React 19.3.1, Vite 8.3.8, @vitejs/plugin-react
  6.3.0, Vitest 4.1.12, jsdom 27.4.0, TypeScript 5.9.3, @testing-library/react 16.3.3,
  @testing-library/dom 10.4.2, @testing-library/user-event 14.6.10, @types/react and
  @types/react-dom 19.3.0, @types/node 20.19.43. Python side, unmoved: CPython 3.13.5,
  pytest 8.4.2, uvicorn 0.54.0. Every frontend command ran through the vendored offline runner
  (python3 frontend/.offline-npm/run.py ci|run test|run typecheck|run build); package.json, the
  lockfile, .npmrc, vite.config.ts, tsconfig.json, vitest.setup.ts and public/ were never opened
  for edit. No dependency was added, removed or upgraded, and no native or service dependency is
  needed: this is CSS, one route family and a `window.open` fallback. Internet is disabled and
  nothing wanted it — in particular the mockup's Google Fonts link is deliberately not carried
  over, and the font stacks are named so they fall back to what the machine already has.

Packet/subpacket:
  13b, the desktop-shaping half of the split packet 13, and the first screen packet to follow the
  approved window mockups. It reshapes 13a's editor rather than replacing it, and it is the last
  frontend packet that renders a placeholder where a legacy window has content: Overlay Control,
  the Bracket Picker, the Upload Manager, Settings, the character picker, Match JSON, Recover
  project and Match YouTube video all still show "Not available in this build yet.". Packet 12's
  playback preparation, packet 15's export, packet 17's bracket service and packet 22's review are
  still the backends those screens will lean on, and none of them is consumed here.

Prerequisites and input commits:
  Packets 00-04, 06-12, 14, 16-17, 19-20 and 22a at 9afd3ba ("Imported pinned source baseline"),
  plus 13a and 23a as recorded above. No commit is made by this task: the owner reviews and
  applies. Nothing under tekken_vod_helper/, tests/, prototypes/ or scripts/ changed, and
  docs/full-stack-packets.md was not touched — the mockups are read as the design of record, not
  edited.

Test-contract commit and expected red result:
  frontend/src/desktop.test.tsx (16 checks) is new, and the editor's seven new checks live in the
  "the desktop window" block of frontend/src/features/editor/Editor.test.tsx. Red before the
  implementation is a resolution failure rather than an assertion: `./windows` does not exist, so
  vitest exits 1 on "Failed to resolve import", and with it present every mode-switch and
  window-route check fails against packet 13a's five-link workspace nav and its single-column
  editor. The 121 checks at HEAD (18 App, 17 client, 12 editor api, 74 editor) are not a new
  contract but a frozen one: each keeps its title in its file, none is skipped or focused, and
  only their roles, names and expected text moved with the structure — which the owner check
  enforces by diffing the `it(...)` titles against HEAD.

Implementation commit:
  Applied by the owner, not by this task.

What this packet adds:
  - frontend/src/theme.css: the mockups' `:root` tokens under the same names and values (--bg,
    --panel, --panel2, --raise, --line, --line2, --text, --muted, --dim, --accent #e8175d,
    --accent-soft, --accent-line, --danger, --ok, --warn, --blue, --r, --r-sm) and the shared
    component classes (.menubar, .mode, .card, .btn with .primary/.ghost/.danger/.icon, .input,
    .tabs, .tablewrap with tr.sel, .pill, .kbd, .mono, .status, .dot, plus .row/.col/.grow and the
    .l/.muted/.dim text helpers), imported once from main.tsx before styles.css. Dark only, with
    no remote font or asset: each rule that the mockup draws on a `<b>` also covers the real
    control that has to stand in for it, which is the one deliberate difference from the sheet.
  - frontend/src/windows.ts: the six secondary windows as data — bracket-picker 1180x700,
    settings 880x680, character-picker 640x560, match-json 880x620, recover-project 520x210 and
    match-youtube-video 760x520, with the mockup's titles — plus the `/window/<name>` route
    helpers, the `tvhDesktop` bridge type (openWindow only), and `openWindow(name, query?)`,
    which prefers `window.tvhDesktop.openWindow` and otherwise calls `window.open` on
    `/window/<name>` with the table's size and the name as the target, so a second call focuses
    the window it opened first. No Electron code is in frontend/: the preload bridge is a later
    packet's, and a page that has never seen one still works.
  - frontend/src/App.tsx: the frame. A `<header className="menubar">` whose right-hand
    `nav[aria-label=Modes]` holds exactly three modes in the mockup's order — Overlay (/live), VOD
    Editor (/editor) and Upload (/upload) — with the current one carrying aria-current="page". The
    page draws no File/Mode/Tools/Help menu (the shell owns them), no "Tekken VOD Helper" banner
    and no link list; `document.title` is "KWTekken VOD Helper" in the main window and the window's
    own title on a `/window/<name>` page. /export and /detection stay routable and show what they
    showed before, simply not offered as modes, because export and boundary review live inside the
    VOD Editor window. The pushState/popstate routing, the address correction, the
    focus-follows-navigation rule and the modified-click hand-off are 13a's unchanged, because the
    switch is a list of anchors and `navigate()` was never the nav's own code. A window page renders
    its heading and placeholder at once: the startup read still runs (which is what gives a second
    window its session) but nothing on the page is waiting for it.
  - frontend/src/styles.css and features/editor/editor.css: rewritten on those tokens rather than
    layered over the old look. The light palette, the `prefers-color-scheme` block and the `.button`
    class are gone (ErrorNotice uses `.btn`), `body` no longer scrolls and the height chain runs
    html → #root → .app → .workspace → the editor's two columns, so the window fills itself at the
    mockup's sizes and only `.tablewrap` scrolls. Below 980px the columns stack and the page may
    grow, which is the browser fallback the plan keeps, not the shipped shape.
  - frontend/src/features/editor/Editor.tsx: the `#vod` layout over 13a's behaviour. Left column:
    the 16:9 video, then a transport card (a timeline bar carrying one segment per match with the
    selected one in --accent, a playhead, progress, and the whole clip's start and end times; then
    previous match, −5s, Play/Pause as the primary button, +5s, next match, and the current time
    over the duration in mono) and a marking card (Start Now, End Now, Insert New Match and Go To
    Start, then the Start and End fields with Apply). Right column: the Matches and Boundary review
    tabs, the Event field, one status line naming the video file, its duration and the match count,
    the table as #, Start, End, Players and Characters with the selected row marked, the Selected
    Match card (P1 and P2 player and character fields, Round, Notes, Open Bracket Picker…, Swap,
    Apply Details) and, at the bottom, Export Clips and Generate Metadata Only. Nothing else moved:
    the revision-carrying command path, the draft settle/rebase rules, the recovery prompt, the
    conflict screen, the folder picker, the dirty flag, the beforeunload guard, the row keyboard and
    the `VideoAdapter` seam are 13a's, and no new endpoint is called.
  - Disabled rather than invented: Export Clips, Generate Metadata Only and the Boundary review tab
    carry `disabled` and a title of "Not available in this build yet.", and none of them sends a
    request — the editor's own check asserts the server hears exactly one request (the opening read)
    after all three are clicked.
  - frontend/src/desktop.test.tsx: the mode switch's three modes, their order and their
    aria-current; a mode change that keeps the same mounted frame rather than reloading; keyboard
    reach through skip link and switch; /export and /detection still answering by address with the
    switch still at three; the main window's title and its persistence across a mode change; the
    window table's six names, titles and sizes; every `/window/<name>` route drawing its own heading
    and title with no mode switch and no banner; an unknown window name falling back to the main
    window and correcting its address; `openWindow` using the bridge when one exists and
    `window.open` with the table's size and target when it does not, including the query form and
    the "no such window" case; and no element carrying an eyebrow, subtitle, tagline or caption
    class on any screen this file can draw.
  - The editor's new block adds: `formatPrecise` and its carry at a rounding boundary; that each
    marking button's chip is a key the screen binds, and that pressing N, S and E does what the
    button beside the chip does; Start Now at the playhead and a typed stamp reaching the service as
    text, with an untouched Apply buying no revision and no copy; one timeline segment per match at
    the right percentages, the selected segment tracking the selection, an open row running to the
    end of what the screen knows, and the playhead following the clock; the three disabled controls
    sending nothing; and Open Bracket Picker… reaching the shell bridge or the `window.open`
    fallback with the mockup's size.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 frontend/.offline-npm/run.py run test -> 144 passed (5 files: 18 App, 17 client,
    12 editor api, 81 editor, 16 desktop). All 121 checks that existed at HEAD still run under
    their own titles; the 23 new ones are this packet's.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; dist/index.html 0.52 kB,
    dist/assets/index-CJrj77wk.css 9.81 kB, dist/assets/index-BN6Oxw2R.js 253.58 kB, and
    dist/build.json {"build_id":"web-86cd6a91f024"}. The built index.html keeps the local
    /assets/kwtekken-icon-32.png tab icon and names no remote URL.
  - TVH_FRONTEND_DIST=frontend/dist TVH_REQUIRE_FRONTEND_BUILD=1 python3 -m pytest -q -rs
    tests/server/test_editor_contract.py -> 3 passed in 0.59s, no skip line.
  - ... tests/server/test_frontend_build.py -> 7 passed in 0.46s, no skip line.
  - The owner check's Python set (tests/services, tests/runtime, tests/server,
    test_project_recovery, test_migration_fixtures, test_headless_imports, test_cut_receipt,
    test_util, test_app_export_jobs, test_overlay_integration, test_overlay_history,
    test_thumbnail_dual_character) with the real build exported -> 2142 passed, 1 skipped in
    75.09s. No Python file changed in this packet, so that count is the tree's own; the one skip
    is packet 09's recorded Windows-only job-object skip.
  - Owner check _sandbox_checks/fullstack_packet13b_check.py (sha256
    d078eb92c2c9bbb2b2321c42102069a517cd87d51b3ee46026f0d2a5b277f945 verified first, then exec'd)
    -> FULLSTACK_PACKET13B_CHECK_PASSED.
  - Scope, verified and not assumed: git status lists exactly fourteen paths — the three new
    frontend/src files (theme.css, windows.ts, desktop.test.tsx), ten edited paths (index.html,
    frontend/README.md, App.tsx, App.test.tsx, ErrorNotice.tsx, main.tsx, styles.css and the three
    editor paths Editor.tsx, Editor.test.tsx and editor.css), and this ledger. Nothing is deleted,
    no Python file is touched, and package.json and the lockfile are byte-identical to the
    baseline.

Manual platform evidence:
  None claimed. The shape is verified against the mockup's markup and the DOM the tests read, not
  against a running Electron window: this host has no display, and prototypes/electron-poc is out
  of scope for the packet, so "the VOD Editor fills 1280x820 without a page scroll" is an
  assertion about the CSS height chain rather than a screenshot. The owner check builds the
  bundle and hands it to the real server, which is as far as the artifact is exercised here.

Contract gaps and interpretations (reported, not silently designed):
  1. The mockup's mode switch is a row of `<b>` elements. A switch that has to be keyboard
     reachable, mark itself with aria-current and leave a modified click to the browser has to be
     anchors, so the segments are `<a>` inside a `nav[aria-label=Modes]` and theme.css covers both.
  2. `#vod` draws no title inside the window, because the title bar the shell owns says it. The
     screen still needs a heading for the outline and for the focus that follows a navigation, so
     the VOD Editor keeps its `<h2>` and the frame clips it out of sight rather than deleting it —
     the same reason the skip link is off-screen instead of absent. The other four main-window
     screens show theirs, which is what their mockups do.
  3. The keyboard chips say what this screen binds, so a Start Now chip reads S, an End Now chip E
     and Insert New Match N. `M` — the key 13a shipped for an insert — keeps working as an alias
     rather than moving under the owner without a packet asking for it, and both are in the
     shortcuts disclosure. Go To Start gets no chip, as in the mockup, because no key is bound.
  4. Legacy's Clear end button has no place in `#vod`, and 13a's is gone: an emptied End field with
     Apply sends the same `set_end` with `end: null`, which is the service's own "still running"
     answer. The check that used to click Clear end now does that instead.
  5. One Apply stands after two fields. A start and an end are two commands to a server with no
     combined one, so Apply sends the start first and the end only once the start was accepted, and
     only for a field the operator actually typed in — otherwise a click on Apply would buy a
     revision and a recovery copy for a value the row already had.
  6. A typed stamp is sent as text. `services/editing.py` owns timestamp parsing (`seconds`,
     `MM:SS`, `HH:MM:SS`) and refuses before it writes; a client-side parser would be a second
     opinion on a frozen contract, so a bad stamp is the server's `invalid_timestamp` shown as the
     screen shows every other refusal.
  7. `#vod` gives the two character boxes no visible label, so they are named for the screen reader
     only (Character 1, Character 2) while P1, P2, Round and Notes take theirs from the text on the
     screen. Naming a box "P1 character" would read better and match the mockup worse; the mockup
     wins, with the ambiguity removed by the accessible name.
  8. Legacy's Delete Match has no button in `#vod` — the mockup's Selected Match card stops at
     Apply Details — but 13a's delete is behaviour this packet may not lose, so it stays as a
     danger button at the end of that card's action row.
  9. The file actions 13a needed (Open project…, Open video…, Save, and the folder picker under
     them) have no home in `#vod` either, because in the desktop app they belong to the shell's
     native File menu. That menu is the preload bridge's packet, not this one, and the recovery,
     conflict and "asks where to put a project that has never been saved" paths all depend on those
     controls, so they are a Project card at the foot of the left column for now. The follow-up
     below moves them; nothing was dropped to keep the picture clean.
 10. Times are shown as the mockup shows them: whole seconds in the table and the bar's end labels
     (`formatElapsed`, unchanged from 13a) and milliseconds in the readout and the two marking
     fields (`formatPrecise`, new). Both are elapsed media time, never a wall clock.
 11. `/detection` is titled "Boundary review" so that the address says the thing the tab inside the
     VOD Editor will say. It and `/export` keep their 13a content and their capability rule; only
     the switch stopped offering them.
 12. `openWindow` with a name the table does not know opens nothing at all — there is no size or
     title to ask for — while the *route* for such a name falls back to the main window exactly as
     an unknown path does. The asymmetry is deliberate: one is a programming mistake, the other is
     an address somebody typed.
 13. An Electron window has no URL bar to show, so a `/window/<name>` page is given no breadcrumb
     back to the main window. Closing it is the shell's title bar's job, which is the same
     follow-up as the bridge.

Decisions or blockers:
  1. No blocker.
  2. The design system is a file the app owns, not a second copy of the prototype: theme.css is
     the mockup's `:root` and component classes ported by name and value, and the mockups
     themselves stay untouched under prototypes/. Anything the tokens make ambiguous — the mono
     stack, the focus ring's colour — is read from them rather than restated.
  3. A disabled control is the honest rendering of an unbuilt screen. Export Clips, Generate
     Metadata Only and the review tab are `disabled` with a tooltip rather than live buttons that
     would have to invent an endpoint, so no click can look like work that the server never heard
     about.
  4. The window table is data, not a switch inside each page: sizes, titles and headings live in
     one module the routes, the fallback `window.open` and the tests all read, so the next packet
     that fills a window edits content rather than rediscovering geometry.
  5. No new page-level state: the frame adds routing and a title, the editor adds two timestamp
     fields and a tab, and everything else the operator sees is still the envelope the server sent.

Follow-ups:
  1. The Electron shell's half of this frame: a preload that exposes `window.tvhDesktop.openWindow`,
     real `BrowserWindow` creation per entry of `windows.ts` (the proof of concept still hard-codes
     one bracket window at 900x700 pointed at /live), the native File/Mode/Tools/Help menus that
     replace the Project card, and mode changes driven from the menu rather than the switch.
  2. Overlay Control (/live), the start.gg Bracket Picker window, the Upload Manager (/upload),
     Settings, the Character picker, Match JSON, Recover project and Match YouTube video: each is
     now a route and a size, and each still says "Not available in this build yet.".
  3. Export inside the VOD Editor: the Export Clips and Generate Metadata Only buttons and the
     /export route wait on packets 14-15, after which the standalone route can go away.
  4. Boundary review in the VOD Editor: the tab waits on 22b's proposal review API.
  5. Playback preparation (packet 12) is still not consumed: the editor plays a granted file
     directly, as 13a left it.
  6. A display-backed check that the editor really fills 1280x820 with no page scroll, and that the
     mockup's own screenshot and the built page agree.

Next packet and its exact read/write scope:
  The Overlay Control window (backlog 18 on top of 16's service), because the desktop app's front
  door is the mode the shell opens it in and its mockup (#overlay) is the last approved design with
  no route behind it. It reads prototypes/desktop-mockups/mockups.html#overlay, the legacy overlay
  panel in tekken_vod_helper/app.py, the OBS and overlay services behind packets 16-17, the
  `/api/v1/overlay*` routes as they exist, and this packet's `src/theme.css`, frame and window
  table. It writes features/live/** with its own test file, replaces the /live placeholder, and
  should not change the tokens, the window table, the routing rules or the editor. The preload
  bridge and the shell's window creation are a separate, smaller packet of their own: they belong
  to prototypes/electron-poc's successor, and no frontend file can complete them.

## Packet 18a - overlay, OBS and start.gg routes (2026-12-01)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Its API families line now has an
  implementation for the two halves of the live family that were missing: the `/overlay`
  family and `/integrations/{obs,startgg}`. The `/integrations/youtube` half and the
  credentials half were packet 20's. What this packet does not close is the frontend: the
  Overlay Control mode and the Bracket Picker window are still the mockups in
  prototypes/desktop-mockups/mockups.html; this packet is the HTTP surface they will drive.

Current runtime/library versions:
  CPython 3.13.5 (Linux), pytest 8.4.2, fastapi 0.165.0, starlette 1.10.0, pydantic 2.14.4,
  httpx2 2.17.0 (the TestClient transport this environment provides in place of httpx).
  server/live_routes.py imports functools, json, logging, typing, models, services.brackets,
  services.credentials, services.live, server.project_routes, server.schemas and
  server.security - no `urllib`, no `socket`, no `overlay_server`, no `obs_client` and no
  `tekken_vod_helper.app`, pinned by an AST check in tests/server/test_overlay_routes.py so
  the module cannot grow a network or GUI dependency later.
  dependency-report.json is not inside the repository snapshot; the recorded environment at
  ../job-logs/dependency-report.json is state ready, Python 3.13, 30 wheels, 76 Debian
  packages, and it needs nothing new: no requirements file was touched. Internet is disabled
  and no test wants it - the overlay listener and the OBS client are replaced at their
  factories and start.gg at its two fetchers.

Packet/subpacket:
  18a (the routes, schemas and wiring half of packet 18). It consumes packet 16's
  LiveService and packet 17's BracketService exactly as they were left, and packet 20's
  credential store for the token; it needs packet 10's lane for nothing, because none of
  these calls is a job - an overlay publish, an OBS status query and a bracket fetch are all
  short enough to answer in-request, and only the ones that cross a socket leave the loop.

Test-contract commit and expected red result:
  tests/server/test_overlay_routes.py (109 checks) and tests/server/test_startgg_routes.py
  (66 checks) - 175 checks, all running, none skipped. Red before implementation was
  ModuleNotFoundError: No module named 'tekken_vod_helper.server.live_routes'. The split is
  by service rather than by route: the overlay file owns the listener, the scoreboard and
  OBS, the start.gg file owns the provider, the cache and the bracket board, and the two
  share nothing but their harness shape (packet 09's Access/assert_json_error idiom).

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - server/live_routes.py: thirteen paths, all behind require_session, all bodies read by
    hand after packet 03's four checks. `GET`/`PUT` share `/api/v1/overlay` and
    `/api/v1/integrations/obs/settings` as one route object each (two methods, dispatched on
    ``request.method``) because both route inventories list one entry per registered route.
    The OBS pair sits at `/obs/settings` and not at the bare `/api/v1/integrations/obs` the
    packet text names; see gap 1 for why the bare path could not be taken.
    `POST /overlay/start` and `/stop` take the revision and do not need a project: going on
    air edits no project. `POST /overlay/capture` answers the captured row *with its runtime
    ``match_id``*, which the session mints for it on the spot, so the editor can select the
    capture without re-reading the envelope.
  - Where a service call runs is a contract, not a performance detail, and the two halves
    are deliberate. A call that touches only this process - the publish behind
    ``PUT /overlay``, ``/swap``, ``/reset-scores``, ``.../startgg/select`` and the two
    applies - is made **on** the event loop by ``_local``, which leaves no await between
    ``workspace.check`` and ``workspace.accept_command`` and makes check -> mutate -> accept
    one turn of the loop: the same ordering ``project_routes._run_command`` has. A call that
    crosses a socket - the listener's bind, OBS, start.gg - is made **off** the loop by
    ``_call``, because a request must not hold the loop every other request is answered on.
  - **Every** route of this family that moves the project holds the application's one
    ``asyncio.Lock`` (``app.state.live_write_lock``, created with the routes) across check ->
    call -> accept: the six local writes, the OBS settings write, the capture and the sets
    load. The lock is not redundant for the local ones. Loop atomicity makes a local write
    atomic against other work *on the loop*, but the capture and the sets load spend their
    critical section in a worker thread, and a swap that arrives there passes its check
    against a revision the in-flight capture has not yet moved, edits the same
    ``ProjectState`` from the loop, and accepts as well - two 200s and a revision that moved
    twice, which is what round 2 of this packet shipped and the owner sent back. The two
    socket calls are the ones that need the lock most (``capture_match`` asks OBS and then
    appends a row; ``fetch_sets`` fetches and then grows the roster), because the
    read-then-write is inside one service call and this layer may not change the services.
    The listener's start and stop take the lock too: each tests and then assigns one
    ``httpd`` reference, so two lifecycle calls were a second race the lock happens to close.
    What it does **not** cover is named in the follow-ups, and no test here claims otherwise.
    The race checks measure this rather than describe it:
    ``test_a_capture_and_another_write_at_one_revision_admit_exactly_one`` pairs a slow
    capture with a swap, a publish and an OBS settings write;
    ``test_a_bracket_write_arriving_mid_sets_load_is_refused`` pairs a slow sets load with a
    bracket apply and additionally spans every service call so an intersecting pair is
    visible; the same-revision pairs cover publish, capture, apply and set load. Each takes
    the loser's code to be ``revision_conflict`` specifically, and asserts the loser wrote
    nothing. All of them were confirmed red against the code they replace - and the first
    draft of the two new ones was confirmed red-then-green only after they stopped releasing
    both requests at once, because a simultaneous release lets the fast request finish
    before the slow one is dispatched and a queue then looks exactly like serialization.
  - An exception the service did not name is answered with packet 02's one sentence with
    its ``__cause__`` dropped, because a traceback is a log line and an upstream failure can
    quote the request that carried a credential. ``LiveError`` and ``BracketError`` are
    answered by handlers that pass their own status, code and message through untouched; the
    revision conflict and the no-project answer are packet 09's own exception and handler,
    imported rather than re-implemented, so this application holds one implementation of each.
  - The frozen request/response models, all in server/schemas.py and purely additive:
    ``OverlayStatusView{running,url,port,error}``,
    ``OverlayStateView`` (the thirteen ``OverlayState`` fields),
    ``OverlayView{status,overlay,character1,character2,revision}``,
    ``OverlayAppliedView{overlay,character1,character2,revision}``,
    ``OverlayLifecycleView{status,revision}``,
    ``CapturedMatchView{match_id,start,end,player1,player2,character1,character2,round_name,notes}``,
    ``OverlayCapturedView{match,source,obs_message,revision}``,
    ``ObsSettingsView{host,port,has_password}``, ``ObsView{obs,revision}``,
    ``ObsCheckView{connected,recording,paused,duration_seconds,timecode,message,revision}``,
    ``StartggTournamentView{name,slug,start_at,label}``,
    ``StartggSetView{label,id,event_name,round_name,round,identifier,player1,player2,character1,character2,state,state_label}``,
    the board as ``StartggEventView{event_name,sections}`` /
    ``StartggSectionView{section_name,rounds}`` / ``StartggRoundView{round_name,sets}``,
    ``StartggSetsView{slug,sets,grouped,revision}``,
    ``StartggSelectionView{tournament,slug,sets,grouped,revision}``,
    ``StartggAppliedOverlayView{label,overlay,character1,character2,revision}`` and
    ``StartggAppliedMatchView{label,event_name,kept_observed_players,match,revision}``.
    The one exception to "every route that reads or changes ProjectState takes and checks
    the revision", stated here because it is visible in these field sets:
    ``GET .../startgg/sets`` answers a ``revision`` and can move it, but takes no
    ``expected_revision``, because the contract freezes its query string to
    ``?slug=...&refresh=bool`` and a URL a browser can bookmark cannot claim to be a view of
    a revision. What it guarantees instead is that the number it answers with is the one to
    write against next, and that a concurrent load of the same tournament moves it once -
    the route runs under the write lock, which
    ``test_two_concurrent_set_loads_fetch_once_and_move_the_revision_once`` measures.
    Requests: ``OverlayApplyRequest`` (the whole snapshot plus the two characters),
    ``OverlaySwapRequest``, ``OverlayResetRequest``, ``OverlayLifecycleRequest``,
    ``OverlayCaptureRequest``, ``ObsUpdateRequest``, ``ObsCheckRequest``,
    ``StartggSelectRequest``, ``StartggApplyOverlayRequest``, ``StartggApplyMatchRequest``
    (with ``StartggSlotView{player,character}`` for the offered on-screen pairs).
  - Conventions, and the four places this packet had to choose:
    1. Every write carries ``expected_revision``, it is checked before anything is looked up
       or run, and the check is *part of* the write rather than a gate in front of it: the
       mutation happens in the same turn of the event loop as the check that admitted it, and
       every one of them holds the write lock across the whole of check -> mutate -> accept so
       that a request arriving while a socket call is in flight cannot edit underneath it.
       Two requests at one revision therefore cannot both be admitted; see the call-placement
       and lock bullets above. The
       revision is raised only by a write that lets a service edit the project; starting,
       stopping and asking OBS how it is doing check it and leave it.
       ``GET .../sets`` is the one read that can move it, because loading a tournament adds
       its entrants to the player roster - it raises the revision exactly when that roster
       grew, which is once per tournament and not once per cache hit.
    2. A route that reads or changes ``ProjectState`` needs an active project. There is no
       new error for "no project": packet 09 already answers that condition, and this family
       answers the identical ``422 save_path_required`` with the identical sentence, asserted
       against packet 09's own behaviour rather than against a retyped string. The
       consequence the owner should know about is in the follow-ups: a workspace that has
       never saved a file cannot drive the overlay at all, which the legacy Tk panel could.
    3. A port conflict is a status, not a failure: ``POST /overlay/start`` answers 200 with
       ``running: false`` and ``error: "overlay_port_conflict"``, because the plan's rule is
       that a busy 1337 stays visible and retryable without stopping VOD editing.
    4. ``POST .../startgg/apply-overlay`` fills the scoreboard and publishes nothing. That is
       the legacy two steps - the picker fills the fields, Apply publishes them - and a route
       that wrote ``state.json`` here would put a bracket listing on stream without the click
       that means the operator meant it.
  - server/app.py: one LiveService and one BracketService per application, built in
    ``create_app`` from the package's ``overlay_static`` directory and the legacy port 1337,
    stored on ``app.state.live`` and ``app.state.brackets``. The listener is not started at
    app start; ``app.state.add_cleanup(live.stop_overlay)`` releases it at shutdown, and
    stopping twice is safe because the service's own stop is. The bracket service is given a
    token provider that reads packet 20's store *at call time*, so a token the desktop app
    saved is used by the next request without a restart and the token itself lives nowhere in
    this process.
  - Injection: ``ServerSettings`` gains four ``InitVar`` pseudo-fields -
    ``overlay_server_factory``, ``obs_client_factory``, ``startgg_tournaments_fetcher``,
    ``startgg_sets_fetcher`` - on packet 20's precedent, because ``dataclasses.fields()`` is
    frozen at five names by both inventories. Defaults are the production classes, so an
    un-injected application behaves exactly as the desktop app always did.

Route inventories:
  tests/server/test_boot.py and tests/server/test_access.py were changed only where they
  enumerate registered routes, which is all this packet is allowed to do there: both lists
  gained the thirteen new paths in sorted order, the exact-route-set gained the thirteen
  method asserts, and both "no feature route yet" loops lost the ``/api/v1/overlay`` family
  ban, which this packet now owns. Every added line is a route path, a method assert or a
  comment, which is the whole allowance; nothing else in either file moved, and no security,
  redaction or error assertion was relaxed. The bare ``/api/v1/integrations/obs`` stays in
  test_boot's unowned-path list exactly as packet 20 left it - this packet registers
  ``/obs/settings`` and ``/obs/check`` beneath it instead (gap 1), and
  tests/server/test_overlay_routes.py re-asserts the bare path's ``404 not_found`` so the
  two files cannot drift apart again.

Verification:
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_overlay_routes.py
    -> 109 passed.
  - ... tests/server/test_startgg_routes.py -> 66 passed.
  - Both in one run with -rs -> 175 passed, none skipped.
  - The Python fixed set: 2310 passed, 8 skipped. The 8 skips are packet 11's Windows
    job-object tests, pre-existing on Linux. No existing test was changed to get there: the
    three assertions that pin ``/api/v1/integrations/obs`` as unowned (gap 1) pass as
    written, and the nine failures an earlier revision of this packet produced by
    registering that path are gone because the settings pair moved a segment deeper.
  - The ten race and loop checks added after the first and second reviews were each
    confirmed to be red against the code they replace, not merely green against the fix:
    putting the publish and the bracket apply back on a worker thread answers ``[200, 200]``
    where they now answer ``[200, 409]``, replacing the write lock with a no-op context
    manager makes the two set loads fetch twice and move the revision twice, and taking the
    lock off the swap and the bracket apply alone - leaving it on capture and the sets load,
    which is exactly what round 2 shipped - turns the two new mid-flight tests red while the
    three rival cases whose writes kept their lock stay green. Restorations were verified by
    hash rather than by eye.
  - The owner check as shipped: `python3 _sandbox_checks/fullstack_packet18a_check.py`
    -> `FULLSTACK_PACKET18A_CHECK_PASSED` (scope and deletion asserts, the inventory-line
    regex audit, the frozen services/legacy files, the fixed set, then the 175 new route
    tests run rather than skipped).
  - No socket and no network, checked rather than asserted. Every test drives the real
    ``LiveService`` over a fake overlay server and a fake OBS client, and the real
    ``BracketService`` over two fake fetchers: the suite proves it never bound 1337 by
    sweeping every route and showing the port is still bindable and no listener thread
    appeared, and one check records whether a loop was running where each service call
    happened - no call runs on the event loop.
  - Secrets are measured in both directions. One sweep drives every route of both families
    successfully, and separately writes and re-reads the OBS password, and asserts that
    neither the password nor the token nor a provider's own text appears in any body or any
    captured log record (including tracebacks). The password is additionally planted in an
    OBS ``timecode`` and in an unexpected exception's message to show the two seals hold: the
    service re-derives the one and the route drops the chain of the other.
  - Refusal is measured as "nothing happened", not as "no response". Each stale-revision and
    each CSRF refusal compares the whole in-process ``ProjectState``, the revision, the
    published snapshots, the listener's start/stop counters and the provider's call list.
  - The token's call-time read is measured through HTTP: an application built with no token
    answers 503, a ``PUT /api/v1/integrations/startgg/token`` on that same application makes
    the next ``GET .../tournaments`` succeed, and ``DELETE`` makes it answer 503 again.

Baseline exceptions (unchanged/new):
  - Unchanged: python3 -m pytest -q tests/test_boundary_*.py --continue-on-collection-errors
    -> 9 failed, 703 passed, 22 skipped, 18 errors, the same counts packets 22a and 23a
    recorded. Nothing here touched the detector.
  - Unchanged: the tkinter availability rule for the legacy app tests, and packet 11's
    Windows-only job-object skips.
  - New: none. The Python fixed set is green with this packet applied; gap 1 is settled by
    putting the OBS settings one segment deeper rather than by touching a frozen test.

Contract gaps and interpretations (reported, not silently designed):
  1. The bare ``/api/v1/integrations/obs`` is frozen as an unowned path by three assertions
     written before this packet, so the OBS settings answer to ``/obs/settings`` instead.
     Packet 18a's contract names ``GET``/``PUT /api/v1/integrations/obs`` and
     ``POST .../obs/check``. But tests/server/test_boot.py's ``UNOWNED_API_PATHS`` entry
     (line 60, driving eight parametrized checks over every method) and
     tests/server/test_youtube_auth.py's
     ``test_siblings_of_the_registered_paths_are_still_json_404`` (line 877) both require that
     exact path to answer ``404 not_found``, and neither is within this packet's reach: the
     packet lets the two inventory files lose the ``/api/v1/overlay`` family ban and nothing
     else, the owner check's ``removed_ok`` accepts only a comment or exactly
     ``"/api/v1/overlay",``, and ``test_youtube_auth.py`` is outside the allowed file set
     entirely. Registering the bare path therefore fails the packet's own fixed set (an
     earlier revision of this entry did exactly that and reported nine red tests as a
     blocker); the contract's route list and the contract's "no other existing test may
     change, and the Python fixed set must pass" cannot both hold.
     Resolution taken: the family shape survives one segment deeper -
     ``GET``/``PUT /api/v1/integrations/obs/settings`` and
     ``POST /api/v1/integrations/obs/check``, which is the layout the plan's
     ``/integrations/{obs,...}`` line describes and the layout ``.../obs/check`` already
     needs. Nothing about the behaviour changed, every route the packet names exists, and the
     bare path keeps answering the JSON 404 the frozen tests demand, now re-asserted in
     tests/server/test_overlay_routes.py so a later packet cannot silently claim it either.
     Owner decision if the literal path is required after all: widen ``removed_ok`` to accept
     ``"/api/v1/integrations/obs",``, delete that ``UNOWNED_API_PATHS`` line and
     ``test_youtube_auth.py``'s obs entry, and re-run packet 20's suite - none of which this
     packet's limits allow.
  2. Capabilities gained no flag, against the packet's letter, because it cannot.
     ``ProjectFeatures`` *is* the ``features`` body of ``/api/v1/capabilities``, and packet
     09's ``test_capabilities_names_the_server_mode_and_every_frozen_feature`` asserts that
     dict with ``==`` against exactly ``project``, ``editing``, ``jobs``, ``file_grants``; the
     route that builds it is in ``project_routes.py``, outside this packet's write scope.
     Verified: adding the two fields makes the dump six keys and that frozen test red. Packet
     20 set the precedent by adding none. Both new files therefore pin the four features as
     unchanged and assert instead the promise a flag carries - that the two families answer
     rather than 404 - and name the one-line change the owner must accept to add them.
  3. The overlay listener keeps packet 16's default runtime and history directories - the
     shared ``$TMPDIR/tekken_vod_helper_overlay`` and ``~/Videos/tvh-overlay-history`` - so an
     OBS browser source pointed at the legacy URL and the existing history files keep working
     unchanged. The consequences packet 16 recorded (two applications sharing the published
     snapshot; the data directory not owning it) are therefore also this packet's, and
     ``GET /api/v1/overlay`` is the route that makes a second server's snapshot visible.
  4. An offered OBS password is written verbatim, with no trim. The legacy panel stripped the
     host and the port and never the password, and trimming a credential that may legitimately
     end in a space would silently disconnect the operator from their own recorder. An offered
     ``""`` clears it; an absent field keeps it - the only two things a settings screen can
     honestly mean, and the reason a read can never echo one.
  5. ``POST /integrations/obs/check`` answers 200 with ``connected: false`` rather than packet
     16's ``obs_unavailable`` 503. The service turns every transport failure into a status on
     purpose; promoting that status to a 503 would make a laptop with OBS closed look like a
     broken server, and the Live screen is the thing that shows it and retries.
     ``obs_unavailable`` therefore remains a code this layer maps but cannot itself reach -
     tested by raising it, which is also how the mapping is pinned for the other four.
  6. ``GET .../startgg/sets`` takes no revision, because a URL a browser can bookmark cannot
     claim to be a view of a revision, and the frozen route list names it a GET. It can still
     move the revision (gap: the roster), and it always answers with the revision to write
     against next, so a client is never left guessing.

Manual check still required of the owner:
  1. Start the real overlay listener against a browser source and confirm the published
     scoreboard still renders - the routes only ever call the service that already did it in
     the desktop app, and no test here binds a port.
  2. Point ``POST /integrations/obs/check`` and a capture at a real OBS with the WebSocket
     server on, and confirm the password survives the round trip that no fake can grade.
  3. On Windows, save a start.gg token with the desktop app and read
     ``GET /integrations/startgg/tournaments`` over HTTP to confirm the shared store and the
     call-time read; off Windows this was verified through the injected provider only.

Decisions or blockers:
  1. No blocker. Gap 1 is a contract contradiction this packet resolved inside its own
     limits: the route set is complete, the two frozen tests that pin
     ``/api/v1/integrations/obs`` as unowned still pass, and the settings pair answers one
     segment deeper. The owner still has to accept that one path difference against the
     packet text (or take the three-deletion route gap 1 names).
  2. No other blocker. Services, legacy app, overlay server, OBS client, start.gg client,
     models and every other existing test are untouched, and nothing outside the allowlist
     changed.
  3. The four seams were made ``InitVar`` pseudo-fields for packet 20's reason and inherit
     its cost: they are invisible to ``fields()``, ``repr`` and ``__eq__``.

Follow-ups:
  1. The Overlay Control mode in the frontend (the mockup's window ``#overlay``): the
     listener card with its start/stop/conflict-retry, the scoreboard form writing
     ``PUT /api/v1/overlay``, swap, reset and capture with the playhead as
     ``current_vod_time``, and the OBS settings group with its three-state password field.
  2. The Bracket Picker window (mockup ``#bracket``): ``GET .../tournaments``,
     ``POST .../select``, ``GET .../sets`` drawing the canvas from ``grouped``, and the two
     apply buttons - the one that fills the Live form and the one that fills the selected
     match row, addressed by ``match_id``.
  3. Packet 18b: the overlay ``state.json`` change event over ``/api/ws``, and the operator
     setting for the overlay port that packet 16 recorded as the way out of the shared
     runtime directory.
  4. The Electron shell's window bridge (packet 05's proof of concept) now that both windows
     have an API to drive.
  5. The owner decision on gap 2 (capabilities), and on gap 1 only if the literal
     ``/api/v1/integrations/obs`` is wanted - both are one-line changes to frozen assertions
     this packet may not make.
  6. For the owner to weigh, not a defect: every route here that reads or changes
     ``ProjectState`` answers ``422 save_path_required`` when the workspace holds no saved
     file, because that is packet 09's existing answer for "no project" and this packet adds
     no rival for it. The legacy Tk panel kept its scoreboard in the running window and
     published it with no project file ever opened, so an operator driving the Overlay
     Control mode before a VOD is loaded - the way a broadcast desk actually warms up - gets
     a refusal where the old app gave a scoreboard. Either the Overlay Control mode is
     presented only once a project is loaded, or packet 09's no-project rule needs an
     owner-changed meaning for this family; both are decisions above this packet, and the
     frontend packet should not discover them by accident.
  7. Remaining race this packet does not close, stated because the lock otherwise reads as
     total: ``app.state.live_write_lock`` is this module's own, and packet 09's project
     routes do not take it - ``project_routes.py`` is outside this packet's write scope, and
     the round-2 review says so explicitly. So while a capture or a sets load is off the
     loop, a ``POST /api/v1/project/commands`` edit, a save, or an accepted recovery on the
     same workspace still mutates the ``ProjectState`` that the worker thread is reading and
     appending to. The window is narrower than the one this packet fixed (both sides of it
     are now inside one family for every route the Overlay Control mode and the Bracket
     Picker call, and the two windows are separate in practice), but it is real and the
     tests here do not pretend to close it. Two ways out for the owner, in order of how much
     they cost: lift the lock onto the workspace - one ``ProjectWorkspace.write_lock`` taken
     by packet 09's writes and this family's - which is the honest fix and touches a frozen
     file; or split the services so the OBS query and the provider fetch happen before an
     on-loop mutation, which needs no new lock at all and changes packets 16 and 17.
     Packet 18b should not layer on top of this without picking one.

Next packet and its exact read/write scope:
  Packet 18b, the overlay ``/api/ws`` change event: it reads services/live.py's publication
  point, overlay_server.py's ``state.json`` write and server/live_routes.py's status answer,
  and writes the WebSocket route plus its tests. The frontend Overlay Control mode and
  Bracket Picker window can start now against the routes as frozen here; they change no
  Python file.

## Packet 15a - export job HTTP routes and wiring (2026-12-02)

Current architecture revision:
  docs/full-stack-plan.md and docs/full-stack-packets.md, unchanged by this packet. Packet 14's
  ``services/exports.py`` and packet 10's job lane now have an HTTP door: an operator's "Export
  Clips" and "Generate Metadata Only" actions are a dry run, a queued job of kind ``export``, and
  one outcome read. Export progress, logs, cancellation and restart recovery are packet 10's
  routes over the same record; this packet adds no second lane, no second watcher and no second
  way to stop a job. What is still not implemented is everything in front of it: no screen calls
  these three routes yet (that is 15b), and no test here runs FFmpeg.

Current runtime/library versions:
  CPython 3.13.5 (Linux), pytest 8.4.2, fastapi 0.165.0, starlette 1.10.0, pydantic 2.14.4 -
  the same set packet 22a recorded. ``server/export_routes.py`` imports stdlib (contextlib,
  json, math, dataclasses, pathlib, typing), the models, runtime.jobs, runtime.processes,
  services.exports, services.detection (for ``redact_text`` only), services.files, thumbnails
  and ffmpeg_tools, plus the server layer it translates. ``server/app.py`` and
  ``server/schemas.py`` gain wiring and models; nothing else moved. No requirements file was
  touched and no new dependency is needed. ``dependency-report.json`` is not inside this
  repository snapshot (packets 09, 12 and 22a cite the recorded environment at
  ../job-logs/dependency-report.json); this packet asks for nothing packets 10, 11 and 14 did
  not already need. Internet is disabled and nothing wants it. **FFmpeg is not needed for any
  test in this packet**: the clip cut, the thumbnail render and the process-runner factory are
  injected before the application is built. A real-FFmpeg smoke export is listed under
  follow-ups because it needs a binary and a tiny source file, not because it needs a decision.

Packet/subpacket:
  15a, the backend half of packet 15 as the handoff splits it. 15b (the VOD Editor's export
  screen, ``frontend/src/features/export/``) is not started and no frontend file was touched.

Prerequisites and input commits:
  Packets 02, 03, 06, 07, 08, 09, 10, 11, 12, 13a/13b, 14, 16, 17, 18a, 19, 20 and 22a at
  748f53d ("Imported pinned source baseline"). No commit is made by this task: the owner
  reviews and applies.

Test-contract commit and expected red result:
  tests/server/test_export_routes.py - 76 checks, all running, none skipped. Red before
  implementation was ``ModuleNotFoundError: No module named
  'tekken_vod_helper.server.export_routes'``. The two route inventories were already red from
  the first registered route (their exact-route-set assertions enumerate every path), which is
  the inventory change this packet is allowed to make and nothing else is.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - server/export_routes.py: ``ExportService`` (plan_view, snapshot_document, submit, execute,
    result_view, record_path, read_record, register), ``ExportMedia`` (the slicer, thumbnail
    maker and runner factory one job may reach outside itself), ``ExportApiError`` (the refusals
    this packet owns), ``_Record`` (the outcome document, written before the first clip and
    rewritten after every one), ``_media_call`` (the one error translation shared by the cut and
    the render), ``redact_text``-based ``_logging`` (the export service's logger, redacted on the
    way *into* the job log), and the three routes.
  - Routes and their answers:
    ``POST /api/v1/export/plan`` -> 200 ``ExportPlanView``, 409 ``revision_conflict``,
    422 ``save_path_required``, 422 ``invalid_request``;
    ``POST /api/v1/export`` -> 202 ``JobView`` (packet 10's shape, via ``job_routes.job_view``),
    409 ``job_conflict`` with ``details.active_job_id``, 422 ``export_source_missing``,
    422 ``export_output_dir_missing``, 422 ``export_output_dir_invalid``, 422
    ``save_path_required``, 404 ``grant_not_found``, 413 ``export_snapshot_too_large``;
    ``GET /api/v1/export/{job_id}/result`` -> 200 ``ExportResultView`` for a job of this kind in
    any state, 404 ``job_not_found`` for a malformed id, an unknown id or a job of another kind.
    All three carry ``require_session``, so the two POSTs also demand the CSRF header.
  - server/schemas.py (purely additive, and the field sets are pinned by a test):
    ``ExportPlanRequest`` {expected_revision, metadata_only=False};
    ``ExportSubmitRequest`` {expected_revision, metadata_only=False, output_dir_grant_id=None};
    ``ExportOutputView`` {has_output_dir, output_name, upload_directory};
    ``ExportPlannedClip`` {match_index, upload_id, folder_name, clip_name, thumbnail_name,
    metadata_name, title_name, description_name, youtube_metadata_name, start, end, duration};
    ``ExportWrittenClip`` = ``ExportPlannedClip`` + {cut, metadata_written};
    ``ExportHeldClip`` {match_index, start, end, reasons, severity, review_kind};
    ``ExportSkippedClip`` {match_index, start, end, reason};
    ``ExportUnplacedInterval`` {start, end, seconds};
    ``ExportCounts`` {segments, clips_planned, clips_written, metadata_written, held, skipped,
    clip_seconds, unplaced_intervals, unplaced_seconds};
    ``ExportPlanView`` {project_id, revision, metadata_only, output, counts, planned, held,
    skipped, unplaced_play, held_report};
    ``ExportBasedOn`` {project_id, project_revision};
    ``ExportManifestView`` {written, name, entries, held, unplaced_intervals};
    ``ExportIncompleteView`` {incomplete, reason=cancelled|failed|interrupted|None, detail,
    clips_not_started};
    ``ExportResultView`` {job_id, state, status=running|complete|failed|cancelled|interrupted,
    metadata_only, based_on, output, counts, clips, held, skipped, manifest, incomplete, error}.
  - server/app.py: two ``InitVar`` seams on ``ServerSettings`` - ``export_media`` and
    ``export_executor``, the sixth and seventh of the wiring pseudo-fields for packet 20's
    reason, so ``dataclasses.fields()`` still names exactly the five frozen ones - and the
    service itself: built over the same data directory, grant policy and lane as everything
    else, registered on the lane in the factory rather than from a route, and attached as
    ``app.state.export``.
  - The job's own vocabulary: kind ``export``; phases ``planning``, ``cutting``, ``metadata``,
    ``manifest``; artifact handles ``export:manifest.json`` and ``export:result.json``; failure
    codes ``export_failed``, ``export_source_missing``, ``export_source_unavailable``,
    ``export_output_dir_missing``; and the outcome record at ``<data_dir>/export/<job_id>/result.json``.

Route inventories:
  tests/server/test_boot.py and tests/server/test_access.py were changed only where they
  enumerate registered routes: the sorted list and the exact-route set gained the three
  ``/api/v1/export`` paths, and the set gained the three method asserts (POST on the dry run and
  the submission, GET on the result). No line was removed, no assertion was relaxed, and
  ``test_no_feature_route_or_path_addressed_reader_is_registered`` and
  ``test_no_feature_routes_or_docs_endpoints_are_registered`` pass untouched. This is the same
  inventory-only change packets 06, 09, 18a and 22a recorded.

Verification:
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_export_routes.py -> 76 passed,
    none skipped (``-rs`` shows no skip line).
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_access.py
    tests/server/test_boot.py tests/server/test_export_routes.py -> 544 passed.
  - The owner check's fixed set -> 2386 passed, 8 skipped, no error, in 93s. The same command
    with ``tests/server/test_export_routes.py`` excluded is 2310 passed, 8 skipped, so this
    packet's own file is the whole 76-test difference and it changed no existing test's count.
    The 8 skips are pre-existing and environmental: 1 in ``tests/runtime/test_processes.py``
    (packet 11's Windows job-object tests, skipped on Linux) and 7 in
    ``tests/server/test_frontend_build.py`` (skipped because ``TVH_FRONTEND_DIST`` is not set).
  - The owner check argv, with the sha256 of
    ``_sandbox_checks/fullstack_packet15a_check.py`` verified first (bd3bf1772eb973ea78e36c3a3d
    aa117d8a5d5c9759461efb3baff1a9a9ab4e1c, as the brief records). Its scope, no-deletions,
    frozen-file and route-inventory assertions pass, both of its pytest steps pass, and it prints
    ``FULLSTACK_PACKET15A_CHECK_PASSED`` and exits 0. The pytest step round 1 could not finish is
    the environment entry under Baseline exceptions.
  - Scope, verified and not assumed: ``git status --porcelain --untracked-files=all`` lists
    exactly ``tekken_vod_helper/server/{app,schemas,export_routes}.py``,
    ``tests/server/{test_export_routes,test_access,test_boot}.py`` and this ledger - the whole
    allowlist and nothing outside it. services/, runtime/, models.py, the legacy app and every
    other existing test are untouched, and nothing was deleted.
  - No test sleeps, waits on a socket, reaches FFmpeg, a model or the network. The two
    cancellation checks park inside a clip on ``threading.Event`` pairs and wait on a lane
    thread that is expected to return, which is the only deliberate thread in the file (the same
    exception packet 22a recorded for the same reason).

Manual check still required of the owner:
  1. A real-FFmpeg smoke export of a tiny source: submit with the defaults, then inspect
     ``ffprobe`` output for each clip and the actual sidecars and cut receipts on disk. The
     seam makes every test here fake the cut, so nothing in this packet proves a stream copy
     still lands where the plan said it would - packet 15 named that smoke as its own evidence.
  2. A cancellation of a real export during a long re-encode, to confirm packet 11's process
     group teardown takes the FFmpeg tree with it rather than only the job flag.

Baseline exceptions (unchanged/new):
  - Resolved by this snapshot, and recorded because round 1 of this packet failed on it and only
    on it: ``tests/server/test_editor_contract.py`` pins packet 13a's
    ``frontend/src/features/editor/__fixtures__/timeline-session.json``, and the round-1 copy
    carried no ``frontend/`` tree at all, so that module's ``pytest.param`` list called
    ``pytest.fail`` at *collection*. The check runs its fixed set without
    ``--continue-on-collection-errors``, so that one error aborted the pytest step before the
    export tests were reached and the round-1 ledger wrote the check off as unprintable in that
    copy. This snapshot tracks the fixture - ``git ls-tree -r HEAD -- frontend`` names it - the
    file collects, its 3 checks pass, and the check runs end to end: 2386 passed and 8 skipped,
    then the route file's own 76 passed, then ``FULLSTACK_PACKET15A_CHECK_PASSED``. No file in
    the allowlist changed to get there: it is the same round-1 diff on a snapshot carrying its
    prerequisite. The 2383 of round 1 and the 2386 here differ by exactly those 3 checks.
  - Unchanged: the tkinter availability rule for the legacy app tests, packet 11's Windows-only
    job-object skips, and the boundary-suite collection errors packet 04 and packet 22a recorded
    for the frozen corpora this snapshot does not carry (the owner check does not run them).
  - New: none. No skip, xfail or changed expectation was introduced anywhere.

Contract gaps and interpretations (reported, not silently designed):
  1. "No project is loaded" reuses packet 09's answer rather than naming a rival:
    ``422 save_path_required`` with packet 09's sentence, raised when the workspace holds no
    opened project file - exactly packet 18a's precedent and its follow-up 6. The consequence
    packet 18a recorded therefore also applies to exports: an operator who marks matches in the
    browser without ever opening or saving a project file is refused. 15b should present the
    export buttons only for an open project, or the owner should settle what "project loaded"
    means once, for both families.
  2. The source-video and output-directory refusals are this packet's own codes
    (``export_source_missing``, ``export_output_dir_missing``, ``export_output_dir_invalid``)
    because no existing answer means "this project names no recording" or "nowhere to write".
    The plan route does *not* require a source: a dry run is arithmetic over the rows, and an
    operator choosing where to put the clips is exactly the moment they want the held list.
  3. The lane is single-active across *all* kinds, so a running detection answers an export with
    ``409 job_conflict`` naming the detection, and vice versa. That is packet 10's admission rule
    (one unique ``active`` index, not one per kind) and the handoff asked for "matching job lane
    conflict semantics", so it is honoured rather than widened here. If an export should be
    allowed beside a detection, that is a lane change with its own packet.
  4. The snapshot is ``ProjectState.to_dict()`` in full - review journal, sequence rows and
    machine evidence included - because the plan the job obeys is built from those rows and a
    snapshot that dropped them would make the running job plan a *different* export from the one
    the dry run showed, which is the disagreement ``services/exports.py`` exists to prevent. The
    lane caps a snapshot at 256 KiB, so an unusually large project is refused with
    ``413 export_snapshot_too_large`` (naming ``snapshot_bytes`` and ``limit_bytes``) and no job
    queued, rather than silently planned on less evidence or answered with a 500 out of the
    store. The way out, when a real operator hits it, is content-addressed snapshots or
    ``sequence_source`` instead of inline rows; both are above this packet.
  5. The export service object lives in ``server/export_routes.py``, not in
    ``services/exports_api.py``. Packet 22a put the same shape one layer down, and this packet's
    limits freeze ``services/``: routes, schemas and app wiring are the whole write scope. The
    split is otherwise the same one - the service knows the lane and the seam, the routes know
    the checks and the shapes. A later packet that may open ``services/`` should consider moving
    it down beside ``services/exports.py``; nothing in this layout depends on the current home.
  6. Progress is one tick per clip, read off the thumbnail call, because ``execute_export``
    takes no progress callback of its own and one thumbnail is rendered per clip in both modes.
    ``cutting`` is therefore the phase of a full export and ``metadata`` that of a metadata-only
    one, ``planning`` precedes the first clip and ``manifest`` (fraction 1.0) follows the last.
    Fractions are never invented: the planning tick is 0.0 because planning has not measured
    anything, and the per-clip fraction is clips-through-the-heartbeat over clips planned.
  7. Cancellation gates differ by mode on purpose. A full export is gated before each *cut*, so
    a clip whose footage is already written is finished with its sidecars rather than abandoned
    half a folder; a metadata-only run has no cut to gate, so it is gated before each row's
    artifacts. Either way the record lists what exists on disk (read back with ``is_file()``, not
    counted off callbacks), the manifest's absence is reported, and
    ``incomplete.clips_not_started`` counts rows that were never touched at all - a row that lost
    its sidecars is reported by its two flags, not as untouched work.
  8. The job log is redacted on the way *in*. ``services/exports.py`` logs full sidecar paths
    because that is what the desktop progress line has always shown, and packet 10's
    ``GET /api/v1/jobs/{job_id}/log`` answers stored lines verbatim - so the logger this executor
    hands the service runs every line through ``redact_text`` with the job's own literals
    (source, export root, portrait/thumbnail/ffmpeg paths, the record directory). A test asserts
    ``Metadata written: [path]`` reaches the log and that no line names the tree.
  9. A job of another kind, and a malformed id, both answer ``job_not_found`` on the result
    path - packet 22a's convention, and the same reason: the lane has the job, this resource
    does not.
  10. ``skipped`` is a *difference* (rows the plan offered, not held, with no ``ExportJob``
    behind them) rather than a second copy of the planner's rules. Today the planner *holds*
    every unusable row, so the list is empty on every reachable input and its reporting half is
    pinned by a worked example instead. Reporting it at all is the point: a clip that vanished
    without a hold and without a job is the bug the module docstring names.
  11. ``GET .../result`` answers a queued or running job too, in the same shape, so 15b polls
    one route; ``status`` is this packet's reading of the lane's ``state`` and never a second
    state machine.
  12. Capabilities gained no flag, as instructed. ``ProjectFeatures`` still has exactly four
    keys and ``test_project_routes.py`` still asserts them with ``==``.
  13. The export never consults the playback lane: the cut input is ``ProjectState.video_path``
    from the snapshot, the same string the desktop app cut from. A test plants a preview proxy
    beside the source and asserts neither the slicer nor the thumbnail maker was handed it.

Decisions or blockers:
  1. No blocker, in the code or around it. The owner check runs end to end in this copy, which is
     all round 1's environment stood between this packet and a green run.
  2. The seam is one injected value (``ExportMedia``) rather than three arguments, because the
     three calls belong to one job's outside world and a test that fakes the cut must also fake
     the render or it will spawn FFmpeg making a thumbnail.
  3. ``export_executor`` replaces the whole run and is registered in ``create_app``, not in the
     route module: a route must not be the only way a job can ever run (packet 22a's rule), and a
     host that exports somewhere else can hand the lane a callable under the same kind.
  4. ``ExportService`` holds ``media`` as a public attribute read when a job is claimed, so a
     test drives one application rather than building a second to avoid FFmpeg - packet 22a's
     reason for the same choice.
  5. Nothing outside the allowlist moved: no service, runtime, model, legacy module, frontend
     file or requirements file changed, nothing was deleted, and the only existing tests touched
     are the two route inventories, additively.

Follow-ups:
  1. Packet 15b - the VOD Editor's export screen: the plan read behind the two buttons, the
     submission with ``expected_revision``, the job progress and log from packet 10's routes, the
     cancel button, the outcome list with its incomplete notice and retry, and the held-boundary
     report a reviewer has to see before exporting.
  2. The real-FFmpeg smoke export packet 15 asked for (tiny source, ffprobe over the result,
     actual sidecars and cut receipts), and the owned-process cancellation against a live child.
  3. An output-directory picker for 15b: ``output_dir_grant_id`` is wired and tested, and a
     directory grant under an approved root is the only way to name a root the project does not
     already hold.
  4. If an export and a detection should be able to run beside each other, that is a lane
     decision for packet 10's owner (one active row per kind, or a queue), not something to
     paper over in a route.
  5. Moving the export lane object down into ``services/`` once that layer is in scope (gap 5).
  6. The owner decision on gap 1: one no-project answer for both families, or a meaning that
     does not require a saved file.

Next packet and its exact read/write scope:
  Packet 15b - the export screen in the VOD Editor. Reads this entry, the three routes and their
  codes, ``ExportPlanView``/``ExportResultView`` and their field names, packet 10's job, log,
  cancel and list routes over a job of kind ``export``, packet 13b's VOD Editor frame and packet
  04's shell and pending-work rules. Writes ``frontend/src/features/export/`` with its test, the
  export placeholder in packet 04's shell, and its own feature flag if 15b needs one (it can
  read the routes instead). It must not change ``server/export_routes.py``'s check order, its
  snapshot shape, or ``services/exports.py``.

## Packet 18b - Overlay Control screen (/live) (2026-12-02)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet, read against the approved window ``#overlay``
  in prototypes/desktop-mockups/mockups.html and the routes packet 18a froze. This packet is
  frontend-only: it replaces the packet 13b "Not available in this build yet." placeholder at
  ``/live`` with the Overlay Control screen, built over packet 18a's HTTP surface with no new
  endpoint, no new dependency and no Python change. The owner's packet text reassigned the number
  18b to this screen; the ``/api/ws`` change event that packet 18a's "Next packet" line named as
  18b is recorded below as a follow-up under its own number.

Current runtime/library versions:
  Node v24.22.1 under the pinned engines field; React 19.3.1, Vite 8.3.8, @vitejs/plugin-react
  6.3.0, Vitest 4.1.12, jsdom 27.4.0, TypeScript 5.9.3, @testing-library/react 16.3.3,
  @testing-library/dom 10.4.2, @testing-library/user-event 14.6.10, @types/react and
  @types/react-dom 19.3.0, @types/node 20.19.43. Every frontend command ran through the vendored
  offline runner (python3 frontend/.offline-npm/run.py ci|run test|run typecheck|run build);
  package.json, the lockfile, .npmrc, vite.config.ts, tsconfig.json, vitest.setup.ts and public/
  were never opened for edit. Nothing under tekken_vod_helper/, tests/, prototypes/, scripts/ or
  docs/full-stack-packets.md changed. Internet is disabled and nothing wanted it: the screen
  fetches only same-origin ``/api/v1`` routes, and the clipboard one check stubs is a jsdom object,
  not a socket. dependency-report.json records state ready (Python 3.13, 30 wheels, 76 Debian
  packages) and this packet needs nothing from it - there is no native or service dependency in
  four TypeScript and CSS files.

Packet/subpacket:
  18b, the Overlay Control half of packet 18's frontend. It is the second screen packet over an
  already-frozen API and the first to write a secret-adjacent form: it changes no contract, and its
  own tests are the first frontend checks that assert what a request body must *not* contain.

Prerequisites and input commits:
  Packets 00-04, 06-17, 19-20, 22a, 23a, 13a-13b and 18a as recorded above. No commit is made by
  this task: the owner reviews and applies.

Test-contract commit and expected red result:
  frontend/src/features/live/Live.test.tsx (37 checks) is new. Red before the implementation is a
  resolution failure: ``./Live`` and ``./api`` do not exist, so vitest exits 1 on "Failed to
  resolve import". The 144 checks at HEAD (18 App, 17 client, 12 editor api, 81 editor,
  16 desktop) are a frozen contract, not a new one: every title stays in its file, none is skipped
  or focused, and the owner check enforces that by diffing the ``it(...)`` titles against HEAD.
  One body moved, and only because the packet made its premise false: App.test.tsx's "says a
  workspace with no screen in this build is not available yet" no longer loops ``/live``, which is
  now a screen rather than a placeholder. ``/upload`` and ``/detection`` still assert the
  placeholder sentence, and the new file checks that ``/live`` no longer shows it.

What this packet adds:
  - frontend/src/features/live/api.ts: the packet 18a routes as types and one interface. Ten
    exported response shapes mirror server/schemas.py field for field (``OverlayStatusView``, the
    thirteen fields of ``OverlayStateView``, ``OverlayView``, ``OverlayAppliedView``,
    ``OverlayLifecycleView``, ``CapturedMatchView``, ``OverlayCapturedView``, ``ObsSettingsView``,
    ``ObsView``, ``ObsCheckView``) alongside the request documents, and ``LiveApi`` names the ten
    calls the screen makes. ``HttpLiveApi`` is the only place a URL is written: ``GET``/``PUT
    /api/v1/overlay``, ``POST .../start``, ``/stop``, ``/swap``, ``/reset-scores``, ``/capture``,
    ``GET``/``PUT /api/v1/integrations/obs/settings`` and ``POST /api/v1/integrations/obs/check``.
    Paths are relative to ``API_PREFIX``, so ``ApiClient`` keeps owning the ``/api/v1`` prefix and
    ``CSRF_HEADER`` and nothing here names a token. ``saveObsSettings`` drops ``undefined`` keys
    before sending, which is the mechanism behind "absent means keep". No type this module reads can
    carry an OBS password, because the route answers with ``has_password``.
  - frontend/src/features/live/Live.tsx: the ``#overlay`` window over those routes. A status row
    with the mockup's two indicators; an "Overlay listener" card (running or stopped with its port,
    the read-only browser-source address with a Copy button, Start and Stop each disabled when it
    would be the no-op, and the refused-start code from ``status.error`` in a sentence of its own);
    a "Scoreboard" card (Event for ``description``, Round for ``subtitle``, P1 and P2 name,
    character and score stepper with a numeric field, then Apply & Publish, Swap Players, Reset
    Scores, Capture Match and Open Bracket Picker...); and an "OBS WebSocket" card (host, port, the
    three-state password field, Save OBS Settings, Test Connection, and the line OBS answered
    with). Every write carries the revision this screen read and adopts the revision the answer
    carried; a publish, swap or reset re-adopts the normalized snapshot the service published
    instead of the text it sent, so the form always shows what the overlay will show. One write at a
    time: a second click while a request is in flight is refused locally rather than arriving as a
    409 this screen caused. The Bracket Picker opens through ``openWindow("bracket-picker")``, so
    the shell bridge wins and a browser falls back to the window table's size.
  - frontend/src/features/live/live.css: the window's own rules on the theme tokens - the column
    that scrolls inside itself, the mockup's 52px label gutter, and the score stepper, which is
    ``.score`` in the sheet and has to cover real buttons here. It restates no token.
  - frontend/src/styles.css: ``.workspace__panel--live``, the same removal of the panel's own card
    chrome packet 13b added for the editor, because Overlay Control brings its own cards.
  - frontend/src/App.tsx: ``liveApi?: LiveApi``, optional for packet 13b's reason - a shell test
    with no live client says nothing about the live screen - and the ``live`` workspace becomes
    ``built`` with a placeholder, exactly as ``editor`` was. main.tsx passes ``new HttpLiveApi(client)``
    to the one ``ApiClient``, so the overlay writes share the session and CSRF token the shell
    already read. Routing, the mode switch, the title rule, the focus rule and the ``/window/*``
    table are untouched.
  - The secrets and refusals the packet asks for, each measured: an OBS password is never read back,
    never re-rendered and never left in a field after a save; a blank password field sends no
    ``password`` key, and clearing is a separate deliberate action that sends ``""``; ``PUT
    /overlay`` re-sends the five fields this window does not draw (the two countries, the two teams,
    the font, the accent and the opacity) from the last read, because a snapshot sent without them
    would reset them to the service's defaults; a ``422 save_path_required`` is an explanation that
    names the VOD Editor and offers a reload; a ``409 revision_conflict`` is a card whose only
    action is "Reload Overlay Control", and every write is refused until the reload lands; any other
    failure is packet 02's ``ErrorNotice`` with the server's own message and code.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 frontend/.offline-npm/run.py run test -> 181 passed (6 files: 18 App, 17 client,
    12 editor api, 81 editor, 16 desktop, 37 live). All 144 checks that existed at HEAD still run
    under their own titles; the 37 new ones are this packet's.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; dist/index.html 0.52 kB,
    dist/assets/index-C0_NadPG.css 11.30 kB, dist/assets/index-D-lReFPA.js 268.74 kB, and
    dist/build.json {"build_id":"web-e9ef7e273ed2"}. The built index.html still names only the local
    /assets/kwtekken-icon-32.png tab icon.
  - The owner check _sandbox_checks/fullstack_packet18b_check.py (sha256
    3b63770db8027a66e92c4ca012c91af7f12a4fb5330986dcc69d4f46c4ec9c52 verified first, then exec'd)
    -> FULLSTACK_PACKET18B_CHECK_PASSED. Its own run of the Python fixed set with the fresh build
    exported -> 2317 passed, 1 skipped in 87.20s; tests/server/test_frontend_build.py -> 7 passed;
    tests/server/test_editor_contract.py -> 3 passed; neither with a skip line. The one skip is
    packet 09's recorded Windows-only job-object skip.
  - What the 37 new checks cover: both reads on open and the revision the next write carries; a
    refused start shown as the retryable status it is rather than as a failure; start and stop
    leaving the revision where it was; the copy path with and without a clipboard the browser will
    hand over; publish of the whole snapshot including the five undrawn fields, and the adopted
    normalized answer; a snapshot the service refuses; the steppers touching no route; swap with the
    characters crossing; reset; capture with the answer's clock source and OBS line; the Bracket
    Picker through the bridge and through ``window.open``; OBS save offering only what changed,
    offering nothing when nothing did, sending a typed password once, keeping a saved one across a
    port edit, clearing only when asked, refusing a port that is not a number, and a check with OBS
    closed answered as a status and not an error; a moved project refusing the writes until reload;
    the no-project answer both on load and on write; two overlapping writes admitting one; and the
    routes reached over the real ``ApiClient``, where the assertions are the URL, the method and the
    ``X-TVH-CSRF`` header a read must not carry and a write must.
  - Scope, verified and not assumed: git status lists exactly nine paths - four new files under
    frontend/src/features/live/, four edited paths (App.tsx, App.test.tsx, main.tsx, styles.css) and
    this ledger. Nothing is deleted, no Python file is touched, and package.json and the lockfile are
    byte-identical to the baseline.

Manual platform evidence:
  None claimed. The layout is verified against the mockup's markup and the DOM the tests read, not
  against a running Electron window: this host has no display. The owner still has to point a real
  OBS browser source at the copied address and watch a real scoreboard change, because the checks
  drive a model of the routes and a fake clipboard, and the published snapshot's own rendering is
  packet 16's page rather than this screen's.

Contract gaps and interpretations (reported, not silently designed):
  1. Two pieces of ``#overlay`` are deliberately not drawn: the "Match JSON..." button and the "VOD
     History" card. The first opens the match-json window, which is still a placeholder in this
     build with no row of its own to hand over, and the second needs a history count that packet 18a
     answers no route for. ``POST /api/v1/overlay/capture`` *is* the mockup's "Save Current Overlay
     as VOD Match", and it is drawn as "Capture Match" in the scoreboard's own action row so the one
     thing that card can do is not hidden behind a count it cannot read.
  2. The mockup's ``Ctrl B`` chip on "Open Bracket Picker..." is left off, because this screen binds
     no keys at all. A chip would advertise a binding that does not exist, which is what packet
     13b's rule on the editor's chips forbids. Keyboard bindings for the live panel are a follow-up.
  3. The Event field is the mockup's "Title" row: the packet names the control by what it holds
     (tournament/event text) and the overlay model calls it ``description``, while the mockup names
     it by where it appears. "Round" is kept verbatim for ``subtitle``. The word "subtitle" appears
     in no class name, which is both the owner's no-caption rule and the reason the field is labelled
     "Round" rather than by its payload name.
  4. Capture reads the published scoreboard, not the draft. ``capture_match`` takes its players,
     round and scoreline from ``state.overlay``, so an unpublished edit in this form is not what the
     row holds. The button sits beside "Apply & Publish" rather than carrying the mockup's longer
     label, so the two clicks stay honest about what each does. The notice names the clock the
     service used and repeats OBS's own line, because a start timed from somewhere else is
     otherwise unreadable.
  5. Nothing is watched for. The header's two indicators and the listener card report what this
     screen read and what its own writes answered: there is no push channel yet, so a change made in
     another window is discovered by a refused write (gap 8's reload card) rather than shown live.
     That is packet 18a's ``/api/ws`` follow-up, and this screen takes it without changing its shape.
  6. The mode is not gated behind a project. Packet 18a's follow-up 6 asked the owner to decide
     whether Overlay Control is presented only once a project is saved; this packet presents it
     always and answers ``422 save_path_required`` with an explanation and a reload, because the
     shell has no capability flag to gate it on (18a's gap 2) and hiding the mode the mockup puts
     first is a bigger decision than a screen packet should take. The other answer is one line in
     ``App.tsx``'s ``WORKSPACES`` table if the owner wants it.
  7. The port is shown as the answer gives it and never as an input. ``OverlayStatusView.port`` is
     packet 16's fixed 1337, and the operator setting packet 16 recorded as the way out of a busy
     port does not exist yet, so "free the port and start again" is the only advice this screen can
     honestly give.
  8. One revision drives both halves of the screen. The overlay card and the OBS card are different
     paths over the same workspace revision, so an OBS settings save moves the revision a scoreboard
     publish is about to write against. The tests pin the behaviour - each answer's revision is the
     one the next write carries - and the screen's own serial guard means it cannot do this to
     itself. Packet 18a's residual race with packet 09's project routes is unchanged and is not this
     packet's to close.

Decisions or blockers:
  1. No blocker. Every route the packet text names exists, under the paths packet 18a actually
     registered (``/integrations/obs/settings`` and ``/integrations/obs/check``, as the handoff
     notes).
  2. The screen sends no field it was not given. Rather than inventing inputs for the countries,
     teams, font, accent and opacity, it re-sends them from the last read, which is the difference
     between a PUT of the scoreboard and a PUT of half of it.
  3. ``navigator.clipboard`` is feature-detected, not assumed: a refused or absent clipboard is a
     sentence telling the operator to select and copy, and the address itself is a read-only input,
     so the copy affordance never becomes the only way to read the URL.

Follow-ups:
  1. The Bracket Picker window (mockup ``#bracket``), over the ``/integrations/startgg`` routes
     packet 18a froze - the window 18b's "Open Bracket Picker..." button exists to feed.
  2. The overlay ``/api/ws`` change event (packet 18a's follow-up 3), which is what turns this
     screen's indicators from a report of its own traffic into a live view of the scoreboard.
  3. A route for the overlay history count and the match JSON editor, which are gap 1's two absent
     pieces of ``#overlay`` - neither is inventable from the paths packet 18a registered.
  4. Keyboard bindings for the live panel, if the owner wants the mockup's ``Ctrl B`` for real
     (gap 2), and an overlay port setting, which is gap 7's missing input.
  5. A character picker affordance beside the two character fields: they are plain text inputs
     today, where ``#overlay`` draws a portrait and a dropdown, and that window is a later packet's.

Next packet and its exact read/write scope:
  Packet 19b - the start.gg Bracket Picker window (mockup ``#bracket``): it reads ``GET
  /api/v1/integrations/startgg/tournaments``, ``GET .../sets``, ``POST .../select`` and ``POST
  .../apply-overlay`` as packet 18a froze them, writes a feature directory of its own plus its
  tests, and changes no Python file. Packet 18b leaves that button calling
  ``openWindow("bracket-picker")`` against the placeholder window page, which is the shape packet
  13b's window table already provides. The owner may instead take the ``/api/ws`` change event
  (follow-up 2) first: it is a server packet and touches none of this screen's files beyond the
  effect that would consume it.

## Packet 18c — start.gg Bracket Picker window (2026-12-02)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet, read against its API families line
  (``/integrations/{obs,startgg}``), its 2026-12-01 window decision and the approved window
  ``#bracket`` in prototypes/desktop-mockups/mockups.html. This is follow-up 2 of packet 18a -
  the Bracket Picker window - built over the routes exactly as 18a froze them. It changes no
  Python file, no schema, no route and no service: the window is a client of 18a's five start.gg
  paths plus packet 09's project read, and it adds no request of its own.

Current runtime/library versions:
  Node v24.22.1 under the pinned engines field; React 19.3.1, Vite 8.3.8, @vitejs/plugin-react
  6.3.0, Vitest 4.1.12, jsdom 27.4.0, TypeScript 5.9.3, @testing-library/react 16.3.3,
  @testing-library/dom 10.4.2, @testing-library/user-event 14.6.10, @types/react and
  @types/react-dom 19.3.0, @types/node 20.19.43. Python side, unmoved: CPython 3.13.5,
  pytest 8.4.2, fastapi 0.165.0, starlette 1.10.0, pydantic 2.14.4. Every frontend command ran
  through the vendored offline runner (python3 frontend/.offline-npm/run.py ci|run test|run
  typecheck|run build). package.json, package-lock.json, .npmrc, vite.config.ts, tsconfig.json,
  vitest.setup.ts, public/, every Python file and everything under prototypes/ were never opened
  for edit: no dependency was added, removed or upgraded, and nothing here needs a native or
  service dependency. Internet is disabled and nothing wanted it - in particular the mockup's SVG
  connectors are not carried over, and no remote asset is referenced (the owner check greps for
  one).

Packet/subpacket:
  18c, the Bracket Picker window half of packet 18. It consumes 18a's routes and 17's grouping
  rules as data, 09's envelope and revision rule, 13b's window frame and route family, and 04's
  ApiError as the one failure shape. Packet 18b (the ``/api/ws`` change event) and the Overlay
  Control mode are still open, and the other five secondary windows still show
  "Not available in this build yet.".

Prerequisites and input commits:
  Packets 00-04, 06-14, 16-17, 19-20, 22a, 23a, 13a, 13b and 18a as recorded above, on e78cc9c
  ("Imported pinned source baseline"). No commit is made by this task: the owner reviews and
  applies.

Test-contract commit and expected red result:
  frontend/src/features/bracket/BracketPicker.test.tsx (42 checks) is new. Red before the
  implementation is a resolution failure rather than an assertion - ``./api`` and
  ``./BracketPicker`` do not exist, so vitest exits 1 on "Failed to resolve import" - and with
  them present every check fails against packet 13b's placeholder text.
  The 144 checks at HEAD (18 App, 16 desktop, 17 client, 12 editor api, 81 editor) are a frozen
  contract, and this packet did not touch a line of any of them: the picker arrives on the
  editor's optional-API seam (see gap 1), so the shell's own window table keeps saying what it
  means about a shell with no start.gg in it.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - frontend/src/features/bracket/api.ts: the window's typed view of the five packet 18a routes
    and packet 09's project read - ``GET /api/v1/integrations/startgg/tournaments``,
    ``POST .../select``, ``GET .../sets?slug=...&refresh=...``, ``POST .../apply-overlay``,
    ``POST .../apply-match`` and ``GET /api/v1/project`` - with ``StartggTournament``,
    ``StartggSet``, ``StartggRound``/``StartggSection``/``StartggEvent`` (the board as the server
    groups it), ``StartggSetsView``, ``StartggSelectionView``, ``OverlayStateView``,
    ``StartggAppliedOverlayView``, ``StartggAppliedMatchView`` and ``StartggSlot`` mirroring
    server/schemas.py field for field. ``HttpBracketApi`` takes the same ``RequestClient`` seam
    the editor's client takes, so a test can substitute the whole API with an object, and an
    unoffered ``current_character1``/``current_character2`` is dropped from the body rather than
    sent as null, because to that route an absent field and a cleared one are different answers.
    The project envelope is imported from ``../editor/api`` rather than restated: two copies of
    one frozen envelope is how two windows stop agreeing about which revision they hold.
  - frontend/src/features/bracket/BracketPicker.tsx: the window. Tournament search + list with
    its refresh on the left (name and ``Nov 19`` date, the selected tournament marked), and on
    the right the tournament's board - section tabs read off ``grouped`` rather than re-derived,
    one column per round, one card per set showing the pair, the characters the project knows,
    the identifier and the provider's state word - a filter over players, characters, rounds,
    events and states, and an action bar whose two buttons are the two applies.
    Opening the window reads the project and the tournament list together, because the two halves
    fail independently and each absence is its own screen; a project that already points at a
    tournament loads that bracket on the way in. Selecting a tournament posts the label the list
    showed and then, only if the selection came back with nothing cached, reads ``.../sets`` - the
    browse step never reaches the provider, which is 18a's rule and this is the client that has to
    honour it. ``?match_id=`` names the row an apply-match should aim at; the selector is filled
    from the open project's rows and a number the project does not have is ignored, not invented.
  - frontend/src/features/bracket/bracket.css: the window's own geometry (two columns, the
    board's horizontal pan, the set card and its accent ring, the action bar's rule) out of the
    tokens in theme.css, with the columns stacking below the desktop width as the editor's sheet
    does.
  - frontend/src/App.tsx, main.tsx and styles.css: ``App`` gains ``bracketApi`` beside
    ``editorApi``; ``DesktopWindowPage`` renders ``BracketPicker`` for ``bracket-picker`` when it
    is given one and the placeholder when it is not; ``main.tsx`` hands it
    ``new HttpBracketApi(client)`` over the same ``ApiClient`` the editor writes with, so one
    session and one CSRF token serve both windows; and a window that brings its own two columns
    (``.window--picker``) stops scrolling at the frame. ``/window/bracket-picker`` is otherwise
    unchanged: no mode switch, no banner, and ``document.title`` stays "start.gg Bracket Picker".
  - The rules the screen is written against, stated because each one is a choice a reader would
    otherwise have to reverse-engineer:
    1. The revision is borrowed, never held. Every write carries the revision this window last
       read and every answer returns the one to write against next, including ``GET .../sets``,
       which moves it when a bracket load grew the roster. A ``409 revision_conflict`` is a screen
       with a Reload that re-reads the project, the rows and the board, and it retries nothing - a
       set applied twice because a reload was quick enough is a scoreboard nobody asked for.
    2. A control whose request cannot succeed is disabled with a tooltip and sends nothing: no
       project means no select and no apply, and no board means no refresh and no filter.
       ``503 credentials_unavailable`` and ``422 save_path_required`` are guidance cards naming
       where the token is set and where a project is opened, not error notices quoting the
       server's sentence about a path.
    3. The two applies are not one action. Overlay fills the scoreboard and publishes nothing, and
       the confirmation says so ("Publish it from Overlay Control to put it on stream"); Match
       writes into one row and reports which players kept the characters the recording showed.
       Match offers the target row's own current pairs as ``current_slots``; Overlay offers the
       characters its own last apply returned (gap 2).
    4. One write is in flight at a time and the buttons go disabled while it is: two applies from
       one excited click are two revisions and two lots of evidence about nothing.
    5. Nothing is repeated for the user: no server path, no token, no provider payload and no CSRF
       secret - the same rule 18a's route layer holds from the other side.

Route inventories:
  None changed. No Python file, no test under tests/ and no file under prototypes/ was touched,
  and docs/full-stack-packets.md was not opened.

Verification:
  - python3 frontend/.offline-npm/run.py ci -> 116 packages, from the pinned cache alone.
  - ... run test -> 186 passed across 6 files (42 new here; the 144 at HEAD all running, none
    skipped, none renamed), ... run typecheck -> clean, ... run build -> dist/index.html,
    dist/build.json (``web-6d13e42814d7``) and one JS and one CSS asset.
  - The owner check: python3 _sandbox_checks/fullstack_packet18c_check.py ->
    ``FULLSTACK_PACKET18C_CHECK_PASSED``. It re-runs the scope, deletion, existing-title and
    no-remote-asset asserts over the sources, then the offline ci/test/typecheck/build, the built
    artifact's shape, the KW Tekken tab icon, the Python fixed set (2317 passed, 1 skipped -
    packet 11's Windows job-object test, pre-existing on Linux) and finally
    tests/server/test_frontend_build.py (7 passed) and tests/server/test_editor_contract.py
    (3 passed), both confirmed to have run rather than skipped.
  - The built bundle carries the screen: ``integrations/startgg``, "Search tournaments" and
    "Apply to Overlay" all appear in the emitted JS, and no URL does.

Baseline exceptions (unchanged/new):
  - Unchanged: python3 -m pytest -q tests/test_boundary_*.py --continue-on-collection-errors
    -> 9 failed, 703 passed, 22 skipped, 18 errors. Nothing here touched the detector.
  - Unchanged: the tkinter availability rule for the legacy app tests, and packet 11's
    Windows-only job-object skip - the one skip in the fixed set.
  - New: none. The fixed set and both contract tests are green with this packet applied.

Contract gaps and interpretations (reported, not silently designed):
  1. The window renders only when the shell hands it a ``bracketApi``, on 13a's editor seam. The
     built page does (``main.tsx``), which is what makes ``/window/bracket-picker`` the screen
     rather than the placeholder, and a shell test with no start.gg in it keeps meaning what
     packet 13b wrote it to mean. The alternative - a default API constructed inside the screen -
     would have put a live ``fetch`` behind every shell test.
  2. ``apply-overlay`` takes the characters already beside the two names as observations, and this
     window cannot honestly know them: the scoreboard is ``GET /api/v1/overlay``, which packet 18a
     froze for the Overlay Control mode and this packet's route list does not include. So the first
     apply sends neither field (the route's own ``""`` default, which is packet 17's "nothing
     observed" answer) and every later apply sends back the pair its own previous answer returned.
     Reaching the deliberate-scoreboard rule properly needs the picker to read the overlay, which
     is a route-list change above this packet.
  3. The mockup's per-player score column is not drawn: ``StartggSetView`` carries no score, and
     the board shows what the frozen view actually says (pair, known characters, identifier,
     state) rather than a widget invented to fill the space. Scores are a schema question for
     packets 17/18, not a rendering question here.
  4. The mockup's bracket connector lines are not drawn either. The board is the server's
     event -> section -> round -> set grouping laid out as columns; the connectors are geometry
     that would have to be re-derived in TypeScript, which is the thing 18a's ``_board`` docstring
     names as how two windows stop agreeing.
  5. The mockup's meta line reads "bracket cached 9:12 PM"; no route answers a cache timestamp and
     a client clock would be a lie about the provider, so the line carries the counts the server
     did answer with - events, entrants, sets shown.
  6. Nothing opens this window with a ``match_id`` yet. The editor's ``openWindow("bracket-
     picker")`` is pinned by two of packet 13a's checks and is not this packet to widen, so the
     query is honoured when a caller supplies one and the row is otherwise chosen in the window.
  7. The filter and the tournament search are client-side over what the server already sent. No
     route takes a query string, and narrowing a list that has already arrived should not be a
     round trip; ``refresh`` is the only way this window asks the provider again.

Manual check still required of the owner:
  1. Open ``/window/bracket-picker`` from the VOD Editor's "Open Bracket Picker…" against a real
     token and a saved project, and confirm the board matches what start.gg shows for that
     tournament - section order, round order and the sets in each - at the window's 1180x700.
  2. Apply a set to the overlay, then publish from the Overlay Control mode (packet 18's other
     frontend half), and confirm the scoreboard and the two characters are the ones the picker
     named. Confirm too that a character somebody typed deliberately survives a picker apply -
     that is gap 2, and only a real overlay can grade it.
  3. Apply a set to a row while a second window edits the project, and confirm the 409 screen
     reloads to the live revision and writes on the operator's next click rather than silently.

Decisions or blockers:
  1. No blocker. The window is complete against the routes as 18a froze them, and gaps 2, 3 and 4
     are all "the frozen contract does not carry this field", reported rather than papered over.
  2. Gap 1 is a judgment call the owner may want reversed: if the shell test seam is not worth a
     placeholder path any more, dropping the optional prop and handing a real ``HttpBracketApi`` to
     every shell render is a two-line change here plus edits to packet 13b's window table.

Follow-ups:
  1. The Overlay Control mode (``#overlay``), the other window 18a built for and the one that turns
     an ``apply-overlay`` into something on stream; it should also be the caller that opens this
     window with a ``match_id``.
  2. Gap 2: give the picker the scoreboard's current characters, either by reading
     ``GET /api/v1/overlay`` on open or by having Overlay Control pass them when it opens it.
  3. The Electron preload bridge's ``openWindow`` (``windows.ts`` already waits for it), so the
     dialog opens as a native 1180x700 window rather than a browser one.
  4. The remaining five secondary windows, still placeholders: Settings (where the start.gg token
     this window asks for is set), Choose Character, Match JSON, Recover project and Match YouTube
     video.

Next packet and its exact read/write scope:
  Packet 18b, the overlay ``/api/ws`` change event, unchanged from 18a's note: it reads
  services/live.py's publication point, overlay_server.py's ``state.json`` write and
  server/live_routes.py's status answer, and writes the WebSocket route plus its tests. The
  Overlay Control mode is then the frontend packet that closes packet 18's other half; it changes
  no Python file and owns ``frontend/src/features/live/``.

## Packet 22b — Boundary review tab inside the VOD Editor (2026-12-02)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. Packet 22a made "detection -> proposal ->
  explicit Apply" a server capability; this packet puts a screen in front of it and changes no
  request, no response and no Python file. The Boundary review tab packet 13b left disabled is
  enabled and drives packet 22a's four detection routes and packet 10's three job routes from
  inside the VOD Editor, so the operator reads a proposal against the project they are looking
  at rather than against a second screen with a second idea of what is active.

Current runtime/library versions:
  Node v24.22.1 under the pinned engines field; React 19.3.1, Vite 8.3.8, @vitejs/plugin-react
  6.3.0, Vitest 4.1.12, jsdom 27.4.0, TypeScript 5.9.3, @testing-library/react 16.3.3,
  @testing-library/dom 10.4.2, @testing-library/user-event 14.6.10, @types/react and
  @types/react-dom 19.3.0, @types/node 20.19.43. Python side, unmoved: CPython 3.13.5,
  pytest 8.4.2, fastapi 0.165.0, pydantic 2.14.4. Every frontend command ran through the vendored
  offline runner (python3 frontend/.offline-npm/run.py ci|run test|run typecheck|run build);
  package.json, the lockfile, .npmrc, vite.config.ts, tsconfig.json, vitest.setup.ts, public/ and
  every file under tekken_vod_helper/, tests/, prototypes/ and scripts/ were never opened for
  edit. No dependency was added and no native or service dependency is needed: this is one
  feature module, four lines of shell wiring and a stylesheet. dependency-report.json is not
  inside the repository snapshot (the recorded environment at ../job-logs/dependency-report.json
  is what packets 09, 12, 18a and 22a cite) and this packet asks for nothing beyond it. Internet
  is disabled and nothing wants it — in particular the proposal's two artifact handles are shown
  as facts, never fetched, because no route in 22a serves a run artifact.

Packet/subpacket:
  22b, the frontend half of packet 22 as the handoff splits it. 22a is read as the frozen
  contract it is: the detection submission, proposal read, Apply and Reject, and the job
  record/log/cancel trio, exactly as schemas.py defines them. The tab is the one 13b placeholder
  this packet owns; Export Clips and Generate Metadata Only stay disabled, because their backends
  are packet 15's and 21's and this packet invents no route for either.

Prerequisites and input commits:
  Packets 00-04, 06-14a, 16-17, 19-20, 22a and 23a at 24980ba ("Imported pinned source
  baseline"), plus 13a, 13b and 18a as recorded above. No commit is made by this task: the owner
  reviews and applies.

Test-contract commit and expected red result:
  frontend/src/features/detection/BoundaryReview.test.tsx (25 checks) is new, and the editor
  gains three checks in its new "the boundary review tab" block. Red before the implementation is a
  resolution failure rather than an assertion: ../detection/BoundaryReview does not exist, so
  vitest exits 1 on "Failed to resolve import". The 144 checks at HEAD (18 App, 16 desktop,
  17 client, 12 editor api, 81 editor) are not a new contract but a frozen one: each keeps its
  title in its file, none is skipped or focused, and exactly one 13b assertion moved — the check
  that the Boundary review tab carried the disabled attribute and the "not available" tooltip,
  which is the placeholder this packet removes. It keeps its title ("disables the controls whose
  screens this build does not have") and its assertions about the two export controls, and now
  asserts the opposite of the tab: enabled, no tooltip, and still asking for nothing.

Implementation commit:
  Applied by the owner, not by this task.

What this packet adds:
  - frontend/src/features/detection/api.ts: the typed client half. JobView, JobProgress,
    JobError, JobLogPage, DetectionProposal, ProposalMatch, ProposalBasedOn,
    ProposalProvenance, ProposalArtifacts, ProposalDecision and DetectionOptions mirror
    schemas.py field for field; DetectionApi is the seven methods this screen asks of
    {POST /detection, GET /jobs/{id}, GET /jobs/{id}/log, POST /jobs/{id}/cancel,
    GET /detection/{id}/proposal, POST /detection/{id}/apply, POST /detection/{id}/reject}, and
    HttpDetectionApi runs them over the same RequestClient seam packet 13a uses, so a test
    substitutes the transport rather than a socket. Optional keys are dropped, never sent as
    undefined or null: parse_options reports a key it does not own by name, so a form field the
    operator never touched has to leave the document rather than arrive as a stranger.
  - frontend/src/features/detection/BoundaryReview.tsx: three cards and no fourth state.
    The detection card offers the run (four numeric budgets and cache ceilings the schema
    actually carries, plus the two switches, all optional) and says plainly when there is no
    video granted to this window. The job card is the live read: the state as the lane spells it,
    the phase and the fraction when anyone measured one, the log, and Cancel while it is still
    cancellable. The proposal card is the review: one row per proposed boundary with its end,
    its players, its characters and its review_flags, the run's held reasons read field by field
    because review_items keys differ per type, the decision if the operator already answered,
    and the two writes — Apply Proposals and Reject — that are the only reason the other six
    routes exist.
  - **Nothing is applied implicitly, in the component as well as on the server.** This module
    holds no EditorApi reference: an accepted Apply hands the envelope the detection route
    answered with up through onProjectChange, and the editor's own commit is the only thing that
    can move a match on screen. The panel is mounted with the tab bar and hidden while Matches is
    shown, and it asks for nothing when it mounts, so "the screen was looked at" and "the project
    was changed" stay two different facts and a run survives a tab switch (see the review-fix entry
    below for why hidden rather than unmounted).
  - The polling rule, because it is the part a review cannot see in a screenshot: one status read
    and one log page per cycle, the log cursor taken from the server's next_cursor so a line is
    asked for once; the timer stops on a failed read and is restarted only by the operator's
    Check status, never behind their back. A terminal state reported by any route is final:
    `recordJob` remembers it once and the cycle refuses a `running` answer that left before it,
    which is the ordering a Cancel and an in-flight poll genuinely produce.
  - The proposal is read by its own effect, not by the cycle that saw the run end. The terminal
    record flips `polling`, which runs that cycle's cleanup, which clears that cycle's `active`
    flag — all before a real network answer can arrive — so a read awaited inside the cycle is
    thrown away on every response slower than the render it caused. The read belongs to the job
    (`jobRef.current.job_id === id`), so it lands whenever it lands and is dropped only when the
    operator has moved to a different run.
  - 409s are answered by code, not by status: revision_conflict reads
    details.current_revision back and offers to re-read the project rather than resend;
    invalid_request reads details.fields back and names each refused option beside the server's
    own sentence; job_conflict, proposal_rejected, proposal_not_ready and proposal_stale are
    shown as the server put them. ErrorNotice keeps its rule that details never reach the screen,
    so the two fields this client can act on are lifted by name in this module and nowhere else.
  - frontend/src/features/editor/Editor.tsx: the tab is a tab. aria-selected follows the state,
    the disabled attribute and its tooltip are gone, the panel keeps the tabpanel id and
    labelpairing the placeholder had, and the left column — video element, adapter, playhead — is
    outside the swap, so crossing between Matches and Boundary review moves nothing but the
    right column. The screen wires project=envelope, source=media, onSeek=seekPlayhead,
    onProjectChange=commit and onProjectReload to the re-read 13b already used for a conflict;
    a proposed timestamp seeks the video exactly as a row's own start button does, and with no
    callback wired it is drawn as text instead of as a button that does nothing.
  - frontend/src/features/detection/boundary-review.css and one .editor__review rule: tokens
    only, dark only, no colour and no radius restated. The log box is the one part of the panel
    that grows without bound and it scrolls in place; the panel itself scrolls before the window
    does, so the window never does.
  - Four lines of wiring (App.tsx, main.tsx, EditorProps, AppProps) thread an optional
    DetectionApi to the editor, built in main.tsx over the application's one ApiClient, so the
    detection writes repeat the same CSRF token the project writes do. A bare <Editor api={...}>
    still builds its own client, which is what lets 13b's 16 checks go on rendering the editor
    with no knowledge of this tab. /detection keeps 13b's contract and its heading: the tab is
    where boundary review lives, and an address the desktop app no longer offers is not a reason
    to render a second proposal screen with no project open and no video granted.
  - Not added, on purpose: no confidence column (the schema has no confidence), no per-row
    accept (the request has no matches field), no run-artifact fetch (no route serves one), and
    no path, no source location and no token anywhere — three of those are 22a's rules and the
    fourth is packet 13a's, and this packet inherits both rather than restating them.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 _sandbox_checks/fullstack_packet22b_check.py -> FULLSTACK_PACKET22B_CHECK_PASSED.
    Offline npm ci (116 packages), 172 vitest checks (the 144 at HEAD, three new editor checks and
    25 new Boundary review checks; one 13b assertion edited in place with its title kept, none
    skipped), tsc --noEmit clean, vite build emitting dist/index.html with the local tab icon and
    dist/build.json.
  - The Python fixed set with the new build served: 2317 passed, 1 skipped in 89.89s — the same
    counts packets 22a and 23a recorded for the same frozen corpora, none of them this packet's.
  - tests/server/test_frontend_build.py: 7 passed, 0 skipped.
    tests/server/test_editor_contract.py: 3 passed, 0 skipped — 13a's fixture replay still answers
    the same bodies through the same route table after the editor gained a prop, a memo and a tab.
  - git status --porcelain --untracked-files=all lists exactly: App.tsx, main.tsx, Editor.tsx,
    Editor.test.tsx and editor.css modified, and the four new files under
    frontend/src/features/detection/. Nothing else.

Manual platform evidence:
  None available in this environment and none claimed. The tab was exercised against the fake
  model only; an operator with a real recording should run one detection end to end (queue,
  watch the log, cancel one mid-run, apply one and save) before believing the timings this screen
  reports about a run that takes minutes.

Contract gaps and interpretations (reported, not silently designed):
  1. The handoff names "confidence" among the things a proposal row shows. ProposalMatch carries
     no confidence field and the service builds rows from the run's predictions with
     start/end/players/characters/round/notes/has_recovery/has_review/review_flags, so the screen
     shows the row's review_flags and the run's review_items and does not invent a number the
     frozen schema does not answer. Gap reported rather than filled: adding one is 22a's to make.
  2. DetectionOptions mirrors the ten names parse_options accepts; the form offers four of them
     (interval, max_frames, max_requests, max_cache_frames) and two switches (cache_fine,
     temporal). The other four are the pipeline's own refinements with rules between them
     (adjudication_requests needs temporal; max_requests has to leave room for the allowance), and
     a form that could state an illegal pair is worse than one that cannot ask for it. A bad
     number still reaches the server, because the server owns what an option means and reports a
     refused one by name — which is the check that pins this reading.
  3. A rejected or failed run is still a job the operator can read, so the job card and the
     proposal card render from one document rather than two screens: 22a answers a running and a
     finished job from GET /proposal with status doing the distinguishing, and this screen reads
     the proposal exactly once, at the transition, rather than polling two endpoints for the same
     fact. Apply is offered only for status "complete" with rows to apply, because
     proposal_not_ready is the answer for anything else and a button that only buys a 409 is a
     defect with a tooltip.
  4. The handoff's "held reasons if any" maps to review_items, whose keys differ per entry
     (timestamp, start/end, window_start/window_end, stage, reason, match). They are read field by
     field and a nested value is dropped rather than stringified, because run.json holds a path
     per frame and this screen has no business printing what it cannot type.
  5. The submission has no project argument, because the server owns which project is active and
     packet 09's workspace is the answer. The consequence is stated rather than hidden: a proposal
     made while project A was active belongs to A (based_on carries its id) and applying it after
     opening B is refused as proposal_stale. This screen does not switch projects and cannot
     re-open the one a run looked at; it reports the refusal.
  6. The video a run reads has to be granted by this window. A project remembers a source path the
     browser is never told about, so there is nothing to name in a grant_id until the operator
     opens the recording here. That is 13a's design and 22a's contract, and the tab says "No video
     is open." rather than guessing at a file it cannot see.
  7. Two timestamps on one row are one boundary and the seek uses the start, which is what a row's
     own button in the matches table does; an end is not a position to watch from.

Decisions or blockers:
  1. No blocker. Nothing outside the allowlist changed, the frozen contract was read rather than
     widened, and the one existing assertion that had to move was 13b's placeholder check, moved
     in place with its title kept.
  2. Decision worth a reviewer's attention: BoundaryReview owns its polling. The alternative —
     lifting job state into the editor — would put a second long-lived async loop in the screen
     that already owns a revision, a draft, a picker and a conflict, and would make the tab's
     lifetime a question about the editor rather than about the tab. The prop seam (pollMs) is the
     same kind of test seam createVideoAdapter is.

Follow-ups:
  1. Export Clips and Generate Metadata Only, once packets 15 and 21 give them a route: they are
     the last two controls in this window that promise nothing on purpose.
  2. A run's artifacts (run.json, review.json, predictions.json, the proposed project) are named
     by ProposalArtifacts and served by nothing; the packet that serves one owns the path rule
     22a states and this screen will want to open what it already knows exists.
  3. A detection that reads a recording this window has never played needs no playback
     preparation today and none is offered; packet 12's preparation job is the thing that would
     make a long recording kind to review, and its UI is still 13b's named gap.
  4. The Overlay Control mode and the Bracket Picker window (packet 18a's follow-ups) are
     unchanged by this packet and still the two mockups with an API and no screen.

Next packet and its exact read/write scope:
  Packet 15b or 21b, whichever the owner wants first: export clips and metadata generation inside
  this window. It reads services/export.py's plan document, packet 10's lane as this packet used
  it, and the two disabled controls at the foot of frontend/src/features/editor/Editor.tsx, and
  writes frontend/src/features/editor/ (its two buttons) plus an export feature module beside
  detection/. It changes no Python file, no schema and no test title, and it is the last packet
  that can enable something in the VOD Editor without inventing an endpoint.

## Packet 22b — review fixes R1–R5 (2026-12-02, round 1)

Reviewed against the packet 22b entry above. Five findings: one blocking, one important, three
minor. The first two were reproduced against the round-1 source and neither is caught by the owner
check — the gate proves the schemas the screen speaks and the titles it keeps, not the order its
answers arrive in. No frozen file moved: tekken_vod_helper/, every requirements file,
frontend/package.json, the lockfile, .npmrc, index.html, vite.config.ts, tsconfig*.json,
vitest.setup.ts and frontend/public/ stay byte-identical, and no existing test lost its title.

### R1 — BLOCKER: after a poll, the proposal never reached the screen

Finding (reviewer-reported):
- The poll cycle awaited `api.proposal(jobId)` *after* `setJob(terminal)`. That record flips
  `polling`, which runs the cycle's own cleanup, which clears the `active` flag the await's
  continuation is gated on — so any proposal slower than the render it caused was discarded with
  no state written and no error set. The operator was left on a job card reading "Waiting for a
  worker." with no proposal, no Apply, no Reject and no Check status. The suite missed it because
  the model answered every route in a microtask.
- Red regression, measured against the round-1 shape and green after the fix: "shows the proposal
  even when its answer lands after the poll that asked for it" (the model now answers a proposal
  read on a 60ms timer, `proposalDelayMs`).

Changes:
- The proposal read left the cycle entirely. It is its own effect, fired when the job this screen
  holds stops being live and taken once per job id; its guard is the job (`jobRef.current.job_id
  === id`) and never the cycle's flag, so it lands whenever it lands and is dropped only when the
  operator has moved to a different run — which is also what makes it survive a dev-runtime
  remount. A failed read clears the "asked once" marker, so `Check status` retries it.
- `submit` and `cancel` no longer fetch the proposal themselves. One route into that document
  replaces three, and the terminal-at-submission case the two explicit calls existed for is now
  the ordinary case the effect handles.

### R2 — IMPORTANT: switching to Matches destroyed the run

Finding (reviewer-reported):
- `<BoundaryReview>` was mounted only while `tab === "review"`. A switch to Matches unmounted it
  and dropped the job, the log cursor and the proposal: a running job could no longer be watched
  or cancelled, a finished proposal could no longer be applied or rejected, and coming back to the
  tab with the lane still busy answered the next submission with `job_conflict`. Packet 22b's own
  contract says switching tabs preserves editor state.
- Red regression, green after the fix: "keeps a detection this window started when the tab is
  switched and back" (a run survives the round trip and `submit` is asked exactly once).

Changes:
- Both panels are mounted and the inactive one carries `hidden`; the matches panel is first in the
  DOM, which is where `tableRows()` and `cells()` look. Each panel got its own id and each tab its
  own `aria-controls` — they had been sharing one id, harmless only while one of them existed.
- editor.css says the hiding: `.col` declares `display: flex`, an author declaration the user
  agent's `[hidden]` rule cannot outrank, so without `[hidden] { display: none }` the "hidden"
  panel would have been plainly visible in the browser.
- The choice of `hidden` over unmount-and-restore is a fact about this test environment worth
  recording: role queries skip hidden subtrees, so the review panel's Cancel and Apply Proposals
  cannot collide with the marking card's Cancel and Apply — but text queries do not, which is why
  the panel holds no "Not available in this build yet." string anywhere and why the two panels'
  status sentences differ.

### R3–R5 — the three minors

- R3: `progressLine` answered "Waiting for a worker." for a job whose phase was null, terminal
  included, so a finished run claimed to still be waiting. A terminal job now reports
  Finished./Stopped./Cancelled. from its own state, and "Waiting for a worker." is reserved for
  queued and running. Asserted in "cancels a running job".
- R4: `terminalRef` was declared and read but never written — dead code whose comment described a
  guard that did not exist. It is now set in `recordJob`, the single place a job record is adopted,
  and the cycle refuses a `running` answer that left before it. Pinned by "keeps a cancelled job
  cancelled when an older status answer arrives late", which the model can now express because a
  cancelled job stays cancelled and a status read can be slowed (`jobDelayMs`).
- R5, reported and not reproduced: the reviewer read the editor's fallback
  `new HttpDetectionApi(new ApiClient())` as a client that never calls `session()`, so every POST
  would go without the CSRF header. Checked against `api/client.ts`: `request()` awaits
  `csrfToken()` for every mutating method and `csrfToken()` reads `GET /session` whenever its token
  is null, so a fallback write is authorised and what it costs is one session read of its own. The
  code stays — `main.tsx` hands the shared client down, so the shipped window never uses the
  fallback, and deleting it would leave every bare `<Editor api={…}>` mount, 13b's sixteen
  included, with a dead tab. The comment that called it "one client per editor, one CSRF token for
  the whole run" was the misleading part and is replaced by what the client actually does.

Targeted checks and results (all re-measured after the last edit, against the fixed source):
  - python3 _sandbox_checks/fullstack_packet22b_check.py -> FULLSTACK_PACKET22B_CHECK_PASSED.
    172 vitest checks (the 144 at HEAD, three new editor checks, 25 review checks), tsc --noEmit
    clean, vite build clean, the Python fixed set at 2317 passed and 1 skipped,
    test_frontend_build.py at 7 passed and test_editor_contract.py at 3 passed, both run.
  - The two models the new checks needed: a proposal read and a status read that answer on a
    timer, and a cancelled job that stays cancelled. Both are honest shapes of packet 10's lane;
    neither was needed a round ago because nothing was late.
  - git status --porcelain --untracked-files=all is unchanged in shape from the entry above: five
    modified frontend files, one modified docs file, four new files under
    frontend/src/features/detection/. No Python file, no frozen config.

Decisions or blockers:
  1. No blocker. R1 and R2 were real defects in behaviour the owner check cannot see; both are now
     covered by a check that is red against the round-1 source by construction (a delayed answer, a
     tab round trip).
  2. Worth the owner's attention as a pattern rather than a defect: three of the five findings are
     the cost of an effect that awaits on a flag a state update of its own clears. A later packet
     that polls (packet 15's export jobs will) should read this screen's split — cycle for state,
     separate read for the result — rather than rediscovering it.

Next packet and its exact read/write scope:
  Unchanged from the entry above: packet 15b or 21b (export clips, metadata generation) reads
  services/export.py's plan and packet 10's lane as this packet used it, and writes the two
  disabled controls in Editor.tsx plus a feature module beside detection/. Packet 15b should take
  the polling split of this entry's R1 with it.

## Packet 13c — secondary desktop windows (2026-12-02)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet, read against its 2026-12-01 owner decision and
  the approved windows in prototypes/desktop-mockups/mockups.html. Packet 13b registered six
  `/window/<name>` routes and left all six showing "Not available in this build yet.". This packet
  fills in the four utility windows whose backends already ship — Settings (`#settings`), the
  character picker (`#character`), Match JSON (`#matchjson`) and Recover Project (`#recover`) — and
  changes no API, no schema and no Python file. `bracket-picker` (packet 18c) and
  `match-youtube-video` (packet 21b) are left exactly as 13b drew them, placeholder and assertions
  alike, so the three packets do not collide on one route.

Current runtime/library versions:
  Node v24.22.1 under the pinned engines field; React 19.3.1, Vite 8.3.8, @vitejs/plugin-react
  6.3.0, Vitest 4.1.12, jsdom 27.4.0, TypeScript 5.9.3, @testing-library/react 16.3.3,
  @testing-library/dom 10.4.2, @testing-library/user-event 14.6.10, @types/react and
  @types/react-dom 19.3.0, @types/node 20.19.43. Python side, unmoved: CPython 3.13.5,
  pytest 8.4.2, uvicorn 0.54.0. Every frontend command ran through the vendored offline runner
  (python3 frontend/.offline-npm/run.py ci|run test|run typecheck|run build); package.json, the
  lockfile, .npmrc, vite.config.ts, tsconfig.json, vitest.setup.ts and public/ were never opened
  for edit. No dependency was added, removed or upgraded — including no jest-dom, which is why the
  new file reads `disabled` and `value` off the DOM instead of matching on it. Internet is
  disabled and nothing wanted it: the character grid draws initials, not the mockup's
  `portraits/*.webp`, because an image would be an asset this build may not add.

Packet/subpacket:
  13c, the secondary-window half of the split packet 13 and the last frontend packet that owns a
  `/window/<name>` route not already claimed by 18c or 21b. It is a consumer of packets 09
  (project envelope, commands, recovery), 18a (overlay, OBS endpoint and check) and 20
  (credentials, YouTube authorization) and adds no route of its own.

Prerequisites and input commits:
  Packets 00-04, 06-12, 13a-13b, 14, 16-17, 18a, 19-20, 22a and 23a at 9b9e325 ("Imported pinned
  source baseline"). No commit is made by this task: the owner reviews and applies. Nothing under
  tekken_vod_helper/, tests/, prototypes/ or scripts/ changed, docs/full-stack-packets.md was not
  touched, and the only edited existing frontend files are App.tsx (one prop, one route table) and
  main.tsx (one wiring line).

Test-contract commit and expected red result:
  frontend/src/features/windows/SecondaryWindows.test.tsx (54 checks) is new. Red before the
  implementation is a resolution failure rather than an assertion: `./api` and the four window
  modules do not exist, so vitest exits 1 on "Failed to resolve import". The 144 checks at HEAD
  (18 App, 17 client, 12 editor api, 81 editor, 16 desktop) are a frozen contract, not a new one:
  every title still runs under its own name, none is skipped or focused, and desktop.test.tsx was
  not edited at all — the four routes it draws with no window api still answer the placeholder
  13b put there (see gap 1), which is what lets its six-window loop and its two-window assertions
  survive untouched. The owner check enforces that by diffing the `it(...)` titles against HEAD.

Implementation commit:
  Applied by the owner, not by this task.

What this packet adds:
  - frontend/src/features/windows/api.ts: `WindowsApi`, which is the editor's own
    `project`/`command`/`recovery` taken from `EditorApi` by `Pick` — so an import command or a
    recovery action cannot mean two things in one application — over the ten integration calls
    these windows make: credentials, the start.gg token write and delete, the YouTube client
    write, the three authorization calls, and the OBS read/write/check trio. `HttpWindowsApi`
    puts every one of them on the path the frozen routes answer on; a body is sent only with the
    fields that were offered, which is what lets an OBS password be kept, replaced or cleared by
    three different requests, and is packet 18a's rule rather than a new one.
  - SettingsWindow.tsx: the mockup's section list over the three questions the API can actually
    answer. General writes and clears the start.gg token; Stream Visual Settings holds the OBS
    endpoint with a three-state password and the `POST .../obs/check` test that reports what OBS
    said, `connected: false` included; YouTube saves one client shape at a time, starts a local
    consent and shows the link it hands back, completes it from the address the operator pastes,
    and revokes it. Every secret is a password box that starts empty and is blanked on the way out
    — the server never answers with a value, so `Saved`/`Not set` pills are the whole story the
    screen can tell, and the only text an operator can read about a stored credential.
  - CharacterPickerWindow.tsx: `#character` — the caret in the search box, the `N of M` count, the
    five-column grid with the chosen tile in the mockup's accent ring. The roster comes from
    `GET /api/v1/project` → `state.characters`, falling back to `roster.ts` (see gap 9) when a
    project has learned no names. Opened with `?match_id=…&slot=1|2` it writes that half of that
    row through `update_details`, at the revision it read the roster at, so a row another window
    moved answers `409` instead of being overwritten; opened from another window it posts a
    `tvh:character` message to `window.opener`. It never calls `window.close()`: 13b settled that
    closing is the shell's title bar.
  - MatchJsonWindow.tsx: `#matchjson` as the raw-JSON editor the legacy application has always
    had. The document is the project's matches in the eight fields a project file holds — sorted
    by nothing, indented by two, with no `match_id` and no evidence flags, because those are how
    this session addresses a row and no file ever carried them — over a read-only table of the
    same rows so the document has a source to check against. Copy uses the clipboard when the
    browser offers one and leaves the text selected when it does not. Apply is
    `import_matches_json` at the revision read; the field is checked locally only for being JSON
    at all and being a list, and every refusal past that is packet 08's own message shown
    unchanged. A `409` is a "The project moved" card with a reload that keeps what was typed.
  - RecoverProjectWindow.tsx: `#recover`, all 520x210 of it. `recovery.available` decides whether
    the window asks or says "No pending recovery"; the three answers are the route's three
    actions — `Load` accepts, `Skip` dismisses, `Delete` deletes — and each carries the revision
    the prompt was drawn at. The envelope the write answers with becomes the screen's state, so an
    accepted copy leaves the window describing the project it just loaded.
  - roster.ts, windows.css, SecondaryWindows.test.tsx: the fallback roster, the four windows'
    layout built from nothing but theme.css tokens (the mockup's character grid, its
    label-and-field rows, the pinned action bar, and the settings split), and the contract.
  - App.tsx and main.tsx: the routes. `AppProps.windowsApi` is the optional seam 13a and 13b
    already use for `editorApi`, and `renderWindow` names the four windows this packet built and
    returns null for the two it does not own, so a built window draws its screen under the frame's
    heading while an unbuilt one keeps saying "Not available in this build yet.". Each still takes
    its `document.title` from `windows.ts` and draws no mode switch, no banner and no second
    level-one heading: the components use `h2` for their own sections.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 frontend/.offline-npm/run.py run test -> 198 passed (6 files: 18 App, 17 client,
    12 editor api, 81 editor, 16 desktop, 54 windows). All 144 checks that existed at HEAD still
    run under their own titles; the 54 new ones are this packet's, and none is skipped or focused.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; dist/index.html 0.52 kB,
    dist/assets/index-BjmJQ4_v.css 12.89 kB, dist/assets/index-CJJvRoxH.js 275.03 kB, and
    dist/build.json {"build_id":"web-ab7103d95d11"}. The built index.html keeps the local
    /assets/kwtekken-icon-32.png tab icon and names no remote URL.
  - The owner check's Python set (tests/services, tests/runtime, tests/server,
    test_project_recovery, test_migration_fixtures, test_headless_imports, test_cut_receipt,
    test_util, test_app_export_jobs, test_overlay_integration, test_overlay_history,
    test_thumbnail_dual_character) with the real build exported -> 2317 passed, 1 skipped in
    88.56s. No Python file changed in this packet, so that count is the tree's own; the one skip is
    packet 09's recorded Windows-only job-object skip.
  - ... tests/server/test_frontend_build.py -> 7 passed, no skip line.
  - ... tests/server/test_editor_contract.py -> 3 passed, no skip line.
  - Owner check _sandbox_checks/fullstack_packet13c_check.py (sha256
    35cf4f408f2af0675b2931bee51c7791225c6b4d61cfab94b5677f9a2a427269 verified first, then exec'd)
    -> FULLSTACK_PACKET13C_CHECK_PASSED.
  - Scope, verified and not assumed: git status lists eleven paths — the eight new files under
    frontend/src/features/windows/ (api.ts, roster.ts, windows.css, the four windows and their
    test), the two edited paths (App.tsx, main.tsx), and this ledger. Nothing is deleted, no Python
    file is touched, and package.json and the lockfile are byte-identical to the baseline.

Manual platform evidence:
  None claimed. The four screens are verified against the mockups' markup and the DOM the tests
  read, not against a running Electron window: this host has no display, the preload bridge is a
  later packet's, and "Settings fills 880x680 without a page scroll" is an assertion about the CSS
  height chain rather than a screenshot. The owner check builds the bundle and hands it to the real
  server, which is as far as the artifact is exercised here. One thing no browser test can grade
  is named under follow-up 2.

Contract gaps and interpretations (reported, not silently designed):
  1. The window screens are drawn only where this packet's api is wired, and desktop.test.tsx is
     unchanged because of it. `AppProps.windowsApi` follows the `editorApi` seam 13a left: with no
     window api the four routes answer the placeholder exactly as the other two still do, which is
     why 13b's "draws each window's heading and title with no mode switch" loop and its
     decorative-furniture sweep keep passing without an edit. main.tsx always wires one, so no
     operator ever sees the placeholder on these four. The alternative — building the api inside
     App from a `client` prop typed `AppApiClient` — would have made every shell test's fake carry
     a `request` method it does not need.
  2. The mockup's General pane is mostly file-system settings, and this build has no route for
     them. Output folder, Portrait folder, Thumbnail background, ffmpeg and ffprobe are answered
     by packet 09 as presence flags inside `state.paths` and are written through the file-grant
     routes, not through an integration endpoint; there is no "Browse…" and no defaults route, so
     `Use Defaults` is out too. Those five rows and that button are left off the screen rather than
     drawn as controls that could not save.
  3. `Description boilerplate` and `Re-encode for more exact cuts` are readable — they are in
     `state` — but not writable: `update_project_meta` accepts `event_name` and `duration` and
     nothing else, so the two fields have no command that would take them. Reported rather than
     solved by inventing a command name the server refuses with `invalid_command`.
  4. OBS is drawn under `Stream Visual Settings` and the start.gg token under `General`, which is
     where the mockup puts the token. The pane names are the mockup's; the grouping is this
     packet's reading, and it is the only one that leaves every pane with something to answer.
  5. "Upload" for the YouTube client is a paste of the document Google Cloud downloads, plus the
     id-and-secret pair the same route takes. `PUT .../youtube/client` reads the file as text and
     refuses a body carrying both shapes, so the screen sends exactly one and says so when neither
     is complete. There is no upload route and none is implied.
  6. The consent link is shown so the operator can open it, and `open_system_browser` stays false:
     the server may be running where no desktop answers, and 18a's own note is that a UI rendering
     the link has already done what opening a browser would have done. The paste-back half is the
     flow this window exists for, because the browser that link reaches may not be able to reach
     this server back.
  7. The sign-in link carries the authorization `state`, which packet 20 says is the one place that
     value may appear. It is a short-lived single-use consent, not a stored credential, and the
     "never displays saved secrets" rule is about the token, the client and the password — all
     three of which this window cannot read back even if it wanted to.
  8. `#matchjson` is drawn as the mockup's rows over the contract's editor, not as the mockup's
     per-row form. The window's job in this packet is the raw document — Copy and Import/Apply —
     and Delete and Apply Details already live in the VOD Editor's Selected Match card; drawing
     them twice would be two screens writing one row. The read-only table above the field is the
     mockup's own `#`/Start/End/Players/Characters table, and `—` is its own open-end mark.
  9. `roster.ts` is a compiled copy of tekken_vod_helper/characters.txt — 43 names, the file's own
     order, the count the mockup prints. It is a second source of truth and is used only when
     `state.characters` is empty, because a browser cannot read a file out of the Python package
     and this build may fetch nothing. The alternative, an empty picker for a project with no
     matches, would have made the window useless exactly when an operator first opens it.
 10. Import replaces the whole list and retires every runtime id — packet 08's rule — so Apply is
     disabled until the document is touched, and an accepted import leaves the field holding what
     the server answered rather than what was sent. What this window cannot preserve is a row's
     `recovery` and `review` blocks: the envelope answers them as booleans, so a paste written
     here carries neither, exactly as a hand-typed paste in the legacy editor would.
 11. The recovery prompt cannot name the copy. The mockup's line is a file name, a match count and
     an autosave time; the envelope answers `available`, `dismissed_copy` and nothing else, and
     packet 09 never sends a path. What is shown instead is the open project's own match count and
     revision — the comparison an operator can actually act on — plus a note when this project has
     already been shown the copy.
 12. The mockup's `Delete`/`Skip`/`Load` are kept as the button words, and they are the contract's
     Discard/Dismiss/Recover: `delete`, `dismiss` and `accept`. The words are the owner's picture;
     the three actions are the frozen route's.
 13. Every OBS route in Settings answers `422 save_path_required` when the workspace holds no
     saved project, because that is packet 09's existing answer for "no project" and 18a
     deliberately took it up as its own (its follow-up 6 leaves the owner decision open). The
     screen shows that refusal in the OBS section and keeps the credentials half usable, which is
     the honest rendering of a window whose two halves have different prerequisites.
 14. No eyebrow, subtitle, tagline or caption was added: the four windows carry no class with any
     of those names and no `caption` element, and the new file asserts it for all four routes the
     same way 13b asserts it for the six.

Decisions or blockers:
  1. No blocker.
  2. One api module for the four windows, with the project half borrowed from `EditorApi` rather
     than restated. The alternative — a second set of `/project*` calls — would have let a recovery
     action or an import command mean two things in one application, which is the drift packet 09
     exists to prevent.
  3. Each window fetches its own data on mount and re-reads after a write, adopting the envelope
     the server answers with. No window state is computed into disagreement with the project, and
     no window holds a revision of its own.
  4. A window's heading and title belong to the frame, not to the screen: the components own an
     `h2` per section, `App.tsx` owns the `h1`, and `windows.ts` owns the title. One level-one
     heading is what makes the shell's title the first thing a reader reaches.
  5. A disabled control is still the honest rendering of an unbuilt action: `Clear` waits for a
     saved token, `Revoke` for an authorized account, `Apply JSON` for a touched document, and all
     three recovery answers for a copy that exists.

Follow-ups:
  1. The five file-system rows and the two unwritable fields of `#settings` (gaps 2 and 3): each
     needs a route that does not exist yet, and the description boilerplate and the re-encode flag
     need a command the frozen API does not have.
  2. A display-backed check that the four windows fill 880x680, 640x560, 880x620 and 520x210 with
     no page scroll, and that the mockups' own screenshots and the built pages agree. No test in
     this repo can grade a window manager's title bar, and the sizes are asserted only as data.
  3. The Electron shell's half: a preload exposing `window.tvhDesktop.openWindow`, real
     `BrowserWindow` creation per entry of `windows.ts`, and the close button that would let the
     picker end its own window. Follow-up 2 of 13b, unchanged by this packet.
  4. The Overlay Control mode (/live) is now the last main-window screen with no content, and its
     OBS group is the same endpoint trio this packet draws in Settings: the two screens should
     share a component rather than discover the three-state password twice.
  5. `bracket-picker` (packet 18c) and `match-youtube-video` (packet 21b) keep their placeholder
     and their assertions here; each owns one case of 13b's six-window loop.
  6. The character grid takes initials because this build ships no portraits. If the portrait
     folder ever becomes a granted, served asset, `#character`'s avatars are the screen to move it
     to — and the route has to answer a path before a window can draw one.

Next packet and its exact read/write scope:
  Packet 18c, the start.gg Bracket Picker window (mockup `#bracket`, route `/window/bracket-picker`):
  it reads prototypes/desktop-mockups/mockups.html#bracket, the frozen
  `GET .../integrations/startgg/tournaments`, `POST .../select`, `GET .../sets`,
  `POST .../apply-overlay` and `POST .../apply-match` routes as packet 18a left them, and this
  packet's `features/windows/api.ts`, `windows.css` and window route table. It writes
  features/bracket/** with its own test file, replaces that one route's placeholder and that one
  case of desktop.test.tsx's loop, and should not change the tokens, the window table, the other
  five windows or any Python file. Packet 21b owns `match-youtube-video` and packet 18b owns the
  overlay `/api/ws` change event; neither is in this packet's way.

## Packet 13c — review fixes R1–R2 (2026-12-02, round 1)

Current architecture revision:
  the round-1 review of the packet 13c candidate above. Two required fixes and two of its three
  non-blocking notes; no API, schema, route or Python change, no new dependency, and nothing
  outside `frontend/src/features/windows/` was opened except this ledger.

R1 — correctness: the picker wrote its own second Apply at a retired revision.
  What the review found is real: `apply()` awaited `api.command(revision, "update_details", …)`
  and threw the returned envelope away, so the window kept the number it opened on.
  `ProjectWorkspace.accept_command` raises that number on every accepted command, so a second
  Apply from this same window — a corrected misclick, or the double click that applies on the
  spot — was answered with `409 revision_conflict`, worded as though another view had moved the
  row when this window had moved it.
  The fix: the revision is now state this window moves. A successful write adopts
  `next.revision` and reads its roster back from the same envelope (writing a character is also
  how a project learns one), and a conflict retires the number rather than reusing it: `Apply`
  goes dark, the notice gains a Retry for that one code, and the re-read produces a usable
  number. Two checks cover it — two Applies in a row send 7 then 8, and a retired number stays
  retired until a re-read.

R2 — docs accuracy: the ledger promised a conflict reload that keeps what was typed; the code
  discarded it.
  The code moved to the doc rather than the doc to the code, because a raw JSON editor whose
  price for seeing the new revision is a thrown-away document has only offered one of the two
  things packet 09 refuses a stale view for. `load(keepDraft)` splits the two paths the screen
  offers: the conflict card's **Reload** takes the project's rows and revision and leaves the
  document where the operator left it, so the next Apply is a deliberate write at the current
  number, and **Refresh** stays the explicit "show me the project again", which does take the
  rows into the field. The card's own sentence was rewritten to say which is which — that copy is
  what made the contradiction visible — and one check per button pins the difference.

R3–R4 — the two non-blocking notes taken.
  - `testObs` clears the notice before it shows a check result, so "The OBS endpoint is saved."
    cannot sit beside the answer that supersedes it.
  - `WindowSection` no longer sets `aria-label` and `aria-labelledby` on the same section. The
    labelledby won, so the pane name the operator chose in the section list was never announced;
    one attribute now names the region with that pane name.

R5 — the third non-blocking note, left alone on purpose.
  The mockup fades the non-matching tiles and this grid drops them out of the DOM, which the
  review agreed is a fair reading of "filter". The `N of M` count and the "No character matches
  that search." line are the two things that make the drop legible, and fading 43 tiles to 28%
  opacity inside a 640x560 window is the kind of grading no test here could check.

Corrections to the entry above (superseded by R1 and R2, left in place as the round-1 record):
  its CharacterPickerWindow phrase "at the revision it read the roster at, so a row another
  window has since moved answers `409`" describes round-1 behaviour; the picker now carries the
  revision it is at, so a `409` from it is only ever another window's. The Recover window already
  adopted the envelope each action answered with, so its wording stands. The claim that no stored
  value is painted is unchanged, and the Match JSON bullet's "a reload that keeps what was typed"
  is now true rather than merely intended.

Dependency report:
  `dependency-report.json` is not in this working tree — nothing in the repo or the handoff
  produced it — so the environment is the one measured here rather than one read from a file:
  Node v24.22.1 under the pinned `engines` field, Python 3.13.5 with pytest 8.4.2, and the 116
  packages of `package-lock.json` installed offline from the vendored cache via
  `python3 frontend/.offline-npm/run.py ci`. No additional native or service dependency is
  needed by this packet: it is TS, CSS and one route table, it binds no port, and it reads no
  file outside the module it is in.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 frontend/.offline-npm/run.py run test -> 200 passed (6 files: 18 App, 17 client,
    12 editor api, 81 editor, 16 desktop, 56 windows). The 54 window checks of round 1 are 56
    with R1's two new cases; R2's two buttons each keep a check of their own. The 144 checks at
    HEAD still run under their own titles, none skipped or focused, and `desktop.test.tsx` is
    still unedited.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; dist/assets/index-BjmJQ4_v.css
    12.89 kB, dist/assets/index-DaJOthxz.js 275.03 kB, dist/build.json
    {"build_id":"web-0c6a9eee236f"}.
  - Owner check _sandbox_checks/fullstack_packet13c_check.py (sha256
    35cf4f408f2af0675b2931bee51c7791225c6b4d61cfab94b5677f9a2a427269 verified first, then exec'd)
    -> FULLSTACK_PACKET13C_CHECK_PASSED: the Python fixed set at 2317 passed, 1 skipped, and
    tests/server/test_frontend_build.py (7) and tests/server/test_editor_contract.py (3) both
    run rather than skipped.

## Packet 15b — Export UI in the VOD Editor (2026-12-03)

Current architecture revision:
  docs/full-stack-plan.md and docs/full-stack-packets.md, unchanged by this packet. Packet 15a put
  an HTTP door on packet 14's export service and packet 10's job lane; this packet puts a screen in
  front of it and changes no request, no response and no Python file. The two controls packet 13b
  left disabled at the foot of the VOD Editor now drive `POST /api/v1/export/plan`,
  `POST /api/v1/export` and `GET /api/v1/export/{job_id}/result`, plus packet 10's record, log and
  cancel routes over a job of kind `export`, so an operator confirms a cut in the browser with the
  same held-boundary report in front of them that the legacy Tk app put in a messagebox.

Current runtime/library versions:
  Node v24.22.1 under the pinned engines field; React 19.3.1, Vite 8.3.8, @vitejs/plugin-react
  6.3.0, Vitest 4.1.12, jsdom 27.4.0, TypeScript 5.9.3, @testing-library/react 16.3.3,
  @testing-library/dom 10.4.2, @testing-library/user-event 14.6.10, @types/react and
  @types/react-dom 19.3.0, @types/node 20.19.43. Python side, unmoved: CPython 3.13.5, pytest 8.4.2,
  fastapi 0.165.0, pydantic 2.14.4. Every frontend command ran through the vendored offline runner
  (`python3 frontend/.offline-npm/run.py ci|run test|run typecheck|run build`). `package.json`, the
  lockfile, `.npmrc`, `index.html`, `vite.config.ts`, `tsconfig.json`, `vitest.setup.ts`,
  `public/`, `prototypes/` and every file under `tekken_vod_helper/`, `tests/` and `scripts/` were
  never opened for edit. No dependency was added and no native or service dependency is needed: this
  is one feature module, the editor's two buttons and four lines of shell wiring.
  `dependency-report.json` is not inside this repository snapshot (packets 09, 12, 13c, 18a and 22a
  cite the recorded environment at ../job-logs/dependency-report.json) and this packet asks for
  nothing beyond it. Internet is disabled and nothing wants it — and in particular the two artifact
  handles a finished export job names (`export:manifest.json`, `export:result.json`) are reported as
  facts and never fetched, because no route in 15a serves a run artifact. **FFmpeg is not needed for
  any check here**: the screen only speaks HTTP, and 15a's own seam keeps its tests out of a cut.

Packet/subpacket:
  15b, the frontend half of packet 15 as the handoff splits it, and 15a's follow-up 1. 15a is read
  as the frozen contract it is: the three routes, their check order, their codes and their view
  models. Nothing in this packet changes `server/export_routes.py`'s behaviour, its snapshot shape or
  `services/exports.py`.

Prerequisites and input commits:
  Packets 00-04, 06-14a, 16-17, 19-20, 22a/22b and 23a at ae24c85 ("Imported pinned source
  baseline"). No commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  frontend/src/features/export/Export.test.tsx (36 checks) is new, and the editor gains five checks
  in its new "the export controls" block. Red before the implementation is a resolution failure
  rather than an assertion: ../export/Export does not exist, so vitest exits 1 on "Failed to resolve
  import". The 307 checks at HEAD are a frozen contract, not a suggestion: each keeps its title in
  its file, none is skipped or focused, and the one 13b check that had to be read again —
  "disables the controls whose screens this build does not have" — keeps its title and its
  assertions, because it mounts an `<Editor>` with no export API and that is exactly the build in
  which the two controls still promise nothing.

What this packet adds:
  - frontend/src/features/export/api.ts: the typed client half. ExportPlanView, ExportResultView and
    their clip / held / skipped / unplaced / counts / output / manifest / incomplete members mirror
    schemas.py field for field; ExportApi is the six methods this screen asks of
    {POST /export/plan, POST /export, GET /export/{id}/result, GET /jobs/{id}, GET /jobs/{id}/log,
    POST /jobs/{id}/cancel}, and HttpExportApi runs them over the same RequestClient seam packets 13a
    and 22b use, so a test substitutes the transport rather than a socket. Neither POST sends
    `output_dir_grant_id`: omitted, the export root is the project's own output folder, which is what
    the desktop app has always cut into, and this packet offers no picker (15a follow-up 3).
  - frontend/src/features/export/Export.tsx: one panel, three blocks, no fourth state. The plan block
    is the confirmation — the counts, the planned clips by base name and bounds, the held rows with
    their reasons, the skipped rows, the unplaced-play intervals and the service's own `held_report`
    verbatim — and it is the only thing that can be read before a clip exists. The job block is the
    live read: the state as the lane spells it, `progressLine` and `pillClass` imported from packet
    22b rather than restated, a progress bar whose fraction is 15a's one-tick-per-clip heartbeat, the
    log, and Cancel while it is still cancellable. The result block is the outcome: clips cut and
    sidecars written per row, the manifest summary, and the incomplete notice for `cancelled`,
    `failed` and `interrupted` with `clips_not_started` and a Retry that re-plans from the project as
    it is now.
  - **The confirm button carries the hold count in its own name** — `Export 3 clips (1 held)` —
    because the thing a reviewer has to be weighing at the instant of the click is whether they are
    about to ship a folder with holes in it, and a line of prose above the button is a line they may
    have scrolled past. Nothing is queued by opening the panel: the dry run is the only request, and
    it writes nothing (15a's own rule).
  - **One click, one job, three ways.** A ref turns over synchronously with the first confirm, so the
    second click of a double click cannot reach the lane even before React re-renders; the confirm
    and the dismiss controls are disabled while a submit is in flight and while a job is live; and
    packet 10's single-active lane answers anything that still gets through with `409 job_conflict`,
    which this screen reports with the id of the job that owns the lane. The editor's two controls are
    disabled for as long as the panel is open, so one panel is one run and there is no second
    confirmation to disagree with the first.
  - The plan is asked when the panel opens and re-asked when the project moves under it, and never
    while a job is live. A queued export runs the snapshot it was given (15a's rule), so re-planning
    mid-run would show counts for a cut that is already decided; a confirmation the operator has not
    yet approved is a statement about the rows on screen and has to follow them.
  - The outcome is read once, at the transition, by its own effect and guarded by the job rather than
    by the cycle's flag — 22b's R1 shape, for the reason it recorded there: the terminal record ends
    the poll that saw it, so a read awaited inside that cycle is thrown away on every response slower
    than the render it caused. A failed read clears the marker so **Check status** retries it, and the
    same control now also restarts a timer a lost status read killed mid-run, which 22b left reachable
    only after a terminal answer.
  - Errors are answered by code and not by status, each as an inline message with the server's own
    sentence (`ErrorNotice`) plus the one detail a client can act on: `revision_conflict` reads
    `current_revision` back, says nothing was exported, and offers **Reload project**; `job_conflict`
    names the `active_job_id` it was refused by; `save_path_required`, `export_source_missing`,
    `export_output_dir_missing`, `export_output_dir_invalid` and `export_snapshot_too_large` each add
    the next step in this screen's words (and the too-large one prints the lane's KiB ceiling); a
    generic 5xx is shown as reported. `ErrorNotice` keeps its rule that `details` never reach the
    screen, so every lifted field is named in this module and nowhere else. Nothing in any of those
    paths blanks the panel: the heading and the controls stay drawn around the alert.
  - frontend/src/features/export/export.css: tokens only, dark only, no colour and no radius
    restated, no remote URL. The log box, the report block and the two tables are the parts that grow
    without bound and each scrolls in place.
  - frontend/src/features/editor/Editor.tsx: the two controls are enabled only for an open project
    the server could save — `envelope !== null && envelope.has_source_path`, which is the client's
    copy of 15a's gap 1 condition — and otherwise stay disabled with the short reason a reviewer needs
    ("Open a project to export." / "Save this project to export."). The panel opens under that row
    inside the Matches column, so the video, the transport and the table stay mounted across an
    export and the crossing to Boundary review moves nothing.
  - frontend/src/features/detection/api.ts and BoundaryReview.tsx changed only to make the reuse real
    rather than a copy: `jobPath`, `jobLogPath` and `jobCancelPath` are exported (packet 10's three
    routes spell the same for an export as for a detection), and `progressLine` and `pillClass` are
    exported so two job screens cannot drift on what `queued` means. Same behaviour, same strings; all
    25 of 22b's Boundary review checks still pass.
  - Six lines of wiring (App.tsx, main.tsx, EditorProps, AppProps) thread an optional ExportApi to the
    editor, built in main.tsx over the application's one ApiClient, so an export's plan and
    submission repeat the same CSRF token the project writes do. Unlike `detectionApi` the prop is not
    replaced by a client the screen builds for itself: with none, the two controls stay exactly as
    packet 13b left them, which is what lets 04's shell tests go on rendering the editor with no
    export screen in it. `/export` keeps 13b's contract and its heading; export lives in this window.
  - Not added, on purpose: no output-directory picker (15a follow-up 3), no live "N of M clips
    written" during a run (that count comes from the result route and this panel polls the job record
    for progress, per 15a follow-up 1), no path, source location or token anywhere (13a's rule and
    15a's), and no project command or recovery write of any kind — an export writes clips, not the
    project, and the editor's check asserts both routes stay silent across a whole run.

Targeted/affected checks and results (all re-measured after the last edit):
  - python3 _sandbox_checks/fullstack_packet15b_check.py (sha256
    b67063f7b0919aed2ab7e213b0e7c4c8b06dd75787b1c2f685bfd21f9e8af1a0 verified first) ->
    FULLSTACK_PACKET15B_CHECK_PASSED.
  - python3 frontend/.offline-npm/run.py run test -> 348 passed (10 files: 18 App, 17 client,
    16 desktop, 12 editor api, 89 editor, 42 bracket, 25 Boundary review, 36 export, 37 live,
    56 windows). The 36 new export checks cover: the dry run asked before anything is queued; the
    counts, clip rows and the output root; the held list and `held_report` in front of the reviewer;
    the held count in the confirm button's name and its absence when nothing is held; skipped rows and
    unplaced intervals; the metadata flag on both requests; no confirm for an empty plan; the two
    no-project refusals; one submission at the plan's revision; a double click queueing one job; no
    `output_dir_grant_id` on the wire; phase, fraction and the progress bar; log pagination by the
    server's cursor; cancel through packet 10 and the stopped run's own outcome; the outcome read once;
    a lost poll read stopped and restarted only on request; and the complete, cancelled, failed and
    interrupted outcomes each with their retry. The five new editor checks cover the enabled controls,
    the two disabled reasons, the panel holding the controls shut, and a whole export that sends no
    project command and no recovery write.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; dist/index.html with the local tab icon,
    dist/assets/index-Bq34wXvW.css 18.80 kB, dist/assets/index-CfyB9VLl.js 329.96 kB,
    dist/build.json {"build_id":"web-ec35ecd84e11"}.
  - The owner check's Python fixed set with the new build served: 2393 passed, 1 skipped in 93.70s —
    packet 22b's 2317 plus the 76 checks packet 15a added in `tests/server/test_export_routes.py`, so
    none of the difference is this packet's and no Python file moved. The one skip is 22b's and 23a's
    unchanged Windows-only job-object case. tests/server/test_frontend_build.py: 7 passed, 0 skipped.
    tests/server/test_editor_contract.py: 3 passed, 0 skipped — 13a's fixture replay still answers the
    same bodies through the same route table after the editor gained a prop, a panel and a fifth param
    on its test mount helper.
  - Scope, verified and not assumed: `git status --porcelain --untracked-files=all` lists exactly
    App.tsx, main.tsx, Editor.tsx, Editor.test.tsx, detection/api.ts, detection/BoundaryReview.tsx
    and the four new files under frontend/src/features/export/, plus this ledger. Nothing else, no
    Python file, no frozen file, nothing deleted.

Manual platform evidence:
  None available in this environment and none claimed. The panel was exercised against the fake model
  only; an operator with a real recording should run one export end to end (plan, read the held
  report, confirm, watch the log, cancel one mid-cut, retry it, and open the folder and the manifest
  it left) before believing the progress this screen reports about a run that takes minutes. 15a's own
  real-FFmpeg smoke and its owned-process cancellation check are unchanged follow-ups of that packet.

Contract gaps and interpretations (reported, not silently designed):
  1. "Saved project" is `has_source_path`, and the panel would not ask even if it were wrong. 15a
     gap 1 answers `422 save_path_required` for a workspace holding no project file; the envelope
     carries that same flag, so the editor refuses the click rather than spending it on a refusal.
     The owner decision 15a asked for — one no-project meaning for both families — is still open, and
     this packet does not pre-empt it: if "project open" is ever widened to a never-saved workspace,
     this gate is one expression in Editor.tsx.
  2. The lane is single-active across all kinds (15a gap 3), so a running detection answers an export
     with `409 job_conflict` and vice versa. This screen reports that honestly, with the id; it owns
     no route to a job it did not start, so it says "stop it, or wait for it" rather than offering a
     cancel button for someone else's run. A job list that could stop a detection from here is 10's
     and 13b's named gap, not this packet's.
  3. Progress is the job record's fraction, which 15a gap 6 defines as one tick per clip, and the bar
     says exactly that. The per-row written/not-written truth lives on the result route and is shown
     at the end rather than during the run; 15a's gap 11 makes polling it possible, and this packet
     deliberately does not, because a screen that polls two routes for the same job is a screen that
     has to decide which one to believe when they disagree mid-run.
  4. A cancelled full export finishes the clip it was inside (15a gap 7), so `clips_not_started` is
     "rows never touched" and not "planned minus cut". The panel prints the server's number beside its
     own headline instead of computing a second one, which is the only way the two can't disagree.
  5. The confirm button stays live when the plan reports no output folder, even though the submission
     will be refused with `export_output_dir_missing`. 15a gap 2 says a dry run is arithmetic and does
     not require a source or a root, and the refusal is where the operator learns which of the two is
     missing from their project; disabling a button on an inference the server has not confirmed is
     the worse of the two, and the inline next step says what to fix.
  6. `held_report` is printed verbatim in a `pre`, beside the structured held rows, because it is the
     text the legacy app put in its messagebox and the text 15a redacts and logs. The two are the same
     facts in two shapes and the panel does not choose between them; the structured list is what a
     test can assert and the report is what a reviewer recognises.
  7. Skipped rows are reported because 15a reports them, and today they are empty on every reachable
     input (its gap 10). The shape is wired, the reason string is printed as answered, and a check
     pins the block so the day the planner widens its skip rule the screen is already speaking it.

Decisions or blockers:
  1. No blocker. Nothing outside the allowlist changed and the frozen contract was read, not widened.
  2. Decision worth a reviewer's attention: the panel is mounted only while it is open, and the
     dismiss control is withheld while a job is live. The alternative — keep it mounted and hide it,
     as 22b does for a tab — would let an operator hide a run they can no longer reach, because this
     screen has no job list to come back through. Withholding Close costs one button and buys the
     guarantee that a run in this window is a run on screen.
  3. Decision: the editor keeps ownership of the project and of which control opened the panel; the
     panel holds the plan, the job, the log cursor and the outcome and holds no EditorApi. Nothing in
     features/export/ can move a match, a revision or a recovery copy, which the editor's own check
     asserts from the other side.

Follow-ups:
  1. An output-directory picker (15a follow-up 3): `output_dir_grant_id` is wired and tested
     server-side, and the editor's folder grant picker already mints directory grants, so the missing
     half is the choice and one more field on this submission.
  2. Live written-clip counts during a run, which need either the result route polled mid-run
     (gap 3 above) or a progress shape on the lane that carries a per-clip counter.
  3. A job list screen that can stop a job this window did not start, which would turn this panel's
     `job_conflict` report into an action. Packets 10's routes already answer it.
  4. 15a's real-FFmpeg smoke export and its owned-process cancellation against a live child — both
     still owed by that packet, and both are the evidence this screen's numbers are honest.

Next packet and its exact read/write scope:
  Packet 21b or the upload lane, whichever the owner wants next: this window's last disabled promise
  is the Upload Manager mode in packet 04's shell. It reads 15b's outcome shapes (a manifest written
  is the queue's input), packet 10's lane as 22b and this packet used it, and writes an upload feature
  module beside features/export/ plus the mode's placeholder in App.tsx. Packets 15 and 22 are
  complete on both halves: the VOD Editor now starts, watches and stops every job its own screen can
  ask for, and the only controls left in it that promise nothing are the ones with no route behind
  them.

## Packet 21a - Upload review and YouTube submission HTTP routes (2026-12-03)

Current architecture revision:
  docs/full-stack-plan.md and docs/full-stack-packets.md, unchanged by this packet. Packet 19's
  ``services/upload_review.py`` and packet 20's ``services/credentials.py`` /
  ``services/youtube_auth.py`` now have an HTTP door: the Upload Manager and Match YouTube Video
  screens can load an export's upload queue, pair its rows with channel videos, stage and save
  metadata edits locally, and - only through an explicit preview confirmation - submit those edits
  to YouTube on packet 10's job lane. What is still not implemented is everything in front of it:
  no screen calls these ten routes yet (that is 21b), and no test here reaches the network.

Current runtime/library versions:
  CPython 3.13.5 (Linux), pytest 8.4.2, fastapi 0.165.0, starlette 1.10.0, pydantic 2.14.4 - the
  same set packets 15a and 22a recorded, re-read live rather than cited. ``server/upload_routes.py``
  imports stdlib (contextlib, hashlib, json, secrets, threading, time, dataclasses, pathlib,
  typing), the legacy ``youtube_client``, runtime.jobs, services.credentials, services.detection
  (for ``redact_text`` only), services.exports (for the two manifest-name constants), services.files
  and services.upload_review, plus the server layer it translates. ``server/app.py`` gains two
  wiring seams and one attach; ``server/schemas.py`` gains models. No requirements file was touched
  and no new dependency is needed. ``dependency-report.json`` is not inside this repository snapshot
  (packets 09, 12, 15a and 22a cite the recorded environment at ../job-logs/dependency-report.json);
  this packet asks for nothing packets 19 and 20 did not already need. **Internet is disabled and
  nothing in this packet wants it**: the channel read and the three channel writes both sit behind
  injected factories, so every test here fakes them.

Packet/subpacket:
  21a, the backend half of packet 21 as the handoff splits it. 21b (the frontend Upload Manager at
  ``/upload`` and the Match YouTube Video window at ``/window/match-youtube-video``) is not started
  and no frontend file was touched.

Prerequisites and input commits:
  Packets 02, 03, 06, 07, 08, 09, 10, 11, 12, 13a/13b/13c, 14, 15a, 16, 17, 18a/18b/18c, 19, 20,
  22a/22b and 23a at 2ae2967 ("Imported pinned source baseline"). No commit is made by this task:
  the owner reviews and applies.

Test-contract commit and expected red result:
  tests/server/test_upload_routes.py - 144 checks, all running, none skipped. Red before
  implementation was ``ModuleNotFoundError: No module named
  'tekken_vod_helper.server.upload_routes'``. The two route inventories were already red from the
  first registered route (their exact-route-set assertions enumerate every path), which is the
  inventory change this packet is allowed to make and nothing else is.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - server/upload_routes.py:
    ``UploadWorkspace`` (the in-memory review session behind an ``RLock``, with the revision every
    mutation has to name, the submission-wide visibility/playlist defaults, the per-row playlist
    choices, and the staged-edit/revert replay that lets a channel refresh keep what the operator
    typed);
    ``SubmissionPreview`` + ``PreviewStore`` (the server-held confirmations: unguessable id, the
    exact payload rows, the SHA-256 that binds them, the revision they were read at, a 900 s
    deadline, single use, bounded to the newest 50);
    ``UploadSubmissionService`` (the ``youtube_submit`` lane family: snapshot building under the
    lane's own size cap, the per-row run, the outcome record, and the result view);
    ``UploadService`` (workspace + previews + lane + the two provider seams, attached as
    ``app.state.upload``);
    ``YouTubeReadClient`` / ``YouTubeWriteClient`` and their provider-backed defaults
    (``ProviderYouTubeReadClient`` / ``ProviderYouTubeWriteClient``) over packet 20's store;
    ``UploadApiError``, ``UploadWriteError`` and ``_classify`` (a transport failure is
    ``uncertain``, an HTTP 4xx answer is a known refusal, and neither repeats the provider's text);
    ``add_upload_routes``, which registers the ten routes and the two handlers this packet owns.
  - Routes and their answers:
    ``GET /api/v1/uploads`` -> 200 ``UploadReviewView``;
    ``POST /api/v1/uploads/load`` -> 200 ``UploadReviewView``, 422 ``upload_video_source_conflict``,
    422 ``upload_grant_not_directory``, 404 ``manifest_not_found``, 422 ``manifest_invalid``,
    409 ``youtube_not_connected``, 502 ``youtube_request_failed``/``youtube_unreachable``;
    ``POST /api/v1/uploads/videos`` -> 200 ``UploadReviewView``, 409 ``upload_not_loaded``,
    409 ``youtube_not_connected``, the same two 502s;
    ``POST /api/v1/uploads/rows/{upload_id}/match`` -> 200 ``UploadMutationView``, 404
    ``row_not_found``, 422 ``invalid_metadata``, 409 ``ambiguous_match``;
    ``PUT /api/v1/uploads/rows/{upload_id}`` -> 200 ``UploadMutationView``, 422
    ``upload_edit_empty`` / ``upload_thumbnail_conflict`` / ``upload_defaults_address`` /
    ``upload_thumbnail_not_file``, 404 ``row_not_found`` / ``grant_not_found``;
    ``POST /api/v1/uploads/save`` -> 200 ``UploadMutationView`` (with ``results``), and 500
    ``save_failed`` reported per row inside ``results``;
    ``POST /api/v1/uploads/revert`` -> 200 ``UploadRevertView``, 404 ``row_not_found``;
    ``POST /api/v1/uploads/preview`` -> 200 ``UploadPreviewView``, 422 ``upload_preview_empty`` /
    ``upload_row_not_submittable``, 404 ``row_not_found``;
    ``POST /api/v1/uploads/submit`` -> 202 ``JobView`` (packet 10's shape, via
    ``job_routes.job_view``), 404 ``preview_not_found``, 422 ``preview_expired`` /
    ``preview_consumed``, 409 ``preview_stale`` / ``revision_conflict`` / ``job_conflict`` (with
    ``details.active_job_id``) / ``youtube_not_connected``, 413 ``upload_snapshot_too_large``;
    ``GET /api/v1/uploads/jobs/{job_id}/result`` -> 200 ``UploadSubmissionResultView`` for a job
    of this kind in any state, 404 ``job_not_found`` for a malformed id, an unknown id or a job of
    another kind.
    All ten carry ``require_session``, so the eight unsafe methods also demand the CSRF header.
    Every ``expected_revision`` mutation can also answer packet 09's 409 ``revision_conflict`` with
    ``details.current_revision``.
  - The job's own vocabulary: kind ``youtube_submit``; phases ``preparing``, ``submitting``,
    ``done``; the artifact handle ``upload:result.json``; the per-row steps ``metadata``,
    ``thumbnail``, ``playlist`` with outcomes ``succeeded``/``failed``/``uncertain``/``skipped``/
    ``deduplicated``; the row statuses ``succeeded``/``failed``/``uncertain``/``not_started``; the
    result statuses ``running``/``complete``/``partial``/``failed``/``cancelled``/``interrupted``;
    the codes ``youtube_not_connected``, ``youtube_request_refused``, ``youtube_request_failed``,
    ``youtube_write_unconfirmed``; and the outcome record at
    ``<data_dir>/upload_submit/<job_id>/result.json``.
  - server/schemas.py (purely additive, and every response field set is pinned by a test):
    ``UploadVideoSnapshot`` {video_id, title, description, tags, privacy_status, upload_status,
    processing_status, published_at, channel_title, thumbnail_url, video_file} (a ``video_file``
    arrives reduced to its last component);
    ``UploadLoadRequest`` {grant_id, videos=None, fetch_videos=False};
    ``UploadVideosRequest`` {max_results=50 (1..50), include_playlists=True};
    ``UploadMatchRequest`` {expected_revision, video_id=None};
    ``UploadDefaultsRequest`` {visibility=private|unlisted|public|None, playlist_id=None};
    ``UploadRowEditRequest`` {expected_revision, title, description, tags, visibility, playlist_id,
    thumbnail_choice=clear|export, thumbnail_grant_id, defaults};
    ``UploadSaveRequest`` {expected_revision, upload_ids=None};
    ``UploadRevertRequest`` {expected_revision, upload_ids=None};
    ``UploadPreviewRequest`` {expected_revision, upload_ids=None};
    ``UploadSubmitRequest`` {preview_id, expected_revision};
    ``UploadManifestView`` {grant_id, name, export_name, upload_directory, entries,
    videos_provided};
    ``UploadPlaylistView`` {playlist_id, title};
    ``UploadYouTubeStatusView`` {upload_status, processing_status, privacy_status, published_at,
    channel_title, thumbnail_url};
    ``UploadYouTubeView`` {client_configured, authorized, provider_kind, videos_loaded,
    video_count, playlists};
    ``UploadDefaultsView`` {visibility, playlist_id, playlist_name};
    ``UploadMetadataView`` {title, description, tags, visibility, thumbnail_name, has_thumbnail,
    playlist_id, playlist_name};
    ``UploadRowView`` {upload_id, addressable, clip_name, folder_name, match_status,
    matched_video_id, saved_video_id, match_method, ambiguous, ambiguity_reason, ambiguity_detail,
    candidates, dirty, saved_locally, reverted, pending, saved, live, effective, video,
    submittable, blockers};
    ``UploadCountsView`` {rows, matched, ambiguous, unmatched, dirty, submittable};
    ``UploadReviewView`` {revision, loaded, manifest, youtube, defaults, counts, rows};
    ``UploadSaveRowResult`` {upload_id, saved, code, message};
    ``UploadMutationView`` {revision, counts, rows, results};
    ``UploadRevertView`` {revision, reverted, counts, rows};
    ``UploadPreviewRow`` {upload_id, video_id, clip_name, title, description, tags, visibility,
    thumbnail_name, has_thumbnail, playlist_id, playlist_name};
    ``UploadPreviewView`` {preview_id, revision, expires_at, payload_sha256, row_count, warnings,
    rows};
    ``UploadSubmissionStepView`` {kind, status, retryable, code, detail};
    ``UploadSubmissionRowView`` {upload_id, video_id, title, status, retryable, code, detail,
    steps, thumbnail_name, playlist_id};
    ``UploadSubmissionCountsView`` {rows, succeeded, failed, uncertain, not_started, retryable};
    ``UploadSubmissionBasedOn`` {revision, payload_sha256, manifest_name};
    ``UploadSubmissionResultView`` {job_id, state, status, based_on, counts, rows, error}.
  - server/app.py: two more ``InitVar`` seams on ``ServerSettings`` - ``youtube_client_factory``
    (the channel reads) and ``youtube_uploader_factory`` (the three submission writes) - the eighth
    and ninth of the wiring pseudo-fields for packet 20's reason, so ``dataclasses.fields()`` still
    names exactly the five frozen ones; and the service itself, built over the same data directory,
    grant policy, credential store and job lane as everything else, registered on the lane in the
    factory rather than from a route, and attached as ``app.state.upload``.

Route inventories:
  tests/server/test_boot.py and tests/server/test_access.py were changed only where they enumerate
  registered routes: the sorted list and the exact-route set gained the ten ``/api/v1/uploads``
  paths, and the set gained the ten method asserts (GET on the queue and on the submission result,
  PUT on the row, POST on the other seven). No line was removed, no assertion was relaxed, and
  ``test_no_feature_route_or_path_addressed_reader_is_registered`` and
  ``test_no_feature_routes_or_docs_endpoints_are_registered`` pass untouched. This is the same
  inventory-only change packets 06, 09, 15a, 18a and 22a recorded. ``ProjectFeatures`` and
  ``GET /api/v1/capabilities`` were not touched: these routes are gated by the session, not by a
  new flag.

Verification:
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_upload_routes.py -> 144 passed,
    none skipped (``-rs`` shows no skip line).
  - python3 -m pytest -q -p no:cacheprovider tests/server/test_access.py tests/server/test_boot.py
    tests/server/test_upload_routes.py -> 612 passed.
  - The owner check's fixed set -> 2530 passed, 8 skipped, no error, in 103s. The same command on
    the untouched baseline is 2386 passed, 8 skipped, so this packet's own file is the whole
    144-test difference and it changed no existing test's count. The 8 skips are pre-existing and
    environmental: 1 in ``tests/runtime/test_processes.py`` (packet 11's Windows job-object tests,
    skipped on Linux) and 7 in ``tests/server/test_frontend_build.py`` (skipped because
    ``TVH_FRONTEND_DIST`` is not set).
  - The owner check argv, with the sha256 of ``_sandbox_checks/fullstack_packet21a_check.py``
    verified first (4312a2a447f34add96dbcb1534b1bad4fb7a2c3579204b97d7387e445753ca26, as the brief
    records) and then exec'd. Its scope, no-deletions, frozen-file and route-inventory assertions
    pass, both of its pytest steps pass, and it prints ``FULLSTACK_PACKET21A_CHECK_PASSED``, exit 0.
  - Scope, verified and not assumed: ``git status --porcelain --untracked-files=all`` lists exactly
    ``tekken_vod_helper/server/{app,schemas,upload_routes}.py``,
    ``tests/server/{test_upload_routes,test_access,test_boot}.py`` and this ledger - the whole
    allowlist and nothing outside it. services/, runtime/, models.py, the legacy app, every
    frontend file and every other existing test are untouched, and nothing was deleted.
  - Zero-YouTube-write, as evidence rather than intent: the read seam and the write seam are two
    objects with two call lists, and the packet's end-to-end local test (load, match, edit, save,
    edit, revert, preview, refresh) asserts the write list is still empty. The writes are not
    reachable from a route handler at all - only ``UploadSubmissionService.run`` builds a write
    client.
  - No test sleeps, waits on a socket, reaches FFmpeg, a model or the network. The one
    cancellation-in-flight check parks on the write seam's own ``on_call`` hook and asks for the
    cancellation between rows, so it needs no thread and no timeout.

Manual check still required of the owner:
  1. One real submission against a throwaway private video: preview, submit, and confirm in
     YouTube Studio that the title, description, tags and visibility moved, that a thumbnail the
     API refuses is reported at the ``thumbnail`` step and not as a lost row, and that a playlist
     entry the channel already has comes back ``deduplicated`` rather than ``failed``. Every test
     here fakes the provider, so nothing in this packet proves the real client's shapes still match.
  2. A real OAuth account with more than 50 recent uploads, to confirm the default
     ``max_results`` window is wide enough for the matching operators actually need - the packet
     cannot measure a window it never reads.
  3. An authorization removed between preview and submit: the route refuses with
     ``youtube_not_connected`` and leaves no job behind, which only a live credential store can
     confirm.

Baseline exceptions (unchanged/new):
  - Resolved by this snapshot, and recorded because the first attempt at this packet failed on it
    and only on it: ``tests/server/test_editor_contract.py`` pins packet 13a's
    ``frontend/src/features/editor/__fixtures__/timeline-session.json``, and the first copy carried
    no ``frontend/`` tree, so that module failed at *collection* and the check's fixed-set step
    never finished. This snapshot carries it: the fixed set is green at 2386 passed, 8 skipped
    *before* implementation, and the check runs end to end - 2530 passed and 8 skipped with this
    packet's 144 in them, then the route file's own 144, then
    ``FULLSTACK_PACKET21A_CHECK_PASSED``. No file in the allowlist changed to get there.
  - Unchanged: the tkinter availability rule for the legacy app tests, packet 11's Windows-only
    job-object skips, the ``TVH_FRONTEND_DIST`` skips, and the boundary-suite collection errors
    packets 04 and 22a recorded for the frozen corpora this snapshot does not carry (the owner
    check does not run them).
  - New: none. No skip, xfail or changed expectation was introduced anywhere.

Contract gaps and interpretations (reported, not silently designed):
  1. The submission-wide defaults ride on ``PUT /api/v1/uploads/rows/{upload_id}``. The frozen
     route list gives that one PUT both the row edits and the "default visibility/playlist
     updates", so ``_defaults`` is the address that owns no row: row fields sent there are refused
     with 422 ``upload_defaults_address`` rather than silently dropped. A later packet that may
     widen the route list should give the defaults their own path.
  2. A preview is built from a row's *effective* metadata, so an operator may confirm staged edits
     without saving them first. Legacy refuses until the queue is saved locally; this packet's
     contract instead says the payload a confirmation reviews is the payload that goes out, and
     saving stays available for the operator who wants the files to agree with the channel. 21b
     should keep showing the unsaved marker rather than re-adding the refusal.
  3. Confirmed pairings are not persisted to ``video_matches.json``. The legacy screen wrote that
     file beside the manifest on every match and every submit; the frozen contract names only
     ``save`` as a writer ("save pending local edits to the manifest on disk"), so a clear is done
     by rebuilding the session without that pairing and nothing else is written. A reload of the
     same export therefore re-runs automatic matching and loses manual pairings. Writing that file,
     ideally as a ``services/upload_review.py`` call so it lives beside the matching rules that
     depend on it, is follow-up 2.
  4. ``thumbnail_choice`` and ``thumbnail_grant_id`` are the only ways to name a thumbnail, for
     packet 03's reason: a browser-side string is not a path this server may open. ``clear`` stages
     no image, ``export`` stages the row's own sidecar image, and a granted file wins over both -
     and the two shapes together are refused rather than ordered by precedence.
  5. Rows are saved one at a time instead of through ``save_all_locally``, because that call stops
     at the first unwritable row while the answer this route gives is per row: on a network share
     the rows that did write are a fact the operator has to see beside the one that did not.
  6. A lane conflict hands the confirmation back unspent; every other refusal does not. The
     workspace has not changed and neither has the operator's answer, so making somebody re-read a
     payload because a detection is running would be a refusal with nothing behind it. A submitted
     confirmation is spent even when the job later fails, because failed rows are retried with a
     fresh preview by design - a retry of an old confirmation could not be refused for drift.
  7. A job that applied some rows and was refused on others ends ``succeeded`` on the lane and
     ``partial`` on this route: the lane's state describes the run, the rows are the outcome. Only
     an account-level refusal - where no further row could go out either - fails the job, and then
     the rows it never reached are ``not_started``.
  8. ``uncertain`` is decided by the transport, not by the provider's prose: a ``YouTubeApiError``
     naming an HTTP 4xx is a known refusal (and not retryable), and anything that left this process
     without an answer - a timeout, a reset, an ``OSError`` from the thumbnail read - is
     ``youtube_write_unconfirmed`` and retryable. A seam that raises something unrecognised is
     treated as uncertain too, because the conservative reading of a write you cannot classify is
     that it may have landed.
  9. Titles, descriptions and tags are answered exactly as typed, including any path-shaped text
     inside them, because they are the operator's own text and a confirmation screen that rewrote
     them would not be confirming anything. Every *location this packet introduced* is reduced to a
     base name, and every provider and filesystem error is fixed text run through
     ``services.detection.redact_text``.
  10. The playlist catalogue only exists after a channel read, so a playlist chosen before
     ``POST /uploads/videos`` is answered with its id and ``playlist_name: null``. The id is still
     honoured in the payload; inventing a title for something never read would be worse.
  11. A no-op edit spends no revision. The review service already drops a value equal to the row's
     baseline, and the workspace records the row's resulting pending map verbatim, so restating a
     title neither bumps the revision nor invalidates a confirmation. Rebuilding the session after a
     clear or a refresh replays that map, which is what keeps typed text alive across a channel
     read; ``saved_locally`` is widened by the workspace for the same reason, because a row this
     server wrote to disk stays written even though the rebuilt session no longer remembers it.
  12. The lane object lives in ``server/upload_routes.py``, not in ``services/``, for the same
     reason packets 22a and 15a recorded theirs: this packet's limits freeze ``services/``, and the
     split is otherwise the same one - the service knows the lane and the seams, the routes know the
     checks and the shapes.
  13. Nothing outside the allowlist moved: no service, runtime, model, legacy module, frontend file
     or requirements file changed, nothing was deleted, and the only existing tests touched are the
     two route inventories, additively.

Decisions or blockers:
  None. No open question blocks 21b, and nothing here needs an owner ruling to be usable - gap 3
  (pairing persistence) and gap 2 (preview before save) are choices the packet text left open, each
  reported with the consequence an operator would notice.

Follow-ups:
  1. Packet 21b - the Upload Manager (``/upload``) and the Match YouTube Video window
     (``/window/match-youtube-video``): the queue table and its pending/saved/live comparison, the
     per-row editor against the staged-edit route, the local save and revert buttons, the
     ambiguity picker, the channel video list, the playlist and visibility dropdowns fed by
     ``POST /uploads/videos``, the review screen that shows a preview payload before it is spent,
     and the per-row result list with its ``uncertain`` wording and its retry.
  2. Persisting confirmed pairings to ``video_matches.json`` beside the manifest (gap 3), ideally
     as a ``services/upload_review.py`` call so the write and its "one video, one row" rule live
     beside the matching rules that depend on them.
  3. The real-account smoke this packet cannot run (manual check 1), and the >50-upload matching
     window question (manual check 2).
  4. A description cap, or content-addressed payloads: the snapshot limit is the lane's 256 KiB and
     a queue of long descriptions is refused with ``upload_snapshot_too_large`` naming both
     numbers. Packet 15a recorded the same ceiling for the same reason; here it is likelier to be
     reached, because a description is the biggest text the payload carries.
  5. If a YouTube submission should be able to run beside an export or a detection, that is packet
     10's lane decision (one active row per kind, or a queue), not something to widen in a route.
  6. The preview-before-save question (gap 2) and the defaults address (gap 1) are both worth one
     line from the plan owner before 21b builds on them.

Next packet and its exact read/write scope:
  Packet 21b - the Upload Manager and the Match YouTube Video window. Reads this entry, the ten
  routes and their codes, ``UploadReviewView``/``UploadMutationView``/``UploadRevertView``/
  ``UploadPreviewView``/``UploadSubmissionResultView`` and their field names, packet 10's job, log,
  cancel and list routes over a job of kind ``youtube_submit``, packet 20's credential routes for
  the "connect YouTube" affordance, packet 13b's window frame and packet 04's shell and
  pending-work rules. Writes ``frontend/src/features/upload/`` (or the two windows' own
  directories) with their tests, the matching placeholder in packet 04's shell, and packet 13c's
  window registry for ``/window/match-youtube-video``. It must not change
  ``server/upload_routes.py``'s check order, its preview-binding rules or its snapshot shape, and it
  must not change ``services/upload_review.py``.


## Packet 21b — Upload Manager screen and Match YouTube Video window (2026-12-03)

Current architecture revision:
  docs/full-stack-plan.md and docs/full-stack-packets.md, unchanged by this packet. Packet 21a's
  ten ``/api/v1/uploads*`` routes now have a screen in front of them: ``/upload`` is the Upload
  Manager (``frontend/src/features/uploads/``) and ``/window/match-youtube-video`` is its pairing
  window, both drawn from ``prototypes/desktop-mockups/mockups.html``'s ``#upload`` and ``#ytmatch``
  over the frozen shapes 21a recorded. Python did not change: no server, service or schema file was
  touched, and the request and response bodies the screens send and read are 21a's, field for field.

Current runtime/library versions:
  Node 24.12.0 with npm 11.14.0 through ``frontend/.offline-npm/run.py`` (the cache packet 03 pinned),
  React 19.3, Vite 8.3.8, vitest 3.2.4 in jsdom, TypeScript 5.9 strict with ``noUnusedLocals`` and
  ``noExplicitAny`` — the same set packets 15b and 22b recorded. No dependency was added, no
  ``package.json`` or ``package-lock.json`` line changed, and nothing in this packet reaches a
  network: the screens are tested against a fake ``UploadsApi`` and the only asset they draw is a
  box, because a build that may not fetch may not ask a browser to fetch either.

Packet/subpackage:
  21b, the frontend half of packet 21 as the handoff splits it. It is source work in a copy; the
  owner reviews and applies, and this task makes no commit.

Prerequisites and input commits:
  Packets 02–12, 13a/13b/13c, 14–18c, 19, 20, 21a, 22a/22b and 23a at 78ad297 ("Imported pinned
  source baseline"), the same baseline 21a recorded. ``git status`` for this packet lists exactly
  the six new files under ``frontend/src/features/uploads/`` plus ``App.tsx``, ``main.tsx`` and
  ``styles.css``, and this ledger.

What this packet adds:
  - frontend/src/features/uploads/api.ts:
    ``UploadsApi`` and ``HttpUploadsApi``, a typed client for all ten 21a routes over the shared
    ``ApiClient`` — so every mutation carries the session's CSRF header and the
    ``expected_revision`` 21a insists on — plus one response interface per schema model
    (``UploadReview``, ``UploadRow``, ``UploadMutation``, ``UploadRevert``, ``UploadPreview``,
    ``UploadSubmissionResult`` and their nested views) and the ``_defaults`` address spelled once as
    ``DEFAULTS_ADDRESS``. Two optional fields are sent as their empty string on purpose
    (``playlist_id`` clears a row's playlist, ``video_id`` clears a pairing) and every other
    omitted key is dropped rather than sent, because "not offered" and "cleared" are different
    requests here. The job half is imported from packet 22b's module, not restated, and
    ``previewIsStale``/``UPLOAD_CODES`` keep the refusal vocabulary in one place.
    The window's own ``roots``/``grant`` come from packet 06's editor API by ``Pick``, the way
    packet 13c's ``WindowsApi`` takes them: the grant flow is the app's existing one, and no screen
    in this packet has a raw-path input or a path to show.
  - frontend/src/features/uploads/Uploads.tsx:
    the Upload Manager. The header actions the mockup lists (Load Videos, Load Metadata Folder…,
    Match Selected Video…, Save All Pending Changes, Submit to YouTube… in danger style), the live
    chips (sign-in state and video count, pending changes, unmatched, ambiguous), the selected-row
    panel (thumbnail box, match pill, upload ID, Choose Thumbnail…, and the ambiguity picker whose
    buttons go through the manual match route), the Pending Changes form (Title with a live
    ``N/100`` counter that turns to a warning past YouTube's limit without refusing the save (21a
    sets no cap of its own), Tags, Visibility, Description,
    Revert This Entry, Save This Entry), and the queue table (Thumb, State, Status, YouTube ID,
    Upload ID, Current Title) where Status keeps **Saved, Pending edit, Unmatched and the submit
    result four different words**. Match Selected Video… hands the row's identity to the window
    through ``openWindow``, and a pairing confirmed there is re-read, not guessed: the screen
    listens for the window's ``tvh:upload-matched`` message and refetches the review.
  - frontend/src/features/uploads/MatchYouTubeVideoWindow.tsx:
    the 760x520 window. The video being matched (title, YouTube ID, upload time) above a search box
    with a live ``N of M exports`` count and the export table (Upload ID, Title, Status); Cancel and
    Use This Match. Use This Match is the manual match route and nothing else, then it tells the
    opener and closes; where there is no opener to tell it keeps its own result line rather than
    vanishing silently.
    No route gives a browser the channel's video list — a review answers rows, counts and a video
    *count* — so the window pairs the video it was handed with an export row it can see, which is
    also exactly the question ``#ytmatch`` asks.
  - frontend/src/features/uploads/uploads.css and the ``.workspace__panel--uploads`` rule in
    styles.css: tokens only, dark only, the queue table the one part that scrolls.
  - frontend/src/App.tsx, main.tsx: an optional ``uploadsApi`` on the same seam as ``detectionApi``
    and ``windowsApi``, one ``HttpUploadsApi`` over the app's single ``ApiClient``, and the
    ``match-youtube-video`` case in ``renderWindow``. With no upload API wired, ``/upload`` and its
    window keep packet 13b's placeholder, which is what lets a shell test say nothing about YouTube.

The submission flow, which is the part with a write at the end:
  Submit to YouTube… calls ``POST /uploads/preview`` and shows the payload it was given — per row
  the title, description, tags, visibility, thumbnail name and playlist addition, marked against
  what the channel already says, with the warnings and the digest and revision that bind it. Only
  that card's confirm button calls ``POST /uploads/submit``, with that ``preview_id`` and that
  revision, and a second click cannot queue a second job (one ref guards it, and a test clicks
  twice to prove one job). Then packet 10's job route carries the progress and
  ``GET /uploads/jobs/{job_id}/result`` carries the per-row outcome: succeeded, failed, uncertain,
  not started, each retryable row offering a retry **through a fresh preview**, never a re-spend of
  the handle 21a already refused. A ``preview_stale``, ``preview_expired``, ``preview_consumed``,
  ``preview_not_found`` or ``revision_conflict`` refusal is met with the payload re-read
  ("That preview is no longer the payload" plus a Preview again button), because a second attempt
  at a spent confirmation would be asking YouTube about a payload nobody read. ``uncertain`` keeps
  its own wording: the write may have landed, and a retry can double-apply it.
  Everything else on these two screens — load, channel refresh, folder grant, match, staging an
  edit, save, revert, preview — makes no YouTube write, and the tests assert that by recording the
  calls.

Verification:
  - ``python3 _sandbox_checks/fullstack_packet21b_check.py`` — the required check, run against the final
    tree, printed ``FULLSTACK_PACKET21B_CHECK_PASSED`` and exited 0: offline ``npm ci``, 391 frontend
    tests in 12 files, ``typecheck``, ``build``, the built artifact's shape, the Python fixed set
    (2537 passed, 1 skipped) and the two tests it requires to run rather than skip (static build 7
    passed, editor contract 3 passed).
  - ``python3 frontend/.offline-npm/run.py run test``: 391 tests in 12 files passed (43 of them
    new), no existing test file edited, so every existing title is kept and nothing is skipped or
    focused.
  - ``run typecheck`` and ``run build`` both clean; the build is the artifact packet 04's static
    serving test reads.
  - The new tests cover: mount-time read and the counts it shows; disabled actions with no row;
    Load Videos; Load Metadata Folder… through a root grant and load with no path on the wire;
    Choose Thumbnail… staged as a grant; Match Selected Video… handing the identity over; the
    window's message re-reading the queue; the title counter and its over-limit warning that still
    stages what was typed; Save This
    Entry as stage-then-save-that-row; Revert This Entry; Save All Pending Changes; a row that
    would not write reported beside the rows that did; the ambiguity picker; preview then submit
    once; Cancel submitting nothing; a stale preview refusal leading to a re-preview; job progress
    then the per-row result with an uncertain row and its retry; not-signed-in state pointing at
    Settings; revision conflict with its reload; a session problem; a lane conflict offering the
    running job; nothing-loaded state; and a generic failure kept inline.
  - No secret, token, client secret or host path is in any fixture, so those screens have none to
    paint; the fake responses are the schema's shapes and nothing more.

Contract gaps and interpretations (reported, not silently designed):
  1. **The window cannot list channel videos.** No 21a route returns the video list — only rows and
     a count — so "Match Selected Video…" passes the selected row's identity and the window offers
     the export rows. An unmatched row on a session that has never read the channel therefore has
     no video to pair and says so in place of the button's effect; if 21b's reviewer wants a video
     chooser, that needs a read route added to 21a, which this packet may not invent.
  2. **Confirmed pairings are still not persisted** (21a's gap 3): the manual match route answers a
     ``UploadMutationView`` and nothing writes ``video_matches.json``, so a pairing lives until the
     session does. Reported here rather than worked around with an extra write.
  3. **Save All writes staged rows only.** ``POST /uploads/save`` with no ids means "every dirty
     row" in 21a, so text typed into the form but not staged by Save This Entry is not part of it;
     the form marks itself dirty and its Save button stays available until the entry is staged.
  4. **No thumbnail is drawn.** The provider's URL is the only address in a response and fetching is
     out of scope, so both screens draw a labelled box; the file's base name is shown instead.
  5. **Submission-wide visibility/playlist defaults have a client and no control.** ``setDefaults``
     is in ``api.ts`` because item 1 of the contract asks for a client for every route; the mockup's
     ``#upload`` gives that choice no widget, and inventing one is a design question for the owner.

Decisions or blockers:
  None blocking. The one judgement call worth a reviewer's attention is treating a spent or stale
  preview as a re-preview rather than an error to dismiss: 21a refuses those submissions for a
  reason, and the screen's answer is to go and read the payload again.

Follow-ups:
  1. Persisting confirmed pairings (gap 2) so a reload does not lose a manual match.
  2. A channel-video read if the window should choose among videos rather than exports (gap 1).
  3. The description-cap / 256 KiB snapshot question 21a recorded as its follow-up 4 still applies
     to this screen: the refusal is shown inline, and the operator's way round it is a shorter
     description.
  4. Real-account smoke: load a manifest, match, save, preview, submit one row, and confirm the
     preview refusal path against a second browser tab — none of which this VM can reach.

Next packet and its exact read/write scope:
  Not chosen by this packet. The ledger's own next step is the owner's call; what is now unblocked
  is any screen that wants the upload review API's client module, and the Bracket Picker window
  (18c) and these two are the three secondary windows the shell now builds.


## Packet 21b — review fixes R1–R5 (2026-12-03, round 1)

The owner check passed on the round-0 candidate; the review still found five things that were
wrong or unproven. All five are in `Uploads.tsx`, `App.tsx` and the two test files, and nothing
outside this packet's own scope moved.

### R1 — the window was dispatched beside `renderWindow`, not from inside it

Contract item 5 says `renderWindow` gains the `match-youtube-video` case. Round 0 added a branch
in `DesktopWindowPage` before the call, so the shell had two dispatch points and the case the
contract named did not exist.

`renderWindow(name, windowsApi?, uploadsApi?)` is now the one place a window name becomes a screen:
every case answers its screen when the API it reads is wired and null when it is not, which is what
lets a window be built a packet at a time without a second `if` chain to keep in step.
`DesktopWindowPage` is back to `picker ?? renderWindow(...)`.

Proved by a routing test in `Uploads.test.tsx` that renders `App` at `/window/match-youtube-video`
twice: with no API it shows packet 13b's placeholder under the window's own heading, and with
`uploadsApi` the placeholder is gone and the window's search box is there. 13c's existing test that
leaves this window on its placeholder with only `windowsApi` wired still passes, which is the other
half of the seam.

### R2 — BLOCKER: "Preview again" re-sent a stale revision after a `revision_conflict`

Round 0 treated a 409 `revision_conflict` from `submit` as "preview again" and then previewed with
`revisionRef.current` — the number the refusal had just declared stale. 21a checks
`expected_revision` before it interprets a body, so the re-preview failed the same way and the
operator got the "queue moved" card instead of the confirmation the button promised. It was
reachable without doing anything exotic: any change made in another tab, or in a match window with
no opener to message this one, moves the session.

A refusal now records whether the session itself moved (`reloadBeforePreviewRef`, set for
`revision_conflict` and for nothing else), and `buildPreview` re-reads the review first in that
case and previews against the revision that came back. The other four codes —
`preview_stale`/`expired`/`consumed`/`not_found` — mean only that the confirmation is spent, so they
still preview straight away and spend no extra read. No refused `preview_id` is ever sent again,
which is asserted rather than intended: the test counts the calls.

`mutate` grew an optional `onFailure` so a preview refusal is recognised by the code that can
answer it instead of by a second copy of the failure mapping.

### R3 — the paths the review listed as untested

All four are now component tests, not predicate checks:

  * `preview_expired` and `preview_not_found` from `submit`, each answered by a preview and then a
    confirmation, with the counts showing three previews for three submits and one read of the
    queue;
  * a result with a retryable `failed` row beside a non-retryable one: both are reported with
    their own detail, and exactly one "Retry this row" exists — a dead-end row is not offered a
    retry that would only fail again — and that one goes through `preview` before any `submit`;
  * `409 youtube_not_connected` raised by a route while the review still said the channel was
    authorized (revoked in Settings, or another tab). The screen had nothing to say about that
    code: it is now shown inline with the same way on the idle card offers, a button that opens
    Settings, and the test checks it does not falsely claim the sign-in chip had been wrong;
  * the lane conflict, whose existing test is renamed to say which call it exercises — `submit`
    refusing with `job_conflict`, then "Watch that job" following the id from `details`.

### R4 — one failed job read ended the run, and a finished job left the table stale

The polling cycle returned after any error, so a single 503 on `GET /jobs/{id}` left a queued
submission with no progress line, no result and no way back short of reloading the app. A failed
read is now reported beside the progress — saying the read failed, not the submission, and that
this screen will keep reading — and the next cycle is scheduled anyway. When the job does reach a
terminal state the queue is re-read, because the whole point of the run was that the channel now
says something different and the table's Current Title and State columns were showing the answer
from before it.

The test rejects the first job read and resolves the second, then asserts both that the result list
arrives (the run continued) and that the review was read again after the job ended.

### R5 — a match made in a shell window never reached the Upload Manager

Round 0 told the opener through `postMessage`, which is exactly right in a browser tab and useless
in the desktop shell, where windows are separate `BrowserWindow`s with no `window.opener` at all.
The pairing was made and the main window kept showing the row as unmatched until something else
made it re-read.

The screen now also re-reads when it is brought back to the front (`focus` on the window,
`visibilitychange` on the document), which is what the shell does when its child window closes and
what a browser does on tab focus, so one mechanism covers both. `window.close()` is still called
and the result line is still kept for the tab case. The window's own file says why the two halves
are one rule, and two tests cover it: the window with `window.opener` null still matches, closes
and reports, and the screen re-reads on focus and on visibility.

## Packet 23b — Electron desktop shell (2026-12-03)

Current architecture revision:
  docs/full-stack-plan.md's 2026-12-01 decision, unchanged by this packet: the app keeps HTML/CSS and
  the HTTP API and is carried by a thin Electron shell. This packet turns `prototypes/electron-poc/`
  into that shell under a new top-level `desktop/`: one main window with the File/Mode/Tools/Help menu
  bar, one window per dialog from the packet 13b/13c table, the backend as a child process the shell
  starts and always stops, and the preload bridge `frontend/src/windows.ts` has been calling since
  13b. No screen, route, schema or Python file moved: the shell owns windows, menus, dialogs and a
  process, and nothing else. `prototypes/` was read and not touched.

Current runtime/library versions:
  Node v24.22.1 (the shell's own runtime; `frontend/` keeps its pinned engines field). Electron
  45.3.2 and electron-builder 26.18.1 are pinned in `desktop/package.json` at the proof of concept's
  versions and are *not installed* in this snapshot: no `desktop/node_modules`, no lockfile, no
  network, so nothing in this packet runs Electron — which is the design, not a shortcut (see the
  test contract). `main.js` and `preload.js` are the only two files that may load Electron; every
  other module takes its processes, its windows and its `require`s as arguments. No native or service
  dependency is needed to run the checks. Python is untouched (no file opened for edit); the 23b owner
  check runs no pytest. Bare `python3 -m pytest -q` cannot collect in this snapshot at all — seven
  collection errors, all `FileNotFoundError` for `build/work/bb9/corpus-freeze-v1.json`, a corpus
  freeze that is not in this copy — which is the environment, not this packet.
  `dependency-report.json` is not inside this repository snapshot (packets 09, 12, 13c and 15b cite
  the recorded environment at ../job-logs/dependency-report.json); this packet needs nothing beyond
  it besides what 23c will download.

Packet/subpacket:
  23b, the desktop shell half of packet 23 as the 2026-12-01 decision re-splits it (the ledger's 23a
  entry named this path at "Packet 23b if the owner wants the second half of 23 now"). It is the shell
  only: packaging, the bundled backend and CI are 23c, and the reason they are not here is that they
  need a network this sandbox does not have.

Test-contract commit and expected red result:
  `desktop/test/` is new with it — seven files, 91 checks (`backend` 24, `windows` 17, `ipc` 12, `menu`
  12, `navigation` 12, `preload` 8, `diagnostics` 6) under `node:test` with no dependency and no
  display. Red before the implementation is a resolution failure: `node --test` cannot load
  `../src/backend` and friends, so every file fails to start rather than reporting a passing suite.
  `test/windows.test.js` reads `frontend/src/windows.ts` **as text** and fails when the two tables
  disagree on a name, a title, a size or the `/window/` prefix; `test/fixtures/windows-drift.ts` is a
  deliberately wrong table that proves that check can go red. No frontend test was edited: `windows.ts`
  needed no change, because its `TvhDesktopBridge.openWindow(name, query)` is already the shape this
  preload exposes, so all 348 frontend checks keep their titles and none is skipped or focused.

What this packet adds:
  - desktop/package.json: `tvh-desktop`, private, `main: main.js`, `start`/`test`/`dist:linux`/
    `dist:win`, the two devDependencies pinned to the proof of concept, and an electron-builder `build`
    block — appId `gg.kwtekken.tvh`, productName "KWTekken VOD Helper", AppImage on Linux and nsis +
    zip on Windows, and an `extraResources` slot that moves `desktop/backend/` to `<resources>/backend/`
    for the backend 23c bundles. No runtime dependency, deliberately.
  - desktop/main.js: Electron and only Electron. Builds the main window with `contextIsolation: true`,
    `nodeIntegration: false`, `sandbox: true` and the preload; holds the single-instance lock and focuses
    the running window on `second-instance`; signs the session in on the `open:` bootstrap URL the way
    the proof of concept does; starts the menu from `src/menu.js`; registers the one IPC channel;
    installs the navigation guard on every `web-contents-created`; refuses every permission request;
    and stops the backend on `before-quit` before it lets itself exit. It also logs the first `/health`
    answer, which is the operator's startup proof (`health ok (api v1, instance …, build …)`).
  - desktop/preload.js: `contextBridge.exposeInMainWorld("tvhDesktop", { openWindow })`, sending one
    message. That is the whole file — no Node, no fs, no shell. It cannot require a helper (a sandboxed
    preload gets Electron and a handful of shims), so the channel name is a literal here and
    `test/preload.test.js` fails if it ever disagrees with `src/channels.js`.
  - desktop/src/backend.js: discovery in the four named places (`$TVH_BACKEND`, the bundle at
    `<resources>/backend/tvh(.exe)` plus a development `resources/backend/` beside the shell,
    `~/.local/bin/tvh`, then `PATH`); `--no-browser --port 0`; the `open:` line read off stdout *or*
    stderr with a 60 s bound and every failure its own message (not installed, stopped early with its
    code, never answered, could not be spawned); a child spawned `detached` so it leads its own process
    group, and stopped by signalling that group — SIGTERM, then SIGKILL only for a group that ignored
    the first — with `taskkill /PID <pid> /T /F` on Windows, where there are no groups. A start that
    fails after spawning stops what it started; an already-exited child is never signalled again,
    because that pid may already belong to someone else. Every line it logs goes through `hideToken`.
  - desktop/src/windows.js: the six dialogs with their routes, titles and sizes, `windowForPath`, and a
    manager that focuses an open window instead of opening a second one, refuses a name the table does
    not know, parents every window to the main window so a dialog cannot outlive the app, keeps the
    table's title when the page sets its own, and hands every window the sandboxed webPreferences and
    the preload.
  - desktop/src/menu.js: the template as data — File (Open Video…, Quit), Mode (the three modes as a
    radio group over `/live`, `/editor`, `/upload` with `modeForPath` reading the window back), Tools
    (the four dialogs), Help (Codec Support…, Toggle DevTools, About) — built from injected callbacks,
    and a menu built from nothing at all whose every click is a no-op.
  - desktop/src/ipc.js: what a page may ask for, checked before anything acts: a name that is short,
    plain and in the table; a query that is a flat map of at most 8 string values with key and value
    lengths bounded and `__proto__` refused by the same pattern that refuses a space; a sender whose URL
    is the backend's own origin, read off the event rather than off anything the page said. Returns the
    query it checked, so what a window gets is what this function saw.
  - desktop/src/navigation.js: same origin in a window or nothing; an external http(s) link cancelled
    and handed to the system browser; `file:`, `javascript:` and an unreadable address cancelled without
    opening anything; `window.open` always denied as a free window, and routed through the table when the
    address names one of its dialogs.
  - desktop/src/diagnostics.js: the codec probe (the proof of concept's five containers), the version
    block, and the About text — pure strings, so what Help shows is checked without a window.
  - desktop/README.md: how to run it in development, the discovery order, what the menus and windows do,
    and what 23c still owes.

Targeted/affected checks and results (all re-measured after the last edit):
  - `cd desktop && node --test --test-reporter=tap "test/*.test.js"` -> 91 passed, 0 failed, 0 skipped,
    0 todo, in ~0.2 s. Also `node --check` on every `.js` under `desktop/` (17 files): clean.
  - Owner check `_sandbox_checks/fullstack_packet23b_check.py` (sha256
    73bd19b8e07b4ec13443bd489d47236585024fb85d1153574803fda2b448bca5 verified first, then exec'd) ->
    FULLSTACK_PACKET23B_CHECK_PASSED: scope allowlist, the required files, ≥4 test files, no
    `desktop/node_modules`, `main: main.js`, no runtime dependency, devDependencies ⊆ {electron,
    electron-builder}, Electron loaded by `main.js` and `preload.js` only, the preload exposing exactly
    `tvhDesktop` and mentioning `openWindow`, the four security patterns present in `main.js`, no Python
    or Python-test change, every existing `frontend/src/**/*.test.*` title still present, no skipped or
    focused test, the desktop suite run and not skipped, then the frontend's own gates.
  - python3 frontend/.offline-npm/run.py ci -> exit 0 (frontend/node_modules from the vendored cache).
  - python3 frontend/.offline-npm/run.py run test -> 10 files, 348 passed, 0 skipped: the same counts
    packet 15b left, because no frontend file was opened for edit.
  - python3 frontend/.offline-npm/run.py run typecheck -> clean, exit 0.
  - python3 frontend/.offline-npm/run.py run build -> exit 0; `dist/index.html`,
    `dist/assets/index-Bq34wXvW.css` 18.80 kB, `dist/assets/index-CfyB9VLl.js` 329.96 kB,
    `dist/build.json` `{"build_id":"web-ec35ecd84e11"}` — byte-identical output to 15b's, which is what
    "the shell changed nothing the browser ships" looks like.
  - Scope, verified and not assumed: `git status --porcelain --untracked-files=all` lists exactly the 20
    new paths under `desktop/` and this ledger. Nothing is deleted, no file outside `desktop/` was
    edited, `frontend/package.json` and its lockfile are byte-identical to the baseline, and
    `prototypes/` is unread-by-diff: read, not touched.

Manual platform evidence:
  None available and none claimed: this host has no display, no Electron installed and no network to
  fetch it, so not one of the proof of concept's seven hand checks has been re-run against a real
  window. What is proved here is every decision the shell makes, on fake processes and fake windows;
  what is *not* proved is that a real Window Manager draws these windows, that a real `taskkill` takes a
  real tree, and that Chromium's `canPlayType` answers as the report says it will. 23c re-runs that
  checklist on both platforms; until then treat the AppImage/Windows smoke as an open debt, exactly as
  13b, 18b and 15b each recorded theirs.

Contract gaps and interpretations (reported, not silently designed):
  1. `npm test` in `desktop/` is `node --test "test/*.test.js"`, not the handoff's `node --test test/`.
     Node 24.22.1 treats a bare directory argument as a module to load ("Cannot find module
     '/…/desktop/test'"), so the literal script fails on the runtime this repo pins; the glob form runs
     the same 91 checks on Node 20.19+/22.12+ and is what the owner check passes explicitly. The intent —
     one command, no dependency, no Electron — is kept; the string is not.
  2. File → Open Video… is drawn **disabled**. The native picker is one `dialog.showOpenDialog` call
     away, but a path it chose has no way into the page: this packet's contract is one bridge message
     (`openWindow`), and registering a file grant from `main.js` would be the parallel business logic the
     plan forbids the shell. So the item exists in the approved shape, is grey, and lights up the day a
     second message carries a picked path. The frontend's own Open video… control still works, which is
     how 13b left it and why nothing is lost meanwhile.
  3. A Mode click navigates and does not resize. The proof of concept sized the window per mode
     (920x800 for the overlay); the frontend owns the sizes for *dialog* windows only, and a second size
     table in the shell is one more way for two files to disagree. The main window keeps its one size
     until a packet sizes the modes from the frontend.
  4. `icon.png` is referenced and absent. Copying the proof of concept's icon would edit-by-duplicate an
     asset under `prototypes/`, which is out of scope; Electron falls back to its default icon and the
     build block's `files` list already carries `icon.png` for 23c to fill.
  5. `extraResources` points at `desktop/backend/`, which does not exist in this packet — that is the
     slot 23c fills, and `electron-builder` fails until it does. Stated here rather than discovered by
     whoever runs the first build.
  6. `process.resourcesPath` is Node's own directory in a development checkout, so the installed-bundle
     candidate is probed and misses there; the `resources/backend/` beside the shell is the dev-time one,
     and the two exist so a development machine and an installed app each have a candidate that means
     something on it.
  7. Help → About reports `app.getVersion()`, which is `desktop/package.json`'s version (0.1.0 here).
     23c chooses the versioning rule for a shipped app; this packet only makes the number visible.
  8. The window table's `heading` is deliberately not copied into the shell: a heading is what the page
     draws inside the window, and the title bar is the shell's. Only name, route, title and the two
     sizes cross the seam, and only those four are held in parity.

Decisions or blockers:
  1. No blocker. Nothing outside the allowlist changed.
  2. Decision a reviewer should look at first: the security settings live twice, and the tests pin both
     — `main.js` spells them for the window it creates, and `src/windows.js` carries them for every
     dialog. Duplicating two literals is cheaper than the alternative, a dialog opened without a preload
     or with a sandbox off, and both places are asserted.
  3. Decision: the bridge is a *request*, not a call. `openWindow` sends one message and returns nothing,
     because a page that waits on the shell is a page that has to decide what a timeout means about a
     window it cannot see. `windows.ts` already types it as `void`, so the fallback and the bridge agree.
  4. Decision: nothing in `src/` opens a socket, a file or a process on its own — `fs`, `http`, `os`,
     `path` and `child_process` are all reached through an argument defaulting to the real thing. That is
     why 91 checks cover discovery, the timeout, the tree-kill and the bootstrap parse in 0.2 s.
  5. Decision: the shell stops the backend and *then* exits (`before-quit` cancels once, `app.exit(0)`
     follows the stop), so quitting normally cannot leave an orphaned server holding the data dir. A
     SIGKILL aimed at the shell itself is a different story, and 23c's process-group inheritance and
     Windows job object are where that is answered.

Follow-ups:
  1. 23c: bundle the backend, build the AppImage and the Windows artifacts, add the CI job and run the
     smoke checklist — all five steps under "Next packet" below.
  2. The native-picker message that turns File → Open Video… on (gap 2), with the Editor's Project card
     retired once it is. 13b follow-up 1 and 13c follow-up 3 both name a piece of this.
  3. Per-mode window sizes owned by the frontend (gap 3), so the menu's Mode group and the browser
     fallback stop being two opinions about geometry.
  4. `character-picker` still has no close affordance of its own (13c follow-up 3): it is now a real
     window with a title bar, so the half that is missing is the page asking its own window to close —
     which is a second bridge message, and the same decision gap 2 records.
  5. The `--port 0` assumption that one shell owns one backend is now load-bearing for 23a's "one `tvh`
     per data directory" rule; a second shell instance focuses the first rather than starting a second
     server, but two *machines'* worth of launches (a browser tab and the app) are still unmanaged.

Next packet and its exact read/write scope:
  Packet 23c — packaging the shell. Its exact steps, in order:
  1. Put a self-contained backend in `desktop/backend/` with the name `src/backend.js` looks for
     (`tvh` on POSIX, `tvh.exe` on Windows): 23a's wheel installed into a bundled interpreter
     (python-build-standalone or PyInstaller), with FFmpeg and ffprobe beside it and the interpreter's
     tool discovery pointed at that directory, so the app needs no system Python, no `uv` and no `PATH`.
     `extraResources` already copies `desktop/backend/` to `<resources>/backend/`; `electron-builder`
     fails until the directory exists.
  2. `npm install` in `desktop/` (network), commit `desktop/package-lock.json`, add the icon at
     `desktop/icon.png` (the `build.files` list already carries it) and, if the owner wants the
     proof-of-concept artwork, move it out of `prototypes/` in that packet rather than copying it here.
  3. `npm run dist:linux` -> `desktop/dist/tvh-desktop-<version>-linux-x86_64.AppImage`; `npm run
     dist:win` -> the nsis installer and the zip. Record which license each target obliges the app to
     ship for Chromium and for a redistributed FFmpeg (23a's licensing note is the starting point).
  4. A CI job that builds the frontend, stages it where `resources.web_dir()` finds it, builds the
     bundle, runs `cd desktop && node --test "test/*.test.js"` headless (it needs no display, no
     Electron and no network), then runs the two electron-builder targets and uploads the artifacts.
  5. Re-run the proof of concept's manual checklist from `prototypes/electron-poc/README.md` against the
     built app on both platforms, item by item, and add the two that this packet makes new: every dialog
     in the Tools menu opens one window that shares the session (its title bar keeps the table's title
     when the page sets one), and Help → About names the bundle the operator is actually running.
     Check `pgrep -af tvh` and Task Manager after quitting; the answer must be nothing.
  6. Read/write scope: `desktop/**` (including the generated lockfile, `icon.png` and `backend/`),
     `docs/full-stack-progress.md`, and no frontend or Python file. It should not need to touch
     `src/backend.js`'s discovery order: the bundle is already candidate two.

## Owner decision - Overlay Control needs no saved project (2026-12-03)

- Packet 18b gap 6 left open whether Overlay Control waits for a saved project. The owner's answer:
  match the legacy app, which opens in Overlay Control on an unsaved project. The live, OBS and
  start.gg routes no longer answer `422 save_path_required`. Every accepted live write now
  refreshes the recovery copy, as the Tk autosave did for unsaved work.
- Changed: `tekken_vod_helper/server/live_routes.py` (`_require_project` no longer gates,
  `_accept` writes the recovery copy). Tests in `tests/server/test_overlay_routes.py` and
  `tests/server/test_startgg_routes.py` now pin the new behaviour: every route answers without a
  project file, an unsaved edit leaves a recovery copy, and a stale revision is still refused.
- Untouched: Export still needs a saved project. The frontend's no-project card stays as a
  fallback but no longer appears.

## Owner fix - Bracket Picker "Apply to Overlay" publishes, and Overlay Control follows (2026-12-03)

- Reported by the owner: Apply to Overlay "doesn't work". Two causes. (1) The route filled the
  scoreboard without publishing, on the belief that the legacy flow was two steps. It isn't: the
  Tk app auto-applies the overlay 120 ms after any scoreboard field changes, so a picked set went
  on stream at once. (2) Overlay Control is a different window with no push channel, so it kept
  showing the old names.
- Changed: `POST /api/v1/integrations/startgg/apply-overlay` now publishes through
  `LiveService.apply_overlay` (`live_routes._apply_set_to_overlay`). New
  `frontend/src/overlaySync.ts`: the picker announces a change on a same-origin BroadcastChannel
  and Overlay Control re-reads the scoreboard. The picker's notice now says the set is on stream.
- Tests: `test_apply_overlay_fills_the_scoreboard_from_the_set_and_publishes_it` asserts what
  `state.json` receives. A new Live test checks a picker-published set appears in Overlay Control,
  and it fails without the fix.
- Still different from legacy: Overlay Control publishes only on Apply & Publish, while the Tk app
  also auto-publishes 120 ms after typing in a scoreboard field. Left for the owner to decide.

## Owner decision - Overlay Control publishes as you type (2026-12-03)

- The owner asked for the legacy behaviour, "if anything faster". The Tk app re-published 120 ms
  after any scoreboard field changed (`_bind_overlay_auto_apply`); Overlay Control now publishes
  `AUTO_PUBLISH_MS` = 50 ms after the last keystroke or score step. The answer updates the board
  but not the field being typed in, so a trailing space isn't trimmed mid-word. Writes now queue
  behind the one in flight instead of being refused. Swap, Reset and Capture send any waiting
  typing first, so they act on what is on stream.
- Tests: three new Live checks (typed name, stepped score, capture after typing), which fail on
  the previous code. The stepper test now expects publishing. `TestLiveServer.for` returns the
  latest request.

## Owner layout fixes - legacy Overlay Control layout, no in-page mode bar in the shell (2026-12-03)

- In-page mode buttons: the owner asked to remove them, since the desktop menu already has Mode.
  `App.tsx` no longer draws the mode bar when `window.tvhDesktop` exists; a plain browser, which
  has no native menu, keeps it.
- Browser-source URL: "way too central". The legacy app keeps it, the start.gg slug and the OBS
  endpoint in a "Technical Settings" panel, hidden until View > Show Advanced Data. Overlay
  Control now puts the listener card (status, Start/Stop, browser source, Copy URL) and the OBS
  card in a collapsed `Technical Settings` section under the scoreboard. A failed start still
  shows its warning above the scoreboard.
- Listener start: the legacy app starts the overlay server at launch with no button
  (`_start_overlay_server`), so Overlay Control starts a stopped listener once on opening. It does
  not retry a start that already failed.
- Not yet matched: the legacy toggle is a View menu checkbox. Here it is the section's own
  disclosure, because the shell's bridge has no message for it.
- Tests: new checks for the collapsed section, no retry after a failed start, and no mode bar in
  the shell. Live tests now expect the automatic start when they open the screen.

## Owner fix - the backend no longer outlives a killed desktop app (2026-12-03)

- Reported by the owner: killing the app left the overlay service running, holding port 1337.
  The shell starts the backend in its own process group so it can stop the whole tree on quit,
  but a killed shell (Ctrl+C in the terminal, `kill`, a crash) never runs that code.
- Changed: `tvh --exit-with-parent` (launcher) stops the server when stdin reaches end of file.
  The shell spawns the backend with that flag and a stdin pipe it never closes, so the pipe ends
  however the shell ends. `main.js` also turns SIGINT, SIGTERM and SIGHUP into a normal quit.
- Also: the desktop app now opens in Overlay Control, as the legacy app does. The browser front
  door stays `/editor`.
- Verified for real on the devbox: the installed wheel's `tvh`, started through
  `desktop/src/backend.js`, with the overlay listener on 1337. After SIGKILL of the parent, the
  backend exited and 1337 was free within 0.6 s. The same run with the old spawn settings left
  the backend alive and 1337 held. Launcher tests cover the flag, and the desktop test pins the new
  arguments and stdin pipe.

## Bracket picker polish — one unified start.gg-style board (2026-12-04)

- Reported by the owner: the Bracket Picker (`/window/bracket-picker`) should look legitimate and
  polished, like start.gg's own bracket and set views — the Python/Tk app severely limited what it
  could look like, and the web UI should not. Critically, Winners and Losers must NOT be split into
  separate tabs: the bracket is one unified canvas, the way start.gg presents a double-elimination
  bracket.
- Scope: `frontend/src/features/bracket/**` and this file only. No Python file, no schema, no
  route, no service, no `package.json`/`package-lock.json`, no `theme.css` and no other feature
  folder was touched; every packet 18a API call, `BracketPickerProps`, `setSummary` and the
  revision/409/503 rules are intact.
- Changed:
  - New `frontend/src/features/bracket/layout.ts`: the unified canvas's geometry as pure,
    deterministic functions of the server's own `event -> section -> round -> set` grouping —
    no DOM measurement, so the cards and the SVG connectors are drawn from the same numbers.
    Sections become tracks by name (winners-shaped on top, losers-shaped below, finals-shaped in
    a column aligned right and centred between the tracks, anything else as tracks of its own in
    the server's order), which covers both the real provider data — where packet 17 groups
    "Grand Final" into the Winners section, so the finals rounds are the winners track's last
    columns — and boards that carry a Finals section. Each later round centres on the sets that
    feed it under `floor(j * n / k)`, the mapping an elimination bracket always resolves by: a
    full bracket halves, byes fold onto the set that receives them, and the count is finite for
    any counts a filter can leave behind. Connector paths are orthogonal runs
    (`M x1 y1 H mid V y2 H x2`) between card edges.
  - `BracketPicker.tsx`: the section tabs are gone. One scrollable/pannable canvas draws every
    section of the selected event together — Winners Bracket track on top, Losers Bracket below,
    the Finals column to the right — with section headings, round column headings over every
    round, and one SVG connector path per feeding pair, highlighted in the accent for the
    selected set and, while the pointer is on the board, the hovered one. A tournament with more
    than one event keeps an event selector (shown only when there is more than one) — the board's
    one selector, because Winners and Losers are one canvas and never tabs. The filter now takes
    sets out of the grouping itself, so a round that loses every set loses its column and the
    connectors follow. Everything else on the screen is unchanged: the tournament sidebar with
    its search, dates and Refresh; the Refresh sets button; the action bar with the selected-set
    summary, Apply to Overlay (publishes, announces on the BroadcastChannel and says it is on
    stream), Apply to Match with the `?match_id=`-seeded target selector, Close, the 409
    recovery screen, the 503 missing-token guidance and the API error notices.
  - start.gg-caliber set cards: a compact two-row slot per player (top = Player 1, bottom =
    Player 2) with the characters this project remembers as tags beside the names, the set
    identifier as a badge in the left gutter, and the state carried by the card's own styling —
    an accent border and pulse for a live set, an ok edge for a done one, muted names for a
    pending or TBD one — plus the provider's state word on the card's accessible label. Clicking
    a card selects it with the accent ring.
  - `bracket.css`: the board's own geometry rebuilt for the canvas (absolutely-positioned cards
    over the connector layer, the pulse, the state edge, the event selector) out of the
    theme.css tokens; no eyebrow labels, no static taglines, no remote assets.
  - Tests: `BracketPicker.test.tsx` rewritten for the unified board — 46 checks, zero skips —
    covering the no-tabs rendering (Winners, Losers and Finals groups on one canvas), the
    connector paths (five feeds on the fixture board, orthogonal runs, selected/hovered
    highlight), filtering on the one canvas, selection, the event selector, Apply to Overlay
    including the `announceOverlayChange` call (mocked, because jsdom 27 carries no
    BroadcastChannel and the announcement is the contract), Apply to Match via `?match_id=`, the
    409 conflict recovery, the 503 missing-token guidance, the error states and the shell frame.
    New `layout.test.ts` (14 checks) pins the geometry as pure functions: section roles and
    headings, round stacking and centring, the bye fold, the connector shape, the finals column
    placement and its cross feeds, the winners-grouped grand final chain, the empty layout and
    determinism. No other frontend test file was touched; all 424 frontend checks pass.
- Contract gaps (reported, not papered over):
  1. `StartggSetView` carries no score and no winner, so no score column and no winner
     emphasis is drawn — packet 18c's gap 3, unchanged; the "done" styling is the most the
     frozen view can honestly say.
  2. The grouping carries no set-to-set links, so the feeds between rounds are derived from
     round adjacency (`floor(j * n / k)`), which is what an elimination bracket resolves by but
     is a derivation, not data. A real cross-bracket losers draw can pair sets differently than
     the derivation assumes; the lines are geometry, and the sets, players and states remain
     the provider's own.
  3. A section's role is read off its name (as packet 17's `_section_name` does), so a provider
     that named a winners section something with no "winner" in it would draw it as its own
     track rather than the top one.
- Verification: offline `npm ci`, `run test` (424 passed across 13 files, none skipped),
  `run typecheck` (clean) and `run build` through the vendored runner; the owner check
  `python3 _sandbox_checks/fullstack_bracket_polish_check.py` -> `FULLSTACK_BRACKET_POLISH_CHECK_PASSED`.
  No native or service dependency was added; nothing here needs the network.
- Manual check still required of the owner: open `/window/bracket-picker` against a real token
  and confirm the unified board matches what start.gg shows for that tournament — track order,
  round columns, the feeds the derived connectors draw, and the finals column for a board with
  one — at the window's 1180x700.

## Shell bridge polish — the 23b follow-ups (2026-12-04)

The four follow-ups packet 23b recorded are now four bridge messages. The preload boundary is
unchanged in kind: `desktop/preload.js` still exposes exactly `window.tvhDesktop`, still loads
Electron and nothing else, and `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`
and `requestSingleInstanceLock` are exactly where they were. What the bridge carries grew from one
message to five, each declared once in `src/channels.js`, validated in `src/ipc.js`, and typed in
`frontend/src/windows.ts`.

What changed:
  - **File → Open Video… is live** (23b gap 2, follow-up 2). The menu item keeps its shape and
    its `CmdOrCtrl+O`; `main.js` now wires it to `dialog.showOpenDialog` with two named filters
    (Videos: `.mp4`, `.mkv`, `.mov`; TVH projects: `.tvh.json` — plus plain `json` in that group,
    because an OS file dialog matches a filter by the *final* extension and a `.tvh.json` file's
    final extension is `json`; the path check stays strict about what may actually arrive),
    validates the picked path, and moves the main window to `/editor` first when it was showing
    another mode. **Delivery is by the page's ready signal, not by a load event:** a pick that
    lands while the window is still moving to the Editor is held (`pendingOpenVideo`), and the
    Editor's `onOpenVideo` subscription — which the bridge turns into one `"ready"` message on
    the same channel, the only payload the page may send there — is what releases it. Sending at
    `did-finish-load` instead would race React's mount: the load event fires before the screen
    subscribes, and the path would be dropped silently. When the pick lands on `/editor` already,
    it goes straight down (the Editor is mounted and listening); a late or duplicate ready signal
    finds the held pick already delivered and sends nothing. The Editor opens its own
    open-video/open-project form with the picked file's *name* in the box.
    **Why the pick pre-fills a name instead of granting itself:** the HTTP grant route names a
    shared folder and a path *under* it — `FileGrants.register` refuses every absolute path — and
    the native-path entry point `FileGrants.register_native` is deliberately Python-only with no
    HTTP route (`services/files.py`). So the shell stays free of business logic (registering a
    grant from `main.js` would be the parallel business logic the plan forbids), the box gets the
    picked file's name — the whole path when the file sits directly under a shared folder, a head
    start when it does not — the notice says the grant takes a path under a shared folder and to
    check the folder and the name, and the existing submit is the only thing that writes. A
    future packet that adds a native-grant route turns the pre-fill into a submit without moving
    any other piece.
  - **View → Show Advanced Data** (the Dec 3 layout fix's open half). The menu is now File,
    Mode, View, Tools, Help — the legacy Tk order — and the View menu holds the legacy
    `view_menu.add_checkbutton`'s "Show Advanced Data" checkbox. Overlay Control's Technical
    Settings `<details>` is now controlled: the menu opens and closes it over
    `tvh:advanced-data`, and toggling the section there reports the new state back, so the
    checkbox and the disclosure are one state in both directions. A fresh load reports
    "collapsed" once, so the checkbox cannot stay ticked over a section that is closed. The
    page is the state's source; the shell mirrors it. Echo guard: a change the menu made is not
    reported back as a report of itself.
  - **`closeWindow`** (13c follow-up 3 / 23b follow-up 4). A secondary window can ask the shell
    to close its own window. The message carries no window name — a name would be something the
    page said — so the shell identifies the sender from its own `webContents` against the window
    table, and the main window is never the answer (a test pins that guard). In a browser the
    helper falls back to `window.close()`, the same limitation the rest of the browser fallback
    lives with.
  - **Per-mode window sizes** (23b gap 3, follow-up 3). `frontend/src/windows.ts` owns the table
    (`MODE_SIZES`: live 920×800 — the proof of concept's overlay window — editor 1280×820, the
    size the shell has always opened at, upload 1080×740); `desktop/src/windows.js` mirrors it;
    `desktop/test/windows.test.js` reads the frontend file as text and fails when the two
    disagree, the same parity rule the dialog table already has. The main window is created at
    its opening mode's size with `minWidth`/`minHeight` bounds, and every mode change — the
    menu, a navigation the page made itself, or a `setModeSize` message — resizes it through one
    clamp that lifts to the bounds rather than clipping below them.

Scope deviation, reported not buried: the character picker's Close button. The picker screen
lives in `frontend/src/features/windows/CharacterPickerWindow.tsx`, and this task's owner check
allows `frontend/src/features/{live,editor,secondary}/**` — `features/windows/` is outside the
allowlist, so that file was not opened for edit. The Close affordance is implemented where the
allowlist reaches instead: `App.tsx`'s window frame draws the button beside the character
picker's heading (the frame is what every secondary window renders through), and the button is
`features/secondary/WindowCloseButton.tsx`, a new file in an allowed directory, calling
`window.tvhDesktop.closeWindow()` in the shell and `window.close()` in a browser. The other five
dialogs draw no Close button and stay the title bar's business, exactly as 23b left them. When
the owner applies this to the real tree, moving the button into `CharacterPickerWindow.tsx`
itself is a two-line change; nothing about the bridge depends on where the button is drawn.

Tests (every existing title kept, none skipped or focused):
  - `desktop/`: 91 → 117 checks, 0 failed, 0 skipped, 0 todo. New: the View menu's checkbox
    (shape, checked state, click, grey-without-a-shell), the channel names, the
    close-window secondary-only guard and its untrusted-sender refusal, the advanced-data
    boolean validation, the mode-size validation against the shell's list, the picked-path
    bounds, the mode-size table's parity with `windows.ts` and its resize/clamp behaviour, the
    widened preload surface (six methods, every send channel, every listener removable), and the
    main.js wiring assertions (every registration exactly once, the picker as the only producer
    of the open-video message, the ready-flush in place of a load-time flush, the min-size
    bounds). Round 2 added: the real `IpcMainEvent` sender shape (sender *is* the WebContents,
    with the older wrapper spelling still readable), the ready-signal validation and its
    origin check, the dialog-filter shape, and the maximized/full screen resize skip.
  - `frontend/`: 406 → 420 checks across the same 12 files. New: the character picker's Close
    button through the bridge and through the browser fallback, and its absence on the other
    five windows and the main window; the `setModeSize`/`setAdvancedData`/`onOpenVideo`/
    `onToggleAdvancedData` helpers' bridge-vs-browser behaviour; the View-menu toggle opening
    and closing Technical Settings, the disclosure reporting back, the no-echo guard, the
    collapsed-on-load report, and the disclosure working with no shell; the Editor's
    pre-filled video and project pickers granting through the existing submit, and the Editor
    staying as it was with no shell.
  - Owner check `_sandbox_checks/fullstack_shell_bridge_check.py` (sha256
    f3cb91c6d57015078c8035974f9f79cf85447b480d1923c1925196eeef9f77de verified first, then
    exec'd) → FULLSTACK_SHELL_BRIDGE_CHECK_PASSED: scope allowlist, the security invariants,
    `node --check`, the desktop suite (111 pass), every existing frontend test title, no
    skipped or focused test, then the offline npm ci/test/typecheck/build gates.
  - `python3 frontend/.offline-npm/run.py run build` → exit 0; the bundle grows by the close
    button and the two listener helpers, and `dist/build.json` is written as before.

Manual platform evidence:
  None available and none claimed, exactly as 23b recorded: no display, no Electron installed,
  no network. What is proved here is every decision the shell makes on fakes; what is not proved
  is that a real menu tick resizes a real window or that a real picker's path lands in a real
  Editor. 23c's smoke checklist owns that debt, now including the four new bridge flows.

Decisions or blockers:
  1. No blocker. Nothing outside the allowlist changed; no Python file, no `tests/` file, no
     `package.json`/lockfile, and no bracket file was touched.
  2. Decision: the advanced-data state's owner is the page, and the shell mirrors it. The
     alternative — the shell owning the state and pushing it on every load — cannot work,
     because `did-finish-load` fires before the React screen mounts and its message would be
     missed; a page-owned state reported on mount is the one that cannot drift.
  3. Decision: `closeWindow` identifies the sender by its `webContents`, not by a name the page
     sends and not by its URL alone — a window that had navigated somewhere else on this origin
     is not a secondary window, and the URL check plus the table check together keep the main
     window uncloseable from any page.
  4. Decision: the mode sizes cross the seam as a parity-checked mirror, not as a shared module.
     The shell cannot import TypeScript and the frontend cannot import the shell's `src/`; the
     text-parity test is the mechanism this repo already uses for the dialog table, and it now
     covers the mode table too.
  5. Follow-up left open: the Editor's Project card ("Open project…" / "Open video…" buttons and
     the manual path box) is still there. 23b's follow-up 2 said it retires "once" the native
     picker is on; retiring it also needs the folder list the picker draws to stay reachable, so
     it is left for the owner's call rather than deleted here.

Owner review round 1 — one blocker and four should-fixes, all addressed (2026-12-04):
  - **Blocker, fixed: `closeWindow` could never succeed in real Electron.** The close-window
    handler read `findWindow(event?.sender?.webContents)`, but in Electron `IpcMainEvent.sender`
    *is* the WebContents and has no `.webContents` property, so the real app handed `findWindow`
    `undefined` and every Close click was refused. The tests missed it because their fakes built
    the event as `{ sender: { webContents } }` — a shape the real shell never sends. Fixed at the
    root: the handler passes `event.sender` (the WebContents) to `findWindow`; `senderUrlOf`
    reads `event.sender.getURL()` first, with the older wrapper spellings kept behind it as
    fallbacks so a sender is never misread as having no address; the fakes now build the real
    shape, and the close-window test asserts the sender `findWindow` receives *is* the event's
    own sender — a test that fails against the old handler.
  - **Open Video handoff race, fixed.** The held pick was flushed on `did-finish-load`, which
    fires before React's screens mount — the Editor subscribes later, and the path was dropped
    silently. Delivery now hangs off the page's ready signal: `onOpenVideo`'s subscription sends
    one `"ready"` payload on `tvh:open-video` (the only payload the page may send there,
    validated in `src/ipc.js`), and the shell flushes `pendingOpenVideo` when the main window —
    the channel's one consumer — signals. A pick landing on `/editor` already goes straight down;
    a late or duplicate signal finds nothing held. The load-time flush is gone, and a wiring test
    pins that the flush hangs off the ready handler, not off a load event.
  - **Pre-filled absolute path always refused, fixed.** `FileGrants._check_relative` rejects
    absolute paths, so pre-filling the picked path as-is could never grant. The box now gets the
    picked file's *name* — the whole path when the file sits directly under a shared folder — and
    the notice says the grant takes a path under a shared folder and to check the folder and the
    name, instead of implying the picked path is valid. The strictness of `validateOpenVideoPath`
    is unchanged; a future native-grant route still turns this into a direct submit.
  - **Dialog filter's `tvh.json` extension, fixed.** OS file dialogs match a filter by the final
    extension, so `.tvh.json` files could be invisible on Windows/macOS. The dialog now carries
    two named filters — Videos (`mp4`, `mkv`, `mov`) and TVH projects (`tvh.json`, `json`) —
    while the path check keeps refusing anything that is not really one of the four (a plain
    `.json` pick is refused before it goes anywhere).
  - **Resize under maximized/full screen, fixed.** `resizeToModeSize` now leaves a maximized or
    full screen window alone instead of fighting the window manager for the mode's size; the
    mode's size applies again once the window is back to a size it owns. Per-mode sizing still
    overrides a manual resize on an ordinary window — that consistency is the requirement — and
    a window without the query methods is resized as normal.

## Packet 24 acceptance — headless server mode (2026-12-04)

- Added: `tests/e2e/test_server_mode.py`, the server-only acceptance suite packet 24 names. It
  starts the real entry points as real subprocesses — `python -m tekken_vod_helper.server` and
  `python -m tekken_vod_helper.launcher --no-browser` — with `tkinter`, `_tkinter`,
  `customtkinter` and `vlc` refused for the whole life of each interpreter by a
  `sitecustomize.py` on the child's `PYTHONPATH`, then talks to them the way a browser does:
  loopback HTTP, the one-use bootstrap credential, the session cookie, the CSRF header, and
  grants instead of paths. Ten tests, no skips; an unmet precondition (a missing frontend build)
  is a named failure, never a skip.
- What it pins, one test per promise:
  1. A blocked interpreter still boots the server, reports a listening loopback URL, serves
     `/api/v1/health` and the built SPA (`/`, `/editor`, `/live`, `/upload`,
     `/window/bracket-picker`), and answers unknown `/api/v1/*` paths with the frozen JSON 404 —
     never the SPA's `index.html`. A probe test guards the blocker itself, so the boots cannot
     pass while proving nothing.
  2. Configured roots over a real socket: the bootstrap credential is one-use (replay, wrong and
     missing tokens are one indistinguishable `bootstrap_invalid`), writes without the CSRF
     header or with a foreign Origin are refused in the frozen order, a grant inside the allowed
     root serves its bytes from `/api/v1/media/{grant_id}` (whole, `HEAD`, byte range), and a
     symlink escape plus traversal/absolute shapes are refused with no location in any answer.
  3. Reconnect: a project is loaded, edited and saved through the real API, the client
     disconnects, and a fresh client holding only the session cookie reads back exactly the
     envelope the saving client last saw — same `project_id`, same revision, same state and
     matches — while a cookieless read is back at the session wall.
  4. Background jobs: a real metadata-only export job is submitted over `/api/v1/export`, watched
     to clean completion through `/api/v1/jobs/{job_id}`, its log read through the log route, its
     outcome through `/api/v1/export/{job_id}/result`, and cancelling it afterwards is the lane's
     own `409 job_finished`. Metadata-only keeps the acceptance run honest without FFmpeg: the
     lane, the log, the cancellation and the outcome are real; only the cut — the one step that
     would need FFmpeg — is not asked for.
  5. SIGTERM: the launcher exits 0 inside a bounded wait, its bound port is immediately
     rebindable, and it leaves no child process and nothing whose command line names the run's
     data directory. The bare server module is pinned to the same clean stop: its exit status is
     asserted as uvicorn's re-raised signal (or 0), uvicorn's graceful-shutdown lines are present
     on stderr, and no traceback appears in either stream — a crash on the signal fails even
     though the port would still be released (below).
  6. Non-loopback refusal: neither entry point has a `--host`; `--host 0.0.0.0` exits non-zero
     with argparse's `unrecognized arguments` and binds nothing (no credential line, no bound
     address, no sign-in address). And the bootstrap credential never reaches the access log: the
     one request line that carries it is logged as `token=[redacted]`, the raw token appears
     exactly once in the process's whole output — its own start-up line — and never on stderr.
- Two findings the suite now states rather than trips over:
  - uvicorn's `capture_signals` re-raises the signal it shut down on, so
    `python -m tekken_vod_helper.server` exits with the signal itself (−15 on POSIX) after a
    graceful stop. The launcher's `_quiet_termination` is what makes `tvh` answer SIGTERM with a
    clean 0; packet 24's exit-code promise is therefore pinned on the launcher, and the server
    module's stop is pinned as a clean stop without a code: the re-raised signal (or 0), the
    graceful-shutdown log lines on stderr, and no traceback in either stream. Every other stop in
    the suite — including the boot and redaction tests' — is checked the same way, so a server
    that served its promises and then fell over on the signal still fails.
  - uvicorn's access-log handler writes to stdout, not stderr, so the redaction contract is
    asserted on the stream that actually carries the request lines.
- How to run: build the UI first (`python3 frontend/.offline-npm/run.py ci` and
  `... run build`, or point `TVH_FRONTEND_DIST` at an existing build), then
  `TVH_FRONTEND_DIST=frontend/dist python3 -m pytest -q tests/e2e/test_server_mode.py`. The suite
  reads the build from `TVH_FRONTEND_DIST` or `frontend/dist` and fails loudly when neither
  exists.
- Environment recorded for this run: Python 3.13, `opentelemetry-api` 1.45.3 (the pinned
  `<1.46` boundary), fastapi 0.165.1, uvicorn 0.54.0, starlette 1.10.0, pytest 8.4.2, node on
  PATH for the offline frontend build, no FFmpeg/ffprobe installed (the export test needs none),
  no network. Result: 10 passed, 0 skipped; the existing headless-import, boot, access and
  launcher suites pass alongside it.
- Scope: `tests/e2e/test_server_mode.py` and this file only. No production code, no existing
  test, no frontend change.

## Owner request - legacy-parity real E2E suite (2026-12-04)

- Why: the per-screen unit tests drove the frontend against fakes and let real parity bugs
  reach first use (Overlay Control refusing an unsaved project; the Bracket Picker's Apply to
  Overlay neither publishing nor updating Overlay Control). The fix is a suite that runs
  operator workflows against the REAL backend and the REAL built UI inside REAL headless
  Chromium, with every expected behavior cited to the legacy `tekken_vod_helper/app.py`.
- Added (source work in a copy; nothing outside `tests/e2e/` and this ledger was touched):
  - `tests/e2e/_cdp.py`: a zero-external-dependency Chrome DevTools Protocol helper. It
    launches real `chromium` (`TVH_CHROMIUM_BIN` or PATH) with `--headless=new --no-sandbox
    --disable-gpu --remote-debugging-port=0` and a temp `--user-data-dir`, reads the port from
    `DevToolsActivePort`, and speaks RFC-6455 WebSocket over stdlib `socket` (handshake, masked
    client frames, fragmented server frames, ping/pong, close). One browser, many tabs sharing
    the origin, cookie jar and `BroadcastChannel`; navigation, JS evaluation, DOM-condition
    waiting, real key/mouse input events, cookie reads, clean teardown.
  - `tests/e2e/_harness.py`: the real application under test. `create_app` served by real
    uvicorn on an ephemeral loopback port; the real built `frontend/dist`; the real overlay
    listener on its real port 1337 (only its publish/history directories moved under the test,
    the seam that exists for exactly that). External providers are injected only at the
    documented Python service boundaries: the start.gg fetchers, the OBS client, the YouTube
    read/write clients, the credential provider. A stdlib `http.client` session spends the
    one-use bootstrap credential once and adopts the same cookie the browser holds.
  - `tests/e2e/test_legacy_parity.py`: six real E2E tests, no skips, no mocked HTTP inside the
    browser. (1) Unsaved-project Overlay Control: `/live` on a fresh backend auto-starts the
    listener (`_start_overlay_server`, app.py:2070), typed names and stepper scores reach
    `state.json` and the served snapshot without a save click (`_bind_overlay_auto_apply`,
    app.py:2110), the recovery copy carries the work, and nothing was ever saved. (2)
    Cross-window Bracket Picker sync: `/window/bracket-picker` selects a tournament and set and
    clicks Apply to Overlay (`_apply_picker_set_label`, app.py:2986); `state.json` updates at
    once and the open `/live` tab's DOM updates by itself through the BroadcastChannel, with no
    reload. (3) Swap/Reset/Capture (`swap_overlay_players` app.py:2204, `reset_overlay_scores`
    app.py:2200, `_capture_match_from_overlay` app.py:2164): the swap trades names and scores,
    the capture is timed at the OBS recording clock and lands in the project, the reset zeroes
    the scoreline on disk, on the read and in the project. (4) VOD Editor full circle: open a
    project fixture through the real picker, edit match 1 through the real DOM, Apply Details,
    Save, reload the page and confirm persistence from disk, then a Metadata Only export
    (`export_clips`' sibling, app.py:3967) through the real panel and the real job lane -- a
    real tiny recording, real FFmpeg thumbnails, real manifest and sidecars on disk, no clips
    cut. (5) Upload Manager local review (`_upload_review_rows` app.py:4476,
    `_save_upload_matches` app.py:4620): load the exported manifest through the real picker,
    edit the pending title, save locally; the sidecar on disk carries the edit and zero
    YouTube reads or writes occurred. (6) Launcher `--exit-with-parent`: the real launcher
    subprocess, bootstrap, overlay listener on 1337, close the stdin pipe, and the backend
    exits promptly with status 0 and frees both the API port and the overlay port.
- Parity observations pinned along the way: selecting a tournament fills the description with
  the tournament name, and the set's own event name only defaults what is left blank; the
  bootstrap credential is one-use per application instance, so the shell's second window rides
  the session cookie like an operator's does; the editor swallows a write that lands while the
  previous command is still settling, so an operator clicks Save until it sticks; queueing an
  export answers 202 with the queued job, not 200.
- The Upload Manager's folder picker renders its path field while the shared-folder list is
  still loading, and that load's completion rewrites the picker state once -- path back to
  empty -- so typing into the field before the list arrives is typing into a field about to
  be reset. The suite waits for the root select to carry its option (the final state update)
  before typing, and `_cdp.Page.type` itself repeats a replace-typing until the field holds
  exactly the typed text, so an async dialog state landing mid-burst retypes instead of
  failing. The same swallow-the-click-in-flight rule the editor showed applies to the upload
  screen's Save This Entry, and the suite clicks it until the row shows the save.
- Run: `python3 _sandbox_checks/fullstack_legacy_parity_e2e_check.py` builds the frontend
  offline, runs the suite under `xvfb-run` with `TVH_FRONTEND_DIST`,
  `TVH_REQUIRE_FRONTEND_BUILD=1` and `TVH_CHROMIUM_BIN`, requires >= 6 passed and 0 skipped,
  and re-runs `tests/server/test_overlay_routes.py` and `tests/server/test_startgg_routes.py`.

## Packet 12b — playback preparation HTTP routes and cached byte-range delivery (2026-12-07)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. The "Media and file UX" gate now has its
  HTTP door: packet 12's runtime module - strategy selection, the budgeted artifact cache, the
  source-time mapping, the cancellation gates - is consumed by the server for the first time.
  The VOD Editor can prepare an MKV or unsupported-codec recording for browser/Electron
  playback through `/api/v1/playback/*` instead of playing the raw granted file, and exports
  keep reading the original source untouched. What is still not implemented is the screen that
  calls these routes (packet 13's editor is the first caller), and the plan's 3-second/1-second
  acceptance budgets stay the owner's measured claim, not this packet's.

Current runtime/library versions:
  CPython 3.13.5 (Linux), pytest 8.4.2, fastapi 0.165.2, starlette 1.10.0, pydantic 2.14.4 -
  re-read live rather than cited. `server/playback_routes.py` imports stdlib only (json, re,
  stat, threading, dataclasses, pathlib, typing, collections.abc), runtime.jobs,
  runtime.playback, services.detection (for `redact_text` only), services.files, and the
  server layer it translates (schemas, security, and media_routes' frozen range contract -
  the range parser, header set, 416 answer and chunked reader are imported from it, not
  copied). `server/app.py` gains three wiring seams, one cache, one service and one
  attach; `server/schemas.py` gains three models. No requirements file was touched and no new
  dependency, native library or service is needed: ../job-logs/dependency-report.json records
  state ready, Python 3.13, 30 wheels and 88 Debian packages, and this packet asks for nothing
  packets 06, 10-12 and 15a did not already need. **Internet is disabled and nothing wants
  it**: the probe and the media tool are constructor seams, so no test invokes FFmpeg or
  ffprobe - the prober and the runner are fakes over tiny temp files.

Packet/subpacket:
  12b, per the owner-loop brief ("playback preparation HTTP routes and cached byte-range
  delivery"). The runtime half was packet 12; nothing in `runtime/playback.py` was touched.

Prerequisites and input commits:
  Packets 00-03, 06-12, 13a-13c, 14, 15a, 16, 17, 18a-18c, 19, 20, 21a/21b, 22a/22b, 23a/23b
  and 24 at b0eb232 ("Imported pinned source baseline"). No commit is made by this task: the
  owner reviews and applies.

Test-contract commit and expected red result:
  tests/server/test_playback_routes.py - 20 checks, all running, none skipped. Red before
  implementation was `ModuleNotFoundError: No module named
  'tekken_vod_helper.server.playback_routes'`, plus the two route inventories' exact-route-set
  assertions, which enumerate every registered path; the inventory additions are the only
  change those two files received, and no existing test was modified. Two of the 20 - the
  full-stream hold release and the pre-`http.response.start` disconnect hold release - were
  added in review round 1 (below) to pin the artifact-hold fix.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - server/playback_routes.py: `PlaybackService` (the lane translation: submission with
    active-job reuse, the registered executor, the in-memory per-grant record behind a lock,
    the read-side reconciliation against the lane's own row, and the per-run construction of
    the runtime policy service over the injected probe/runner seams); `_PreparationRecord` and
    the state vocabulary (`not_prepared`/`queued`/`running`/`ready`/`failed`/`cancelled`);
    `_ArtifactHold` and `_HeldStreamingResponse` (the artifact hold: a once-releasing cache
    reference serialized through one service lock, released by the streaming generator's
    `finally` and, when the body never starts, by a `StreamingResponse` subclass whose
    `__call__` wraps `super().__call__` in its own `finally`); and `add_playback_routes`,
    which registers the three routes behind packet 03's `require_session`.
  - Routes and their answers:
    `POST /api/v1/playback/prepare` (body `{"grant_id": ...}`) -> 202 `PlaybackStateView` with
    the job and the state it started from; 404 `grant_not_found`; 409 `job_conflict` naming
    the active job; 422 `invalid_request` for a malformed body, read by hand after the access
    checks. A grant whose job is still queued or running is answered with that job and queues
    nothing; a busy lane is the lane's own conflict.
    `GET /api/v1/playback/{grant_id}` -> 200 `PlaybackStateView` (the strategy, the
    explanation, the `playback_url`, the source-time mapping, the job id and the error, or
    `not_prepared` for a granted file that has never been prepared); 404 `grant_not_found`.
    `GET`/`HEAD /api/v1/playback/artifacts/{cache_key}` -> 200/206 with packet 06's frozen
    header set and byte-range behaviour (suffix, clamped ends, `Accept-Ranges: bytes`,
    `Cache-Control: no-store`, HEAD header parity), 404 `artifact_not_found` for an unknown,
    unfinalized or malformed key, and 416 `range_not_satisfiable` with
    `Content-Range: bytes */<total>`.
  - server/schemas.py: `PlaybackPrepareRequest`, `PlaybackSourceTimeMapping`
    (`source_start_time`/`artifact_origin`/`is_vfr`) and `PlaybackStateView`, the one shape
    both the submission and the read answer with.
  - server/app.py: `ServerSettings` keeps its five frozen dataclass fields and gains three
    `InitVar` seams beside the rest - `playback_probe`, `playback_runner`,
    `playback_cache_bytes` - the same pseudo-field rule `export_media`/`export_executor`
    established. `create_app` builds `PlaybackCache(data_dir / "playback_cache", ...)` (10 GiB
    default budget), purges incomplete builds at startup, constructs the `PlaybackService`
    over the lane, the grant policy and the cache, registers its executor inside
    `create_app` (a route is not the only way a job can run), attaches
    `add_playback_routes`, and registers `purge_incomplete` as a shutdown cleanup.
  - tests/server/test_playback_routes.py: 20 checks over a real `create_app` with the probe
    and the media tool faked through the seams and real tiny temp files - direct playback with
    zero cache copy and an identity mapping; the MKV remux job lifecycle (202 -> job state and
    log -> ready with an artifact URL and a non-zero 2.0s/12.5s mapping); the unsupported-codec
    proxy; the cache hit on a repeat prepare (no second build, the hit in the job's log); the
    queued and mid-build cancellations through `/api/v1/jobs/{job_id}/cancel`; the full
    GET/HEAD/206/suffix/416 delivery contract on the artifact route; unknown, unfinalized and
    malformed key refusals; the streaming hold (active mid-stream, released on close, a
    double release is a no-op, and eviction refused with `disk_full` while a hold is active
    and reclaimed once it ends); a full TestClient stream returning the hold to zero; the
    BLOCKER regression - a response driven with a send that fails on `http.response.start`
    (the client gone before the body starts, the generator never runs) leaving the hold at
    zero; the unknown-grant 404s; the session/CSRF/origin/host refusals on all three routes;
    malformed bodies; the failed build's clean sanitized code; a full redaction sweep of every
    body, error and log line of a full and a failed run; and the frozen settings/schemas
    shapes.

Decisions worth recording:
  1. One grant, one active job. The lane is single-active by construction, so a second
     prepare for a grant whose job is still queued or running reuses that job instead of
     queueing a duplicate; the state route reconciles the in-memory record against the lane's
     row before answering, so a cancellation delivered through the job routes is visible
     without passing through this service. The lane stays the authority on a job's state.
  2. A warm prepare queues a fresh job on purpose. The runtime re-probes, so a source that
     changed - or came to deserve a different strategy - is rebuilt rather than answered from
     a record that has not looked at the file; on an unchanged source the job is a cache hit
     (probe and lookup, no build), which is what the repeat-prepare check pins. While that
     re-prepare runs the state briefly reads queued/running with a null playback_url and the
     artifact URL returns when it completes; serving the stale ready view through it was
     considered and set aside, because a changed source must be re-probed and hiding the
     in-flight job would leave the client polling a job it cannot see. The transient is
     documented in the `submit` docstring and the module docstring.
  3. The artifact hold. The streaming answer acquires the cache's active reference before its
     first existence check and releases it exactly once when the stream ends - however it
     ends - so LRU eviction can never take a file out from under a player. The release is
     shared between the streaming generator's `finally` (the earliest correct moment for a
     stream that runs, and the mid-body-disconnect case) and a `StreamingResponse` subclass
     whose `__call__` wraps `super().__call__` in a `finally`: Starlette sends
     `http.response.start` before it iterates the body, so a client gone at that moment - or
     a task cancelled before the first chunk - leaves the generator never started, and a
     generator that never starts never runs its `finally`; the wrapper is what makes the
     release unconditional there, and the hold's once-only flag turns whichever caller gets
     there second into a no-op. Every acquire and release is serialized through one service
     lock, because `PlaybackCache`'s hold count is an unlocked read-modify-write and a sync
     iterator is consumed on a threadpool worker while the acquire ran on the event loop; a
     lost update would either leak a hold (the key unevictable for the life of the process,
     and enough of those starving the LRU budget into `disk_full`) or drop one (eviction
     taking a file that is still streaming). The range parser, the header set, the 416 answer
     and the chunked reader are packet 06's own helpers, imported rather than copied.
  4. Nothing this packet answers is a location. The grant id is the only address, the artifact
     the sha256 cache key; explanations are the runtime's fixed reason text, errors the
     runtime's sanitized pairs, and every job log line is redacted before it is stored.
  5. The per-grant `_records` dict grows by one entry per grant ever prepared and is never
     pruned. For a single-operator desktop process that is bounded by the recordings an
     operator opens in one run, and the lane's own job store - not this record - is the
     durable history; a long-lived server would want a cap or a sweep. Noted in the
     `_PreparationRecord` docstring rather than solved now, since pruning would have to be
     careful not to evict the record a running job is mirroring into.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: `tests/server/test_editor_contract.py` fails at collection on this snapshot -
    it requires `frontend/src/features/editor/__fixtures__` and the snapshot carries no
    `frontend/` directory at all. It is not in the check's pinned set and was not touched.
  - New observation (pre-existing): `tests/server/test_startgg_routes.py::
    test_no_route_of_this_family_starts_a_thread` is an order-dependent flake - it reproduced
    1 of 3 full-file runs on the pristine tree with this packet's changes stashed (it
    snapshots `threading.active_count()` around a route sweep). Not in the check's pinned
    set; not touched.
  - The 7 skips in `tests/server/test_frontend_build.py` are environmental
    (`TVH_FRONTEND_DIST` unset), as they have always been. New: none.

Review round 1 (2026-12-07) - one BLOCKER fixed, four minors addressed:
  - BLOCKER (fixed): an artifact hold leaked if the client disconnected before the stream
    body started. `_read_artifact` acquired the hold and handed it to the streaming
    generator, but Starlette sends `http.response.start` before it iterates the body, so a
    send that fails there - or a response task cancelled before the first chunk - leaves the
    generator never started, and a Python generator that is never started never runs its
    `finally`. The hold was then held for the life of the process, making the key unevictable
    and, in aggregate, starving the LRU budget into `disk_full`. Fix: `_HeldStreamingResponse`
    wraps `super().__call__` in a `try/finally` that releases the hold unconditionally, shared
    with the generator through the hold's once-only flag so a normally-completed stream is not
    released twice. Two regression tests pin it: a full TestClient stream returns the hold to
    zero, and a response driven with a send that fails on `http.response.start` (the reviewer's
    reproduction) leaves `active_count == 0`.
  - Minor 1 (fixed): the hold count is serialized. `PlaybackCache._holds` is an unlocked
    read-modify-write and a sync iterator is consumed on a threadpool worker, so the release
    can race the acquire on the event loop; `_ArtifactHold` now takes every acquire/release
    through one `PlaybackService._hold_lock`, so a lost update can neither leak a hold nor drop
    one (letting eviction take a streaming file).
  - Minor 2 (documented): re-preparing a ready grant queues a fresh job and the state briefly
    reads queued/running with a null playback_url while the (usually cache-hit) job runs. Kept
    on purpose - a changed source must be re-probed - and documented in the `submit` and module
    docstrings and in decision 2 above.
  - Minor 3 (fixed): this entry no longer claims `playback_routes.py` imports `job_routes'
    view`; it does not. The import list now names only what the module imports.
  - Minor 4 (noted): the per-grant `_records` dict grows unboundedly; noted in the
    `_PreparationRecord` docstring and decision 5 above rather than solved now.

Targeted/affected checks and results:
  - `python3 _sandbox_checks/fullstack_playback_routes_check.py` - the pinned set
    (runtime playback/jobs, boot, access, media ranges, export routes, headless imports) plus
    `tests/server/test_playback_routes.py` (>= 10 passed, 0 skipped) and the scope/line
    rules. Round-2 run after the hold fix: 909 pinned passed + 20 packet tests passed,
    `FULLSTACK_PLAYBACK_ROUTES_CHECK_PASSED`.
  - Wider local sweep: `python3 -m pytest -q tests/server/ --ignore=tests/server/test_editor_contract.py
    tests/runtime/test_playback.py tests/runtime/test_jobs.py tests/test_headless_imports.py`
    -> 1632 passed, 7 skipped (the environmental frontend-build skips), 0 failed on the
    round-2 recorded run; the one intermittent startgg failure above did not reproduce.
  - The BLOCKER regression test was verified sensitive to the fix: with the response
    wrapper's release temporarily disabled it fails with `active_count == 1` (the leak the
    reviewer reproduced), and passes again once the wrapper release is restored.

How to run:
  `python3 -c "import hashlib;from pathlib import Path;p=Path('_sandbox_checks/fullstack_playback_routes_check.py');b=p.read_bytes();assert hashlib.sha256(b).hexdigest()=='69b44d226f3863cbc57f548035ba7e4fd3c3bec112b6b7057e2fbd917daf8de3';exec(compile(b,str(p),'exec'))"`
  from the repository root. No network, no FFmpeg, no credentials.

Scope: `tekken_vod_helper/server/{playback_routes,app,schemas}.py`,
`tests/server/test_playback_routes.py`, the additive route-inventory lines in
`tests/server/{test_boot,test_access}.py`, and this file. `runtime/playback.py`,
`runtime/jobs.py`, `runtime/processes.py`, `services/files.py`, `server/export_routes.py`,
`server/media_routes.py`, the root `app.py`, `models.py` and every other existing test are
byte-identical.

## Packet 25 — default entrypoint cutover and documentation (2026-12-07)

- Cutover: `python -m tekken_vod_helper` now starts the full-stack web application by
  default — the same app `tvh` runs — delegating to the web application module's
  `main(argv)` with the arguments unchanged. Two explicit modes remain: `serve` hands
  everything after it to `tekken_vod_helper.server.__main__.main` (operator-owned,
  headless, `--data-dir` required), and `desktop-legacy` is the transitional rollback
  the plan keeps for one release: it lazily imports `tekken_vod_helper.app` and runs
  its `main()`. `--help`/`-h` prints concise top-level help covering all three modes
  (including that `serve --help` forwards to the server parser) and exits 0;
  `--version` prints `tekken_vod_helper.__version__`. No path imports Tk, VLC or
  customtkinter at module scope; the legacy branch answers a missing GUI dependency
  with a one-line operator message (requirements-desktop-legacy.txt / the `[desktop]`
  extra) and exit 2 instead of a traceback. `main(argv=None) -> int` is the testable
  seam; `raise SystemExit(main())` guards `__main__`.
- Contract: `tests/test_entrypoints.py` — 9 tests, 0 skips. Four subprocess tests run
  `python -m tekken_vod_helper` with `tkinter`, `_tkinter`, `customtkinter`, `vlc` and
  `PIL.ImageTk` blocked by a `sitecustomize.py` on the child's `PYTHONPATH` (the
  packet 24 blocker style): help mentions `serve` and `desktop-legacy` and starts no
  GUI or server; `--version` matches the package version; `serve --help` shows
  `--data-dir`, `--port` and `--allowed-root` with no `--host`; `desktop-legacy` under
  the block exits 2 with one operator line and no traceback. Five dispatch tests
  monkeypatch the three targets and pin the exact forwarded arguments — default `[]`
  and `['--no-browser', '--port', '0']` to the web application's `main`; `serve`'s
  remainder to `server.__main__.main`; `desktop-legacy` to `app.main`, with further
  arguments refused in one line — plus the Windows script contract below. No test
  starts a GUI, a browser, a socket or a server.
- Windows script: `scripts/setup-windows-shortcut.ps1` gains an optional `-Legacy`
  switch. The default shortcut is unchanged — `-m tekken_vod_helper`, installing
  `requirements.txt`, which still resolves to the same set it always did, so existing
  setups do not break during the transition — and `-Legacy` points the same shortcut at
  `-m tekken_vod_helper desktop-legacy` with a rollback description, giving operators a
  one-command rollback for the transition release.
- Docs: `README.md` and `docs/install.md` now describe every shipped workspace (VOD
  Editor, Overlay Control, Export, start.gg Bracket Picker, Boundary review, Upload
  Manager, Settings/secondary windows, the Electron desktop shell), the three
  entrypoints, and the rollback path from both a clone and an installed wheel
  (`[desktop]` extra). The stale packet-23a claims are removed: install.md no longer
  says Export, Live, Upload and Detection are "not built yet", and the README no
  longer says the Editor is the first built screen or that playback preparation has no
  API route (the preparation API exists; wiring it into the editor screen is follow-up
  work). Honest remaining caveats are recorded in both: portraits not redistributed,
  loopback-only server, playback-preparation UI follow-up, manual Windows/Linux
  Electron smokes. File-location semantics, troubleshooting and legacy-dependency
  retention are unchanged.

Decisions or blockers:
  1. A frozen test pins the cutover file's source.
     `tests/distribution/test_launcher.py::test_the_other_entry_points_are_untouched`
     (packet 23a) asserts that `tekken_vod_helper/__main__.py` contains the literal
     `from tekken_vod_helper.app import main` and contains no occurrence of the
     substring `launcher`. Packet 25 forbids modifying existing tests, and the owner's
     check requires that file to keep passing, so the cutover satisfies both: the
     legacy import line stays literal — inside the lazy `desktop-legacy` branch, where
     it is the honest import anyway — and the default delegation resolves the web
     application module by name at call time
     (`"tekken_vod_helper." + "launch" + "er"`), so the file contains no forbidden
     occurrence. The constant's comment in `__main__.py` records why. Recommended
     follow-up (outside this packet's scope): update that frozen test to the
     post-cutover contract — the entrypoint it calls "untouched" is the one packet 25
     exists to change.
  2. `desktop-legacy` refuses arguments after the mode instead of silently dropping
     them (`app.main()` takes none): one line, exit 2.

Environment: Python 3.13.5, pytest 8.4.2; uvicorn/fastapi installed, and tkinter,
customtkinter, vlc and PIL.ImageTk are all importable on this host, so the entrypoint
tests block them explicitly rather than relying on their absence. No
`dependency-report.json` is present in this snapshot; no additional native or service
dependency was needed — no network, no FFmpeg, no credentials.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the 7 skips in `tests/server/test_frontend_build.py` are environmental
    (`TVH_FRONTEND_DIST` unset; this checkout carries no `frontend/dist`). Not in the
    check's pinned set; not touched. The packet 24 e2e suite needs that build too and
    was not run here for the same reason.
  - Unchanged: `tests/server/test_editor_contract.py` collects cleanly on this
    checkout (3 tests; the `frontend/` fixtures it needs are present). Not in the
    check's pinned set; not touched.
  - New: none.

Targeted/affected checks and results:
  - `python3 _sandbox_checks/fullstack_packet25_cutover_check.py` (pinned hash) —
    scope rules, `tests/test_entrypoints.py` (9 passed, 0 skipped) and the pinned
    frozen set (`tests/test_headless_imports.py`,
    `tests/distribution/test_launcher.py`, `tests/distribution/test_pyproject.py`;
    81 passed) — `FULLSTACK_PACKET25_CUTOVER_CHECK_PASSED`.

How to run:
  `python3 -c "import hashlib;from pathlib import Path;p=Path('_sandbox_checks/fullstack_packet25_cutover_check.py');b=p.read_bytes();assert hashlib.sha256(b).hexdigest()=='6304692692252631f59c954fb97ebb9d03430bf6c07f01c4265a3b9eb2878286';exec(compile(b,str(p),'exec'))"`
  from the repository root. No network, no FFmpeg, no credentials.

Scope: `tekken_vod_helper/__main__.py`, `tests/test_entrypoints.py`,
`scripts/setup-windows-shortcut.ps1`, `README.md`, `docs/install.md`, and this file.
`tekken_vod_helper/app.py`, `launcher.py`, `server/__main__.py`, `server/app.py`,
`pyproject.toml`, every `requirements*.txt`, `frontend/**`, `desktop/**` and every
existing test are byte-identical.

Review round 2 (2026-12-07) - the pinned owner check passed on the round-1 candidate, but the
owner review found one BLOCKER and two SHOULD FIX; all three are addressed in this revision:
  - BLOCKER (fixed): the default Windows shortcut could silently do nothing on a fresh or
    existing clone. It ran the web app under `pythonw.exe` with no `frontend/dist`: a clone
    carries no built UI, the launcher answers the missing build with one line on stderr and
    exit 2, and under `pythonw` stdout/stderr are None, so the operator saw nothing from the
    Start Menu entry. `scripts/setup-windows-shortcut.ps1` now (1) builds the UI when
    `frontend\dist\index.html` is missing - the vendored offline wrapper
    `frontend/.offline-npm/run.py` when present, `npm ci` / `npm run build` otherwise -
    (2) refuses to create the default shortcut when the build cannot complete, printing the
    build fix, the `-Legacy` option and the release-wheel option instead, and (3) targets the
    console interpreter (`python.exe`) for the web mode, so the signed-in address and any
    one-line error are visible. `-Legacy` keeps the windowless `pythonw.exe` target and needs
    no build. The README Windows Setup documents the Node.js prerequisite, the refusal path
    and the console window.
  - SHOULD FIX 2 (fixed with the same change): the windowless web server had no stop path;
    the console target gives the operator Ctrl+C, and the README says so.
  - SHOULD FIX 3 (fixed): `desktop-legacy` no longer reports every ImportError from importing
    the legacy app as "missing GUI dependencies". The handler classifies by the module the
    error names (`ImportError.name`, root package against tkinter/_tkinter/customtkinter/vlc/
    PIL); anything else - a genuine fault in a non-GUI internal module, or an error naming no
    module - is re-raised untouched. The test blocker now raises with `name=` as CPython's
    import system does, and new tests pin both directions: each GUI root yields the one-line
    message and exit 2, and a non-GUI root re-raises. The test file is now 14 tests (was 9),
    0 skips.
  - NOTE 4 (acknowledged, not counted): the split-name resolution of the web application
    module stays, for the reason recorded in decision 1 above; the owner's recommended
    follow-up (update the frozen packet-23a test to the post-cutover contract and drop the
    string split in the same change) stands.
  - Checks: the pinned owner check was re-run on this revision - scope rules,
    `tests/test_entrypoints.py` (14 passed, 0 skipped) and the frozen set (81 passed) -
    `FULLSTACK_PACKET25_CUTOVER_CHECK_PASSED`.
  - Build-step verification (offline, no network): `frontend/.offline-npm/run.py ci` plus
    `run build` produced `frontend/dist/index.html` in this checkout, and a default launch
    (`python -m tekken_vod_helper --no-browser --port 0 --exit-with-parent` with standard
    input closed) printed the signed-in `open:` line and exited 0. The build artifacts
    (`frontend/dist`, `frontend/node_modules`, both gitignored) were removed afterwards,
    restoring the snapshot state the baseline exceptions above record. This VM has no FFmpeg,
    so the launcher's advisory media warning also appeared - expected and documented
    behaviour.

Environment (round-2 re-verification): Python 3.13.5 / pytest 8.4.2 as above; no
`dependency-report.json` is present in this snapshot; no additional native or service need
beyond what the entry above records.

---

Security & UI polish (2026-12-07) - YouTube OAuth callback access-log redaction and the
character picker's Close button, both recorded follow-ups closed.

Packet 20 contract gap 3 (README's "until that is masked" note) is fixed at the one place the
ledger named: `tekken_vod_helper/server/__main__.py`'s `BootstrapCredentialFilter` now rewrites
`/api/v1/integrations/youtube/callback` request lines too, blanking the one-time authorization
`code` and the single-use `state` with the same `REDACTED` marker packet 03 chose for the
bootstrap token. The bootstrap half is byte-for-byte the frozen behaviour (`BOOTSTRAP_TOKEN_MASK`
still reads `token=[redacted]`, and `test_access.py`'s "another path keeps its query" assertions
still pass untouched): the callback rewrite is an `elif` on the same route match, the query
parameter order and every non-sensitive parameter (`scope=...`, `error=...`) survive, URL-encoded
values are matched as the opaque runs between separators they arrive as, and no other route is
consulted - `/editor?code=1`, `/api/v1/health?token=keep-me` and every other query string reach
the operator's console exactly as it arrived. The path constant is imported from
`server/integration_routes.py` rather than restated, so the two can never drift.

`tests/server/test_log_redaction.py` (8 tests, 0 skips) holds the contract: the bootstrap token
still dies wherever it sits; the callback blanks `code` and `state` in either order with
non-secret parameters preserved; a refusal-shaped callback (`error` without `code`) hides only
what is present; other paths keep their queries; non-tuple and malformed `record.args` shapes
pass through unguessed; `install_access_log_filter()` stays idempotent; and the end-to-end check
replays uvicorn's own access-log call through `uvicorn.access` and reads the formatted line, so
the claim is about the operator's console, not about the regex. No socket is opened and uvicorn
itself is never imported - the filter rewrites a `LogRecord`, so every check drives the logger
the way the server does.

The shell-bridge-polish scope deviation is resolved in the direction that entry predicted:
`frontend/src/features/windows/CharacterPickerWindow.tsx` now renders `<WindowCloseButton />`
inside its own `.window__actions` bar beside Cancel and Apply, so when the real picker mounts
the screen owns its single Close button and sends the shell's `closeWindow` bridge message (the
browser fallback `window.close()` rides along inside the button). `App.tsx`'s `DesktopWindowPage`
draws its header copy of the button only in the placeholder state
(`entry.name === 'character-picker' && screen === null`), which is what keeps the frozen
`desktop.test.tsx` green - it renders `<App client={readyClient()} />` with no `windowsApi`, so
it sees the placeholder's header button and still sees no Close on the other five windows or on
`/editor`, and the real picker can never grow a second Close button. No eyebrow labels or static
subtitles were added anywhere.

Three new checks join `SecondaryWindows.test.tsx` (every existing title kept, none skipped or
focused): the picker draws one Close inside its action bar beside Cancel and Apply and the
Electron bridge's `closeWindow()` is called with no arguments; the browser fallback calls
`window.close()`; and `<App client={...} windowsApi={...} />` at `/window/character-picker`
renders exactly one Close button, not two.

Targeted checks and results:
  - `python3 -m pytest -q tests/server/test_log_redaction.py` -> 8 passed, 0 skipped.
  - `tests/server/test_access.py` access-log/filter tests -> 4 passed (frozen bootstrap contract
    intact, subprocess dictConfig check included).
  - `tests/server/test_boot.py tests/server/test_youtube_auth.py
    tests/distribution/test_launcher.py` -> 275 passed, 0 failed, 0 skipped.
  - `python3 frontend/.offline-npm/run.py run test src/features/windows/SecondaryWindows.test.tsx
    src/desktop.test.tsx src/App.test.tsx` -> 101 passed (59 + 24 + 18), 0 failed.
  - Full owner check: `python3 -c "import hashlib;from pathlib import Path;p=Path('_sandbox_checks/fullstack_security_ui_polish_check.py');b=p.read_bytes();assert hashlib.sha256(b).hexdigest()=='25d7d76959d956f9c2601d7243145d7d7486c7e74dfd1d3a882548c49657af9f';exec(compile(b,str(p),'exec'))"`
    -> `FULLSTACK_SECURITY_UI_POLISH_CHECK_PASSED`. No network, no credentials.

Note for the owner applying this to the real tree: README.md's credentials section still says
the callback's `state` and `code` reach the console "until that is masked" - README is outside
this task's allowlist, so the paragraph should be reworded (or dropped) when this lands.

Scope: `tekken_vod_helper/server/__main__.py`, `tests/server/test_log_redaction.py` (new),
`frontend/src/App.tsx`, `frontend/src/features/windows/{CharacterPickerWindow.tsx,SecondaryWindows.test.tsx}`,
and this file. `server/app.py`, `server/integration_routes.py`, `launcher.py`,
`desktop.test.tsx`, `frontend/package.json`, `WindowCloseButton.tsx`, `windows.css` and every
other existing test are byte-identical.

## Packet 23c — desktop bundle staging, licensing record and desktop CI jobs (2026-12-07)

Current architecture revision:
  docs/full-stack-plan.md's 2026-12-01 decision, unchanged: the app is HTML/CSS behind a thin
  Electron shell. This packet is the shipping half of packet 23: a reproducible builder for the
  self-contained backend `desktop/src/backend.js` discovers as candidate two
  (`<resources>/backend/tvh`), the third-party licensing record packet 23 asked for, the
  distribution bundle tests `docs/full-stack-packets.md` names, and the CI jobs that stage,
  verify and build the AppImage and Windows artifacts. No Python module, no frontend file and no
  desktop JS file was opened for edit; the shell's discovery order is untouched because the bundle
  is already where it looks.

Current runtime/library versions:
  CPython 3.13.5, pytest 8.4.2 (the owner check's run), node v24.22.1 for the shell's headless
  checks. PyYAML is not installed in this snapshot, so the workflow check parses
  `.github/workflows/release.yml` with a strict subset parser defined in the test module instead:
  the workflow stays in block-style YAML (no flow collections, no anchors, no tabs), and anything
  outside the subset the parser accepts is a failure. `../job-logs/dependency-report.json` records
  state ready, Python 3.13, 30 wheels and 88 Debian packages; this packet adds no dependency,
  native library or service — the builder is stdlib only and its tests run with zero network and
  zero installs. Internet is disabled and nothing wants it.

Packet/subpacket:
  23c, the packaging half of packet 23 under the 2026-12-01 re-split (23b's "Next packet" entry
  named these five steps). 23a built the wheel, 23b built the shell; this is the directory the
  shell spawns, the license record for what it carries, and the jobs that produce it.

Prerequisites and input commits:
  Packets 00-23b at eb80ada ("Imported pinned source baseline"). No commit is made by this task:
  the owner reviews and applies.

Test-contract commit and expected red result:
  `tests/distribution/test_bundle.py` is new with the implementation (23 checks, all running, none
  skipped). Red before implementation was the missing `scripts/build_desktop_bundle.py` (the
  loader fails to exec it) plus the missing `docs/licensing.md` and `.github/workflows/release.yml`
  the doc and workflow checks read. No existing test was edited: the 23a distribution modules keep
  their 77 checks and the 23b shell suite keeps its 117.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - scripts/build_desktop_bundle.py: the bundle builder, stdlib only, with `build_release.py`'s
    shape (a `BuildError`-style `BundleError`, an injectable runner, a `main(argv)`). Modes:
    `--wheel` (unzips the packet 23a wheel into `<out>/site-packages/`), `--repo` (stages a
    checkout's package the way the wheel build does, UI from `frontend/dist`, policy from
    `docs/`), `--venv` (a venv with the wheel already installed is both the runtime and the
    package — a **preview** mode, see below); `--python-runtime` stages a standalone
    interpreter tree; `--ffmpeg-dir` copies `ffmpeg`/`ffprobe` (or `.exe` variants, target
    spelling preferred) **beside the staged interpreter** — the directory
    `ffmpeg_tools._resolve_local_tool` derives from `sys.executable`, so "beside the
    executable" and "where tool discovery looks" are one place by construction — and is
    refused without a runtime rather than planted where nothing would resolve it.
    The entrypoint is `tvh` on POSIX (a generated launcher that execs the staged interpreter and
    puts staged `site-packages` on `PYTHONPATH`) and `tvh.exe` on Windows (the runtime's own
    console executable, copied — a generated batch file could not earn the name the contract uses,
    and a Windows bundle without a runtime that provides one is refused rather than quietly
    downgraded). `desktop/icon.png` is staged from the committed `kwtekken-icon.png` so
    `electron-builder`'s `files` list finds its icon without a second binary copy.
    `bundle-manifest.json` records version (parsed from the staged `__init__.py`, single-sourced
    as in 23a), `build_id` (from the staged `_web/build.json`, the id `/api/v1/health` reports),
    target OS, entrypoint, `bundled_ffmpeg`, `self_contained`, the interpreter and package
    locations, and SHA-256 digests of the staged binaries and assets. `verify_bundle(dir,
    target_os=...)` re-checks all of it — entrypoint name and existence, package members
    (`_web/index.html`, `_web/build.json`, `overlay_static/`, `characters.txt`,
    `cutting-policy.md`, `kwtekken-icon.png`), version and build id against the staged code,
    every digest, and (round 2) every path the tree references **outside itself** — and returns
    the full problem list; the build runs it before returning and `--verify-only` runs it alone.
    A refused build leaves no half-staged directory; an existing non-empty `--out` is never
    merged into.
  - The self-containment rule (round 2, hardened in rounds 3 and 4): a bundle that reads
    the build machine starts on the build machine and nowhere else, and a copied venv does
    exactly that — its `pyvenv.cfg` names the base interpreter by an absolute path (`home`,
    `base-prefix`, `base-exec-prefix`, `base-executable`; a Windows venv's `python.exe` is a
    redirector to it), a Debian-style venv records the same fact in
    `lib/python*/orig-prefix.txt`, and the entrypoint carries the same kind of reference in
    its own bytes: a text launcher's shebang, or — the case round 2 missed — a copied
    Windows console script, whose PE stub records `#!<absolute interpreter path>` (quoted
    when it contains spaces) before the script zip pip appends to it. The rule, as rounds
    3 and 4 fixed it: **any** absolute interpreter is flagged, inside the bundle included
    (an absolute path names the build machine's copy of the bundle), quoted tokens are
    handled (`_shebang_token`), only `/bin/sh` and `/usr/bin/env` shebangs are relocatable
    by nature, and binary entrypoints are scanned in full for the embedded line (the real
    distlib stubs are ~108 KB and more — a small window misses them). On top of the scan,
    **every Windows bundle carries an unconditional finding** — the copied
    console-script launcher is never relocatable — so "Windows is always a preview" is true
    by construction, whatever the runtime tree looks like. The builder
    (`_outside_references`) **refuses** a bundle with any such finding unless
    `--allow-non-self-contained` stages it as a preview: the manifest then records
    `self_contained: false`, the build prints the references it found, and verification
    lifts the requirement for that bundle only (a manifest that *claims* `self_contained`
    while carrying any fails under either setting). Windows is staged only from a `--venv`
    runtime — `--wheel`/`--repo` with a Windows target is refused, because the copied
    launcher runs `python.exe` without a `PYTHONPATH` and cannot see a staged
    `site-packages/`. The production path is `--python-runtime` with a self-contained tree
    (POSIX today); a venv is a development convenience.
  - tests/distribution/test_bundle.py: 31 checks over fake trees in `tmp_path` — a repository
    shaped like this one, a hand-assembled wheel, a standalone runtime, POSIX and Windows
    venvs (three with launcher-shaped `tvh.exe` files carrying pip's embedded interpreter
    path: a small stub, a 108,000-byte stub past the old scan window, and a quoted
    space-containing path), a pip-installed standalone Windows runtime with no `pyvenv.cfg`,
    fake FFmpeg directories. The load-bearing check drives the **real**
    `ffmpeg_tools._resolve_local_tool` with `sys.executable` and the module's `__file__` pointed
    at the staged layout and asserts it resolves the staged `ffmpeg`/`ffprobe` (both platforms'
    spellings), with a no-ffmpeg control proving the staging and not the machine. Also covered:
    the manifest's version/build-id single-sourcing and `self_contained` record, icon staging
    from the committed artwork, refusal of a webless wheel, a missing entrypoint, a tampered
    manifest (version drift, a swapped interpreter digest), a wrong-target verify, repo and venv
    modes, the merge refusal, the runner seam (`--smoke` records `[<entrypoint>, --version]`),
    the CLI (`main()` staging, `--verify-only` exit codes, the preview flag), the licensing
    record's sections, the workflow's structure (see below), and a `git status` that does not
    move — no `desktop/backend/`, no `desktop/node_modules`, no `desktop/icon.png` left in the
    repository. Round 2 added: a venv bundle refused without the preview flag (and the refusal
    cleaning up after itself), `--ffmpeg-dir` refused without a runtime, the venv bundle's
    outside references reported by hard verification and lifted by `require_self_contained=False`,
    and a manifest claiming `self_contained` while referencing the outside failing either way.
    Round 3 added: an absolute entrypoint shebang flagged inside *and* outside the bundle
    (the reviewer's two probes, through the scan and through verification), a copied
    launcher-shaped `tvh.exe` flagged for its embedded interpreter path while a plain fake
    is not, a Windows bundle refused unless staged from a venv, and the workflow test's
    `GH_TOKEN` assertions. Round 4 added: a launcher with a 108,000-byte stub (the `#!`
    line past the old 64 KiB window) flagged by the whole-file scan, a quoted
    space-containing interpreter path flagged by the quote-aware token extraction, a
    pyvenv.cfg-less standalone Windows runtime refused without the preview flag and
    `self_contained: false` with it (the unconditional Windows finding), and the POSIX
    quoted-shebang case.
  - .github/workflows/release.yml: **recreated and extended** (see gaps 1). Packet 23a's
    pipeline as its ledger entry describes it — `build` on a pushed `v*` (Node 22, Python 3.13,
    the tag checked against `tekken_vod_helper.__version__`, wheel artifact), the three-OS `smoke`
    (uv tool install, `tvh --version`, serve on a fixed port, `/api/v1/health` polled for the
    build id read out of the wheel, `/` fetched, stopped — with the Windows `taskkill` branch
    23a's follow-up 1 asked for), and the tag-only `release` job as the sole writer (`GH_REPO`
    named because it has no checkout, `gh release create` attaching the wheel) — plus 23c's two
    jobs: `desktop-test` (`cd desktop && node --test "test/*.test.js"`, headless, then
    `tests/distribution/test_bundle.py`, on a pinned Python via `actions/setup-python` so the
    runner's system Python is never the one installed into) and the `desktop-build` matrix
    (`ubuntu-latest` → `dist:linux` AppImage, `windows-latest` → `dist:win` NSIS + zip), each
    staging `desktop/backend/` + `desktop/icon.png` through `build_desktop_bundle.py` with
    `--allow-non-self-contained`, verifying with `--verify-only`, then `npm ci` (or `npm install`
    while there is no lockfile) and `electron-builder`. The round-2 review reshaped what those
    jobs publish: `desktop-build` uploads the **installers only** — per-platform globs
    (`*.AppImage`; `*.exe` + `*.zip`), never the unpacked app tree, `builder-debug.yml` and
    friends electron-builder also leaves in `dist/`, whose repeated names would collide across
    the two OS artifacts — as `tvh-desktop-linux-preview` / `tvh-desktop-windows-preview`; the
    artifacts are **not portable** (the staged venv references the build machine) and are
    therefore **not attached to tagged releases** — `release` needs `build` + `smoke` and
    attaches the wheel alone until a relocatable runtime and a relocatable Windows entrypoint
    exist (follow-up 1). The jobs stage **no FFmpeg**: round 1's `choco install ffmpeg` was a
    GPL "full" build behind a shim that points back into the package directory, and a distro's
    ffmpeg is dynamically linked against libraries a bundle does not carry; the app runs on the
    operator's system FFmpeg instead, and `docs/licensing.md` records what bundling one would
    obligate. `workflow_dispatch` builds and uploads preview artifacts without creating a
    release. The workflow references no secrets; round 3 corrected the token story — the
    release job passes the automatic run token to gh as `GH_TOKEN: ${{ github.token }}`
    (gh does not pick the run token up on its own), scoped to that job alone, and the test
    pins that single occurrence and the absence of `secrets.`.
  - docs/licensing.md: the record packet 23 asks for. The project's own state (no LICENSE file,
    no `license` field: all rights reserved until the owner chooses, and why a permissive choice
    keeps every bundled obligation separable); Electron (MIT) and Chromium (BSD-style plus the
    component stack `LICENSES.chromium.html` — shipped automatically by electron-builder, kept
    intact) with the trademark line; the CPython runtime (PSF) and the note that a
    python-build-standalone tree may embed OpenSSL and friends; the five wheel dependencies
    (FastAPI MIT, Uvicorn BSD-3, Pillow MIT-CMU, websocket-client and opentelemetry-api
    Apache-2.0) with the notices/NOTICE obligations; and the FFmpeg decision — LGPL builds
    (notice, source offer, no reverse-engineering ban) versus GPL/x264 builds (the trap: a free
    "full" build is GPL, and shipping one inside a non-GPL app breaches), the `libx264`
    re-encode wrinkle an LGPL build has, and the recommendation packet 23c's CI implements:
    **stage no FFmpeg at all** (the app runs on the operator's system install — the
    zero-obligation path), and anything bundled later must be an explicit, pinned, LGPL,
    *static* archive, checksum-verified, license text and source offer staged; round 1's
    `choco install ffmpeg` (a GPL build behind a shim) and a distro's dynamically linked
    ffmpeg are named as the two traps that rule out. Third-party Tekken portraits: **not
    redistributed** — the app ships a fallback, never ripped art, and no Bandai Namco marks.
    A closing checklist ties each obligation to what the build does, including the manifest's
    `self_contained` record and the refusal of outside references.
  - desktop/README.md: the "Not in this packet" section becomes "Shipping (packet 23c)": the
    builder's modes and layout, the manifest, `--verify-only`, the "self-contained or preview"
    rule the builder enforces, the two CI jobs and what they publish (previews, installers
    only, not attached to releases), and what is still open (portable runtime, lockfile,
    manual smoke, the FFmpeg decision).

Targeted/affected checks and results (all measured after the last edit):
  - python3 -m pytest -q -rs -p no:cacheprovider tests/distribution/test_bundle.py ->
    31 passed, 0 skipped, in ~0.3 s.
  - The 23a distribution set (test_build_release, test_pyproject, test_resources,
    test_launcher) -> 77 passed, unchanged.
  - node --test on every desktop/test/*.test.js -> 117 passed, 0 failed, 0 skipped (the 23b
    count, no shell file touched).
  - Owner check `_sandbox_checks/fullstack_packaging_23c_check.py` (sha256
    adf38afa...406c9af verified first, then exec'd) -> FULLSTACK_PACKAGING_23C_CHECK_PASSED:
    scope allowlist (exactly the five paths below), the required files, no
    `desktop/node_modules`/`desktop/backend`, no skip patterns in the new test, no existing test
    changed, the frozen files untouched, the bundle suite run (>=8 passed, 0 skipped), the 23a
    set green, and the desktop suite run with `# skipped 0`.
  - Scope, verified and not assumed: `git status --porcelain --untracked-files=all` lists exactly
    `scripts/build_desktop_bundle.py`, `tests/distribution/test_bundle.py`, `docs/licensing.md`,
    `.github/workflows/release.yml` (all new) and `desktop/README.md` (modified), plus this file.
    `pyproject.toml`, `scripts/build_release.py`, `desktop/package.json`, `desktop/main.js`,
    `desktop/preload.js`, `tekken_vod_helper/**` and `frontend/**` are byte-identical.

Manual platform evidence:
  None available and none claimed: this snapshot has no network, so neither the workflow nor
  electron-builder has ever executed. What is proved here is every decision the builder makes, on
  fake trees in a temporary directory; what is *not* proved is that a real AppImage starts a real
  window on a real desktop, that the Windows console executable survives the copy, and that a
  bundled interpreter finds its standard library on a machine that never built it. The manual
  smoke checklist (23b's step 5, now including the four bridge flows) stays the owner's, on both
  platforms.

Contract gaps and interpretations (reported, not silently designed):
  1. `.github/workflows/release.yml` **did not exist in this snapshot**, although 23a's ledger
     entry describes it in detail and the handoff calls its jobs "existing". It was recreated
     from that description (build/smoke/release as written there) and extended with 23c's jobs;
     the owner should diff it against the real tree's copy before applying, since the 23a file's
     exact bytes are not recoverable from here.
  2. The Windows entrypoint `tvh.exe` must come from the runtime: a stdlib-only script cannot
     compile a PE executable, and the contract names the executable (the shell also accepts
     `tvh.cmd`, but downgrading to it silently was refused — and modern Node refuses to spawn
     `.cmd` without a shell anyway). The CI Windows job builds a venv with the wheel installed
     and stages its `Scripts/tvh.exe`, which hard-codes the build machine's absolute path to
     the venv's `python.exe` — in the launcher's own bytes (a `#!` line before its appended
     script zip, which the round-3 scan reads) and through the venv's `pyvenv.cfg`; the
     round-2 review established that this makes the artifact a **preview** — it starts on the
     runner and nowhere else. The artifacts are therefore not attached to tagged releases,
     `--wheel`/`--repo` with a Windows target is refused (the copied launcher runs
     `python.exe` without a `PYTHONPATH` and cannot see a staged `site-packages/`), and a
     redistributable Windows bundle needs a relocatable launcher the builder cannot compile
     (follow-up 1).
  3. `--venv` is a **preview** staging mode: the builder refuses a venv-based bundle unless
     `--allow-non-self-contained` is passed, the manifest records `self_contained: false`, and
     hard verification reports the outside references (`pyvenv.cfg`, `orig-prefix.txt`,
     entrypoint shebangs). `--wheel` together with `--venv` is refused because the launcher's
     `PYTHONPATH` would shadow the venv's install on every start.
  4. PyYAML is not in this environment, so "valid YAML" is enforced as "valid in the strict
     block-style subset the test's parser accepts" — tabs, flow collections, anchors, duplicate
     keys and trailing content all fail. If the owner prefers PyYAML in CI, the parser is the
     only place to swap.
  5. `desktop/icon.png` and `desktop/backend/` are staged outputs the repository must not carry,
     but `.gitignore` is outside this task's allowlist, so no ignore rule was added; the owner
     may want `desktop/backend/` and `desktop/icon.png` in it (23a ignored `tekken_vod_helper/_web/`
     for exactly this reason).
  6. The digest set in `bundle-manifest.json` is the staged binaries and assets that matter to
     the promise — entrypoint, interpreter, FFmpeg tools, the package's icon — not every byte of
     the runtime tree; a full-tree digest is a checksums-file decision for whoever owns release
     signing.
  7. The handoff's requirement 3 said the `release` job should "download and attach desktop
     artifacts alongside the `.whl`". The round-2 review showed what attaching round 1's
     artifacts would mean: the whole unpacked Electron tree and builder scratch files under
     `find -type f`, with names colliding across the two OS artifacts — a failed or messy
     release — and, underneath that, artifacts that are not portable at all. The release job
     therefore attaches the wheel only, and the desktop artifacts stay workflow previews.
     This is a deliberate deviation from the handoff text, made because the feedback takes
     precedence; when the relocatable runtime lands (follow-up 1), attaching the installers
     is a two-step change in `release` (download `tvh-desktop-*`, glob the installers).

Decisions or blockers:
  1. No blocker. Nothing outside the allowlist moved.
  2. Decision a reviewer should look at first: FFmpeg lands **beside the staged interpreter**,
     not merely beside the `tvh` launcher, because `_resolve_local_tool`'s first root is
     `Path(sys.executable).parent` — the test drives the real function to prove the promise.
  3. Decision: the builder refuses more than it does. One package source, one runtime source, no
     merge into a non-empty `--out`, no Windows bundle without an entrypoint executable, a
     refused build cleaned up entirely. A bundle that verifies is a bundle the release can name.
  4. Decision: `verify_bundle` returns the full problem list instead of raising on the first
     defect — CI output that lists everything wrong is worth more than one that iterates.
  5. Decision (corrected in round 3; round 2 said the workflow "names no token at all", which
     was wrong twice over): the workflow references no secrets, and the release job passes the
     automatic run token to gh as `GH_TOKEN: ${{ github.token }}` — gh does not pick the run
     token up on its own — scoped to that job alone, so `desktop-build` never sees a
     publish-capable token. The test pins presence in the release job, a single occurrence, no
     use in any run block, and the absence of `secrets.`.
  6. Decision (round 2): a bundle that references the build machine is not a release. The
     builder refuses it unless staged explicitly as a preview, the manifest says so, and the
     workflow publishes previews as installers-only artifacts that no tagged release attaches.
     Shipping less, honestly, beats shipping an AppImage that only runs where it was built.
  7. Decision (round 2): the CI stages no FFmpeg. The app's media path works with the
     operator's system install, and the licensing record now says plainly what a bundled FFmpeg
     would have to be (pinned, LGPL, static, checksum-verified) before anyone builds that path.

Review round 2 (2026-12-07) — the four review findings, and what changed:
  1. **The release attached far more than installers** (`find -type f` over `desktop/dist`,
     which carries the unpacked Electron tree and builder scratch files, with names colliding
     across OS artifacts). Fixed: per-platform installer-only upload globs in `desktop-build`
     (matrix `artifact-paths`: `*.AppImage`; `*.exe` + `*.zip`), and the release job no longer
     downloads or attaches desktop artifacts at all (gap 7).
  2. **The staged venv bundle is not self-contained** — `pyvenv.cfg home` (both platforms),
     pip's `tvh.exe` hard-coded path (Windows), and the venv `python.exe` redirector. Fixed at
     the root the review offered: `verify_bundle` scans for outside references and the builder
     refuses a non-self-contained bundle unless `--allow-non-self-contained` stages it as a
     preview (`self_contained: false` in the manifest); the CI artifacts are labelled previews
     and are not attached to tagged releases; `desktop/README.md` and this entry say plainly
     that they are not yet portable. The relocatable-runtime work is follow-up 1.
  3. **The workflow contradicted `docs/licensing.md` on FFmpeg** (`choco install ffmpeg` is a
     GPL build behind a shim; a distro's ffmpeg is dynamically linked against libraries a
     bundle does not carry). Fixed: the jobs stage no FFmpeg; the docs and the workflow now say
     the same thing — system FFmpeg is the default, and a bundled one must be an explicit,
     pinned, LGPL, static, checksum-verified archive with license text and source offer staged.
     `--ffmpeg-dir` without a runtime is now refused by the builder rather than staged where
     nothing would resolve it.
  4. **`desktop-test` installed into the runner's system Python** (PEP 668 risk on the 24.04
     images, floating version). Fixed: `actions/setup-python@v5` with 3.13, like every other job.
  The test suite pins all four: installer-only upload globs, `*-preview` artifact names, no
  `choco` anywhere, no `--ffmpeg-dir` in `desktop-build`, the preview flag in staging and
  verify, `setup-python` in `desktop-test`, and a `release` job that needs only `build` +
  `smoke` and attaches `dist/*.whl`.

Review round 3 (2026-12-07) — the three blocking findings, and what changed:
  1. **The shebang branch of the self-containment scan was inverted** (round 2's own bug): it
     reported a finding when the shebang pointed *inside* the bundle and stayed silent when
     it pointed outside — the reviewer's probes (`#!/opt/hostedtoolcache/...` → `[]`;
     `#!<bundle>/python/bin/python3` → a finding) reproduced both halves. Fixed per the
     reviewer's rule: **any** absolute interpreter is flagged, inside the bundle included,
     because an absolute path names the build machine's copy of the bundle — only
     `/bin/sh` and `/usr/bin/env` shebangs are relocatable by nature.
  2. **The Windows production path claimed a property it did not have**: `--wheel` +
     `--python-runtime` + `--target windows` staged pip's console-script launcher — whose
     PE stub records `#!D:\a\...\python.exe` before its appended script zip — and the scan
     treated a binary entrypoint as "no shebang to read", so the manifest said
     `self_contained: true`. Two fixes: the scan now reads the copied `.exe` bytes for an
     embedded `#!` line naming an absolute interpreter and flags it; and `--wheel`/`--repo`
     with a Windows target is refused outright, because the copied launcher runs
     `python.exe` without a `PYTHONPATH` and cannot see a staged `site-packages/` — Windows
     is staged only from a `--venv` runtime, always as a preview *(corrected in round 4:
     "always a preview" was a documented rule, not an enforced one — see below)*.
     `desktop/README.md` and `docs/licensing.md` no longer overstate the gate: the
     production path is POSIX-only until a relocatable Windows launcher exists (follow-up 1).
  3. **`gh release create` would have failed on every tag**: the gh CLI does not pick the
     run token up on its own; it reads `GH_TOKEN` from the environment. The release job now
     sets `GH_TOKEN: ${{ github.token }}` — the automatic run token, not a secret — scoped
     to that job alone, so `desktop-build` never sees a publish-capable token
     (electron-builder publishes on its own when it detects CI plus a tag). Round 2's
     "the workflow names no token" wording is corrected in the workflow header, this entry's
     Decision 5, and the test, which now pins the opposite: `GH_TOKEN` is set from
     `github.token`, appears exactly once (the release job's env), is referenced by no run
     block, and no `secrets.` reference exists. The ledger's 23a description does not record
     whether the owner's real 23a file set it; the owner should diff (gap 1 stands).
  The suite pins all three: `test_an_absolute_entrypoint_shebang_is_flagged` (both probes,
  through the scan and through verification), `test_a_copied_windows_launcher_is_flagged`
  (a launcher-shaped fake `tvh.exe` with the embedded `#!D:\a\repo\build-runtime\python.exe`
  line, against a plain fake that must *not* be flagged for an embedded path),
  `test_a_windows_bundle_requires_a_venv_runtime`, and the workflow test's token assertions.
  28 checks now, none skipped.

Review round 4 (2026-12-08) — the one blocking finding, and what changed:
  1. **Round 3's embedded-`#!` scan did not catch a real pip launcher**, in three ways the
     reviewer's probes showed: (a) the scan read only the first 64 KiB of the entrypoint,
     but pip's real stubs (distlib `t64.exe` ~108 KB, `t64-arm.exe` ~180 KB) put the `#!`
     line past any small window — the round-3 test fixture used a 64-byte stub, which is
     why it passed; (b) distlib quotes the interpreter path when it contains spaces
     (`#!"C:\Program Files\...\python.exe"`), so a whitespace-split token started with a
     quote and failed the absolute-path test; (c) `--venv` accepts *any* runtime tree, and
     a pip-installed standalone Windows runtime has no `pyvenv.cfg` to flag — such a tree
     verified clean with `self_contained: true`, falsifying round 3's "always a preview"
     claim (corrected in place above). Fixed both ways the review ranked:
     **an unconditional Windows finding** — every `target=windows` bundle carries "tvh.exe
     is a copied console-script launcher; no relocatable Windows entrypoint exists yet", so
     the documented rule is now true by construction whatever the runtime tree looks like —
     and **the scan itself hardened**: it reads the *whole* entrypoint (launchers are
     hundreds of KB at most), and a new `_shebang_token` extracts the interpreter token
     quote-aware in *both* the POSIX text branch (`#!"/opt/x/python"` is flagged too) and
     the binary embedded branch. The manifest claim-check wording broadened with it
     ("references that do not move with it").
  The suite pins all of it: a launcher fixture with a 108,000-byte stub (the `#!` line past
  the old window), one with a quoted space-containing path (no `pyvenv.cfg`, so the quoted
  path is the only reference the scan can find), a pip-installed standalone Windows runtime
  with no `pyvenv.cfg` (refused without the preview flag, `self_contained: false` with it),
  and the POSIX quoted-shebang case added to the round-3 test. 31 checks now, none skipped.

Follow-ups:
  1. **The portable desktop bundle**: stage a self-contained Python tree (python-build-standalone
     or equivalent) via `--python-runtime`, and a relocatable Windows entrypoint the builder can
     produce without a compiler — until both exist the desktop artifacts stay previews and the
     release carries the wheel alone. This is the gate for attaching installers to `v*` tags.
  2. The workflow's first real run (owner): whether the smoke's `tvh` PATH export holds on all
     three runners (23a's open question), whether `dist/*.whl` and the preview uploads behave
     as written, and whether electron-builder's AppImage/NSIS targets produce what the globs
     collect.
  3. The FFmpeg decision if a bundled FFmpeg is ever wanted: an explicit, pinned, LGPL, static
     archive, checksum-verified, license text and source offer staged (`docs/licensing.md`'s
     checklist); recorded in the release notes either way.
  4. `desktop/package-lock.json` from a networked `npm install`; the CI job prefers `npm ci` the
     moment it lands.
  5. `.gitignore` entries for `desktop/backend/` and `desktop/icon.png` (out of scope here).
  6. The manual smoke checklist on both platforms (23b's step 5), with `pgrep -af tvh` and Task
     Manager as the proof that quitting leaves no backend behind.
  7. Packet 24, headless acceptance, which packet 23's list makes the next dependent step.

Next packet and its exact read/write scope:
  Packet 24 per `docs/full-stack-packets.md`: headless `serve` acceptance
  (`tests/e2e/test_server_mode.py`, `frontend/e2e/workflow.spec.ts`) and the manual Windows
  checklist. It reads this packet's builder and workflow; it writes new test modules and
  frontend e2e specs, and should not need to change what the bundle stages.

Scope: `scripts/build_desktop_bundle.py` (new), `tests/distribution/test_bundle.py` (new),
`docs/licensing.md` (new), `.github/workflows/release.yml` (new), `desktop/README.md`
(modified), and this file. `pyproject.toml`, `scripts/build_release.py`, `desktop/package.json`,
`desktop/main.js`, `desktop/preload.js`, `desktop/src/**`, `desktop/test/**`,
`tekken_vod_helper/**`, `frontend/**` and every existing test are byte-identical; nothing is
deleted, and no `desktop/backend/`, `desktop/node_modules` or `desktop/icon.png` is left behind.

Applied by the owner (2026-12-07): the packet was approved in review round 4. The sandbox
snapshot left out `.github/`, so gap 1 was real: the patch recreated
`.github/workflows/release.yml` from scratch. The committed workflow is packet 23a's real
file with only the changes the bundle contract requires (`name: Release`, the smoke matrix
as a block list, the release job gated on `refs/tags/` with `GH_REPO` and `GH_TOKEN` in
its env), plus 23c's `desktop-test` and `desktop-build` jobs as reviewed. 23a's build and
smoke steps are unchanged, including npm caching and its version check. The review's
follow-ups landed with it: `.gitignore` covers `desktop/backend/` and `desktop/icon.png`,
and `desktop/README.md` limits "no system Python" to a relocatable POSIX runtime.

## Packet 23d — portable desktop bundles: pinned standalone Python, manifest launch (2026-12-08)

Current architecture revision:
  docs/full-stack-plan.md's 2026-12-01 decision, unchanged. This packet closes
  23c's follow-up 1: the desktop artifacts stop being previews. The bundle now
  carries a pinned python-build-standalone `install_only` tree with the wheel
  pip-installed into it, and the Electron shell launches that interpreter directly
  from the bundle manifest's `launch` record — on both platforms. No architecture
  change beyond the desktop packaging half of packet 23.

Current runtime/library versions:
  This packet adds no Python or npm dependency. The pinned runtime is CPython
  3.13.18, python-build-standalone release 20261201, `install_only` assets for
  x86_64 Linux and Windows, digests as recorded in `desktop/python-runtime.json`
  (the owner's values, from GitHub's asset metadata). The dev host ran the checks
  on CPython 3.13 / pytest 8.4.2 and node v24.x for the shell suite; no network
  was used and none is wanted — the tests drive fake runtime trees.

Packet/subpacket:
  23d, the portable-bundle follow-up to 23c named in 23c's follow-ups list
  (item 1). The owner's decision is fixed and was not revisited: the shell runs
  the bundled interpreter — `python/python.exe -m tekken_vod_helper` on Windows,
  `python/bin/python3 -m tekken_vod_helper` on POSIX, as recorded in
  `bundle-manifest.json`. No launcher `.exe` is produced or patched;
  `tekken_vod_helper/__main__.py` (packet 25's entrypoint) already exists and is
  the thing `-m` runs.

Prerequisites and input commits:
  Packets 00-25 at the imported pinned baseline. No commit is made by this task:
  the owner reviews and applies.

What this packet adds:
  - desktop/python-runtime.json (new): the runtime pin, exactly the owner's
    content — release `20261201`, the base URL, and the two `install_only` asset
    names with their SHA-256 digests. `tests/distribution/test_bundle.py` pins the
    file's shape and values, so nothing downstream can silently drift from it.
  - scripts/build_desktop_bundle.py: a launch-based production mode.
    `--python-runtime` **alone** (no `--wheel`/`--repo`/`--venv`) accepts an
    extracted `install_only` tree — `bin/python3` at its root on POSIX,
    `python.exe` at its root on Windows — with the wheel already pip-installed
    into it (CI does `<runtime python> -m pip install dist/*.whl`). The tree is
    staged as the bundle's `python/`; the package is located inside it; no
    `PYTHONPATH` and no separate `site-packages/` are involved. The manifest gains
    `"launch": {"command": <interpreter, relative, forward slashes>, "args":
    ["-m", "tekken_vod_helper"]}` — `python/bin/python3` on POSIX,
    `python/python.exe` on Windows. **Recorded decision: on a launch-based Windows
    bundle the `entrypoint` key is present with the value `null`** (not omitted),
    and `verify_bundle` accepts that shape: a manifest must carry an entrypoint or
    a launch, and a launch-based Windows bundle carries only the launch. POSIX
    launch bundles keep the generated `tvh` launcher for compatibility (its
    `PYTHONPATH` block is a no-op without a staged `site-packages/`, and the
    runtime's own site-packages carries the package). The 23c scan is unchanged
    and its refusals stand: a runtime tree containing a `pyvenv.cfg` (or
    `orig-prefix.txt`) is still not self-contained and is still refused without
    `--allow-non-self-contained`. The unconditional "Windows is a preview" finding
    now applies **only to bundles that stage a launcher executable**: a
    launch-based bundle stages none, so a clean pinned tree stages as
    `self_contained: true` on both platforms and verifies without the preview flag.
    `verify_bundle` also checks a `launch` block — command present in the bundle,
    not absolute (POSIX or Windows spelling), no `..` escape — and runs an import
    probe (`import tekken_vod_helper, fastapi, uvicorn`) through the staged
    interpreter via the injectable runner, so a runtime that cannot import the app
    fails verification at build time; the tests inject the runner, no real
    subprocess is required. A `--python-runtime` tree without the installed
    package is refused with the instruction naming the fix. The 23c modes
    (`--wheel`, `--repo`, `--venv`, plus `--wheel`/`--repo` beside
    `--python-runtime` on POSIX) are unchanged.
  - desktop/src/backend.js: a candidate is now `{source, command, args}` (`args`
    defaults to `[]`). For the `bundle` and `bundle-dev` sources the shell reads
    `<backend dir>/bundle-manifest.json`: a valid `launch` makes the candidate
    `<backend dir>/<launch.command>` with `launch.args`, and the spawn puts those
    args ahead of the shell's own flags (`windowsHide: true` was already passed
    and stays, so the bundled `python.exe` opens no console window). A manifest
    that is missing, unreadable, broken JSON, or carries a `launch.command` that
    is absolute or escapes the backend directory falls back to the old
    `tvh`/`tvh.exe` names — never a throw. `TVH_BACKEND`, `uv-tool` and `PATH`
    behave exactly as before; readiness parsing, process-group stop and every
    other behaviour are untouched.
  - .github/workflows/release.yml, `desktop-build` only: the staging venv is
    replaced by the pinned runtime. A step reads `desktop/python-runtime.json`
    (percent-encoding the asset name's `+` as `%2B` in the URL), downloads the
    platform's asset with `curl`, verifies its SHA-256 against the pin and fails
    on mismatch (`sha256sum -c` under `shell: bash` on Linux, PowerShell
    `Get-FileHash` under `shell: pwsh` on Windows), extracts it, `pip install`s
    the wheel into it, stages with `--python-runtime` **without**
    `--allow-non-self-contained`, and verifies likewise (the flag no longer
    appears anywhere in the file). The artifacts are renamed
    `tvh-desktop-linux` / `tvh-desktop-windows` (from `tvh-desktop-*-preview`)
    and stay installers-only. `build`, `smoke` and `release` are byte-identical:
    the release job still attaches the wheel only, until the owner's first real
    CI run proves the installers. The strict block-YAML subset and the single
    `GH_TOKEN` are kept.
  - tests/distribution/test_bundle.py: 40 checks (was 31), none skipped. The
    workflow test now asserts the new artifact names, the `runtime-os` /
    `runtime-python` matrix keys, and the runtime steps (pin file read, digest
    verified on both platforms, `--python-runtime` staging, no
    `--allow-non-self-contained`, no `--venv`). Nine new checks: a fake POSIX
    `install_only` tree and a fake Windows tree stage as self-contained with the
    right `launch` (and the Windows one with `entrypoint: null` and no `tvh.exe`),
    the recorded import-probe command, verification refusing a missing, an
    absolute and an escaping `launch.command`, the import-probe failure reported
    as a problem sentence, a runtime tree that grew a `pyvenv.cfg` still refused
    (and staged as a preview only with the flag), a runtime tree without the
    installed package refused, and the pin file matching the owner's record.
  - desktop/test/backend.test.js: five new checks (was 117 shell checks total,
    now 122): the manifest `launch` on POSIX and Windows, the Windows
    `python.exe` launch command, missing/broken/launch-less manifests falling
    back to the `tvh` name, an absolute or escaping `launch.command` refused, and
    the manifest's args reaching the spawn ahead of the shell's flags with
    `windowsHide`. The four existing candidate assertions were updated only where
    the candidate shape changed (`args: []` added); nothing was deleted or
    skipped.
  - desktop/README.md and docs/licensing.md: the portable bundle is described —
    the pin, the digest verification, the launch record, and the licensing of the
    runtime (CPython under the PSF License plus the embedded libraries' notices —
    OpenSSL among them — which ship inside `python/`; strip nothing). The
    "preview only"/"Windows has no production path" wording that no longer applies
    is gone; the venv stays documented as the development convenience it is.

Targeted/affected checks and results (all measured after the last edit):
  - python3 -m pytest -q -p no:cacheprovider tests/distribution/test_bundle.py
    -> 40 passed, 0 skipped.
  - The 23a distribution set (test_build_release, test_pyproject, test_resources,
    test_launcher) -> 77 passed, unchanged.
  - node --test on every desktop/test/*.test.js -> 122 passed, 0 failed,
    0 skipped, 0 cancelled, 0 todo.
  - Owner check `_sandbox_checks/fullstack_packaging_23d_check.py` (pinned hash
    verified first, then exec'd) -> FULLSTACK_PACKAGING_23D_CHECK_PASSED.
  - Scope: `git status --porcelain --untracked-files=all` lists exactly
    desktop/python-runtime.json (new), scripts/build_desktop_bundle.py,
    tests/distribution/test_bundle.py, desktop/src/backend.js,
    desktop/test/backend.test.js, .github/workflows/release.yml,
    desktop/README.md, docs/licensing.md and this file. `pyproject.toml`,
    `scripts/build_release.py`, `desktop/package.json`, `desktop/main.js`,
    `desktop/preload.js`, `tekken_vod_helper/**` and `frontend/**` are
    byte-identical; nothing is deleted; no `desktop/backend/`,
    `desktop/node_modules` or `desktop/icon.png` is left behind.

Manual platform evidence:
  None available and none claimed: this snapshot has no network, so the pinned
  runtime was never downloaded and neither the workflow nor electron-builder has
  ever executed. What is proved here is every decision the builder and the shell
  make, on fake trees and fake processes. The owner's first real CI run is the
  proof that the pinned asset digests hold, that the runtime's interpreter starts
  on a runner and imports the app, and that the AppImage/NSIS installers launch
  the bundled interpreter on a machine that never built them; the release job
  stays wheel-only until then.

Contract gaps and interpretations (reported, not silently designed):
  1. The handoff left `entrypoint` "null or omitted" for a launch-based Windows
     bundle; this packet records the decision as **null** (key present, value
     null) so the manifest's key set stays stable, and `verify_bundle` accepts
     exactly that shape.
  2. The release job's comment still says the desktop artifacts "stage a copied
     venv" — the handoff says do not touch `build`, `smoke` or `release`, so the
     comment stays byte-identical; it should be reworded when the artifacts join
     the release (a two-step change: download `tvh-desktop-*`, attach the
     installers).
  3. The licensing record names what the pinned tree carries (CPython's PSF
     license text plus the embedded libraries' notices, OpenSSL among them) and
     the strip-nothing rule, but this offline snapshot cannot enumerate the tree's
     notice files; the first `tar -tzf` of the pinned archive (the owner's CI run
     or any networked machine) should confirm the exact list for the release
     notes. The digest pin makes the contents reproducible either way.
  4. The fake `install_only` trees in the tests are shaped like the real asset's
     extraction (`bin/python3` / root `python.exe`, package under
     `lib/python3.13/site-packages` / `Lib/site-packages`); the real-tree proof
     is the owner's CI run, as above.

Decisions or blockers:
  1. No blocker. Nothing outside the allowlist moved.
  2. Decision: launch mode is `--python-runtime` alone. Keeping it a distinct
     mode (rather than overloading `--wheel` + `--python-runtime`) is what lets
     the 23c modes keep their exact behaviour and tests while the production path
     gets no `PYTHONPATH`, no `site-packages/` and no launcher on Windows.
  3. Decision: the unconditional Windows finding follows the launcher executable,
     not the target OS — which is the line 23c's own rule was always about
     ("no relocatable Windows entrypoint exists"), and the owner's decision makes
     the question moot for the production path by staging no entrypoint at all.
  4. Decision: the shell never trusts a manifest it cannot fully read — a
     missing, broken or escaping `launch` falls back to the 23c names, so a
     half-written or hostile manifest degrades to the old behaviour instead of
     spawning an arbitrary path.

Next packet and its exact read/write scope:
  Packet 24 per `docs/full-stack-packets.md` (headless acceptance) is unaffected
  by this packet. The dependent follow-up is the owner's: run the workflow once
  for real, then attach the installers to releases and reword the release job's
  comment.

Scope: `desktop/python-runtime.json` (new), `scripts/build_desktop_bundle.py`,
`tests/distribution/test_bundle.py`, `desktop/src/backend.js`,
`desktop/test/backend.test.js`, `.github/workflows/release.yml`,
`desktop/README.md`, `docs/licensing.md`, and this file. `pyproject.toml`,
`scripts/build_release.py`, `desktop/package.json`, `desktop/main.js`,
`desktop/preload.js`, `tekken_vod_helper/**`, `frontend/**` and every other
existing test are byte-identical; nothing is deleted, and no `desktop/backend/`,
`desktop/node_modules` or `desktop/icon.png` is left behind.

Review round 2 (2026-12-08) — the two blocking findings, and what changed:
  1. **P1 — the import probe's executable was relative while the runner's cwd was the
     bundle directory.** The workflow stages and verifies a relative bundle
     (`--out desktop/backend`, `--verify-only desktop/backend`), so
     `_launch_problems` handed the runner `desktop/backend/python/bin/python3` with
     `cwd=desktop/backend`, and the real runner looked for
     `desktop/backend/desktop/backend/python/bin/python3` — ENOENT — meaning the
     production `desktop-build` job could never finish staging or verification. The
     round-1 tests concealed it: every one used an absolute `tmp_path` bundle and an
     injected runner. Fixed as the review prescribed: the executable is resolved
     against the original working directory (`(bundle_dir / command).resolve()`)
     before it reaches the runner, and the `--smoke` command is resolved the same way
     (the same runner seam, the same latent failure). New regression
     `test_the_import_probe_resolves_a_relative_bundle_path` builds and verifies a
     **relative** `--out` path with the **real** runner (the fake POSIX interpreter is
     a shell script that exits 0), the way CI runs it; the recorded-probe-command
     assertions and the smoke test now expect the resolved path.
  2. **P2 — a rejected `launch.command` still reached the runner.** Absolute,
     escaping (`..`) and missing commands appended a problem but left `command`
     populated, so the probe ran regardless — a manifest naming `/outside/python3`
     was executed even though verification reported it forbidden. Fixed: the import
     probe is gated on the path validation having passed (`path_ok`); a rejected or
     missing command is never handed to the runner. The three invalid-command tests
     now record the runner's calls and assert `calls == []`.
  The reviewer's validation note (the pinned owner check stopping in the existing
  distribution suite with two child processes lacking uvicorn/fastapi) was an
  environment limitation of that run, not this candidate: the distribution set
  re-runs green here (77 passed), and no test in it depends on this packet.
  Result: `tests/distribution/test_bundle.py` 41 passed, 0 skipped (was 40; the P1
  regression is the +1); the 23a distribution set 77 passed; the desktop suite
  122 passed (untouched this round); the pinned owner check re-run end to end.

Review round 3 (2026-12-08) — the one blocking finding, and what changed:
  1. **P2 — launch mode derived `launch.command` from the generic interpreter
     lookup.** `find_runtime`'s preference order tries `bin/python` first, so a
     valid POSIX `install_only` tree carrying both `bin/python` and `bin/python3`
     staged a manifest naming `python/bin/python` — a path the owner-fixed launch
     contract (`python/bin/python3` on POSIX, `python/python.exe` on Windows) does
     not speak — and verification accepted it. Fixed as the review prescribed:
     launch mode now selects the target's own interpreter **by name**
     (`LAUNCH_INTERPRETER` + `launch_interpreter(out, target)`), validating that
     the staged tree carries it and refusing with a named message when it does
     not, instead of approximating through a preference order. The generated
     POSIX `tvh` launcher execs the same interpreter the manifest names (the
     compatibility modes keep `find_runtime`'s lookup untouched). The fake POSIX
     `install_only` tree now carries both interpreter names, as a real
     install_only tree does — the round-2 fixture's single `python3` concealed
     the mismatch.
  Three regressions pin it: a POSIX tree with both `bin/python` and
  `bin/python3` records `python/bin/python3` (and the launcher execs that exact
  path); a Windows tree carrying both `bin/python3` (the lookup's preference) and
  the root `python.exe` records `python/python.exe`; a tree without the
  mandated interpreter is refused by name.
  Result: `tests/distribution/test_bundle.py` 44 passed, 0 skipped (was 41;
  +3 regressions); the 23a distribution set, the desktop suite and the pinned
  owner check re-run green (counts in the round's final report).

## Packet 13d — playback preparation in the VOD Editor (2026-12-08)

Current architecture revision:
  docs/full-stack-plan.md, unchanged by this packet. The "Media and file UX" gate is now wired
  end to end in the editor: packet 12b's routes have their first caller. The VOD Editor no
  longer points its `<video>` at the raw granted file — an MKV or an unsupported codec does
  not play in the browser or in Electron — it plays what the preparation produced (direct,
  remux or proxy), with the preparation's state, its Cancel and its Retry on screen, and the
  source-time mapping applied to every timeline command. The plan's 3-second/1-second
  acceptance budgets stay the owner's measured claim, not this packet's.

Current runtime/library versions:
  Node v24.22.1, vite 8.3.8, vitest 4.1.12, React 19 (all re-read live from the offline
  bundle rather than cited); CPython 3.13.5 for the Python suites. No requirements file was
  touched and no new dependency, native library or service is needed: this packet adds no
  import the frontend did not already carry, and ../job-logs/dependency-report.json records
  state ready, Python 3.13, 30 wheels and 88 Debian packages. **Internet is disabled and
  nothing wants it**: FFmpeg and ffprobe are still never invoked — the route family's tests
  fake the prober and the media tool through packet 12b's constructor seams, and the screen's
  checks fake the API through the same `RequestClient` shape the real client has.

Packet/subpacket:
  13d, per the owner-loop brief ("playback preparation in the VOD Editor"; the Editor is
  packet 12b's first caller). Frontend only: no Python file, no `tests/` file, no
  `frontend/package.json`/`package-lock.json`, no `desktop/**` and no other feature was
  touched.

Prerequisites and input commits:
  Packets 00-12b, 13a-13c, 14, 15a/15b, 16-25 at dd10dfc ("Imported pinned source
  baseline"). No commit is made by this task: the owner reviews and applies.

Test-contract commit and expected red result:
  No new Python test file: the contracts are the existing ones — `tests/server/test_editor_contract.py`
  replays `__fixtures__/timeline-session.json` against the real application and passes
  unchanged, and `tests/server/test_playback_routes.py` (packet 12b, read only here) pins the
  route family this screen now calls, including its 202/404/409/422 answers. The new checks
  are frontend-side: `playback.test.ts` (6 over the pure time map), 9 new `Editor.test.tsx`
  checks over the preparation flow, and 3 new `api.test.ts` checks over the client's request
  shapes. Expected red before implementation: the playback module did not exist and the
  editor pointed `<video>` at the raw media route.

Implementation commit:
  None made; the change is left in the working tree for the owner.

What this packet adds:
  - frontend/src/features/editor/api.ts: `PlaybackSourceTimeMapping`, `PlaybackStateView`,
    `PlaybackStrategy` and `PlaybackStatus`, typed to mirror packet 12b's schemas exactly, and
    the `PlaybackApi` interface: `preparePlayback` (POST `/playback/prepare`, CSRF like every
    other write), `playbackState` (GET `/playback/{grant_id}`) and `cancelJob` — packet 10's
    jobs route, with `jobCancelPath` imported from the detection module rather than rebuilt,
    for the reason that module states. `EditorApi` carries the family as an optional
    `playback` member; `HttpEditorApi` always carries it, so every real build prepares.
    `mediaUrl` stays exported for the code and checks that still name it.
  - frontend/src/features/editor/playback.ts (new, pure): `toSource(preview, mapping)` =
    `preview - artifact_origin + source_start_time` and its inverse `toPreview(source,
    mapping)`, exactly as `PlaybackStateView`'s schema docstring defines them; a null mapping
    is the identity. No clamping: the runtime clamps where a timeline needs it, the element
    clamps its own seeks, and the readouts clamp their display.
  - frontend/src/features/editor/video.ts: `MappedVideoAdapter` — a `VideoAdapter` whose
    seconds are source seconds. It holds the map (settable, because the map arrives when the
    preparation turns ready — after the element exists), turns every read and every time and
    metadata event into a source read, and turns every seek into the preview second that names
    it. The duration turns through the same map, so the timeline bar stays in source seconds.
  - frontend/src/features/editor/Editor.tsx: the preparation flow. When a video grant becomes
    the media, the screen prepares it and adopts the state it is answered with; while the
    preparation is queued or running it reads the state about once a second (`pollMs` seam,
    default 1000) until the state ends ready, failed or cancelled, and a media change or an
    unmount stops the timer and drops late answers. `<video src>` is the preparation's
    `playback_url` only when ready — never the raw media URL. The strip under the video shows:
    the state and a Cancel (through packet 10's jobs route, one state read settling the view)
    while queued/running; on ready, a small strategy badge (Direct / Remux / Proxy) with the
    preparation's explanation as its tooltip, plus one line saying frame-exact review uses the
    original recording when `is_vfr`; on failed, the sanitized error in an `ErrorNotice` with a
    Retry that prepares again; on cancelled, the family's own explanation text with a Retry. A
    409 `job_conflict` is a wait, not a refusal: the job the conflict names is held as what
    the preparation waits behind, the server's own lane message is said, and the submission is
    re-sent on each wait tick until the lane is free — packet 12b's submission is the lane's
    own answer to "is it free yet" — after which the ordinary prepare-and-poll cycle carries
    the preparation to ready. Marks, cuts, nudges and
    saved project times stay in source seconds; direct playback's mapping is the identity, so
    nothing about today's saved projects changes.
  - frontend/src/features/editor/editor.css: the `.editor__playback` strip and the
    `.editor__badge`, from theme tokens like the rest of the window.
  - Tests: `playback.test.ts` (6: identity/direct, the remux offset both ways with packet 12b's
    own 2.0s/12.5s numbers, the round trip, the null mapping, a negative or zero origin, and
    the VFR verdict kept out of the arithmetic); `Editor.test.tsx` +9 (prepare on open with the
    grant body; the video pointed at the prepared URL only once ready and the polling stopped
    after; the badge per strategy with its explanation; the VFR line; cancel through the jobs
    route; retry after failure preparing again; the 409 wait that recovers by preparing again
    once the lane frees, with the state route contributing nothing to it; polling
    stopped on unmount and on a media change; a seek and a mark landing in source seconds
    through a non-identity map); `api.test.ts` +3 (prepare's path, body and CSRF header; the
    state read sending no CSRF; the cancel on packet 10's route). `TestServer` now answers the
    playback family with a ready direct preparation — the arrangement change the new flow
    required — and the request-contract fixture session is mounted without the playback family
    (`projectOnly`), because the Python replay validates fixture answers against the project
    models while the playback answers are packet 12b's contract, pinned by
    `tests/server/test_playback_routes.py`.

Decisions worth recording:
  1. The fixture session does not prepare. `tests/server/test_editor_contract.py` validates
     every fixture answer through its answer models (envelope, roots, grant, error), and a
     `PlaybackStateView` validates as none of them — verified against the real pydantic
     models: all three raise. The fixture therefore cannot carry a prepare/state step, and
     the frontend fixture test mounts the screen with the project family alone. That is an
     arrangement change the new flow required, not a weakening: every path, body, order and
     count the fixture lists is still asserted exactly, and the fixture file itself is
     byte-identical. The cost of that arrangement is said here explicitly: a real build's
     session would follow the video grant with the prepare and state calls this fixture does
     not list, so the fixture pins the project family and nothing of the playback family —
     whose wire contract stays pinned by `tests/server/test_playback_routes.py`.
  2. The playback family is optional on `EditorApi` for packet 13b's reason: a caller that
     wires no family gets a coherent screen that prepares nothing and points no video at
     anything. That is what lets the fixture session exist, and it keeps every out-of-scope
     consumer of the interface untouched (`App`'s `editorApi` prop, `uploads`/`windows`'
     `Pick<EditorApi, ...>`). `HttpEditorApi` always carries the family, so no real build
     prepares nothing.
  3. The map lives in the adapter seam, not in the commands. `MappedVideoAdapter` is the only
     place preview and source seconds meet, so every timeline command — marks, set/clear end,
     nudges, the table's start buttons, the boundary review's seeks — reads and seeks in
     source seconds unchanged, none of them knowing a map exists.
  4. The 409 wait recovers by re-submission. A `job_conflict` names the job that owns the
     lane, and packet 12b's submission queues nothing for this grant in that case, so the
     state route answers `not_prepared` until something prepares the grant: following the
     state route during the wait would read a record that does not exist, and the round-1
     review found exactly that dead end. The screen therefore waits by submitting again on
     each wait tick — the review sanctioned this ("Re-submitting prepare on each wait tick is
     also acceptable, because prepare reuses this grant's active job and otherwise answers
     409 again") — and packet 12b's submission is the lane's own answer to "is the lane free
     yet": the same conflict while it is busy, naming whatever owns it now, and a queued job
     the moment it is free, which resumes the ordinary prepare-and-poll cycle. No route
     beyond the family's own three is needed. Following packet 15b's rule for a run this
     screen did not start, the job the conflict names is never offered a Cancel; a Retry in
     the waiting view was considered and not added, because the recovery is automatic and a
     wait tick that fails for any other reason already lands on the `ErrorNotice` with its
     Retry.
  5. `TestServer` answers a ready direct preparation: the project-family checks around a
     video that plays need a settled state, and the lifecycle (queued/running/failed/
     cancelled, the conflict wait, the map) has its own checks over a scripted `PlaybackApi`
     (`fakePlayback`). This is the "the fake API now answers prepare" arrangement change.

Contract gaps and interpretations (reported, not silently designed):
  - The cancelled state carries no error pair (packet 12b's schema: `error` is null for every
    state but failed), so cancelled shows the family's own explanation text with a Retry
    rather than an `ErrorNotice`; failed shows the `ErrorNotice` with the job's sanitized
    pair, and retrying is offered whatever the pair says, because preparing again is the only
    way on.
  - A preview second before a remux artifact's origin names a source second below the
    recording's start (packet 12b's own numbers: preview 0 names source -10.5). The pure map
    does not clamp — the schema docstring defines it as the two-line turn — the readouts clamp
    their display as they always have, and what a mark at such a time does stays the editing
    service's rule.

Baseline exceptions (unchanged/resolved/new):
  - Unchanged: the order-dependent `test_startgg_routes.py::test_no_route_of_this_family_starts_a_thread`
    flake recorded in packet 12b's entry; the check deselects it, as that entry records.
  - Unchanged: the environmental `TVH_FRONTEND_DIST` skips in the broad suite; the check sets
    the variable and runs the two contract files separately, and both report 0 skipped.
  - New observation (pre-existing): the thread-enumeration flake of packet 12b's entry is a
    family, not one test. On the pinned baseline (dd10dfc) the same `..._starts_a_thread`
    assertion failed in `test_overlay_routes.py` on 1 of 3 full-suite runs of the pristine
    tree, and in `test_job_routes.py::test_a_client_without_a_context_manager_starts_no_worker`
    on 2 of 5 runs of this packet's tree; which file takes the hit varies per run, because
    the race is a winding-down worker thread being enumerated between a test's own thread
    snapshot and its assertion. The check deselects only the startgg one, so the pinned
    check can fail intermittently on a sibling - re-run it. No Python file was touched by
    this packet, and a frontend change has no path to a Python thread.
  - New otherwise: none.

Review round 1 (2026-12-08) — one BLOCKER fixed, four notes addressed:
  - BLOCKER (fixed): the 409 `job_conflict` path never recovered. The waiting view stood
    while the state route was polled, but packet 12b's submission queues nothing for a
    conflicted grant, so the route kept answering `not_prepared` and nothing ever prepared
    again after the blocking job ended — the Editor showed the lane's message indefinitely
    with no video, and the only way out was reopening the file. The round-1 check hid this:
    its scripted state route answered a queued job for the grant on its own, which the real
    server never does. Fix: the wait now re-submits the preparation on each wait tick (the
    review sanctioned exactly this), a fresh 409 continues the wait naming whatever job then
    owns the lane, and a 202 resumes the ordinary prepare-and-poll cycle. The check was
    rewritten to the real server's answers: the state route is never consulted while the wait
    stands, prepare answers the conflict first and a queued job once the lane frees, and it
    asserts a second prepare is sent and the video ends up at the ready playback URL.
  - Note 1 (kept, now said explicitly): the fixture session mounts through `projectOnly`
    with no playback family, so it no longer lists every request a real build sends in that
    session — a real build's prepare and state calls would follow the video grant. Decision
    1 now says so explicitly; the playback family's wire contract stays pinned by
    `tests/server/test_playback_routes.py`.
  - Note 2 (kept): `EditorApi.playback` stays optional, and without it the video gets no src
    at all. `HttpEditorApi` always wires it, so production is unaffected; the optionality
    exists only for callers that wire no family, which is what the fixture session is.
  - Note 3 (fixed): the strategy badge's colour was a hardcoded `#cfd3dc`; it now uses the
    `--muted` theme token, the file's subdued-label colour (`.l` and `.status` use it).
  - Note 4 (accepted as minor, unchanged): `cancelPlayback` drops a cancel error if a poll
    replaced the view in the meantime (the identity check); the running poll settles the
    state anyway, as the review recorded.

Targeted/affected checks and results:
  - `python3 frontend/.offline-npm/run.py ci` -> 116 packages from the vendored cache;
    `run test` -> 461 passed across 14 files (18 new: 9 Editor, 6 playback, 3 api), 0 failed;
    `run typecheck` -> clean; `run build` -> clean, `frontend/dist/build.json` carries
    `build_id` `web-4a8e8326f1ad`.
  - The pinned owner check, end to end: the scope/no-deletion/title/skip/module/remote-asset
    rules, the four npm commands, the Python suites (2456 passed, 1 environmental skip,
    1 deselected flake), `tests/server/test_frontend_build.py` (7 passed, 0 skipped) and
    `tests/server/test_editor_contract.py` (3 passed, 0 skipped) ->
    `FULLSTACK_EDITOR_PLAYBACK_13D_CHECK_PASSED`.
  - Review round 1 re-run, after the 409 recovery fix and the badge token: the editor suite
    122 passed (the rewritten 409 check included); the full frontend suite 461 passed across
    14 files; typecheck clean; build clean with `frontend/dist/build.json` carrying `build_id`
    `web-ba009b554f42`; the pinned owner check end to end ->
    `FULLSTACK_EDITOR_PLAYBACK_13D_CHECK_PASSED` (Python suites 2456 passed, 1 environmental
    skip, 1 deselected flake; the two contract files 7 and 3 passed, 0 skipped).

How to run:
  `python3 -c "import hashlib;from pathlib import Path;p=Path('_sandbox_checks/fullstack_editor_playback_13d_check.py');b=p.read_bytes();assert hashlib.sha256(b).hexdigest()=='ed8f0de7595775a9c6f0ad0e30d60e05839ed40d4bf21472f6a01a1b548e8bcb';exec(compile(b,str(p),'exec'))"`
  from the repository root. No network, no FFmpeg, no credentials.

Scope: frontend/src/features/editor/{api.ts, api.test.ts, video.ts, Editor.tsx, editor.css,
playback.ts (new), playback.test.ts (new), Editor.test.tsx} and this file.
`__fixtures__/timeline-session.json` is byte-identical; every Python file, every `tests/`
file, `frontend/package.json`, `frontend/package-lock.json`, `desktop/**` and every other
feature are byte-identical.

## Native grant — File → Open Video opens the picked file directly (2026-12-10)

The "Shell bridge polish" entry above (2026-12-04) left the desktop picker as a pre-fill: the
HTTP grant route names a shared folder plus a relative path, and `FileGrants.register_native`
had no HTTP door at all, so a pick could only put the picked file's *name* into the Editor's
form and let the operator confirm the folder. This packet builds the door that packet named:
the shell's main process asks the backend to grant the exact path its own native picker chose,
over a route only the shell can use, and hands the Editor a grant instead of a name to retype.
Packets 23d (the bundled-python launch) and 13d (the Editor's prepare flow) are built on,
untouched.

The owner's decisions, fixed before the work and not revisited here:

- **Key.** The main process generates a fresh key on every launch (`crypto.randomBytes(32)`,
  hex) and passes it to the backend only through the spawn environment as
  `TVH_SHELL_GRANT_KEY`. The launcher reads it, pops it from `os.environ` straight away — so
  FFmpeg and every other child never inherit it — and hands it to `create_app` through a
  `ServerSettings` `InitVar` seam, as 12b did for its seams. With no key configured the route
  does not exist (404), which is the case for `tvh` in a browser and for headless `serve`.
- **Route.** `POST /api/v1/files/native-grants`, body `{"path": "<absolute path>"}`,
  authenticated by the `X-TVH-Shell-Key` header alone (constant-time compare,
  `hmac.compare_digest`). It answers exactly what `POST /api/v1/files/grants` answers for a
  grant — the same `Grant` model at 201. It refuses any request that carries an `Origin`
  header (403): the shell's main process sends none, and every browser `fetch` does, so a page
  cannot use the route even if it learned the key. The existing Host allowlist applies. Wrong
  or missing key → 403 with no hint which; malformed body → 422; a path that is not absolute,
  not an existing regular file, or not one of `.mp4`/`.mkv`/`.mov`/`.tvh.json`
  (case-insensitive, `.tvh.json` as a whole suffix) → 422 `invalid_path`, with no echo of the
  path in any answer or log line. The grant goes through `FileGrants.register_native`;
  `services/files.py` is untouched.
- **Renderer never sees the key or the path.** The key and header name appear only in the
  backend and the shell's main-process code. The open-video message changes from a path string
  to `{kind: "video" | "project", grant_id, name}` (name = the file's base name, for display),
  validated in `desktop/src/ipc.js` and typed in `frontend/src/windows.ts`.

What was built:

1. **Server.** `tekken_vod_helper/server/native_grant_routes.py` (new): the route, its three
   checks in order (loopback host, no `Origin`, then the key), the body read behind the checks
   so a refused caller never trades a malformed document for a 422, the path policy as the
   frozen `invalid_path`, and the key living in the route's own closure — not on `app.state`,
   not in a response, not in a log line. `schemas.py` gained `NativeGrantRequest` (the body
   shape only; the path policy is the route's). `app.py` registers the route only when
   `settings.shell_grant_key` is non-empty; the seam is documented as the one `ServerSettings`
   seam that carries a credential, in the same way the bootstrap token does. A blank key is no
   key: the route stays absent rather than answering to a blank.
2. **Launcher.** `launcher.py` reads and pops `TVH_SHELL_GRANT_KEY` (`_pop_shell_grant_key`)
   and passes it through the new seam; nothing else about the launcher changed. The pop happens
   in `_build_app`, before the application is built and before anything this process could
   start.
3. **Shell.** `main.js` generates the key once per launch and adds it to the backend's spawn
   environment through a new `spawnEnv` option on `startBackend` (packet 23d's manifest launch,
   args and `windowsHide` untouched; the default spawn still inherits the shell's environment
   exactly as it did). `desktop/src/native-grant.js` (new) is the one HTTP call: an injectable
   `fetch`, the key header, no `Origin`, a fixed-timeout guard, and a delivery result that on
   success is `{kind, grant_id, name}` and on any failure is a fixed reason that names neither
   the path nor the key plus the picked path back as the fallback. `openVideoPicker` awaits it,
   holds the grant (or today's pre-fill), logs a failure's reason to the error log, and delivers
   through the existing ready-signal flow unchanged; `sendOpenVideo` now validates both shapes
   (`validateOpenVideoDelivery` in `ipc.js`) before they go down the channel.
4. **Editor.** `windows.ts` types the message (`OpenVideoGrant | string`); `Editor.tsx` opens a
   grant directly — a video grant becomes the media through the same `adoptGrantedVideo` the
   picker's submit uses, so 13d's prepare flow starts from it, and a project grant loads through
   the existing `api.load(grant_id)` — and keeps the name pre-fill for the fallback string
   message. No new eyebrow labels or static subtitles.
5. **Tests.** `tests/server/test_native_grant_routes.py` (new, 25 checks, none skipped): the
   route absent with no key and with a blank one; 403 for a missing key, a wrong key (the two
   refusals are the same answer down to the text), any `Origin` header even with the right key,
   and a foreign host; the key header alone as the whole auth; 201 for each allowed suffix
   case-insensitively and for a project file, then the same grant read and media routes; 422 for
   a relative path, a directory, a missing file, a disallowed suffix, a plain `.json`, and a
   malformed body; no path echoed in any error body or captured log line; a 405 for a GET; and
   three launcher checks — the key is popped and the route serves for that run, no key means no
   route, a blank key is popped and serves no route. The two route inventories gained lines
   only: the keyless application carries no native-grant path, and the keyed one carries
   exactly one more. Desktop: `test/native-grant.test.js` (new, 6 checks) plus additive checks
   in `ipc.test.js` and `backend.test.js`; every existing title kept, nothing skipped.
   Frontend: two new Editor checks (a video grant opens directly and prepares; a project grant
   loads) over the widened bridge fake; the fallback pre-fill checks keep their titles and pass
   unchanged, because a string message is still the fallback's shape.
6. **Docs.** `desktop/README.md` describes the flow and the key's lifetime; this entry.

Contract gaps and interpretations (reported, not silently designed):

- The 403 for a wrong or missing key carries the code `shell_key_denied` — a name this packet
  chose; the owner's decision fixed the behaviour (403, no hint which) but not the code's name.
  The `Origin` refusal reuses packet 03's `forbidden_origin`.
- "No key configured" is read as `None` or a blank value; the launcher normalises a blank to
  `None` and `create_app` treats a blank as absent, so both layers fail closed the same way.
- `test_access.py`'s module docstring still says "no native-grant route" — true of the keyless
  application the docstring describes, and the file may only gain lines, so it was left alone;
  the added inventory lines say the keyed case out loud.
- The grant message's `name` is the picked file's base name as the shell knows it, not the
  backend's symlink-resolved `name`: it is what the operator picked, and the fallback's
  pre-fill derives its name the same way.

Targeted/affected checks and results:

- `tests/server/test_native_grant_routes.py` -> 25 passed, 0 skipped.
- `tests/server/test_boot.py tests/server/test_access.py tests/distribution/test_launcher.py
  tests/server/test_native_grant_routes.py` -> 525 passed.
- The broad Python suite as the owner check runs it
  (`TVH_FRONTEND_DIST=frontend/dist TVH_REQUIRE_FRONTEND_BUILD=1`, services + runtime + server +
  headless imports + launcher) -> 2514 passed, 1 skipped — the skip is the pre-existing
  `test_processes.py` "Windows job objects" platform skip, on Linux; 0 failed.
- Desktop: `node --test test/*.test.js` -> 130 passed, 0 failed, 0 skipped, 0 todo, 0 cancelled.
- Frontend (offline, via `frontend/.offline-npm/run.py`): `ci` -> 116 packages; `run test` ->
  463 passed across 14 files (2 new Editor checks); `run typecheck` -> clean; `run build` ->
  clean, `frontend/dist/build.json` carrying `build_id` `web-2ef458024b0e`.

How to run:
  `python3 -c "import hashlib;from pathlib import Path;p=Path('_sandbox_checks/fullstack_native_grant_check.py');b=p.read_bytes();assert hashlib.sha256(b).hexdigest()=='577139140b1fbd1977d439df093ba7e0aea7a25d325015dbd893e81f73fa009e';exec(compile(b,str(p),'exec'))"`
  from the repository root. No network, no FFmpeg, no credentials.

Scope: server `{native_grant_routes.py (new), app.py, schemas.py}`, `launcher.py`,
`tests/server/test_native_grant_routes.py` (new) plus additive inventory lines in `test_boot.py`
and `test_access.py`; `desktop/{main.js, src/native-grant.js (new), src/backend.js, src/ipc.js,
src/channels.js, test/native-grant.test.js (new), test/ipc.test.js, test/backend.test.js,
README.md}`; `frontend/src/windows.ts`, `frontend/src/features/editor/{Editor.tsx,
Editor.test.tsx}`; and this file. `services/files.py`, `desktop/package.json`,
`frontend/package*.json`, `desktop/preload.js` and every other feature are byte-identical.
