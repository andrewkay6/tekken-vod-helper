/** The desktop frame: the mode switch, the window routes, and the shell's window bridge.

  Packet 13b turns the web shell into the desktop app's main window and gives the app its
  secondary windows (`prototypes/desktop-mockups/mockups.html`, and the 2026-12-01 decision in
  `docs/full-stack-plan.md`). What this file holds is the contract that shape imposes on the
  page: which modes the switch offers and in what order, that every old address still answers,
  that a window route looks like the window it stands for, that `openWindow` prefers the shell
  bridge, and that none of it grew the decorative furniture the owner ruled out.

  The VOD Editor's own screen is `features/editor/Editor.test.tsx` and the startup states are
  `App.test.tsx`; nothing here repeats them.
*/

import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App, type AppApiClient } from "./App";
import { type Capabilities, type Health, type Session } from "./api/client";
import {
  DESKTOP_WINDOWS,
  MODE_SIZES,
  desktopWindow,
  modeSize,
  onOpenVideo,
  onToggleAdvancedData,
  openWindow,
  setAdvancedData,
  setModeSize,
  windowPath,
} from "./windows";

const HEALTH: Health = {
  status: "ok",
  api_version: 1,
  instance_id: "instance-1",
  build_id: "web-0123456789ab",
};

const SESSION: Session = { csrf_token: "csrf-token-never-shown" };

/** The two windows, their titles and their sizes. */
const WINDOW_TABLE: readonly { name: string; heading: string; title: string; width: number; height: number }[] = [
  { name: "bracket-picker", heading: "start.gg Bracket Picker", title: "start.gg Bracket Picker", width: 1180, height: 700 },
  { name: "settings", heading: "Settings", title: "Settings", width: 880, height: 680 },
];

function readyClient(): AppApiClient {
  const capabilities: Capabilities = {
    mode: "server",
    features: { project: true, editing: true, jobs: true, file_grants: true },
    has_roots: false,
  };
  return {
    health: () => Promise.resolve(HEALTH),
    session: () => Promise.resolve(SESSION),
    capabilities: () => Promise.resolve(capabilities),
  };
}

/**
 * The decorative furniture the owner ruled out, recognised by its class name.
 *
 * The rule is that a screen says what it is once — in its heading, or in the title bar the
 * shell draws — so nothing may add an eyebrow above a heading, a subtitle below one, or a
 * tagline or caption beside either. Live status text is not in that family and is asserted
 * where it belongs.
 */
const BANNED = '[class*="eyebrow"], [class*="subtitle"], [class*="tagline"], [class*="caption"]';

function decorativeFurniture(root: ParentNode): Element[] {
  return [
    ...Array.from(root.querySelectorAll(BANNED)),
    // A table caption would be the same mistake in an element rather than a class name.
    ...Array.from(root.querySelectorAll("caption")),
  ];
}

afterEach(() => {
  window.history.replaceState(null, "", "/");
  document.title = "";
  delete window.tvhDesktop;
});

describe("the main window", () => {
  it("draws no mode bar — Overlay Control is the only screen", async () => {
    render(<App client={readyClient()} />);
    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });

    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
    expect(screen.queryByRole("banner")).toBeNull();
  });

  it("names the app in document.title", async () => {
    render(<App client={readyClient()} />);
    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });

    expect(document.title).toBe("KWTekken VOD Helper");
  });
});

describe("the window table", () => {
  it("holds the two secondary windows at their sizes", () => {
    expect(DESKTOP_WINDOWS.map((entry) => entry.name)).toEqual(WINDOW_TABLE.map((entry) => entry.name));
    expect(DESKTOP_WINDOWS.map((entry) => [entry.heading, entry.title, entry.width, entry.height])).toEqual(
      WINDOW_TABLE.map((entry) => [entry.heading, entry.title, entry.width, entry.height]),
    );
  });

  it("draws each window's heading and title with no mode switch", async () => {
    for (const entry of WINDOW_TABLE) {
      window.history.replaceState(null, "", windowPath(entry.name));
      const { unmount } = render(<App client={readyClient()} />);

      expect(screen.getByRole("heading", { name: entry.heading, level: 1 })).toBeTruthy();
      expect(screen.getByText("Not available in this build yet.")).toBeTruthy();
      expect(document.title).toBe(entry.title);
      expect(screen.getByRole("main")).toBeTruthy();
      expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
      expect(screen.queryByRole("banner")).toBeNull();

      unmount();
    }
  });

  it("sends a window name the app does not know to Overlay Control", async () => {
    window.history.replaceState(null, "", "/window/nowhere");
    render(<App client={readyClient()} />);

    expect(await screen.findByRole("heading", { name: "Overlay Control", level: 2 })).toBeTruthy();
    await waitFor(() => expect(window.location.pathname).toBe("/live"));
    expect(document.title).toBe("KWTekken VOD Helper");
  });
});

describe("openWindow", () => {
  const realOpen = window.open;

  afterEach(() => {
    window.open = realOpen;
  });

  it("asks the desktop bridge when the shell provided one", () => {
    const bridge = vi.fn();
    window.tvhDesktop = { openWindow: bridge };
    const fallback = vi.fn((): Window | null => null);
    window.open = fallback;

    openWindow("settings", { section: "youtube" });

    expect(bridge).toHaveBeenCalledWith("settings", { section: "youtube" });
    expect(fallback).not.toHaveBeenCalled();
  });

  it("opens its own window at the table's size when there is no bridge", () => {
    const fallback = vi.fn((): Window | null => null);
    window.open = fallback;

    openWindow("bracket-picker");

    // The name is the target, so a second call focuses the window the first one opened.
    expect(fallback).toHaveBeenCalledWith(
      "/window/bracket-picker",
      "bracket-picker",
      "width=1180,height=700",
    );
  });

  it("puts a query on the fallback address too", () => {
    const fallback = vi.fn((): Window | null => null);
    window.open = fallback;

    openWindow("settings", { section: "startgg" });

    expect(fallback).toHaveBeenCalledWith(
      "/window/settings?section=startgg",
      "settings",
      "width=880,height=680",
    );
  });

  it("opens nothing for a window it has no size or title for", () => {
    const fallback = vi.fn((): Window | null => null);
    window.open = fallback;

    openWindow("nowhere");

    expect(fallback).not.toHaveBeenCalled();
    expect(desktopWindow("nowhere")).toBeUndefined();
  });
});

describe("the no-caption rule", () => {
  it("leaves the decorative furniture out of every screen it can draw", async () => {
    window.history.replaceState(null, "", "/live");
    const { unmount } = render(<App client={readyClient()} />);
    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });
    expect(decorativeFurniture(document.body)).toHaveLength(0);
    unmount();

    for (const entry of WINDOW_TABLE) {
      window.history.replaceState(null, "", windowPath(entry.name));
      const { unmount: unmountWin } = render(<App client={readyClient()} />);
      await screen.findByRole("heading", { level: 1 });
      expect(decorativeFurniture(document.body)).toHaveLength(0);
      unmountWin();
    }
  });
});

describe("the shell's per-mode window sizes", () => {
  it("holds the live mode size the shell can mirror", () => {
    expect(Object.keys(MODE_SIZES)).toEqual(["live"]);
    for (const size of Object.values(MODE_SIZES)) {
      expect(size.width).toBeGreaterThan(0);
      expect(size.height).toBeGreaterThan(0);
    }
    expect(modeSize("nowhere")).toBeUndefined();
  });

  it("asks the bridge for the size, and asks nothing in a browser", () => {
    const setModeSizeBridge = vi.fn();
    window.tvhDesktop = { openWindow: vi.fn(), setModeSize: setModeSizeBridge };

    setModeSize("live");
    expect(setModeSizeBridge).toHaveBeenCalledWith("live");

    delete window.tvhDesktop;
    expect(() => setModeSize("live")).not.toThrow();
  });
});

describe("the shell's open-video and advanced-data listeners", () => {
  it("hands back the shell's unsubscribe, and null when there is no shell", () => {
    const videoListener = vi.fn();
    const advancedListener = vi.fn();
    const unsubscribes: Array<() => void> = [];
    const onOpenVideoBridge = vi.fn(() => {
      const stop = () => {};
      unsubscribes.push(stop);
      return stop;
    });
    const onToggleAdvancedDataBridge = vi.fn(() => {
      const stop = () => {};
      unsubscribes.push(stop);
      return stop;
    });
    window.tvhDesktop = {
      openWindow: vi.fn(),
      onOpenVideo: onOpenVideoBridge,
      onToggleAdvancedData: onToggleAdvancedDataBridge,
    };

    const stopOne = onOpenVideo(videoListener);
    const stopTwo = onToggleAdvancedData(advancedListener);
    expect(onOpenVideoBridge).toHaveBeenCalledWith(videoListener);
    expect(onToggleAdvancedDataBridge).toHaveBeenCalledWith(advancedListener);
    expect(stopOne).not.toBeNull();
    expect(stopTwo).not.toBeNull();
    stopOne!();
    stopTwo!();
    expect(unsubscribes).toHaveLength(2);

    delete window.tvhDesktop;
    expect(onOpenVideo(videoListener)).toBeNull();
    expect(onToggleAdvancedData(advancedListener)).toBeNull();
  });

  it("reports the advanced-data state to the bridge, and to nobody in a browser", () => {
    const setAdvancedDataBridge = vi.fn();
    window.tvhDesktop = { openWindow: vi.fn(), setAdvancedData: setAdvancedDataBridge };

    setAdvancedData(true);
    setAdvancedData(false);
    expect(setAdvancedDataBridge.mock.calls).toEqual([[true], [false]]);

    delete window.tvhDesktop;
    expect(() => setAdvancedData(true)).not.toThrow();
  });
});
