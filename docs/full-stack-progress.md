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

Next packet and its exact read/write scope:
  Packet 01 — headless thumbnail imports and dependency boundary.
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
