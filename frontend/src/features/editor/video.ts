/** The playback seam the timeline commands are written against.

  A mark is the playhead, so the editor has to read a clock. It never reads `HTMLVideoElement`
  directly: `services/editing.py` refuses and rounds a time by its own rules, and a test that
  drove those commands through a media element would be testing JSDOM's idea of playback
  rather than this application's. So the element behind a granted recording is wrapped once,
  in `ElementVideoAdapter`, and everything else in the editor talks to this interface.

  One subscription carries both events the screen needs. `timeupdate` is as fine a clock as a
  browser offers and `loadedmetadata` is when a duration first becomes true, which is the two
  facts the playhead readout and the seek limits are built from.

  The seconds this interface speaks are source seconds, and `MappedVideoAdapter` is what keeps
  that true when the playable file is not the recording: it holds packet 12b's source-time
  map — or null, which is the identity — and turns every read into a source read and every
  seek into the preview second that names it, so no timeline command knows a map exists.
*/

import type { PlaybackSourceTimeMapping } from "./api";
import { toPreview, toSource } from "./playback";

/** What the media element says happened. */
export type VideoEvent =
  | { kind: "time"; currentTime: number }
  | { kind: "metadata"; duration: number };

/** Receives every event an adapter publishes; returns nothing. */
export type VideoListener = (event: VideoEvent) => void;

/** Ends a subscription; calling it twice is allowed. */
export type VideoUnsubscribe = () => void;

/** The playback the editor is willing to depend on. */
export interface VideoAdapter {
  /** Where the playhead is, in seconds of elapsed media time. */
  currentTime(): number;
  /** The recording's length, or 0 when it is not known yet. */
  duration(): number;
  /** Whether the element is stopped, as it last reported. */
  paused(): boolean;
  /** Moves the playhead. Adapters clamp to what the media element will accept. */
  seek(seconds: number): void;
  /** Play if stopped, stop if playing. */
  togglePlay(): void;
  /** Hears the clock. The returned function ends the subscription. */
  subscribe(listener: VideoListener): VideoUnsubscribe;
}

/** Builds the adapter for the element the editor rendered. */
export type VideoAdapterFactory = (element: HTMLVideoElement) => VideoAdapter;

/**
 * The playback of one `<video>` element.
 *
 * `duration` is read live rather than remembered: a stream that has not reported its metadata
 * yet has no length to clamp against, and a seek into a recording the browser has not finished
 * describing is the element's problem, not this wrapper's.
 */
export class ElementVideoAdapter implements VideoAdapter {
  private readonly element: HTMLVideoElement;
  private readonly listeners = new Set<VideoListener>();

  constructor(element: HTMLVideoElement) {
    this.element = element;
    this.element.addEventListener("timeupdate", this.onTime);
    this.element.addEventListener("loadedmetadata", this.onMetadata);
  }

  currentTime(): number {
    return this.element.currentTime;
  }

  duration(): number {
    const { duration } = this.element;
    return Number.isFinite(duration) ? duration : 0;
  }

  paused(): boolean {
    return this.element.paused;
  }

  seek(seconds: number): void {
    const target = seconds < 0 ? 0 : seconds;
    const length = this.duration();
    this.element.currentTime = length > 0 && target > length ? length : target;
    this.publish({ kind: "time", currentTime: this.element.currentTime });
  }

  togglePlay(): void {
    if (this.element.paused) {
      void this.element.play().catch(() => undefined);
      return;
    }
    this.element.pause();
  }

  subscribe(listener: VideoListener): VideoUnsubscribe {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  /** Drops the element's listeners; the editor calls it when the element goes away. */
  release(): void {
    this.element.removeEventListener("timeupdate", this.onTime);
    this.element.removeEventListener("loadedmetadata", this.onMetadata);
    this.listeners.clear();
  }

  private readonly onTime = () => {
    this.publish({ kind: "time", currentTime: this.element.currentTime });
  };

  private readonly onMetadata = () => {
    this.publish({ kind: "metadata", duration: this.duration() });
  };

  private publish(event: VideoEvent): void {
    for (const listener of [...this.listeners]) {
      listener(event);
    }
  }
}

/** The production adapter: the element the editor rendered is the whole dependency. */
export const attachElementVideo: VideoAdapterFactory = (element) =>
  new ElementVideoAdapter(element);

/**
 * A `VideoAdapter` whose seconds are source seconds.
 *
 * The timeline commands never learn a map exists: they read the playhead, mark, nudge and
 * seek in the recording's own seconds, and this wrapper — holding packet 12b's
 * source-time map, or null, which is the identity — turns every read into a source read
 * and every seek into the preview second that names it. The element behind it stays in
 * preview seconds; the conversion is this class's whole job.
 *
 * `setMapping` replaces the map under a running adapter, because the map arrives when the
 * preparation turns ready — after the element exists — and the clock is re-published so
 * the playhead readout follows the map the moment it lands.
 */
export class MappedVideoAdapter implements VideoAdapter {
  private readonly listeners = new Set<VideoListener>();
  private mapping: PlaybackSourceTimeMapping | null;

  constructor(
    private readonly inner: VideoAdapter,
    mapping: PlaybackSourceTimeMapping | null = null,
  ) {
    this.mapping = mapping;
    this.inner.subscribe((event) => {
      if (event.kind === "time") {
        this.publish({ kind: "time", currentTime: toSource(event.currentTime, this.mapping) });
      } else {
        this.publish({ kind: "metadata", duration: toSource(event.duration, this.mapping) });
      }
    });
  }

  /** Replaces the map; the clock is re-published so the readout follows it at once. */
  setMapping(mapping: PlaybackSourceTimeMapping | null): void {
    this.mapping = mapping;
    this.publish({ kind: "time", currentTime: this.currentTime() });
  }

  currentTime(): number {
    return toSource(this.inner.currentTime(), this.mapping);
  }

  duration(): number {
    return toSource(this.inner.duration(), this.mapping);
  }

  paused(): boolean {
    return this.inner.paused();
  }

  /** Takes source seconds and aims the element at the preview second that names them. */
  seek(seconds: number): void {
    this.inner.seek(toPreview(seconds, this.mapping));
  }

  togglePlay(): void {
    this.inner.togglePlay();
  }

  subscribe(listener: VideoListener): VideoUnsubscribe {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private publish(event: VideoEvent): void {
    for (const listener of [...this.listeners]) {
      listener(event);
    }
  }
}
