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

import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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

/** The six windows, their titles and their mockup sizes, exactly as the packet names them. */
const WINDOW_TABLE: readonly { name: string; heading: string; title: string; width: number; height: number }[] = [
  { name: "bracket-picker", heading: "start.gg Bracket Picker", title: "start.gg Bracket Picker", width: 1180, height: 700 },
  { name: "settings", heading: "Settings", title: "Settings", width: 880, height: 680 },
  { name: "character-picker", heading: "Choose Character", title: "Choose Character", width: 640, height: 560 },
  { name: "match-json", heading: "Match JSON", title: "Match JSON", width: 880, height: 620 },
  { name: "recover-project", heading: "Recover Project", title: "Recover Project", width: 520, height: 210 },
  { name: "match-youtube-video", heading: "Match YouTube Video", title: "Match YouTube Video", width: 760, height: 520 },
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

/** Reaches an address the way a shell menu or a typed URL does. */
async function openPath(path: string): Promise<void> {
  act(() => {
    window.history.pushState(null, "", path);
    window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
  });
  await waitFor(() => expect(window.location.pathname).toBe(path));
}

function modeLinks(): HTMLElement[] {
  const nav = screen.getByRole("navigation", { name: "Modes" });
  return within(nav).getAllByRole("link");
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

describe("the mode switch", () => {
  it("draws no mode bar inside the desktop shell, whose native Mode menu switches modes", async () => {
    window.tvhDesktop = { openWindow: vi.fn() };
    window.history.replaceState(null, "", "/editor");
    render(<App client={readyClient()} />);
    await screen.findByRole("heading", { level: 2 });

    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
  });

  it("shows exactly the three modes the desktop app has, in the mockup's order", async () => {
    render(<App client={readyClient()} />);
    await screen.findByRole("navigation", { name: "Modes" });

    const links = modeLinks();
    expect(links.map((link) => link.textContent)).toEqual(["Overlay", "VOD Editor", "Upload"]);
    expect(links.map((link) => link.getAttribute("href"))).toEqual(["/live", "/editor", "/upload"]);
  });

  it("marks the mode showing, and only that one", async () => {
    window.history.replaceState(null, "", "/upload");
    render(<App client={readyClient()} />);
    await screen.findByRole("navigation", { name: "Modes" });

    const current = modeLinks().filter((link) => link.getAttribute("aria-current") === "page");
    expect(current.map((link) => link.textContent)).toEqual(["Upload"]);
  });

  it("changes mode without a page load", async () => {
    const user = userEvent.setup();
    render(<App client={readyClient()} />);
    const nav = await screen.findByRole("navigation", { name: "Modes" });

    await user.click(screen.getByRole("link", { name: "Overlay" }));

    // The same element is still on the page, so nothing was thrown away and re-fetched.
    expect(screen.getByRole("navigation", { name: "Modes" })).toBe(nav);
    expect(window.location.pathname).toBe("/live");
    expect(await screen.findByRole("heading", { name: "Overlay Control", level: 2 })).toBeTruthy();
  });

  it("is reachable and operable from the keyboard alone", async () => {
    const user = userEvent.setup();
    render(<App client={readyClient()} />);
    await screen.findByRole("navigation", { name: "Modes" });

    // The skip link first, then the three modes in order.
    await user.tab();
    expect(document.activeElement?.textContent).toBe("Skip to content");
    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("link", { name: "Overlay" }));
    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("link", { name: "VOD Editor" }));

    await user.keyboard("{Enter}");
    await waitFor(() => expect(window.location.pathname).toBe("/editor"));
    expect(screen.getByRole("heading", { name: "VOD Editor", level: 2 })).toBeTruthy();
  });
});

describe("the routes the switch does not offer", () => {
  it("still answers export and boundary review by address", async () => {
    render(<App client={readyClient()} />);
    await screen.findByRole("navigation", { name: "Modes" });

    await openPath("/export");
    expect(screen.getByRole("heading", { name: "Export", level: 2 })).toBeTruthy();
    expect(screen.getByText("Export planning and job control will appear here.")).toBeTruthy();

    await openPath("/detection");
    expect(screen.getByRole("heading", { name: "Boundary review", level: 2 })).toBeTruthy();
    expect(screen.getByText("Not available in this build yet.")).toBeTruthy();

    // Export and boundary review live inside the VOD Editor window, so the switch stays at three.
    expect(modeLinks()).toHaveLength(3);
  });
});

describe("the main window's title", () => {
  it("names the app, not the page", async () => {
    render(<App client={readyClient()} />);
    await screen.findByRole("navigation", { name: "Modes" });

    expect(document.title).toBe("KWTekken VOD Helper");
  });

  it("keeps that title across a mode change", async () => {
    const user = userEvent.setup();
    render(<App client={readyClient()} />);
    await screen.findByRole("navigation", { name: "Modes" });

    await user.click(screen.getByRole("link", { name: "Upload" }));
    await screen.findByRole("heading", { name: "Upload Manager", level: 2 });

    expect(document.title).toBe("KWTekken VOD Helper");
  });
});

describe("the window table", () => {
  it("holds the six secondary windows at their mockup sizes", () => {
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
      // A dialog is not a mode: it has no switch, and nothing else in the page's way.
      expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
      expect(screen.queryByRole("banner")).toBeNull();

      unmount();
    }
  });

  it("sends a window name the app does not know to the main window", async () => {
    window.history.replaceState(null, "", "/window/nowhere");
    render(<App client={readyClient()} />);

    expect(await screen.findByRole("heading", { name: "VOD Editor", level: 2 })).toBeTruthy();
    expect(screen.getByRole("navigation", { name: "Modes" })).toBeTruthy();
    await waitFor(() => expect(window.location.pathname).toBe("/editor"));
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

    openWindow("match-json", { match: "m_0004" });

    expect(fallback).toHaveBeenCalledWith(
      "/window/match-json?match=m_0004",
      "match-json",
      "width=880,height=620",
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
    for (const path of ["/editor", "/live", "/upload", "/export", "/detection"]) {
      window.history.replaceState(null, "", path);
      const { unmount } = render(<App client={readyClient()} />);
      await screen.findByRole("navigation", { name: "Modes" });
      expect(decorativeFurniture(document.body)).toHaveLength(0);
      unmount();
    }

    for (const entry of WINDOW_TABLE) {
      window.history.replaceState(null, "", windowPath(entry.name));
      const { unmount } = render(<App client={readyClient()} />);
      await screen.findByRole("heading", { level: 1 });
      expect(decorativeFurniture(document.body)).toHaveLength(0);
      unmount();
    }
  });

  it("adds none of it when the mode changes", async () => {
    const user = userEvent.setup();
    render(<App client={readyClient()} />);
    await screen.findByRole("navigation", { name: "Modes" });

    await user.click(screen.getByRole("link", { name: "Upload" }));
    await screen.findByRole("heading", { name: "Upload Manager", level: 2 });

    expect(decorativeFurniture(document.body)).toHaveLength(0);
  });
});

describe("the shell's close-window message", () => {
  const realClose = window.close;

  afterEach(() => {
    window.close = realClose;
  });

  it("gives the character picker a Close button that asks the shell to close its own window", async () => {
    const user = userEvent.setup();
    const closeWindow = vi.fn();
    window.tvhDesktop = { openWindow: vi.fn(), closeWindow };
    window.history.replaceState(null, "", windowPath("character-picker"));
    render(<App client={readyClient()} />);

    await screen.findByRole("heading", { name: "Choose Character", level: 1 });
    await user.click(screen.getByRole("button", { name: "Close" }));

    // The message carries no name: the shell works out which window the sender is.
    expect(closeWindow).toHaveBeenCalledTimes(1);
    expect(closeWindow).toHaveBeenCalledWith();
  });

  it("closes its own browser window when there is no shell to ask", async () => {
    const user = userEvent.setup();
    const close = vi.fn();
    window.close = close;
    window.history.replaceState(null, "", windowPath("character-picker"));
    render(<App client={readyClient()} />);

    await screen.findByRole("heading", { name: "Choose Character", level: 1 });
    await user.click(screen.getByRole("button", { name: "Close" }));

    expect(close).toHaveBeenCalledTimes(1);
  });

  it("draws the Close button on the character picker alone, and never in the main window", async () => {
    for (const entry of WINDOW_TABLE) {
      if (entry.name === "character-picker") {
        continue;
      }
      window.history.replaceState(null, "", windowPath(entry.name));
      const { unmount } = render(<App client={readyClient()} />);
      await screen.findByRole("heading", { name: entry.heading, level: 1 });
      expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
      unmount();
    }

    window.history.replaceState(null, "", "/editor");
    const { unmount } = render(<App client={readyClient()} />);
    await screen.findByRole("heading", { name: "VOD Editor", level: 2 });
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
    unmount();
  });
});

describe("the shell's per-mode window sizes", () => {
  it("holds the three modes, each with a size the shell can mirror", () => {
    expect(Object.keys(MODE_SIZES)).toEqual(["live", "editor", "upload"]);
    for (const size of Object.values(MODE_SIZES)) {
      expect(size.width).toBeGreaterThan(0);
      expect(size.height).toBeGreaterThan(0);
    }
    // The overlay is the narrow window, the editor the roomy one, the queue between.
    expect(modeSize("live")!.width).toBeLessThan(modeSize("editor")!.width);
    expect(modeSize("upload")!.width).toBeLessThan(modeSize("editor")!.width);
    expect(modeSize("nowhere")).toBeUndefined();
  });

  it("asks the bridge for the size, and asks nothing in a browser", () => {
    const setModeSizeBridge = vi.fn();
    window.tvhDesktop = { openWindow: vi.fn(), setModeSize: setModeSizeBridge };

    setModeSize("editor");
    expect(setModeSizeBridge).toHaveBeenCalledWith("editor");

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
