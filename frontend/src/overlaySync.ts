/**
 * Tells other windows that the published scoreboard changed.
 *
 * The legacy app had one scoreboard in one process, so a set picked in its Bracket Picker
 * showed up in Overlay Control at once. Here each window is its own page, and the server has
 * no push channel yet, so the window that wrote announces it on a same-origin
 * BroadcastChannel and Overlay Control re-reads the scoreboard. Without BroadcastChannel
 * (old test environments) both calls do nothing.
 */
const CHANNEL = "tvh-overlay";

export function announceOverlayChange(): void {
  if (typeof BroadcastChannel === "undefined") {
    return;
  }
  const channel = new BroadcastChannel(CHANNEL);
  channel.postMessage({ kind: "overlay-changed" });
  channel.close();
}

export function onOverlayChange(listener: () => void): () => void {
  if (typeof BroadcastChannel === "undefined") {
    return () => {};
  }
  const channel = new BroadcastChannel(CHANNEL);
  channel.onmessage = () => listener();
  return () => channel.close();
}
