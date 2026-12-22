/** A window table that does not match the shell's: one title changed, one size changed, one
 *  extra window. `test/windows.test.js` parses it to prove the parity check can fail. */
export interface DesktopWindow {
  name: string;
  heading: string;
  title: string;
  width: number;
  height: number;
}

export const WINDOW_PREFIX = "/window/";

export const DESKTOP_WINDOWS: readonly DesktopWindow[] = [
  {
    name: "bracket-picker",
    heading: "start.gg Bracket Picker",
    title: "Bracket Picker",
    width: 1180,
    height: 700,
  },
  {
    name: "settings",
    heading: "Settings",
    title: "Settings",
    width: 900,
    height: 680,
  },
  {
    name: "character-picker",
    heading: "Choose Character",
    title: "Choose Character",
    width: 640,
    height: 560,
  },
  {
    name: "match-json",
    heading: "Match JSON",
    title: "Match JSON",
    width: 880,
    height: 620,
  },
  {
    name: "recover-project",
    heading: "Recover Project",
    title: "Recover Project",
    width: 520,
    height: 210,
  },
  {
    name: "match-youtube-video",
    heading: "Match YouTube Video",
    title: "Match YouTube Video",
    width: 760,
    height: 520,
  },
  {
    name: "drift-window",
    heading: "Drift",
    title: "Drift",
    width: 100,
    height: 100,
  },
];
