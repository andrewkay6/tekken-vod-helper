# Third-party licensing record

What Tekken VOD Helper ships, what each piece is licensed under, and what the shipped
app must therefore do. Recorded by packet 23c (2026-12-07) because that packet is the
first one that redistributes runtimes and media tools inside the desktop bundle; the
packet 23 contract asked for exactly this record ("record packaging/licensing decisions
if redistributing FFmpeg or other runtimes").

This is an engineering record, not legal advice. The owner makes the final licensing
calls; the point of the document is that no redistribution decision is made silently and
every obligation has a name attached to it.

## What the desktop bundle contains

`scripts/build_desktop_bundle.py` stages, into `desktop/backend/` (copied into the
installed app by `electron-builder`'s `extraResources`):

| Piece | Where it comes from | Licensed under |
| --- | --- | --- |
| The app's own Python package (`tekken_vod_helper/`) | the packet 23a wheel, built from this repository | the project's own license (see below — currently none declared) |
| The built web UI (`_web/`) | the same wheel | ditto |
| A Python interpreter (`python/`) | the pinned python-build-standalone `install_only` tree (`desktop/python-runtime.json`), wheel installed into it; or a venv (development only) | PSF License + the embedded libraries' notices (see below) |
| The wheel's Python dependencies (FastAPI, Uvicorn, Pillow, websocket-client, opentelemetry-api) | installed into the staged runtime | per package (see below) |
| `ffmpeg` / `ffprobe` (optional) | `--ffmpeg-dir` — **packet 23c's CI stages no FFmpeg**; the app runs on the operator's system install (see below) | FFmpeg's license — LGPL or GPL depending on the build (see below) |
| The app icon (`kwtekken-icon.png`, staged as `desktop/icon.png`) | this repository | the project's own artwork |

What is **not** in the bundle: third-party Tekken character portraits. No third-party
game art is redistributed — not by the app, not by the bundle, not by the CI jobs. The
portrait art used by the Editor is artwork an operator owns and points the app at
locally; the app ships a fallback, never someone else's ripped assets. The one artwork
file the bundle carries is the project's own KWTekken icon.

## Tekken VOD Helper itself

As of this record the repository carries **no LICENSE file**, and `pyproject.toml`
declares no `license` field: until the owner adds one, all rights are reserved and the
code may not be copied, modified or redistributed. Two consequences the owner should
decide together with this document:

1. **Choose the project license before publishing any binary.** A permissive license
   (MIT or Apache-2.0) is compatible with every component listed below, including a
   bundled LGPL FFmpeg. Apache-2.0 additionally carries an express patent grant, which
   is the stronger choice if the project ever wants contributions back.
2. **Keep the app's own terms compatible with what it bundles.** Distributing a *GPL*
   FFmpeg build inside or beside the app is the one combination that can oblige the
   whole distributed work to follow GPL terms (see FFmpeg below). A permissive project
   license plus an LGPL-only FFmpeg build keeps every obligation separable.

## Electron and Chromium

The desktop shell (`desktop/`) is an Electron app; Electron 45.3.2 is pinned in
`desktop/package.json`.

* **Electron** is licensed under the **MIT** license. Obligation: reproduce the
  copyright notice and license text in the distributed app (electron-builder includes
  them; keeping a copy of the notices inside the app — an About screen entry or a
  bundled `licenses/` directory — is the durable form).
* **Chromium**, which Electron embeds, is **BSD-3-Clause-style** for the bulk of its
  source, with a large set of additional third-party components under other permissive
  and some reciprocal licenses. The authoritative list is **`LICENSES.chromium.html`**,
  which the Electron project ships with its binaries and which `electron-builder`
  places into the app automatically. Obligation: ship that file with the app (it is
  shipped; do not strip it) and keep the per-component notices intact.
* **Reciprocal licenses inside Chromium** (e.g. LGPL pieces among the embedded
  components): Chromium's own distribution already satisfies the corresponding source
  obligations for those components; the app inherits the duty only by *modifying*
  Chromium, which this project does not.
* **Trademarks.** "Electron", "Chromium" and "Chrome" are marks of their respective
  projects. The app may state that it is built with Electron; it must not use the
  marks in a way that suggests endorsement, and the product name stays "KWTekken VOD
  Helper". The same applies to the Tekken name and art: the app is a helper tool and
  is not affiliated with or endorsed by Bandai Namco; no Bandai Namco marks or assets
  ship with it (see the portraits note above).

## The bundled Python runtime

The interpreter staged under `python/` is CPython, licensed under the **PSF License
Agreement** — a short, permissive, BSD-style license. Obligations: keep the copyright
notice and license text with the runtime (a full CPython distribution carries them;
do not strip them when staging).

Since packet 23d the release bundles carry a **pinned python-build-standalone
`install_only` tree**. `desktop/python-runtime.json` pins the release (`20261201`), the
two asset names (CPython 3.13.18, x86_64 Linux and Windows) and their SHA-256 digests,
and the CI workflow verifies the download against the pin (`sha256sum -c` /
`Get-FileHash`) before extracting it, so what ships is byte-identical to what was
reviewed. That tree is CPython under the **PSF License**, plus the notices for the
libraries the build embeds — OpenSSL among them (its notice is an Apache-2.0-style
dual license), alongside the other components a CPython build links against (zlib,
libffi and friends), each under its own permissive notice. The notice files the tree
carries — CPython's own license text and the embedded libraries' notices — ship
**inside `python/`** when the tree is staged as the bundle's runtime, and the rule for
this project is to strip nothing: every notice file the pinned tree carries travels
with it, and the digest pin is what makes "whatever the tree carries" a reproducible,
reviewable fact rather than a moving target. Record the runtime's version, origin and
digest in the release notes, as this record already asks.

A venv staged from the build machine's own Python is a development convenience, not a
redistributable runtime — its `pyvenv.cfg` points at an interpreter that may not exist
on the target machine (see `desktop/README.md`), and the builder stages such a bundle
only as an explicitly-marked preview.

## The Python dependencies

The wheel installs five headless dependencies into the runtime
(`pyproject.toml`'s `dependencies`). Each is permissive; each requires its copyright
notice and license text to travel with a redistributed copy:

| Package | License | Obligation |
| --- | --- | --- |
| FastAPI | MIT | keep the copyright notice and license text |
| Uvicorn | BSD-3-Clause | keep the notice; do not use the authors' names to endorse |
| Pillow | MIT-CMU | keep the notice and license text |
| websocket-client | Apache-2.0 | keep the notice, the LICENSE text and any NOTICE file; state changes if modified |
| opentelemetry-api | Apache-2.0 | same as websocket-client |

The durable form: a `licenses/` directory (or a third-party-notices file) inside the
shipped app holding every dependency's text, generated at build time from the installed
distributions' metadata rather than copied by hand. This record names the licenses; the
build that ships must carry the texts.

## Redistributed FFmpeg (the decision that matters)

The bundle may carry `ffmpeg` and `ffprobe` beside the staged interpreter so the app
needs no system install (packet 23's "no prerequisites" goal). `tekken_vod_helper`
execs both tools as separate processes; `ffmpeg_tools._resolve_local_tool` finds them
beside the interpreter, which is where `scripts/build_desktop_bundle.py --ffmpeg-dir`
stages them.

FFmpeg is libre software, but its license is **not one license**. This is the
distinction the record exists for:

* **LGPL builds.** FFmpeg proper is **LGPL 2.1 or later** when built *without* GPL
  components. Distributing an LGPL build obliges the app to: (1) ship the LGPL license
  text; (2) permit reverse engineering for the purpose of debugging modifications —
  the app's terms must not forbid it; (3) provide the FFmpeg source, or a written
  offer to provide it, for the exact build shipped; and (4) keep the attribution
  intact. None of this infects the app's own code: the tools run as separate
  processes, and LGPL's terms are satisfied by the notice, source offer and the
  no-forbidden-restrictions clause.
* **GPL builds (the x264 trap).** A build compiled with **x264** (or x265, or other
  GPL parts) is a **GPL** work, because those libraries are GPL and FFmpeg links them.
  Distributing such a binary triggers GPL's source obligations — corresponding source
  for the whole binary, build scripts included — and distributing it inside an app
  whose own license is not GPL-compatible puts the combined distribution in breach.
  The free "full" FFmpeg builds people download are usually exactly these.
* **The functional wrinkle.** The app's re-encode path asks for `libx264`
  (`ffmpeg_tools.slice_clip`). An LGPL-only build has no `libx264`, so re-encode
  exports fail on a bundle whose FFmpeg is LGPL-only; stream-copy cuts, playback and
  probing work fine, and a user with a system FFmpeg (the `docs/install.md` table)
  gets both. This is a real trade-off, stated here so it is chosen, not discovered.

**Recommendation, and what packet 23c's CI does:** the release workflow **stages no
FFmpeg at all** — the app runs on the operator's system FFmpeg, which `docs/install.md`
already documents for every platform, and which carries no redistribution obligation
for this project. The app runs and serves either way; without media tools it prints one
line and keeps running. Unless the owner decides to bundle GPL compliance deliberately
— source offers for the exact binary, and a project license compatible with GPL —
anything shipped through `--ffmpeg-dir` must be an **LGPL-only build**, and it must be a
**static, self-contained** one:

* **Copy nothing off the build machine.** A package manager's FFmpeg (a Windows
  `choco install ffmpeg`, for instance) is usually a GPL-configured "full" build — and
  its executable is often a *shim* that points back into the package directory, so
  copying the file alone produces an ffmpeg.exe that is broken everywhere else. A
  distro's FFmpeg is GPL-configured too, and dynamically linked against
  `libavcodec`/`libavformat`/... sonames that a bundle does not carry, so it will not
  run on a machine that did not install it.
* **Bundle only from an explicit source:** a pinned release archive built LGPL-only and
  static (no dynamic library dependencies outside the system), its checksum verified
  against the publisher's published value before staging, and its license text and
  source offer staged beside it in the app.
* **Record the choice:** the release notes name the FFmpeg build (or "none"), its
  origin and its checksum, exactly as they name the runtime's.

Whatever is chosen, the shipped app must carry: the FFmpeg license text (LGPL or GPL as
built), the attribution, the source or written offer for the exact build, and — for the
LGPL path — terms that do not forbid reverse engineering for debugging. What must not
happen by accident is a free GPL build being dropped into `--ffmpeg-dir` and shipped as
if it were LGPL.

## What the build must do (checklist)

1. `scripts/build_desktop_bundle.py` records every staged binary and asset in
   `bundle-manifest.json` with SHA-256 digests, and `verify_bundle` re-checks them —
   so a release can state exactly what shipped. It also records `self_contained` and
   refuses to ship a bundle carrying any reference that does not move with it — a
   copied venv's `pyvenv.cfg`, an entrypoint shebang naming an absolute interpreter,
   or a copied console script's embedded interpreter path (read out of the whole
   entrypoint, quoted tokens included) — unless the bundle is staged explicitly as
   a preview. Bundles that stage a copied launcher executable carry the Windows
   finding **by construction** (no relocatable console-script launcher exists);
   packet 23d's launch-based runtime bundles stage no launcher at all — the shell
   runs the pinned interpreter the manifest names — and verify as self-contained on
   both platforms.
2. Packet 23c's CI **stages no FFmpeg**; any FFmpeg that goes into `--ffmpeg-dir` comes
   from an explicit, pinned, LGPL, static archive with its checksum verified and its
   license text and source offer staged. The choice is recorded in the release notes
   with the runtime's origin.
3. `LICENSES.chromium.html` and the Electron MIT notice ship with the app
   (electron-builder does this automatically; do not strip the app's resources).
4. The CPython runtime ships with its PSF notice (and any embedded-component notices).
5. A `licenses/` record for the five Python dependencies ships with the app.
6. The project's own LICENSE exists before any binary is published.
7. No third-party Tekken art, and no Bandai Namco marks, anywhere in the bundle.