import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App, type AppApiClient } from "./App";
import { ApiError, type Capabilities, type Health, type Session } from "./api/client";
import { ErrorNotice } from "./ErrorNotice";

const HEALTH: Health = {
  status: "ok",
  api_version: 1,
  instance_id: "instance-1",
  build_id: "web-0123456789ab",
};

const SESSION: Session = { csrf_token: "csrf-token-never-shown" };

function capabilities(project: boolean): Capabilities {
  return {
    mode: "server",
    features: { project, editing: project, jobs: true, file_grants: true },
    has_roots: false,
  };
}

function networkError(): ApiError {
  return new ApiError({
    status: 0,
    code: "network_unavailable",
    message: "The server did not answer. Check that it is still running.",
    retryable: true,
  });
}

function unauthenticatedError(): ApiError {
  return new ApiError({
    status: 401,
    code: "unauthenticated",
    message: "This request needs the local session cookie.",
    retryable: false,
  });
}

/**
 * The client is replaced wholesale rather than intercepted at `fetch`: every state the
 * shell can reach is one of these three calls succeeding or failing, and a test that
 * names the call says which state it is about.
 */
function fakeClient(options: {
  health?: () => Promise<Health>;
  session?: () => Promise<Session>;
  capabilities?: () => Promise<Capabilities>;
} = {}): AppApiClient {
  return {
    health: vi.fn(options.health ?? (async () => HEALTH)),
    session: vi.fn(options.session ?? (async () => SESSION)),
    capabilities: vi.fn(options.capabilities ?? (async () => capabilities(true))),
  };
}

async function renderReady(client: AppApiClient) {
  render(<App client={client} />);
  return screen.findByRole("heading", { name: "Overlay Control", level: 2 });
}

afterEach(() => {
  window.history.replaceState(null, "", "/");
});

describe("startup", () => {
  it("says it is connecting while health is in flight", async () => {
    let resolveHealth: (value: Health) => void = () => {};
    const client = fakeClient({
      health: () =>
        new Promise<Health>((resolve) => {
          resolveHealth = resolve;
        }),
    });

    const { container } = render(<App client={client} />);

    const status = await screen.findByRole("status");
    expect(status.textContent).toContain("Connecting to Tekken VOD Helper…");
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();

    act(() => resolveHealth(HEALTH));
    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });
    expect(container.querySelector('[role="status"]')).toBeNull();
  });

  it("presents an unreachable API and recovers through Retry", async () => {
    const user = userEvent.setup();
    const client = fakeClient({
      health: vi
        .fn<() => Promise<Health>>()
        .mockRejectedValueOnce(networkError())
        .mockResolvedValue(HEALTH),
    });

    render(<App client={client} />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Can't reach Tekken VOD Helper");
    expect(alert.textContent).toContain("The server did not answer.");
    expect(alert.textContent).toContain("network_unavailable");
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();

    await user.click(screen.getByRole("button", { name: "Retry" }));

    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(client.health).toHaveBeenCalledTimes(2);
  });

  it("treats a server-side failure as unreachable too, with Retry even when not retryable", async () => {
    const user = userEvent.setup();
    const client = fakeClient({
      health: vi
        .fn<() => Promise<Health>>()
        .mockRejectedValueOnce(
          new ApiError({
            status: 503,
            code: "frontend_not_built",
            message: "The frontend build is not available.",
            retryable: false,
          }),
        )
        .mockResolvedValue(HEALTH),
    });

    render(<App client={client} />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Can't reach Tekken VOD Helper");
    expect(alert.textContent).toContain("The frontend build is not available.");

    // The unavailable screen has no other way forward, so Retry is always offered there.
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });
  });

  it("explains an unsigned browser without ever asking for the token", async () => {
    const client = fakeClient({ session: async () => Promise.reject(unauthenticatedError()) });

    render(<App client={client} />);

    expect(
      await screen.findByRole("heading", { name: "Open the app from its startup link", level: 1 }),
    ).toBeTruthy();
    expect(screen.getByText(/one-time link/i).textContent).toContain("one-time link");
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    // There is no way to paste or type a credential into this screen.
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(document.querySelector("input")).toBeNull();
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
  });

  it("shows Overlay Control once everything answers, with no mode switch", async () => {
    await renderReady(fakeClient());

    expect(screen.queryByRole("banner")).toBeNull();
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
    // The window is named by its title bar, so the page draws no banner heading of its own.
    expect(screen.queryByRole("heading", { name: "Tekken VOD Helper", level: 1 })).toBeNull();
    expect(screen.getByRole("main")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Overlay Control", level: 2 })).toBeTruthy();
  });

  it("reads the session on the way up so a later mutation already has its token", async () => {
    const client = fakeClient();
    await renderReady(client);

    expect(client.health).toHaveBeenCalledTimes(1);
    expect(client.session).toHaveBeenCalledTimes(1);
    expect(client.capabilities).toHaveBeenCalledTimes(1);
    // The token is a secret the page never renders.
    expect(document.body.textContent).not.toContain(SESSION.csrf_token);
  });
});

describe("the ready shell", () => {
  it("puts the skip link first so the keyboard route to content exists", async () => {
    const { container } = render(<App client={fakeClient()} />);
    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });

    const skip = container.querySelector<HTMLAnchorElement>("a.skip-link");
    expect(skip?.textContent).toBe("Skip to content");
    expect(skip?.getAttribute("href")).toBe("#tvh-main");

    // It is the first focusable thing in the app, and everything else is in the shell.
    const focusables = Array.from(container.querySelectorAll("a[href], button, [tabindex]"));
    expect(focusables[0]).toBe(skip);
    expect(document.getElementById("tvh-main")).toBeTruthy();
  });

  it("opens Overlay Control without stealing initial focus", async () => {
    await renderReady(fakeClient());

    expect(screen.getByRole("heading", { name: "Overlay Control", level: 2 })).toBeTruthy();
    // Opening the app must not have taken the reader's focus.
    expect(document.activeElement).toBe(document.body);
  });

  it("renders the heading alone, with no eyebrow or subtitle around it", async () => {
    const { container } = render(<App client={fakeClient()} />);
    await screen.findByRole("heading", { name: "Overlay Control", level: 2 });

    const panel = container.querySelector(".workspace__panel");
    const heading = screen.getByRole("heading", { name: "Overlay Control", level: 2 });
    expect(heading.parentElement).toBe(panel);
    expect(heading.previousElementSibling).toBeNull();
    const texts = Array.from(panel?.querySelectorAll("p") ?? []).map((node) => node.textContent);
    expect(texts).toEqual(["The overlay control panel will appear here."]);
  });

  it("keeps browser back working through popstate", async () => {
    await renderReady(fakeClient());

    act(() => {
      window.history.pushState(null, "", "/live");
      window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
    });

    const liveHeading = await screen.findByRole("heading", { name: "Overlay Control", level: 2 });
    expect(liveHeading).toBeTruthy();
    expect(window.location.pathname).toBe("/live");
  });
});

describe("routing", () => {
  it("sends a path the app does not know to Overlay Control and fixes the address", async () => {
    window.history.replaceState(null, "", "/nowhere");
    await renderReady(fakeClient());

    expect(screen.getByRole("heading", { name: "Overlay Control", level: 2 })).toBeTruthy();
    await waitFor(() => expect(window.location.pathname).toBe("/live"));
  });

  it("treats the bare root as Overlay Control", async () => {
    window.history.replaceState(null, "", "/");
    await renderReady(fakeClient());

    expect(screen.getByRole("heading", { name: "Overlay Control", level: 2 })).toBeTruthy();
    await waitFor(() => expect(window.location.pathname).toBe("/live"));
  });
});

describe("ErrorNotice", () => {
  it("shows the server's message and code, and nothing that looks like JSON", () => {
    const error = new ApiError({
      status: 409,
      code: "conflict",
      message: "Someone saved this project first.",
      details: { expected: 3, actual: 4 },
      retryable: false,
    });

    const { container } = render(<ErrorNotice error={error} onRetry={() => {}} />);

    expect(screen.getByText("Someone saved this project first.")).toBeTruthy();
    expect(screen.getByText("conflict")).toBeTruthy();
    expect(container.textContent).not.toContain("{");
    expect(container.textContent).not.toContain("expected");
    expect(container.textContent).not.toContain(SESSION.csrf_token);
  });

  it("offers Retry only when repeating the request could end differently", () => {
    const retryable = new ApiError({
      status: 502,
      code: "bad_response",
      message: "The server answered 502 without an error message.",
      retryable: true,
    });
    const refused = new ApiError({
      status: 403,
      code: "csrf_failed",
      message: "The CSRF header did not match this session.",
      retryable: false,
    });

    const { unmount } = render(<ErrorNotice error={retryable} onRetry={() => {}} />);
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    unmount();

    render(<ErrorNotice error={refused} onRetry={() => {}} />);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

    // A request that never got an answer is worth another try even with no flag on it.
    unmount();
    render(<ErrorNotice error={networkError()} onRetry={() => {}} />);
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("presents a refused read as an error the shell does not paper over", async () => {
    const client = fakeClient({
      capabilities: async () => {
        throw new ApiError({
          status: 403,
          code: "forbidden_origin",
          message: "The request came from a different origin.",
          retryable: false,
        });
      },
    });

    render(<App client={client} />);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Tekken VOD Helper could not start");
    expect(alert.textContent).toContain("The request came from a different origin.");
    expect(alert.textContent).toContain("forbidden_origin");
    // Not retryable, so this screen offers no button: repeating it only asks to be refused.
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(client.capabilities).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
  });
});
