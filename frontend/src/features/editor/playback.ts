/** The source-time map packet 12b's playback states carry, as two pure functions.

  A prepared recording is not always the recording: a remux or a proxy is a built file
  whose own presentation starts somewhere else. Every state view therefore travels with
  a `PlaybackSourceTimeMapping`, and this module is the only place the two clocks are
  related. `PlaybackStateView`'s schema defines the turn exactly:

  > A preview mark at `p` therefore names source time `p - artifact_origin +
  > source_start_time`.

  `toSource` is that sentence, and `toPreview` is its inverse — the same arithmetic run
  the other way, so a source second names the preview second that shows it. A `null`
  mapping is the identity: it is what the state carries before a preparation is ready,
  and for direct playback the server answers both origins equal, which is the identity
  too. Nothing here clamps: the runtime clamps where a timeline needs it, the element
  clamps its own seeks, and the readouts clamp their display — the map itself is the
  two lines the schema docstring states.
*/

import type { PlaybackSourceTimeMapping } from "./api";

/** Preview seconds (what the playable file shows) to source seconds (what the project
  marks): `preview - artifact_origin + source_start_time`. A null mapping is the identity. */
export function toSource(
  preview: number,
  mapping: PlaybackSourceTimeMapping | null,
): number {
  if (mapping === null) {
    return preview;
  }
  return preview - mapping.artifact_origin + mapping.source_start_time;
}

/** Source seconds to the preview second that names them — `toSource`'s inverse:
  `source - source_start_time + artifact_origin`. A null mapping is the identity. */
export function toPreview(
  source: number,
  mapping: PlaybackSourceTimeMapping | null,
): number {
  if (mapping === null) {
    return source;
  }
  return source - mapping.source_start_time + mapping.artifact_origin;
}