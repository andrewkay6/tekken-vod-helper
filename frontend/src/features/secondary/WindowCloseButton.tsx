/** The close affordance a secondary window's own page asks the shell for.

  Packet 23b left the character picker with no way to close itself: closing a window belonged to
  the shell's title bar, and a page that called `window.close()` would be a page that only works
  when it happens to have been opened by script. The `closeWindow` bridge message gives the page
  a way to ask its *own* window to close — the shell works out which window the sender is, so
  the message carries no name and can never close the main window — and this is the control that
  sends it.

  In a browser there is no shell to ask, so the fallback is `window.close()`, which only works
  for a window a script opened; the browser fallback keeps that limitation and the title bar
  does the closing there.

  Only the character picker draws one today. The other five dialogs are still the shell's title
  bar's business, and the bridge message works for any of them when a later packet wants it to.
*/

import { useCallback } from "react";

import { closeCurrentWindow } from "../../windows";
import "./secondary.css";

export function WindowCloseButton() {
  const close = useCallback(() => {
    closeCurrentWindow();
  }, []);
  return (
    <button type="button" className="btn ghost window__close" onClick={close}>
      Close
    </button>
  );
}