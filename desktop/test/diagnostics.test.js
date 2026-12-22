"use strict";

/** The two Help read-outs, as text. */

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { CODEC_PROBES, codecProbeScript, formatAbout, formatCodecReport, formatVersions } = require("../src/diagnostics");

const VERSIONS = { app: "0.1.0", electron: "45.3.2", chrome: "141.0.7390.44", node: "22.12.0", platform: "linux/x64" };

test("the containers an operator brings are the ones that get probed", () => {
  assert.deepEqual(CODEC_PROBES.map(([label]) => label), [
    "MP4 H.264 + AAC",
    "MP4 HEVC",
    "WebM VP9 + Opus",
    "MP4 AV1",
    "Matroska (generic)",
  ]);
});

test("the codec report names the build and answers every probe", () => {
  const text = formatCodecReport(
    { "MP4 H.264 + AAC": "probably", "MP4 HEVC": "", "WebM VP9 + Opus": "probably", "MP4 AV1": "no", "Matroska (generic)": "maybe" },
    VERSIONS
  );
  const lines = text.split("\n");
  assert.equal(lines[0], "KWTekken VOD Helper: 0.1.0");
  assert.match(text, /Electron: 45\.3\.2/);
  assert.match(text, /Chromium: 141\.0\.7390\.44/);
  assert.match(text, /MP4 H\.264 \+ AAC: probably/);
  assert.match(text, /MP4 AV1: no/);
  assert.match(text, /Matroska \(generic\): maybe/);
});

test("a version that is not there is left out rather than printed blank", () => {
  assert.equal(formatVersions({ app: "1", chrome: undefined, platform: "" }), "KWTekken VOD Helper: 1");
  assert.equal(formatVersions(), "");
});

test("the probe is a script that asks a video element about each type", () => {
  const script = codecProbeScript();
  assert.match(script, /document\.createElement\('video'\)/);
  assert.match(script, /canPlayType/);
  for (const [, type] of CODEC_PROBES) {
    assert.ok(script.includes(JSON.stringify(type).slice(1, -1)) || script.includes(type), type);
  }
  // Compiles, because a window is going to evaluate it verbatim.
  assert.doesNotThrow(() => new Function(`return (${script});`));
});

test("About says what this build is, where the app is served from and where it keeps data", () => {
  const text = formatAbout({
    versions: VERSIONS,
    backend: { command: "/home/op/.local/bin/tvh", source: "uv-tool", base: "http://127.0.0.1:4317" },
    dataDir: "/home/op/.config/tvh-desktop",
  });
  assert.match(text, /Electron: 45\.3\.2/);
  assert.match(text, /Backend: \/home\/op\/\.local\/bin\/tvh \(uv-tool\) on http:\/\/127\.0\.0\.1:4317/);
  assert.match(text, /Data: \/home\/op\/\.config\/tvh-desktop/);
});

test("About says so when there is no backend", () => {
  assert.match(formatAbout({ versions: {} }), /Backend: not started/);
  assert.equal(formatAbout({}).includes("Data:"), false);
});
