/** Overlay Control, driven against a model of the packet 18a overlay and OBS routes.

  Nothing here reaches a network. `TestLiveServer` is a model of `server/live_routes.py`: it keeps
  one revision, refuses a write built on a stale one with the `409 revision_conflict` packet 09
  answers, gives every project route the same `422 save_path_required`, normalizes a published
  snapshot the way packet 16 does, and answers the OBS settings pair with `has_password` and never
  with the password. The screen is rendered over `HttpLiveApi`, so the assertions name the method,
  path and body it actually sent rather than a call shape invented by the mock — which is what
  makes these checks about the frozen contract and not about this file.

  The OBS checks are where the packet's secret rule is measured: a blank password field has to
  leave the saved credential alone, an offered `""` has to clear it, and no answer, field, status
  line or log of the DOM may ever carry the value.
*/

import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App, type AppApiClient } from "../../App";
import {
  ApiClient,
  API_PREFIX,
  CSRF_HEADER,
  ApiError,
  type Capabilities,
  type Health,
  type HttpMethod,
  type Session,
} from "../../api/client";
import {
  HttpLiveApi,
  OBS_CHECK_PATH,
  OBS_SETTINGS_PATH,
  OVERLAY_CAPTURE_PATH,
  OVERLAY_PATH,
  OVERLAY_RESET_SCORES_PATH,
  OVERLAY_START_PATH,
  OVERLAY_STOP_PATH,
  OVERLAY_SWAP_PATH,
  type OverlayStateView,
  type OverlayStatusView,
} from "./api";
import { announceOverlayChange } from "../../overlaySync";
import { AUTO_PUBLISH_MS, Live } from "./Live";

// ----------------------------------------------------------------------- the model

interface SentRequest {
  method: string;
  path: string;
  body: Record<string, unknown>;
}

const EVENT = "Basement Brawl #11 (CAFE EDITION)";
const ROUND = "Winners Quarter-Final";
const DEFAULT_ACCENT = "#e8175d";

/** `OverlayState` mid-set, including the five fields this window does not draw. */
const SCOREBOARD: OverlayStateView = {
  description: EVENT,
  subtitle: ROUND,
  p1name: "googy",
  p1country: "CA",
  p1score: 2,
  p1team: "CAFE",
  p2name: "PWDDA | Ariz",
  p2country: "US",
  p2score: 1,
  p2team: "PWDDA",
  font: "Bahnschrift",
  accent_color: DEFAULT_ACCENT,
  opacity: 0.9,
};

function conflict(current: number): ApiError {
  return new ApiError({
    status: 409,
    code: "revision_conflict",
    message: "The project changed since that revision.",
    details: { expected: current - 1, actual: current },
    retryable: false,
  });
}

function noProject(): ApiError {
  return new ApiError({
    status: 422,
    code: "save_path_required",
    message: "There is no path to save this project to.",
    retryable: false,
  });
}

function invalidOverlay(): ApiError {
  return new ApiError({
    status: 422,
    code: "invalid_overlay_state",
    message: "The overlay state could not be published.",
    retryable: false,
  });
}

/**
 * A model of the overlay and OBS routes, not a stub of the client.
 *
 * It keeps one revision and moves it exactly as packet 18a does: publishing the scoreboard, a
 * swap, a reset and a capture each move it once, while starting, stopping and asking OBS how it is
 * doing check it and leave it where it is. A route that reads or changes the project refuses
 * outright when the workspace holds no saved file.
 */
class TestLiveServer {
  readonly requests: SentRequest[] = [];
  revision = 7;
  listenerPort = 1337;
  status: OverlayStatusView = { running: false, url: null, port: 1337, error: null };
  overlay: OverlayStateView = { ...SCOREBOARD };
  character1 = "Nina";
  character2 = "Reina";
  obsHost = "127.0.0.1";
  obsPort = 4455;
  obsPassword = "";
  /** The code a refused start answers with, or null when the listener can bind. */
  startError: string | null = null;
  obsConnected = true;
  obsRecording = true;
  obsPaused = false;
  obsMessage = "OBS is ready.";
  obsTimecode = "0:12:34.500";
  captureSource = "OBS";
  /** Set to refuse every project route, which is what an unsaved workspace answers. */
  noProject = false;
  /** Errors thrown by the two reads that open the screen. */
  overlayLoadError: ApiError | null = null;
  obsLoadError: ApiError | null = null;
  /** Rows a capture appended, oldest first. */
  readonly rows: Record<string, unknown>[] = [];

  private gates = new Map<string, { promise: Promise<void>; release: () => void }>();

  get api(): HttpLiveApi {
    return new HttpLiveApi(this);
  }

  /** Requests in arrival order, so a check can name exactly what the screen sent. */
  get sent(): string[] {
    return this.requests.map((request) => `${request.method} ${request.path}`);
  }

  /** The one request the check is about, by method and path. */
  /** The latest such request: typing auto-publishes, so earlier ones are mid-typing snapshots. */
  for(method: string, path: string): SentRequest | undefined {
    return [...this.requests]
      .reverse()
      .find((request) => request.method === method && request.path === path);
  }

  count(method: string, path: string): number {
    return this.requests.filter((entry) => entry.method === method && entry.path === path).length;
  }

  /**
   * Freezes the next request for this method and path until `release` runs.
   *
   * The screen's own serialization is only observable in the window where a write has left and
   * not yet answered, which is exactly what a fake that answered instantly cannot show.
   */
  hold(method: string, path: string): void {
    const key = `${method} ${path}`;
    let release: () => void = () => {};
    const promise = new Promise<void>((done) => {
      release = done;
    });
    this.gates.set(key, { promise, release });
  }

  release(method: string, path: string): void {
    const gate = this.gates.get(`${method} ${path}`);
    if (gate !== undefined) {
      this.gates.delete(`${method} ${path}`);
      gate.release();
    }
  }

  async request<T>(method: HttpMethod, path: string, body?: unknown): Promise<T> {
    const key = `${method} ${path}`;
    this.requests.push({ method, path, body: (body ?? {}) as Record<string, unknown> });
    const gate = this.gates.get(key);
    if (gate !== undefined) {
      // The gate stays in place until `release` runs, which is the point of holding one.
      await gate.promise;
    }
    return this.answer(method, path, (body ?? {}) as Record<string, unknown>) as T;
  }

  private answer(method: string, path: string, body: Record<string, unknown>): unknown {
    switch (`${method} ${path}`) {
      case `GET ${OVERLAY_PATH}`: {
        this.requireProject();
        if (this.overlayLoadError !== null) {
          throw this.overlayLoadError;
        }
        return {
          status: this.status,
          overlay: this.overlay,
          character1: this.character1,
          character2: this.character2,
          revision: this.revision,
        };
      }
      case `PUT ${OVERLAY_PATH}`: {
        this.write(body);
        this.overlay = this.normalize(body);
        this.character1 = text(body.character1);
        this.character2 = text(body.character2);
        this.revision += 1;
        return this.applied();
      }
      case `POST ${OVERLAY_SWAP_PATH}`: {
        this.write(body);
        const held = this.overlay;
        this.overlay = {
          ...held,
          p1name: held.p2name,
          p2name: held.p1name,
          p1score: held.p2score,
          p2score: held.p1score,
          p1team: held.p2team,
          p2team: held.p1team,
        };
        const offered1 = text(body.character1);
        const offered2 = text(body.character2);
        this.character1 = offered2;
        this.character2 = offered1;
        this.revision += 1;
        return this.applied();
      }
      case `POST ${OVERLAY_RESET_SCORES_PATH}`:
        this.write(body);
        this.overlay = { ...this.overlay, p1score: 0, p2score: 0 };
        this.revision += 1;
        return this.applied();
      case `POST ${OVERLAY_CAPTURE_PATH}`: {
        this.write(body);
        this.rows.push({
          match_id: `m_00${this.rows.length + 1}`,
          start: 3600,
          end: null,
          player1: this.overlay.p1name,
          player2: this.overlay.p2name,
          character1: text(body.character1),
          character2: text(body.character2),
          round_name: this.overlay.subtitle,
          notes: "",
        });
        this.revision += 1;
        return {
          match: this.rows[this.rows.length - 1],
          source: this.captureSource,
          obs_message: this.obsMessage,
          revision: this.revision,
        };
      }
      case `POST ${OVERLAY_START_PATH}`: {
        // Starting and stopping need no project: going on air edits no file.
        this.check(body);
        this.status =
          this.startError === null
            ? {
                running: true,
                url: `http://127.0.0.1:${this.listenerPort}`,
                port: this.listenerPort,
                error: null,
              }
            : { running: false, url: null, port: this.listenerPort, error: this.startError };
        return { status: this.status, revision: this.revision };
      }
      case `POST ${OVERLAY_STOP_PATH}`:
        this.check(body);
        this.status = { running: false, url: null, port: this.listenerPort, error: null };
        return { status: this.status, revision: this.revision };
      case `GET ${OBS_SETTINGS_PATH}`:
        this.requireProject();
        if (this.obsLoadError !== null) {
          throw this.obsLoadError;
        }
        return { obs: this.redacted(), revision: this.revision };
      case `PUT ${OBS_SETTINGS_PATH}`: {
        this.write(body);
        const offered = ["host", "port", "password"].filter((field) => field in body);
        if (offered.length > 0) {
          if (typeof body.host === "string") {
            this.obsHost = body.host.trim() === "" ? "127.0.0.1" : body.host.trim();
          }
          if (typeof body.port === "number") {
            this.obsPort = body.port;
          }
          if (typeof body.password === "string") {
            this.obsPassword = body.password;
          }
          this.revision += 1;
        }
        return { obs: this.redacted(), revision: this.revision };
      }
      case `POST ${OBS_CHECK_PATH}`:
        this.write(body);
        return {
          connected: this.obsConnected,
          recording: this.obsRecording,
          paused: this.obsPaused,
          duration_seconds: this.obsRecording ? 754.5 : 0,
          timecode: this.obsTimecode,
          message: this.obsConnected ? this.obsMessage : "OBS is not reachable with those settings.",
          revision: this.revision,
        };
      default:
        throw new Error(`unhandled request: ${method} ${path}`);
    }
  }

  /** Packet 09's existing answer for a workspace holding no saved file. */
  private requireProject(): void {
    if (this.noProject) {
      throw noProject();
    }
  }

  private check(body: Record<string, unknown>): void {
    if (Number(body.expected_revision) !== this.revision) {
      throw conflict(this.revision);
    }
  }

  private write(body: Record<string, unknown>): void {
    this.requireProject();
    this.check(body);
  }

  /** Packet 16's normalization: trimmed text, integer scores, house accent, clamped opacity. */
  private normalize(body: Record<string, unknown>): OverlayStateView {
    const score = (value: unknown): number => {
      const raw = typeof value === "number" ? String(value) : text(value);
      if (!/^-?\d+$/.test(raw)) {
        throw invalidOverlay();
      }
      return Number(raw);
    };
    const accent = text(body.accent_color);
    const opacity = Number(body.opacity);
    return {
      description: text(body.description),
      subtitle: text(body.subtitle),
      p1name: text(body.p1name),
      p1country: text(body.p1country),
      p1score: score(body.p1score),
      p1team: text(body.p1team),
      p2name: text(body.p2name),
      p2country: text(body.p2country),
      p2score: score(body.p2score),
      p2team: text(body.p2team),
      font: text(body.font) === "" ? "Bahnschrift" : text(body.font),
      accent_color: /^#[0-9a-fA-F]{6}$/.test(accent) ? accent.toLowerCase() : DEFAULT_ACCENT,
      opacity: Number.isFinite(opacity) ? Math.max(0, Math.min(1, opacity)) : 1,
    };
  }

  private applied(): Record<string, unknown> {
    return {
      overlay: this.overlay,
      character1: this.character1,
      character2: this.character2,
      revision: this.revision,
    };
  }

  /** The endpoint as the route answers it: the password is presence, never the value. */
  private redacted(): Record<string, unknown> {
    return { host: this.obsHost, port: this.obsPort, has_password: this.obsPassword !== "" };
  }
}

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

// ------------------------------------------------------------------------ helpers

function openLive(server: TestLiveServer): void {
  render(<Live api={server.api} />);
}

/** Opens the screen and waits for both reads to have landed. */
/**
 * Opens the screen and lets its opening settle. Like the legacy app, the screen starts a stopped
 * listener by itself, so when that start is due this waits for it to land.
 */
async function ready(server: TestLiveServer): Promise<TestLiveServer> {
  const startDue = !server.status.running && server.status.error === null && server.startError === null && !server.noProject;
  openLive(server);
  await screen.findByRole("heading", { name: "Overlay listener", level: 2 });
  if (startDue) {
    await waitFor(() => expect(server.sent).toContain(`POST ${OVERLAY_START_PATH}`));
    await waitFor(() =>
      expect((screen.getByRole("button", { name: "Start listener" }) as HTMLButtonElement).disabled).toBe(true),
    );
  }
  return server;
}

/** What opening the screen sends: the two reads, then the legacy-style automatic start. */
const OPENING = [`GET ${OVERLAY_PATH}`, `GET ${OBS_SETTINGS_PATH}`, `POST ${OVERLAY_START_PATH}`];

function box(name: string): HTMLInputElement {
  return screen.getByRole("textbox", { name }) as HTMLInputElement;
}

function button(name: string): HTMLButtonElement {
  return screen.getByRole("button", { name }) as HTMLButtonElement;
}

function passwordField(): HTMLInputElement {
  return screen.getByLabelText("Password") as HTMLInputElement;
}

/**
 * Installs a clipboard for the checks that read one.
 *
 * `userEvent.setup()` puts its own `navigator.clipboard` on the page, so a stub written before it
 * is simply replaced and the check passes against a clipboard the test never chose.
 */
function stubClipboard(writeText: (...args: string[]) => Promise<void>): void {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
}

/** The two indicators the mockup puts beside the window's title. */
function statusRow(): string {
  return document.querySelector(".live__status")?.textContent ?? "";
}

/** The one status line the screen is currently reporting, whoever it is about. */
function statusLines(): string[] {
  return screen.getAllByRole("status").map((node) => node.textContent ?? "");
}

async function statusShown(fragment: string): Promise<void> {
  await waitFor(() => {
    expect(statusLines().some((line) => line.includes(fragment))).toBe(true);
  });
}

const HEALTH: Health = {
  status: "ok",
  api_version: 1,
  instance_id: "instance-1",
  build_id: "web-0123456789ab",
};

const SESSION: Session = { csrf_token: "csrf-token-never-shown" };

const CAPABILITIES: Capabilities = {
  mode: "server",
  features: { project: true, editing: true, jobs: true, file_grants: true },
  has_roots: false,
};

function shellClient(): AppApiClient {
  return {
    health: () => Promise.resolve(HEALTH),
    session: () => Promise.resolve(SESSION),
    capabilities: () => Promise.resolve(CAPABILITIES),
  };
}

afterEach(() => {
  window.history.replaceState(null, "", "/");
  delete window.tvhDesktop;
});

describe("opening Overlay Control", () => {
  it("reads the scoreboard and the OBS endpoint the screen is built from", async () => {
    const server = await ready(new TestLiveServer());

    expect(server.sent).toEqual(OPENING);
    expect(box("Event").value).toBe(EVENT);
    expect(box("Round").value).toBe(ROUND);
    expect(box("P1").value).toBe("googy");
    expect(box("P2").value).toBe("PWDDA | Ariz");
    expect(box("P1 character").value).toBe("Nina");
    expect(box("P2 character").value).toBe("Reina");
    expect(box("P1 score").value).toBe("2");
    expect(box("P2 score").value).toBe("1");
    // The listener was stopped, so the screen started it, as the legacy app does on opening.
    expect(statusRow()).toContain("Overlay live on :1337");
    expect(statusRow()).toContain("OBS not checked");
    // Nothing the server keeps to itself reaches the page: neither the token nor a path.
    expect(document.body.textContent).not.toContain(SESSION.csrf_token);
    expect(passwordField().value).toBe("");
  });

  it("writes at the revision it read, then at the one the answer carried", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Reset Scores"));
    expect(server.for("POST", OVERLAY_RESET_SCORES_PATH)?.body).toEqual({ expected_revision: 7 });

    await user.click(button("Reset Scores"));
    expect(server.count("POST", OVERLAY_RESET_SCORES_PATH)).toBe(2);
    // The second write is built on the revision the first one answered with, not on 7 again.
    expect(server.requests[server.requests.length - 1].body).toEqual({ expected_revision: 8 });
  });

  it("explains a session with no saved project instead of failing every button", async () => {
    const server = new TestLiveServer();
    server.noProject = true;
    openLive(server);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("none saved to a file");
    expect(screen.getByRole("button", { name: "Reload Overlay Control" })).toBeTruthy();
    // The screen asks nothing else of a server that cannot answer.
    expect(server.sent).toEqual([`GET ${OVERLAY_PATH}`, `GET ${OBS_SETTINGS_PATH}`]);
    expect(screen.queryByRole("button", { name: "Apply & Publish" })).toBeNull();
  });

  it("re-reads a project the operator saved while this screen was open", async () => {
    const server = new TestLiveServer();
    server.noProject = true;
    const user = userEvent.setup();
    openLive(server);
    await screen.findByRole("alert");

    server.noProject = false;
    await user.click(screen.getByRole("button", { name: "Reload Overlay Control" }));

    await screen.findByRole("heading", { name: "Scoreboard", level: 2 });
    expect(box("P1").value).toBe("googy");
  });

  it("presents a failed read as an error with a way on", async () => {
    const server = new TestLiveServer();
    server.overlayLoadError = new ApiError({
      status: 500,
      code: "internal_error",
      message: "The server failed to handle the request.",
      retryable: true,
    });
    const user = userEvent.setup();
    openLive(server);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Overlay Control could not load");
    expect(alert.textContent).toContain("internal_error");

    server.overlayLoadError = null;
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByRole("heading", { name: "Overlay listener", level: 2 });
  });

  it("keeps a refused OBS read inside its own card", async () => {
    const server = new TestLiveServer();
    server.obsLoadError = new ApiError({
      status: 503,
      code: "obs_unavailable",
      message: "OBS is not reachable with those settings.",
      retryable: false,
    });
    await ready(server);

    expect(screen.getByText("The OBS endpoint could not be read.")).toBeTruthy();
    // A scoreboard is still a scoreboard on a machine whose OBS is closed.
    expect(box("P1").value).toBe("googy");
    expect(button("Apply & Publish").disabled).toBe(false);
  });
});

describe("another window changing the scoreboard", () => {
  it("shows a set the Bracket Picker published, as the legacy app's shared form did", async () => {
    const server = await ready(new TestLiveServer());
    expect(box("P1").value).toBe("googy");

    // The picker's apply publishes on the server, then tells every window.
    server.overlay = { ...server.overlay, p1name: "Crispy", p2name: "DeJov3", p1score: 0, p2score: 0 };
    server.character1 = "";
    server.character2 = "";
    server.revision += 2;
    act(() => announceOverlayChange());

    await waitFor(() => expect(box("P1").value).toBe("Crispy"));
    expect(box("P2").value).toBe("DeJov3");
    expect(box("P1 score").value).toBe("0");
  });
});

describe("publishing as you type, as the legacy app did", () => {
  it("publishes a typed name without a click, faster than the legacy 120 ms", async () => {
    expect(AUTO_PUBLISH_MS).toBeLessThan(120);
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.clear(box("P2"));
    await user.type(box("P2"), "Ariz ");

    await waitFor(() => expect(server.overlay.p2name).toBe("Ariz"));
    // The server trims for the stream, but the field being typed in keeps its trailing space.
    expect(box("P2").value).toBe("Ariz ");
    expect(server.sent.filter((line) => line === `PUT ${OVERLAY_PATH}`).length).toBeGreaterThan(0);
  });

  it("publishes a stepped score without a click", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Increase P1 score"));

    await waitFor(() => expect(server.overlay.p1score).toBe(3));
  });

  it("sends waiting typing before a capture, so the row is what is on stream", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup({ delay: null });

    await user.clear(box("P1"));
    await user.type(box("P1"), "Crispy");
    await user.click(button("Capture Match"));

    await waitFor(() => expect(server.sent).toContain(`POST ${OVERLAY_CAPTURE_PATH}`));
    const writes = server.sent.filter((line) => !line.startsWith("GET"));
    expect(writes.at(-1)).toBe(`POST ${OVERLAY_CAPTURE_PATH}`);
    expect(writes.at(-2)).toBe(`PUT ${OVERLAY_PATH}`);
    expect(server.overlay.p1name).toBe("Crispy");
  });
});

describe("the legacy layout", () => {
  it("keeps the browser source, listener and OBS under a collapsed Technical Settings", async () => {
    await ready(new TestLiveServer());
    const technical = document.querySelector("details.live__technical") as HTMLDetailsElement;
    expect(technical).not.toBeNull();
    expect(technical.open).toBe(false);
    expect(technical.querySelector("summary")?.textContent).toBe("Technical Settings");
    expect(technical.contains(box("Browser source"))).toBe(true);
    expect(technical.contains(button("Save OBS Settings"))).toBe(true);
    expect(technical.contains(box("P1"))).toBe(false);
  });

  it("does not retry a start that already failed; the warning stays above the scoreboard", async () => {
    const server = new TestLiveServer();
    server.status = { running: false, url: null, port: 1337, error: "overlay_port_conflict" };
    await ready(server);
    expect(server.count("POST", OVERLAY_START_PATH)).toBe(0);
    const warning = document.querySelector(".live__warning") as HTMLElement;
    expect(warning).not.toBeNull();
    expect((document.querySelector("details.live__technical") as HTMLElement).contains(warning)).toBe(false);
  });
});

describe("the shell's View menu toggle", () => {
  /**
   * A bridge that holds the page's listener the way the shell's channel does, so a check can
   * fire the menu's toggle at the screen and watch what the screen reports back.
   */
  function bridge() {
    const listeners = new Set<(shown: boolean) => void>();
    const setAdvancedData = vi.fn();
    window.tvhDesktop = {
      openWindow: vi.fn(),
      onToggleAdvancedData: vi.fn((callback: (shown: boolean) => void) => {
        listeners.add(callback);
        return () => listeners.delete(callback);
      }),
      setAdvancedData,
    };
    return {
      listeners,
      setAdvancedData,
      fromMenu: (shown: boolean) => {
        act(() => {
          for (const listener of [...listeners]) {
            listener(shown);
          }
        });
      },
    };
  }

  function technical(): HTMLDetailsElement {
    return document.querySelector("details.live__technical") as HTMLDetailsElement;
  }

  it("opens and closes Technical Settings when the menu toggles it", async () => {
    const shell = bridge();
    await ready(new TestLiveServer());
    expect(technical().open).toBe(false);

    shell.fromMenu(true);
    expect(technical().open).toBe(true);

    shell.fromMenu(false);
    expect(technical().open).toBe(false);
  });

  it("reports the disclosure back to the shell when the operator toggles it", async () => {
    const user = userEvent.setup();
    const shell = bridge();
    await ready(new TestLiveServer());

    // A fresh load tells the shell the section is collapsed, so the checkbox tells the truth.
    expect(shell.setAdvancedData).toHaveBeenCalledWith(false);

    await user.click(screen.getByText("Technical Settings"));
    expect(technical().open).toBe(true);
    expect(shell.setAdvancedData).toHaveBeenLastCalledWith(true);

    await user.click(screen.getByText("Technical Settings"));
    expect(technical().open).toBe(false);
    expect(shell.setAdvancedData).toHaveBeenLastCalledWith(false);
  });

  it("does not echo a menu-driven change back to the shell", async () => {
    const shell = bridge();
    await ready(new TestLiveServer());
    shell.setAdvancedData.mockClear();

    shell.fromMenu(true);
    expect(technical().open).toBe(true);
    expect(shell.setAdvancedData).not.toHaveBeenCalled();
  });

  it("keeps the disclosure working with no shell to report to", async () => {
    const user = userEvent.setup();
    await ready(new TestLiveServer());

    await user.click(screen.getByText("Technical Settings"));
    expect(technical().open).toBe(true);
    await user.click(screen.getByText("Technical Settings"));
    expect(technical().open).toBe(false);
  });
});

describe("the listener", () => {
  it("starts the listener at the revision this screen read", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Start listener"));

    expect(server.for("POST", OVERLAY_START_PATH)?.body).toEqual({ expected_revision: 7 });
    await waitFor(() => expect(statusRow()).toContain("Overlay live on :1337"));
    expect(screen.getByText("Running on port 1337")).toBeTruthy();
    // The address a browser source needs, and the only way back off the port.
    expect(box("Browser source").value).toBe("http://127.0.0.1:1337");
    expect(button("Start listener").disabled).toBe(true);
    expect(button("Stop listener").disabled).toBe(false);
    // Going on air edits no project, so the revision stays where it was.
    expect(server.revision).toBe(7);
  });

  it("stops the listener and frees the port", async () => {
    const server = new TestLiveServer();
    server.status = { running: true, url: "http://127.0.0.1:1337", port: 1337, error: null };
    const user = userEvent.setup();
    await ready(server);

    await user.click(button("Stop listener"));

    expect(server.for("POST", OVERLAY_STOP_PATH)?.body).toEqual({ expected_revision: 7 });
    await waitFor(() => expect(statusRow()).toContain("Overlay listener stopped"));
    expect(screen.getByText("Stopped, port 1337 free")).toBeTruthy();
    expect(box("Browser source").value).toBe("");
  });

  it("shows a refused start as the status it is, and lets the operator try again", async () => {
    const server = new TestLiveServer();
    server.startError = "overlay_port_conflict";
    const user = userEvent.setup();
    await ready(server);

    await user.click(button("Start listener"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Another program already holds this port");
    expect(alert.textContent).toContain("overlay_port_conflict");
    // A conflict is a 200 with a code rather than a failed request: nothing was thrown away.
    expect(statusRow()).toContain("Overlay listener stopped");
    expect(button("Start listener").disabled).toBe(false);
    expect(screen.queryByText("The server failed to handle the request.")).toBeNull();
  });

  it("copies the browser-source address for OBS without asking the server", async () => {
    const server = new TestLiveServer();
    server.status = { running: true, url: "http://127.0.0.1:1337", port: 1337, error: null };
    const user = userEvent.setup();
    // `userEvent.setup()` installs its own clipboard, so the stub has to come after it.
    const writeText = vi.fn(() => Promise.resolve());
    stubClipboard(writeText);
    await ready(server);

    await user.click(button("Copy URL"));

    expect(writeText).toHaveBeenCalledWith("http://127.0.0.1:1337");
    await statusShown("browser-source URL was copied");
    expect(server.sent).toEqual([`GET ${OVERLAY_PATH}`, `GET ${OBS_SETTINGS_PATH}`]);
  });

  it("says so when the browser will not hand over the clipboard", async () => {
    const server = new TestLiveServer();
    server.status = { running: true, url: "http://127.0.0.1:1337", port: 1337, error: null };
    const user = userEvent.setup();
    stubClipboard(vi.fn(() => Promise.reject(new Error("refused"))));
    await ready(server);

    await user.click(button("Copy URL"));

    await statusShown("Select the address and copy it yourself");
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("the scoreboard", () => {
  it("publishes the whole snapshot, keeping what this screen does not draw", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.clear(box("P2"));
    await user.type(box("P2"), "Ariz");
    await user.click(button("Apply & Publish"));

    const sent = server.for("PUT", OVERLAY_PATH)?.body as Record<string, unknown>;
    expect(sent).toEqual({
      expected_revision: expect.any(Number),
      description: EVENT,
      subtitle: ROUND,
      p1name: "googy",
      p1country: "CA",
      p1score: "2",
      p1team: "CAFE",
      p2name: "Ariz",
      p2country: "US",
      p2score: "1",
      p2team: "PWDDA",
      font: "Bahnschrift",
      accent_color: DEFAULT_ACCENT,
      opacity: 0.9,
      character1: "Nina",
      character2: "Reina",
    });
    await statusShown("scoreboard was published");
    expect(server.overlay.p2name).toBe("Ariz");
  });

  it("adopts the snapshot the service published instead of the text it sent", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.clear(box("P1"));
    await user.type(box("P1"), "  googy  ");
    await user.clear(box("P1 score"));
    await user.type(box("P1 score"), "03");
    await user.click(button("Apply & Publish"));

    // The service trims and parses; the form goes back to what the overlay will show.
    await waitFor(() => expect(box("P1").value).toBe("googy"));
    expect(box("P1 score").value).toBe("3");
    expect(server.overlay.p1score).toBe(3);
  });

  it("refuses a snapshot the service would not publish and leaves the draft alone", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.clear(box("P1 score"));
    await user.type(box("P1 score"), "2.5");
    await user.click(button("Apply & Publish"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The overlay state could not be published.");
    expect(alert.textContent).toContain("invalid_overlay_state");
    // A refused write moved nothing, so the next write still carries the same revision.
    expect(server.revision).toBe(7);
    expect(box("P1 score").value).toBe("2.5");
  });

  it("steps a score with the steppers and never below nil", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Increase P1 score"));
    expect(box("P1 score").value).toBe("3");
    await user.click(button("Decrease P1 score"));
    await user.click(button("Decrease P1 score"));
    await user.click(button("Decrease P1 score"));
    expect(box("P1 score").value).toBe("0");
    await user.click(button("Decrease P2 score"));
    expect(box("P2 score").value).toBe("0");
    // Stepping publishes by itself, as the legacy auto-apply did for the score fields.
    await waitFor(() => {
      expect(server.overlay.p1score).toBe(0);
      expect(server.overlay.p2score).toBe(0);
    });
  });

  it("swaps the two sides and takes their characters across", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("⇄ Swap Players"));

    expect(server.for("POST", OVERLAY_SWAP_PATH)?.body).toEqual({
      expected_revision: 7,
      character1: "Nina",
      character2: "Reina",
    });
    await waitFor(() => expect(box("P1").value).toBe("PWDDA | Ariz"));
    expect(box("P2").value).toBe("googy");
    expect(box("P1 score").value).toBe("1");
    expect(box("P2 score").value).toBe("2");
    // The characters trade places with the players they belong to.
    expect(box("P1 character").value).toBe("Reina");
    expect(box("P2 character").value).toBe("Nina");
    await statusShown("two sides were swapped");
  });

  it("resets both scores for the next set", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Reset Scores"));

    expect(server.for("POST", OVERLAY_RESET_SCORES_PATH)?.body).toEqual({ expected_revision: 7 });
    await waitFor(() => expect(box("P1 score").value).toBe("0"));
    expect(box("P2 score").value).toBe("0");
    await statusShown("reset to zero");
  });

  it("captures the published scoreboard and says which clock it used", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Capture Match"));

    expect(server.for("POST", OVERLAY_CAPTURE_PATH)?.body).toEqual({
      expected_revision: 7,
      character1: "Nina",
      character2: "Reina",
    });
    await statusShown("Captured googy vs PWDDA | Ariz from the OBS clock. OBS is ready.");
    expect(server.rows).toHaveLength(1);
  });

  it("reports what OBS said when a capture had to fall back to another clock", async () => {
    const server = new TestLiveServer();
    server.captureSource = "draft";
    server.obsMessage = "OBS is not reachable with those settings.";
    const user = userEvent.setup();
    await ready(server);

    await user.click(button("Capture Match"));

    await screen.findByText(
      "Captured googy vs PWDDA | Ariz from the draft clock. OBS is not reachable with those settings.",
    );
  });

  it("opens the bracket picker through the shell bridge when there is one", async () => {
    const server = new TestLiveServer();
    const bridge = vi.fn();
    window.tvhDesktop = { openWindow: bridge };
    const user = userEvent.setup();
    await ready(server);

    await user.click(button("Open Bracket Picker…"));

    expect(bridge).toHaveBeenCalledWith("bracket-picker", undefined);
    expect(server.sent).toEqual(OPENING);
  });

  it("opens its own window for the bracket picker when there is no bridge", async () => {
    const server = new TestLiveServer();
    const fallback = vi.fn((): Window | null => null);
    window.open = fallback;
    const user = userEvent.setup();
    await ready(server);

    await user.click(button("Open Bracket Picker…"));

    expect(fallback).toHaveBeenCalledWith(
      "/window/bracket-picker",
      "bracket-picker",
      "width=1180,height=700",
    );
  });
});

describe("the OBS endpoint", () => {
  it("offers only what changed and leaves a blank password out of the request", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.clear(box("Host"));
    await user.type(box("Host"), "192.168.1.20");
    await user.click(button("Save OBS Settings"));

    const sent = server.for("PUT", OBS_SETTINGS_PATH)?.body as Record<string, unknown>;
    expect(sent).toEqual({ expected_revision: 7, host: "192.168.1.20" });
    expect("password" in sent).toBe(false);
    await screen.findByText("The OBS endpoint was saved. The saved password was left alone.");
    expect(server.obsHost).toBe("192.168.1.20");
    expect(server.obsPort).toBe(4455);
    expect(box("Host").value).toBe("192.168.1.20");
  });

  it("offers nothing when the operator changed nothing", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Save OBS Settings"));

    expect(server.for("PUT", OBS_SETTINGS_PATH)?.body).toEqual({ expected_revision: 7 });
    // A save that offered no field is no write, so the project did not move.
    expect(server.revision).toBe(7);
  });

  it("sends a typed password once and never shows it again", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    const password = passwordField();
    expect(password.type).toBe("password");
    expect(password.value).toBe("");
    expect(password.placeholder).toBe("No password saved");

    await user.type(password, "hunter2");
    await user.click(button("Save OBS Settings"));

    expect(server.for("PUT", OBS_SETTINGS_PATH)?.body).toMatchObject({ password: "hunter2" });
    expect(server.obsPassword).toBe("hunter2");
    await waitFor(() => expect(passwordField().value).toBe(""));
    // Neither the field, the page nor any status line keeps a credential.
    expect(document.body.innerHTML).not.toContain("hunter2");
    await screen.findByText("The OBS endpoint and its password were saved.");
    expect(button("Remove saved password").disabled).toBe(false);
  });

  it("leaves a saved password alone while the endpoint is edited", async () => {
    const server = new TestLiveServer();
    server.obsPassword = "kept-quietly";
    const user = userEvent.setup();
    await ready(server);

    expect(passwordField().placeholder).toContain("leave blank to keep");
    await user.clear(box("Port"));
    await user.type(box("Port"), "4456");
    await user.click(button("Save OBS Settings"));

    const sent = server.for("PUT", OBS_SETTINGS_PATH)?.body as Record<string, unknown>;
    expect(sent).toEqual({ expected_revision: 7, port: 4456 });
    expect(server.obsPassword).toBe("kept-quietly");
    await screen.findByText("The OBS endpoint was saved. The saved password was left alone.");
    // The secret never came back: the answer says only that there is one.
    expect(document.body.innerHTML).not.toContain("kept-quietly");
  });

  it("removes a stored password only when the operator asks", async () => {
    const server = new TestLiveServer();
    server.obsPassword = "kept-quietly";
    const user = userEvent.setup();
    await ready(server);

    await user.click(button("Remove saved password"));
    await screen.findByText("Saving will remove the stored password.");

    await user.click(button("Save OBS Settings"));

    expect(server.for("PUT", OBS_SETTINGS_PATH)?.body).toEqual({
      expected_revision: 7,
      password: "",
    });
    expect(server.obsPassword).toBe("");
    await screen.findByText("The OBS endpoint was saved and the stored password was removed.");
    expect(passwordField().placeholder).toBe("No password saved");
  });

  it("refuses a port that is not a whole number without writing", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.clear(box("Port"));
    await user.type(box("Port"), "ssh");
    await user.click(button("Save OBS Settings"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The OBS port must be a whole number from 1 to 65535.");
    expect(server.sent).toEqual(OPENING);
    expect(server.obsPassword).toBe("");
  });

  it("tests the connection and shows what OBS answered", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    await user.click(button("Test Connection"));

    expect(server.for("POST", OBS_CHECK_PATH)?.body).toEqual({ expected_revision: 7 });
    await screen.findByText("OBS is ready. — recording, 0:12:34.500");
    await waitFor(() => expect(statusRow()).toContain("OBS connected"));
    // A check reads the project and changes nothing.
    expect(server.revision).toBe(7);
  });

  it("shows paused recording, and shows a laptop with OBS closed as an answer", async () => {
    const server = new TestLiveServer();
    const user = userEvent.setup();
    await ready(server);

    server.obsPaused = true;
    await user.click(button("Test Connection"));
    await screen.findByText("OBS is ready. — recording, paused, 0:12:34.500");

    server.obsConnected = false;
    await user.click(button("Test Connection"));
    await screen.findByText("OBS is not reachable with those settings.");
    await waitFor(() => expect(statusRow()).toContain("OBS not connected"));
    // `connected: false` is a 200 and a status line, not a failure the screen reports as one.
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("a stale view", () => {
  it("stops writing when the project moved and reloads on request", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    // Another window moved the project, so this screen's revision is no longer current.
    server.revision = 8;
    server.overlay = { ...server.overlay, p1name: "Mochi" };

    await user.click(button("Reset Scores"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Another window changed this project");
    await user.click(screen.getByRole("button", { name: "Reload Overlay Control" }));

    await screen.findByRole("heading", { name: "Overlay listener", level: 2 });
    await waitFor(() => expect(box("P1").value).toBe("Mochi"));
    expect(screen.queryByRole("alert")).toBeNull();
    // The reloaded screen writes at the revision it was just given.
    await user.click(button("Reset Scores"));
    expect(server.requests.at(-1)?.body).toEqual({ expected_revision: 8 });
  });

  it("keeps a write refused for want of a project as an explanation", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    server.noProject = true;
    await user.click(button("Reset Scores"));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("none saved to a file");
    expect(server.revision).toBe(7);
  });
});

describe("one write at a time", () => {
  it("refuses a second write while one is still on its way", async () => {
    const server = await ready(new TestLiveServer());
    const user = userEvent.setup();

    server.hold("POST", OVERLAY_RESET_SCORES_PATH);
    await user.click(button("Reset Scores"));

    expect(button("Reset Scores").disabled).toBe(true);
    expect(button("Apply & Publish").disabled).toBe(true);
    expect(button("Capture Match").disabled).toBe(true);
    await user.click(button("Reset Scores"));
    expect(server.count("POST", OVERLAY_RESET_SCORES_PATH)).toBe(1);

    await act(async () => {
      server.release("POST", OVERLAY_RESET_SCORES_PATH);
      await Promise.resolve();
    });
    await waitFor(() => expect(button("Reset Scores").disabled).toBe(false));
    expect(server.count("POST", OVERLAY_RESET_SCORES_PATH)).toBe(1);
    await statusShown("reset to zero");
  });
});

describe("Overlay Control in the window frame", () => {
  it("takes the /live route over the placeholder packet 13b left", async () => {
    const server = new TestLiveServer();
    window.history.replaceState(null, "", "/live");
    render(<App client={shellClient()} liveApi={server.api} />);

    expect(await screen.findByRole("heading", { name: "Overlay Control", level: 2 })).toBeTruthy();
    await screen.findByRole("heading", { name: "Overlay listener", level: 2 });
    expect(screen.queryByText("Not available in this build yet.")).toBeNull();
    expect(screen.getByRole("link", { name: "Overlay" }).getAttribute("aria-current")).toBe("page");
    expect(box("P1").value).toBe("googy");
  });

  it("leaves the decorative furniture out of the screen", async () => {
    const server = new TestLiveServer();
    server.status = { running: true, url: "http://127.0.0.1:1337", port: 1337, error: null };
    const { container } = render(<Live api={server.api} />);
    await screen.findByRole("heading", { name: "Overlay listener", level: 2 });

    const banned = container.querySelectorAll(
      '[class*="eyebrow"], [class*="subtitle"], [class*="tagline"], [class*="caption"], caption',
    );
    expect(banned).toHaveLength(0);
  });
});

describe("the frozen request shape", () => {
  it("addresses the routes packet 18a registered, and no others", async () => {
    const server = new TestLiveServer();
    const api = server.api;
    const at = () => server.revision;

    await api.overlay();
    await api.startOverlay(at());
    await api.stopOverlay(at());
    await api.swapPlayers({ expected_revision: at(), character1: "Nina", character2: "Reina" });
    await api.resetScores({ expected_revision: at() });
    await api.captureMatch({ expected_revision: at(), character1: "Nina", character2: "Reina" });
    await api.applyOverlay({
      expected_revision: at(),
      description: EVENT,
      subtitle: ROUND,
      p1name: "googy",
      p1country: "CA",
      p1score: 2,
      p1team: "CAFE",
      p2name: "Ariz",
      p2country: "US",
      p2score: 1,
      p2team: "PWDDA",
      font: "Bahnschrift",
      accent_color: DEFAULT_ACCENT,
      opacity: 0.9,
      character1: "Nina",
      character2: "Reina",
    });
    await api.obsSettings();
    await api.saveObsSettings({ expected_revision: at(), port: 4456 });
    await api.checkObs({ expected_revision: at() });

    expect(server.sent).toEqual([
      `GET ${OVERLAY_PATH}`,
      `POST ${OVERLAY_START_PATH}`,
      `POST ${OVERLAY_STOP_PATH}`,
      `POST ${OVERLAY_SWAP_PATH}`,
      `POST ${OVERLAY_RESET_SCORES_PATH}`,
      `POST ${OVERLAY_CAPTURE_PATH}`,
      `PUT ${OVERLAY_PATH}`,
      `GET ${OBS_SETTINGS_PATH}`,
      `PUT ${OBS_SETTINGS_PATH}`,
      `POST ${OBS_CHECK_PATH}`,
    ]);
  });

  it("leaves an undefined OBS field out of the document, which is how the route keeps it", async () => {
    const server = new TestLiveServer();

    await server.api.saveObsSettings({ expected_revision: 7, host: "obs.local", port: undefined });

    expect(server.for("PUT", OBS_SETTINGS_PATH)?.body).toEqual({
      expected_revision: 7,
      host: "obs.local",
    });
  });

  /**
   * The whole HTTP stack, not a mock of it: `ApiClient` owns the `/api/v1` prefix, the CSRF
   * header a mutation has to repeat, and the session read that fills it. A screen that reached
   * the routes by another path would pass every check above and still be refused by the server.
   */
  it("sends every write through the session CSRF header over the real client", async () => {
    const seen: { url: string; method: string; headers: Record<string, string> }[] = [];
    const fetchImpl = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      const method = init?.method ?? "GET";
      seen.push({ url: String(input), method, headers });
      const body =
        method === "GET" && !String(input).endsWith("/session")
          ? { obs: { host: "127.0.0.1", port: 4455, has_password: false }, revision: 8 }
          : { csrf_token: SESSION.csrf_token };
      return Promise.resolve(
        new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    });
    const client = new ApiClient({ fetch: unknownFetch(fetchImpl) });
    const api = new HttpLiveApi(client);

    await api.obsSettings();
    await api.saveObsSettings({ expected_revision: 7 });

    const read = seen.find((entry) => entry.method === "GET" && entry.url !== `${API_PREFIX}/session`);
    const write = seen.find((entry) => entry.method === "PUT");
    expect(read?.url).toBe(`${API_PREFIX}${OBS_SETTINGS_PATH}`);
    expect(read?.headers[CSRF_HEADER]).toBeUndefined();
    expect(write?.url).toBe(`${API_PREFIX}${OBS_SETTINGS_PATH}`);
    expect(write?.headers[CSRF_HEADER]).toBe(SESSION.csrf_token);
    expect(write?.headers["Content-Type"]).toBe("application/json");
    // The token is a secret the page never renders, and a read never carries.
    expect(document.body.textContent).not.toContain(SESSION.csrf_token);
  });
});

function unknownFetch(
  impl: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>,
): typeof fetch {
  return impl as unknown as typeof fetch;
}
