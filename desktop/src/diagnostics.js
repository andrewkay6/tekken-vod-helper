"use strict";

/** The two read-outs the Help menu shows, as text this shell owns.

  Codec support is a fact about the Chromium inside this build of the shell — it is the whole
  reason the 2026-12-01 decision chose Electron over a system webview — and the version report
  is what an operator pastes into a bug. Both are built here so `main.js` only has to carry
  strings to a dialog.
*/

/** The containers an operator actually brings the app, and the codec profiles they carry. */
const CODEC_PROBES = [
  ["MP4 H.264 + AAC", 'video/mp4; codecs="avc1.640028, mp4a.40.2"'],
  ["MP4 HEVC", 'video/mp4; codecs="hvc1.1.6.L120.90"'],
  ["WebM VP9 + Opus", "video/webm; codecs=\"vp9, opus\""],
  ["MP4 AV1", 'video/mp4; codecs="av01.0.08M.08"'],
  ["Matroska (generic)", "video/x-matroska"],
];

/**
 * The answer a page gives about its own codecs.
 *
 * It runs in the window, on the backend's origin, because `canPlayType` is a fact about the
 * renderer that will play the video and nowhere else. The shape matches the proof of
 * concept's report so an operator comparing the two reads the same list.
 */
function codecProbeScript() {
  return `(() => {
    const video = document.createElement('video');
    const probes = ${JSON.stringify(CODEC_PROBES)};
    const answer = {};
    for (const [label, type] of probes) {
      answer[label] = video.canPlayType(type) || 'no';
    }
    return answer;
  })()`;
}

/** The probe's answer read back as the dialog's text. An unknown label is kept, not dropped. */
function formatCodecReport(answer, versions = {}) {
  const labels = Object.keys(answer ?? {});
  const lines = labels.map((label) => `${label}: ${answer[label]}`);
  return `${formatVersions(versions)}\n\n${lines.join("\n")}`;
}

function formatVersions(versions = {}) {
  const known = [
    ["KWTekken VOD Helper", versions.app],
    ["Electron", versions.electron],
    ["Chromium", versions.chrome],
    ["Node", versions.node],
    ["Platform", versions.platform],
  ].filter(([, value]) => value !== undefined && value !== null && value !== "");
  return known.map(([label, value]) => `${label}: ${value}`).join("\n");
}

/** The About box: what this build is, and where the app it is showing is being served from. */
function formatAbout(details = {}) {
  const backend = details.backend
    ? `Backend: ${details.backend.command} (${details.backend.source}) on ${details.backend.base}`
    : "Backend: not started";
  return [formatVersions(details.versions ?? {}), backend, details.dataDir ? `Data: ${details.dataDir}` : null]
    .filter(Boolean)
    .join("\n");
}

module.exports = { CODEC_PROBES, codecProbeScript, formatAbout, formatCodecReport, formatVersions };
