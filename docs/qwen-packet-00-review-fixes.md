# Packet 00 verification and required fixes

Reviewed 2026-10-21 on `plan/full-stack-single-app` at `ebb6a15`.
Scope: Qwen commits `cc59d3e` and `ebb6a15` relative to `3f141cb`.
Only packet 00 has been implemented; there is no full stack runtime to verify yet.
No production changes were found. Fix the characterization tests before packet 01.

## Checks actually run

```bash
.venv/bin/python -m pytest tests/test_migration_fixtures.py -q
# 17 passed

.venv/bin/python -m pytest -q
# Collection stops: tkinter missing in test_app_export_jobs.py,
# test_overlay_integration.py, test_project_recovery.py (existing limitation).

.venv/bin/python -m pytest -q \
  --ignore=tests/test_app_export_jobs.py \
  --ignore=tests/test_overlay_integration.py \
  --ignore=tests/test_project_recovery.py
# 192 passed, 2 failed, 1 skipped, 2 xfailed, 11 passing subtests.
# The same two existing tests/test_boundary_metadata.py player-order failures.

git diff 3f141cb..HEAD --check
# Passes.
```

The additional review probes below used temporary in-memory patches only. They
did not change Qwen's code or fixtures. No native Windows run was available.

## F1 — P1: writer test escapes tmp_path on Windows

Location: `tests/test_migration_fixtures.py:438–456`.

`VIRTUAL_ROOT = "C:/exports/basement-brawl-7"` is relative on Linux but absolute on
Windows. Changing cwd to `tmp_path` therefore does not contain the writes on the
primary release platform. The test can create/overwrite files in a real
`C:\exports\basement-brawl-7` or fail with permissions. Later relocation tests can
also find those generated origin files instead of exercising fallback resolution.

Confirmed with Python's platform-independent Windows path parser:
`PureWindowsPath(VIRTUAL_ROOT).is_absolute()` is True, and joining it to a Windows
temporary directory discards that directory. This is a verified path-semantics
issue, not a claimed Windows execution result.

The byte comparisons also depend on Linux output: native `Path` strings use
backslashes on Windows and text-mode writers may use CRLF. The checked-in goldens
use forward slashes/LF, so a native Windows run can fail despite equivalent output.
Assertions that fixed `C:/exports/...` paths do not exist also depend on host state.

Required change:

- Build all writable jobs with a real export root under `tmp_path`. Do not pass
  the virtual origin root to any writer. Avoid changing the process cwd.
- Compare generated JSON semantically against fixed goldens, translating only
  known path fields from the temporary output root to the canonical fixture root
  and normalizing separators in those path fields. Assert generated path ownership
  separately; do not normalize arbitrary string fields or discard path assertions.
- Compare text sidecars after universal-newline decoding, preserving exact text
  and the single trailing newline. Keep byte checks on static fixtures if useful.
- Make relocation tests deterministic: copy fixtures into `tmp_path`, and change
  only that temporary manifest's origin references to a guaranteed missing root
  under `tmp_path`. Assert fallback finds each copied sidecar, not origin content.
- Keep virtual fixture paths as data. Remove assertions about whether a fixed
  path exists on the actual host. Do not change production code or regenerate
  goldens just to accommodate this.

Acceptance: regressions verify all write targets stay under `tmp_path`, including
when a Windows-looking origin is present as fixture data. Native Windows must pass
without using C:\exports; report a Windows check as pending if unavailable.

## F2 — P2: headless fixture leaks fake GUI imports

Location: `tests/test_migration_fixtures.py:136–197`.

Teardown removes selected `sys.modules` entries but leaves the imported controller
on `tekken_vod_helper.app` (the package attribute). It also leaves
`tekken_vod_helper.thumbnails` and `PIL.ImageTk` cached with references to fake Tk.
On Tk-capable hosts it unconditionally removes an existing real controller entry
instead of restoring the prior state. These effects make later imports/tests
dependent on test order and can conceal the headless-import problem packet 01 is
supposed to expose.

Confirmed by calling `pytest.main` for the 17 tests inside a fresh interpreter:
after completion, `tekken_vod_helper.app` still exists with a base class defined in
`test_migration_fixtures`; `PIL.ImageTk.tkinter` references the stub module, while
`tkinter` is no longer in `sys.modules`.

Required change: isolate stub-backed controller imports and their behavior checks
in a dedicated subprocess, or fully restore all touched modules AND package
attributes, including pre-existing identities and transitive ImageTk imports.
Subprocess isolation is recommended because the dependency graph is easy to miss.
Keep pure model/fixture tests in the ordinary pytest process. Do not globally stub
Tk in conftest or make the existing GUI-dependent collection failures disappear.

Acceptance: a fresh-process regression snapshots relevant imports/package
attributes before and after running the legacy checks, and detects stub leakage.
Check failure-path cleanup too. Where real modules are already loaded, preserve
their identities. Do not claim this supplies headless production support.

## F3 — P2: manifest writer has no golden-output coverage

Location: `tests/test_migration_fixtures.py:387–456`.

The suite validates the stored manifest and invokes the live sidecar writers, but
never invokes `_write_youtube_manifest`. A regression in the actual manifest
writer is therefore invisible to these characterization tests.

Confirmed by a pytest review plugin replacing
`legacy_app.TekkenVodHelperApp._write_youtube_manifest` with a function that raises
`AssertionError` whenever called: all 17 tests still passed. The patch lived only
in that probe process.

Required change: invoke the actual manifest writer using jobs rooted in
`tmp_path`, then compare its complete JSON output against the fixed manifest
using the narrowly scoped path translation from F1. Assert version, upload root,
entry order/count, IDs, filenames, folders and every sidecar reference.

Acceptance: temporarily replace the writer with a no-op or change one manifest
field in memory; the new characterization check must fail. Restore the patch
after the probe. Never change expectations to accept broken writer output.

## Execution order for Qwen

Use three small fix subpackets: F1, F2, then F3. For each, first write a regression
that exposes the issue, record the expected failure, then repair only test
infrastructure/coverage. These are explicitly authorized revisions to the packet
00 tests following review, not permission to weaken the behavioral contract.
Preserve the current fixed upload IDs, titles, project schema and sidecar values.

Read allowlist:

- This review, `docs/full-stack-qwen.md`, and packet 00 in the backlog.
- `tests/test_migration_fixtures.py` and its existing fixtures.
- Only relevant controller export/manifest/relocation methods and import header.
- `tekken_vod_helper/thumbnails.py` import header for F2.

Write allowlist:

- `tests/test_migration_fixtures.py`.
- At most one new helper and one focused regression test under `tests/`, if needed
  for subprocess isolation. Use filenames that ordinary pytest will collect only
  when intended; no import-time controller loading in the parent process.
- `docs/full-stack-progress.md` (record these findings, changes, commands/results,
  any pending Windows check, and the revised next step).

Do not modify production code, dependencies, cutting policy or checked-in goldens.
Do not touch pre-existing untracked handoff/recovery files or run/regenerate the
scratch `.qwen/tmp/generate_migration_golden.py`; it repeats the unsafe path pattern.
Do not begin packet 01 in this fix task.

Run targeted tests after each subpacket, then the baseline command above. Existing
Tk collection blockers and the two boundary-order failures remain separate.
Also run `git diff --check`. Commit only explicitly allowlisted files if committing;
never use `git add .` in this workspace.

## Copyable handoff prompt

```text
Fix packet 00 according to docs/qwen-packet-00-review-fixes.md on branch
plan/full-stack-single-app. Read that file first, then only the source slices
listed there. Resolve F1 (Windows/temp-path containment and portable comparisons),
F2 (headless stub import isolation), and F3 (actual manifest writer coverage), in
that order as small test-first subpackets. Keep golden values and production
behavior unchanged. Follow the exact write allowlist, verify the regressions fail
before repairing each issue, run targeted tests and the documented baseline, and
update docs/full-stack-progress.md with evidence. Do not begin packet 01. Report
Windows validation as pending unless you actually run it on Windows. Finish with
the changes, test results, and any remaining limitation.
```
