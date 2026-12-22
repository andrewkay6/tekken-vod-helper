/** The source-time map, checked against the sentence `PlaybackStateView`'s schema
  defines it by.

  The numbers are packet 12b's own: its route checks pin a game recording whose source
  starts at 2.0s and a built artifact whose presentation was measured at 12.5s, so a
  preview second runs ten and a half seconds ahead of its source. Direct playback is the
  identity — the server answers both origins equal — and a null mapping is the identity
  too, which is what makes today's saved projects survive the map unchanged.
*/

import { describe, expect, it } from "vitest";

import type { PlaybackSourceTimeMapping } from "./api";
import { toPreview, toSource } from "./playback";

/** Packet 12b's remux mapping: the source starts at 2.0s, the built artifact at 12.5s. */
const REMUX: PlaybackSourceTimeMapping = {
  source_start_time: 2.0,
  artifact_origin: 12.5,
  is_vfr: false,
};

/** Direct playback: the artifact is the source, so both origins are the source's own. */
const DIRECT: PlaybackSourceTimeMapping = {
  source_start_time: 3.0,
  artifact_origin: 3.0,
  is_vfr: false,
};

describe("the source-time map", () => {
  it("leaves direct playback on itself, both ways", () => {
    expect(toSource(100, DIRECT)).toBe(100);
    expect(toPreview(100, DIRECT)).toBe(100);
    expect(toSource(0, DIRECT)).toBe(0);
    expect(toPreview(0, DIRECT)).toBe(0);
  });

  it("turns a remux preview into source seconds exactly as the schema docstring says", () => {
    // The schema's sentence: p - artifact_origin + source_start_time.
    expect(toSource(12.5, REMUX)).toBe(2.0);
    expect(toSource(100, REMUX)).toBeCloseTo(89.5, 10);
    // ...and the inverse: source - source_start_time + artifact_origin.
    expect(toPreview(2.0, REMUX)).toBe(12.5);
    expect(toPreview(89.5, REMUX)).toBeCloseTo(100, 10);
    // A preview second is ten and a half ahead of its source under this mapping.
    expect(toSource(0, REMUX)).toBe(-10.5);
    expect(toPreview(0, REMUX)).toBe(10.5);
  });

  it("round-trips a preview second back to itself through both turns", () => {
    for (const preview of [0, 0.5, 12.5, 95.5, 3599.99, 86399.25]) {
      expect(toPreview(toSource(preview, REMUX), REMUX)).toBeCloseTo(preview, 10);
    }
    for (const source of [0, 2.0, 10, 500, 3735.1]) {
      expect(toSource(toPreview(source, REMUX), REMUX)).toBeCloseTo(source, 10);
    }
  });

  it("treats a null mapping as the identity in both directions", () => {
    // Null is what the state carries before a preparation is ready; nothing is turned.
    expect(toSource(42.25, null)).toBe(42.25);
    expect(toPreview(42.25, null)).toBe(42.25);
    expect(toSource(-7, null)).toBe(-7);
    expect(toPreview(-7, null)).toBe(-7);
  });

  it("maps through a negative or zero origin without special cases", () => {
    const negative = { source_start_time: -3.5, artifact_origin: 0, is_vfr: false };
    // p - 0 + (-3.5): a preview second names a source second 3.5 behind it.
    expect(toSource(10, negative)).toBe(6.5);
    expect(toPreview(6.5, negative)).toBe(10);
    const zero = { source_start_time: 0, artifact_origin: 0, is_vfr: false };
    expect(toSource(10, zero)).toBe(10);
    expect(toPreview(10, zero)).toBe(10);
  });

  it("keeps the variable-frame-rate verdict out of the arithmetic", () => {
    // `is_vfr` is a fact about the source the screen reads; the two clocks turn the same
    // however it was measured.
    const vfr: PlaybackSourceTimeMapping = { ...REMUX, is_vfr: true };
    expect(toSource(100, vfr)).toBe(toSource(100, REMUX));
    expect(toPreview(89.5, vfr)).toBe(toPreview(89.5, REMUX));
  });
});