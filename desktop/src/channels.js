"use strict";

/** The messages the preload bridge may carry, named once so the shell and the bridge agree.

  `preload.js` cannot require this file (a sandboxed preload gets only Electron and a handful of
  Node shims), so each channel name is repeated there as a literal, and `test/preload.test.js`
  fails when the two disagree. What each message is for:

  - `tvh:open-window` — a page asks the shell for one of the table's secondary windows.
  - `tvh:close-window` — a secondary window asks the shell to close its own window; the shell
    refuses unless the sender *is* one of those windows (the main window is never the answer).
  - `tvh:open-video` — the shell hands the page what its own native picker earned: a native
    grant (`{kind, grant_id, name}`) when the backend granted the picked path, or the picked
    path itself for the Editor's name pre-fill when the grant could not be made; the page's
    one message on this channel is the ready signal below, and nothing else.
  - `tvh:advanced-data` — the View menu's "Show Advanced Data" checkbox and Overlay Control's
    Technical Settings disclosure, one state in both directions.
  - `tvh:mode-size` — a page asks the shell to size the main window for one of the three modes.
*/

/** The one message the preload bridge may send to open a window. */
const OPEN_WINDOW_CHANNEL = "tvh:open-window";

/** A secondary window asking the shell to close its own window. */
const CLOSE_WINDOW_CHANNEL = "tvh:close-window";

/** The shell handing the page a native grant for its picker's pick, or the pre-fill path. */
const OPEN_VIDEO_CHANNEL = "tvh:open-video";

/**
 * The one payload the page may send on `tvh:open-video`, and the only trigger that flushes a
 * picked path the shell held for a page that was still loading when the pick landed. A pick is
 * delivered the moment the page says it is listening; the page says so by subscribing, which is
 * what makes the delivery deterministic instead of a race against React's mount.
 */
const OPEN_VIDEO_PAGE_READY_SIGNAL = "ready";

/** The advanced-data state, toggled from the View menu and mirrored by the page's disclosure. */
const ADVANCED_DATA_CHANNEL = "tvh:advanced-data";

/** A page asking the shell to size the main window for a mode. */
const MODE_SIZE_CHANNEL = "tvh:mode-size";

module.exports = {
  ADVANCED_DATA_CHANNEL,
  CLOSE_WINDOW_CHANNEL,
  MODE_SIZE_CHANNEL,
  OPEN_VIDEO_CHANNEL,
  OPEN_VIDEO_PAGE_READY_SIGNAL,
  OPEN_WINDOW_CHANNEL,
};