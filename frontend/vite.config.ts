import { defineConfig, type Plugin } from "vitest/config";
import { createHash } from "node:crypto";

import react from "@vitejs/plugin-react";

const BUILD_MANIFEST_NAME = "build.json";
const BUILD_ID_PREFIX = "web-";

/** The bytes of one emitted file, reduced to something a hash can read. */
function textOf(entry: { type?: unknown; code?: unknown; source?: unknown }): string {
  if (entry.type === "chunk") {
    return typeof entry.code === "string" ? entry.code : "";
  }
  if (typeof entry.source === "string") {
    return entry.source;
  }
  if (entry.source instanceof Uint8Array) {
    return Buffer.from(entry.source).toString("hex");
  }
  return "";
}

/**
 * Writes `dist/build.json`, which the server reads to answer its own `build_id`.
 *
 * The id has to identify the bundle and not the moment it was built: the launcher in
 * packet 05 waits for a readiness answer carrying the id of the build it is serving, and
 * a timestamp would make that unanswerable. So it is a SHA-256 over the sorted output
 * file names and their contents, which is stable across repeated builds of one source
 * tree and changes when any byte of the bundle changes. The manifest is emitted after
 * the digest, so the id cannot depend on its own value.
 */
function buildManifestPlugin(): Plugin {
  return {
    name: "tvh-build-manifest",
    apply: "build",
    generateBundle(_options, bundle) {
      const hash = createHash("sha256");
      for (const [fileName, emitted] of Object.entries(bundle).sort(([left], [right]) =>
        left < right ? -1 : left > right ? 1 : 0,
      )) {
        hash.update(fileName);
        hash.update("\u0000");
        hash.update(textOf(emitted as { type?: unknown }));
        hash.update("\u0000");
      }
      this.emitFile({
        type: "asset",
        fileName: BUILD_MANIFEST_NAME,
        source: `${JSON.stringify({ build_id: `${BUILD_ID_PREFIX}${hash.digest("hex").slice(0, 12)}` })}\n`,
      });
    },
  };
}

export default defineConfig({
  plugins: [react(), buildManifestPlugin()],
  build: {
    // Vite has to find the mount point in index.html, and the emitted script is what
    // the server's static routing test asks for.
    sourcemap: false,
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    setupFiles: ["./vitest.setup.ts"],
  },
});
