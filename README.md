# Tekken VOD Helper

A small desktop app for turning a local Tekken tournament recording into match clips.

The first version is a manual-review workflow:

- Open a local video file, including MKV.
- Scrub through preview frames, or play the video with sound in the preview pane through VLC.
- Mark where each new match begins.
- Optionally mark explicit match ends.
- Assign player names and characters.
- Set a project event name for exported thumbnails and upload text.
- Export one folder per match with:
  - sliced `.mp4` clip,
  - generated `thumbnail.jpg`,
  - upload-ready `title.txt` and `description.txt`,
  - `match.json` metadata.

## Requirements

- Python 3.8+ (the desktop app; the headless backend targets Python 3.13 — see [docs/full-stack-plan.md](docs/full-stack-plan.md))
- FFmpeg and ffprobe
- VLC media player, for embedded video playback
- Pillow

Python dependencies are split by what needs a display:

| File | Installs |
| --- | --- |
| `requirements.txt` | Everything below, for the desktop app (what the Windows setup script installs) |
| `requirements-base.txt` | Pillow, websocket-client — headless backend, integrations, detection |
| `requirements-desktop-legacy.txt` | base + customtkinter, python-vlc — the legacy Tk shell |
| `requirements-test.txt` | base + pytest |

`requirements.txt` resolves to the same set it always did, so existing setups are unaffected. Install only `requirements-base.txt` on a machine with no display; Tk itself comes from the interpreter (bundled by the Windows installer, `python3-tk` on Linux) and is not installed by a wheel.

## Windows Setup

Clone the repository, then run the setup script from the repository root:

```powershell
git clone <repository-url>
cd tekken-vod-helper
.\scripts\setup-windows-shortcut.ps1
```

The script creates `.venv` if needed, installs `requirements.txt`, and adds a **Tekken VOD Helper** shortcut to the current user's Start Menu. The shortcut runs:

```text
.venv\Scripts\pythonw.exe -m tekken_vod_helper
```

It uses the checked-in `tekken_vod_helper\kwtekken-icon.ico`, so the Start Menu entry and launched app use the KW Tekken icon. To refresh dependencies or repair the shortcut after moving the clone, run the setup script again.

Install FFmpeg separately and either add it to `PATH` or configure `ffmpeg.exe` and `ffprobe.exe` in **Settings**. Install VLC separately so `python-vlc` can load the VLC runtime for embedded playback.

Optional setup flags:

```powershell
.\scripts\setup-windows-shortcut.ps1 -Desktop
.\scripts\setup-windows-shortcut.ps1 -SkipDependencies
```

`-Desktop` also creates a desktop shortcut. `-SkipDependencies` only creates or repairs shortcuts.

## Manual Development Setup

Create and activate a virtual environment, then install Python dependencies. Use `requirements.txt` for the desktop app; on a machine with no display, `requirements-base.txt` is enough for the headless code. The Pillow pin is chosen by interpreter version — 10.4 below 3.9, 11.3 on 3.9, and 12 on 3.10 and newer; that last choice is a pin policy, and on Python 3.14 it installs Pillow 12 because Pillow 10.x does not support Python 3.14:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

To run the test suite, install `requirements-test.txt` as well.

## Run

The recovered local match detector and streamed, Qwen-driven historical backtests
share the same pipeline: see [boundary detection and backtesting](docs/boundary-workflow.md).
Its runtime context follows [the recovered cutting policy](docs/cutting-policy.md).

```powershell
python -m tekken_vod_helper
```

App-level commands live in the menu bar:

- **File**: open video, load/save project, exit.
- **Settings**: configure output override, portraits, FFmpeg paths, and re-encoding.

Use the large **Export Clips** button under the match editor to export the current project.

Set **Event** above the match list to include the event name in thumbnails, metadata, titles, and descriptions. Choose an optional thumbnail background image in **Settings -> Thumbnail background**. Put reusable social links or other upload boilerplate in **Settings -> Description boilerplate**.

## Frontend

The web UI is a React/TypeScript/Vite application in `frontend/`, served by the same process as the API. Node is only needed to build it; the packaged app ships its output.

```powershell
python frontend/.offline-npm/run.py ci   # or: npm ci, from frontend/
python frontend/.offline-npm/run.py run build
python -m tekken_vod_helper.server --data-dir DIR --static-dir frontend/dist
```

The server prints a one-time bootstrap link when it starts; open that link in your browser to sign the session in. `frontend/dist/build.json` carries the build id the server reports at `/api/v1/health`. Use `python frontend/.offline-npm/run.py run test` or `run typecheck` for the frontend checks. See [the full-stack plan](docs/full-stack-plan.md) and [the packet ledger](docs/full-stack-progress.md).

## Portraits

By default, portraits load from the repository-level `portraits` folder. You can override the folder in **Settings**. If a saved project points to a portrait folder that no longer exists, the app falls back to the default portraits.

Portrait filenames should match character names after simple normalization:

- `Jin.png`
- `Devil Jin.jpg`
- `jack-8.webp`

The character selectors are editable, so new characters or local aliases can be typed directly.

## Developer Roster Update

Roster sync is a developer-only workflow. Update the bundled character list and portraits from the command line:

You can also run it from the command line:

```powershell
python scripts/sync_roster.py --download-portraits --portraits portraits
```

The generated portrait filenames are normalized from the visible character names, such as `Devil_Jin.png` and `Armor_King.webp`, so the thumbnail exporter can match them automatically.

For offline use, `scripts/import_roster_html.py` still accepts a saved fighters HTML file.

Larger knees-up / full-body renders from each fighter's tekken.com page can be saved as reference assets with `python scripts/sync_full_renders.py` (writes `portraits_full/` plus `manifest.json`; `--only-missing` adds new fighters only). The app does not use these; thumbnails still use `portraits/`.

## Export Notes

By default, clips export next to the source video in a folder named `<video name>_matches`. Set an output override in **Settings** if you want a fixed export location.

Explicit match ends are used when set. If a match has no end marked, export uses the next match start as its end, and the final match uses the video duration.

By default, clips export as `.mp4` using FFmpeg stream copy/remux for speed. Enable **Re-encode for more exact cuts** in **Settings** when starts need to be closer to the exact marked frame or the source codecs cannot be remuxed into MP4.

Each match folder also includes `title.txt` and `description.txt` for manual YouTube uploads without using the YouTube API.

Exports also create an `_youtube_uploads` folder inside the output directory. All exported `.mp4` files are copied there with stable `tvh-...` IDs in their filenames so the whole folder can be drag-dropped into YouTube Studio at once. Each match folder includes a `youtube.json` file, and `_youtube_uploads/manifest.json` points from each video file to its generated title, description, thumbnail, and match metadata.

In **Upload Manager**, click **Load Videos** and **Load Metadata Folder...**. Matching accepts spaces or underscores in place of the upload ID's hyphens. The status shows whether a match came from the title or a saved YouTube video ID. For missing IDs or ambiguous uploads, select the YouTube row and use **Match Selected Video...**. Manual matches and matches submitted to YouTube are saved in `_youtube_uploads/video_matches.json`, so they survive title changes; keep this file with the export folder.

The playlist dropdown applies to all videos in the submitted batch. It suggests a close event-name match when the tournament numbers agree; review the suggestion or choose **No playlist change**. Submission adds videos without duplicating existing playlist entries. Review each matched entry, save its changes locally, and use **Submit to YouTube...** to confirm the updates and playlist choice.

Generated titles over 100 characters first drop the edition subtitle (such as `CAFÉ EDITION`), then the round if necessary, keeping the tournament name (such as `Basement Brawl #7`). Loading existing metadata uses the same rule. Exceptionally long matchup text is shortened at a word boundary with an ellipsis while retaining the tournament name.

Selecting a matched video defaults its pending visibility to **Public**. You can override that choice. **Save All Pending Changes** prepares all matched metadata and pending edits for submission, including videos you have not selected individually; untouched matched entries default to Public. Unmatched entries are skipped. Saving locally does not submit changes to YouTube.

## YouTube 1440p Upscale

To upscale exported clips to 1440p with NVIDIA NVENC before uploading to YouTube:

```powershell
.\scripts\upscale-to-1440p.ps1
```

By default, this reads videos from `C:\Users\ak\Videos` and writes `.mp4` files to `C:\Users\ak\Videos\youtube_1440p`.

Useful options:

```powershell
.\scripts\upscale-to-1440p.ps1 -InputDir "C:\path\to\clips"
.\scripts\upscale-to-1440p.ps1 -InputDir "C:\path\to\clips" -Recurse
.\scripts\upscale-to-1440p.ps1 -Cq 16
.\scripts\upscale-to-1440p.ps1 -NvencPreset p7
```

Lower `-Cq` values produce larger, higher-quality files. The default is `18`.
The default NVENC preset is `p5`, which is faster than `p7` and still a good fit for 1440p YouTube uploads that will be re-encoded.
