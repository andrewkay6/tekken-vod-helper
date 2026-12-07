/** The four utility windows, driven against a model of the frozen integration API.

  Nothing here reaches a network. Each window is rendered through `App` at its own
  `/window/<name>` address — the way a shell menu or a typed URL reaches it — so these checks
  cover the route as well as the screen: the heading the frame draws, the exact document title
  `windows.ts` names, the mode switch that is not there, and the calls the screen actually made.

  The fake `WindowsApi` answers with the shapes `server/schemas.py` defines and nothing more:
  credentials are three booleans and a provider kind, the OBS endpoint is host, port and
  `has_password`. That is what makes the secret checks below mean something — a screen rendered
  over a response that cannot carry a token has no token to paint. Each of them also pins that no
  value the operator typed is left in the page after the write that stored it, which is the half
  only the frontend can get wrong.

  `bracket-picker` and `match-youtube-video` are packets 18c and 21b's routes and stay asserted
  in `desktop.test.tsx`; the block here only proves they still answer their placeholder once this
  packet's api is wired.
*/

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi, type Mock } from "vitest";

import { App, type AppApiClient } from "../../App";
import { ApiError, type Capabilities, type Health, type Session } from "../../api/client";
import { windowPath } from "../../windows";
import type {
  CommandFields,
  EditorCommand,
  ProjectEnvelope,
  RecoveryAction,
} from "../editor/api";
import {
  HttpWindowsApi,
  type CredentialStatus,
  type ObsCheck,
  type ObsView,
  type WindowsApi,
  type YouTubeAuthorization,
} from "./api";
import { initials, pickTarget } from "./CharacterPickerWindow";
import { documentFor, validate } from "./MatchJsonWindow";
import { DEFAULT_CHARACTERS } from "./roster";

// --------------------------------------------------------------------- the answers

const HEALTH: Health = { status: "ok", api_version: 1, instance_id: "i-1", build_id: "web-1" };
const SESSION: Session = { csrf_token: "csrf-token-never-shown" };

const NOTHING_CONFIGURED: CredentialStatus = {
  provider_kind: "file",
  startgg_token: false,
  youtube_client: false,
  youtube_authorized: false,
};

const EVERYTHING_CONFIGURED: CredentialStatus = {
  provider_kind: "file",
  startgg_token: true,
  youtube_client: true,
  youtube_authorized: true,
};

const OBS: ObsView = { obs: { host: "127.0.0.1", port: 4455, has_password: false }, revision: 7 };

/** What the window adopts after an endpoint write: a password is saved, and the revision moved. */
const OBS_SAVED: ObsView = { obs: { host: "127.0.0.1", port: 4455, has_password: true }, revision: 8 };

const OBS_UP: ObsCheck = {
  connected: true,
  recording: true,
  paused: false,
  duration_seconds: 42,
  timecode: "0:00:42.000",
  message: "recording",
  revision: 8,
};

const AUTHORIZATION: YouTubeAuthorization = {
  authorization_url: "https://accounts.google.com/o/oauth2/auth?state=abc123",
  expires_at: 1764590000,
};

const CLIENT_FILE = '{"installed":{"client_id":"a.apps","client_secret":"a-secret"}}';

function envelope(overrides: Partial<ProjectEnvelope> = {}): ProjectEnvelope {
  const base: ProjectEnvelope = {
    project_id: "p-1",
    revision: 7,
    has_source_path: true,
    missing_media: [],
    recovery: { available: false, dismissed_copy: false },
    state: {
      event_name: "Basement Brawl #11",
      description_boilerplate: "",
      reencode: false,
      duration: 0,
      players: ["Ariz", "googy"],
      characters: ["Nina", "Reina"],
      player_characters: {},
      paths: {},
      overlay: {},
      obs: { host: "127.0.0.1", port: 4455, has_password: false },
      startgg: { tournament_slug: "" },
    },
    matches: [
      {
        match_id: "m_0001",
        start: 10,
        end: 120.5,
        player1: "googy",
        player2: "Ariz",
        character1: "Nina",
        character2: "Reina",
        round_name: "Winners QF",
        notes: "",
        has_recovery: false,
        has_review: false,
      },
    ],
  };
  return { ...base, ...overrides };
}

function withCopy(available: boolean, dismissed = false): ProjectEnvelope {
  return envelope({ recovery: { available, dismissed_copy: dismissed } });
}

/** `WindowsApi` with every method a mock, each answering one of the shapes above. */
type WindowsMocks = { [K in keyof WindowsApi]: Mock };

function fakeWindows(): WindowsApi & WindowsMocks {
  const api = {
    credentials: vi.fn(() => Promise.resolve(NOTHING_CONFIGURED)),
    saveStartggToken: vi.fn(() => Promise.resolve(EVERYTHING_CONFIGURED)),
    deleteStartggToken: vi.fn(() => Promise.resolve(NOTHING_CONFIGURED)),
    saveYouTubeClient: vi.fn(() => Promise.resolve(EVERYTHING_CONFIGURED)),
    startYouTubeAuthorization: vi.fn(() => Promise.resolve(AUTHORIZATION)),
    completeYouTubeAuthorization: vi.fn(() => Promise.resolve(EVERYTHING_CONFIGURED)),
    revokeYouTubeAuthorization: vi.fn(() => Promise.resolve(NOTHING_CONFIGURED)),
    obsSettings: vi.fn(() => Promise.resolve(OBS)),
    saveObsSettings: vi.fn(() => Promise.resolve(OBS_SAVED)),
    checkObs: vi.fn(() => Promise.resolve(OBS_UP)),
    project: vi.fn(() => Promise.resolve(envelope())),
    command: vi.fn(() => Promise.resolve(envelope({ revision: 8 }))),
    recovery: vi.fn(() => Promise.resolve(envelope({ revision: 8 }))),
  };
  return api as unknown as WindowsApi & WindowsMocks;
}

function refused(api: WindowsApi & WindowsMocks, method: keyof WindowsMocks, error: ApiError): void {
  (api[method] as unknown as Mock).mockRejectedValue(error);
}

function failure(status: number, code: string, message: string): ApiError {
  return new ApiError({ status, code, message, retryable: false });
}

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

/** Reaches a window the way a shell menu does: the address, then the app over it. */
function openWindowAt(path: string, api: WindowsApi): void {
  window.history.replaceState(null, "", path);
  render(<App client={readyClient()} windowsApi={api} />);
}

/**
 * The two assertions the matcher library this project ships cannot make.
 *
 * There is no jest-dom here, and adding one is not this packet's call: a disabled button and a
 * field's value are both plain DOM, and reading them directly is what keeps the check honest
 * about the element the operator would actually click.
 */
function isDisabled(element: HTMLElement): boolean {
  return (element as HTMLButtonElement).disabled === true;
}

function valueOf(element: HTMLElement): string {
  return (element as HTMLInputElement).value;
}

/** The mockup's decorative furniture, recognised by its class name. */
const BANNED = '[class*="eyebrow"], [class*="subtitle"], [class*="tagline"], [class*="caption"]';

/** Stands in for the window that opened this one as a dialog. */
function fakeOpener(): Mock {
  const postMessage = vi.fn();
  Object.defineProperty(window, "opener", { value: { postMessage }, configurable: true });
  return postMessage;
}

afterEach(() => {
  window.history.replaceState(null, "", "/");
  document.title = "";
  delete window.tvhDesktop;
  Object.defineProperty(window, "opener", { value: null, configurable: true });
  Reflect.deleteProperty(navigator, "clipboard");
});

// ------------------------------------------------------------------------ settings

describe("the settings window", () => {
  it("asks what is configured and what the OBS endpoint is when it opens", async () => {
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);

    expect(await screen.findByRole("heading", { name: "Settings", level: 1 })).toBeTruthy();
    expect(await screen.findByText("start.gg token: Not set")).toBeTruthy();
    expect(api.credentials).toHaveBeenCalledTimes(1);
    expect(api.obsSettings).toHaveBeenCalledTimes(1);
  });

  it("is a window and not a mode: its own title, no mode switch, no banner", async () => {
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    expect(document.title).toBe("Settings");
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
    expect(screen.queryByRole("banner")).toBeNull();
  });

  it("saves a start.gg token and leaves no trace of it on the page", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByText("start.gg token: Not set");

    const field = screen.getByLabelText("API token");
    expect(field.getAttribute("type")).toBe("password");

    await user.type(field, "secret-startgg-token");
    await user.click(screen.getByRole("button", { name: "Save token" }));

    expect(api.saveStartggToken).toHaveBeenCalledWith("secret-startgg-token");
    await screen.findByText("start.gg token: Saved");
    // The tick is the whole answer this screen is allowed to give about a stored value, and the
    // box that held it is empty again.
    expect(valueOf(field)).toBe("");
    expect(screen.queryAllByDisplayValue("secret-startgg-token")).toHaveLength(0);
    expect(document.body.textContent).not.toContain("secret-startgg-token");
  });

  it("clears a saved token through the route that forgets it", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    api.credentials.mockResolvedValue(Promise.resolve(EVERYTHING_CONFIGURED));
    openWindowAt(windowPath("settings"), api);
    await screen.findByText("start.gg token: Saved");

    await user.click(screen.getByRole("button", { name: "Clear" }));

    expect(api.deleteStartggToken).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("start.gg token: Not set")).toBeTruthy();
  });

  it("offers no way to clear a token that was never saved", async () => {
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByText("start.gg token: Not set");

    expect(isDisabled(screen.getByRole("button", { name: "Clear" }))).toBe(true);
  });

  it("refuses an empty token without asking the server to store one", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "Save token" }));

    expect(await screen.findByText("Type a token before saving it.")).toBeTruthy();
    expect(api.saveStartggToken).not.toHaveBeenCalled();
  });

  it("writes the endpoint it was shown and tests the connection it just saved", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "Stream Visual Settings" }));
    expect(valueOf(await screen.findByLabelText("Host"))).toBe("127.0.0.1");
    expect(valueOf(screen.getByLabelText("Port"))).toBe("4455");
    expect(screen.getByText("Password: Not set")).toBeTruthy();
    const password = screen.getByLabelText("Password");
    expect(password.getAttribute("type")).toBe("password");
    expect(valueOf(password)).toBe("");

    await user.click(screen.getByRole("button", { name: "Save endpoint" }));
    expect(api.saveObsSettings).toHaveBeenCalledWith({ host: "127.0.0.1", port: 4455 }, 7);

    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(api.checkObs).toHaveBeenCalledWith(8);
    expect(await screen.findByText("recording")).toBeTruthy();
  });

  it("offers a password in the write only when the operator asked for one", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "Stream Visual Settings" }));
    await screen.findByLabelText("Host");

    // Nothing typed: the endpoint write keeps the saved credential and names no password.
    await user.click(screen.getByRole("button", { name: "Save endpoint" }));
    expect(api.saveObsSettings).toHaveBeenLastCalledWith({ host: "127.0.0.1", port: 4455 }, 7);

    await user.type(screen.getByLabelText("Password"), "obs-secret");
    await user.click(screen.getByRole("button", { name: "Save endpoint" }));
    expect(api.saveObsSettings).toHaveBeenLastCalledWith(
      { host: "127.0.0.1", port: 4455, password: "obs-secret" },
      8,
    );
    expect(valueOf(screen.getByLabelText("Password"))).toBe("");
    expect(document.body.textContent).not.toContain("obs-secret");

    // The checkbox is the only way to say "clear it", which the route reads as an empty offer.
    await user.click(screen.getByLabelText("Clear the saved password"));
    await user.click(screen.getByRole("button", { name: "Save endpoint" }));
    expect(api.saveObsSettings).toHaveBeenLastCalledWith(
      { host: "127.0.0.1", port: 4455, password: "" },
      8,
    );
  });

  it("keeps a port that was cleared out of the write instead of sending zero", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "Stream Visual Settings" }));
    await user.clear(screen.getByLabelText("Port"));
    await user.click(screen.getByRole("button", { name: "Save endpoint" }));

    expect(api.saveObsSettings).toHaveBeenLastCalledWith({ host: "127.0.0.1" }, 7);
  });

  it("refuses a port that is not a number without writing anything", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "Stream Visual Settings" }));
    await user.clear(screen.getByLabelText("Port"));
    await user.type(screen.getByLabelText("Port"), "not-a-port");
    await user.click(screen.getByRole("button", { name: "Save endpoint" }));

    expect(await screen.findByText("The port must be a number.")).toBeTruthy();
    expect(api.saveObsSettings).not.toHaveBeenCalled();
  });

  it("says what is wrong when the credential store refuses", async () => {
    const api = fakeWindows();
    refused(
      api,
      "credentials",
      failure(503, "credentials_unavailable", "The credential store is unavailable."),
    );
    openWindowAt(windowPath("settings"), api);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The credential store is unavailable.");
    expect(alert.textContent).toContain("credentials_unavailable");
    // A store that will not answer about credentials still leaves the OBS half of the screen.
    expect(screen.getByRole("button", { name: "Save token" })).toBeTruthy();
  });

  it("retires a token draft the server refused to store", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    refused(
      api,
      "saveStartggToken",
      failure(503, "credentials_unavailable", "The credential store is unavailable."),
    );
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.type(screen.getByLabelText("API token"), "typed-and-refused");
    await user.click(screen.getByRole("button", { name: "Save token" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("credentials_unavailable");
    expect(valueOf(screen.getByLabelText("API token"))).toBe("");
    expect(document.body.textContent).not.toContain("typed-and-refused");
  });

  it("says when the OBS endpoint belongs to a project that was never saved", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    refused(
      api,
      "obsSettings",
      failure(422, "save_path_required", "There is no path to save this project to."),
    );
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "Stream Visual Settings" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("There is no path to save this project to.");
    expect(alert.textContent).toContain("save_path_required");
    // The refusal is the OBS half's own: the credentials half still read, and still offers.
    expect(screen.queryByLabelText("Host")).toBeNull();
    expect(api.credentials).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "General" })).toBeTruthy();
  });

  it("starts a sign-in, completes it from the pasted address, and revokes it", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "YouTube" }));
    await user.click(screen.getByRole("button", { name: "Start sign-in" }));
    expect(api.startYouTubeAuthorization).toHaveBeenCalledWith(false);
    expect(await screen.findByDisplayValue(AUTHORIZATION.authorization_url)).toBeTruthy();

    const pasted = "http://127.0.0.1:8000/callback?state=abc123&code=4";
    await user.type(screen.getByLabelText("Address the browser landed on"), pasted);
    await user.click(screen.getByRole("button", { name: "Complete sign-in" }));
    expect(api.completeYouTubeAuthorization).toHaveBeenCalledWith(pasted);
    expect(await screen.findByText("YouTube is connected.")).toBeTruthy();
    expect(screen.getByText("YouTube account: Saved")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(api.revokeYouTubeAuthorization).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("The YouTube authorization is revoked.")).toBeTruthy();
    expect(screen.getByText("YouTube account: Not set")).toBeTruthy();
  });

  it("sends a pasted client file and nothing else, then forgets it", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "YouTube" }));
    fireEvent.change(screen.getByLabelText("client_secret.json"), { target: { value: CLIENT_FILE } });
    await user.click(screen.getByRole("button", { name: "Save client" }));

    expect(api.saveYouTubeClient).toHaveBeenCalledWith({ clientJson: CLIENT_FILE });
    expect(valueOf(screen.getByLabelText("client_secret.json"))).toBe("");
    expect(document.body.textContent).not.toContain("a-secret");
  });

  it("takes a typed id and secret when no file was pasted, and never shows either again", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "YouTube" }));
    const secret = screen.getByLabelText("Client secret");
    expect(secret.getAttribute("type")).toBe("password");

    await user.type(screen.getByLabelText("Client id"), "a.apps");
    await user.type(secret, "typed-client-secret");
    await user.click(screen.getByRole("button", { name: "Save client" }));

    expect(api.saveYouTubeClient).toHaveBeenCalledWith({
      clientId: "a.apps",
      clientSecret: "typed-client-secret",
    });
    expect(valueOf(screen.getByLabelText("Client id"))).toBe("");
    expect(valueOf(secret)).toBe("");
    expect(document.body.textContent).not.toContain("typed-client-secret");
  });

  it("asks for both halves of a client rather than sending one", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("settings"), api);
    await screen.findByRole("heading", { name: "Settings", level: 1 });

    await user.click(screen.getByRole("button", { name: "YouTube" }));
    await user.type(screen.getByLabelText("Client id"), "only-the-id");
    await user.click(screen.getByRole("button", { name: "Save client" }));

    expect(await screen.findByText("Paste the client file, or fill in both halves.")).toBeTruthy();
    expect(api.saveYouTubeClient).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------- character picker

describe("the character picker", () => {
  it("reads the roster from the open project and offers no mode switch", async () => {
    const api = fakeWindows();
    openWindowAt(windowPath("character-picker"), api);

    expect(await screen.findByRole("heading", { name: "Choose Character", level: 1 })).toBeTruthy();
    expect(document.title).toBe("Choose Character");
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
    expect(api.project).toHaveBeenCalledTimes(1);
    expect(await screen.findByRole("button", { name: "Nina" })).toBeTruthy();
    expect(screen.getByText("2 of 2")).toBeTruthy();
    expect(document.querySelectorAll("img")).toHaveLength(0);
  });

  it("falls back to the bundled roster when the project has learned no names", async () => {
    const api = fakeWindows();
    api.project.mockResolvedValue(Promise.resolve(envelope({ state: { ...envelope().state, characters: [] } })));
    openWindowAt(windowPath("character-picker"), api);

    const total = DEFAULT_CHARACTERS.length;
    expect(await screen.findByText(`${total} of ${total}`)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Kunimitsu" })).toBeTruthy();
  });

  it("filters the grid from the search box, which holds the caret when the window opens", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    api.project.mockResolvedValue(
      Promise.resolve(envelope({ state: { ...envelope().state, characters: [...DEFAULT_CHARACTERS] } })),
    );
    openWindowAt(windowPath("character-picker"), api);

    const search = await screen.findByRole("searchbox", { name: "Search characters" });
    expect(document.activeElement).toBe(search);

    await user.type(search, "ni");
    expect(screen.getByText("2 of 43")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Nina" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Kunimitsu" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "King" })).toBeNull();

    await user.clear(search);
    await user.type(search, "qqqq");
    expect(screen.getByText("0 of 43")).toBeTruthy();
    expect(screen.getByText("No character matches that search.")).toBeTruthy();
  });

  it("marks the chosen tile and writes nothing until Apply", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(`${windowPath("character-picker")}?match_id=m_0001&slot=1`, api);

    const nina = await screen.findByRole("button", { name: "Nina" });
    expect(isDisabled(screen.getByRole("button", { name: "Apply" }))).toBe(true);

    await user.click(nina);
    expect(nina.getAttribute("aria-pressed")).toBe("true");
    expect(api.command).not.toHaveBeenCalled();
  });

  it("writes the named slot of the named row when it was opened for one", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(`${windowPath("character-picker")}?match_id=m_0001&slot=2`, api);

    await user.click(await screen.findByRole("button", { name: "Reina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(api.command).toHaveBeenCalledWith(7, "update_details", {
      match_id: "m_0001",
      character2: "Reina",
    });
    expect(await screen.findByText("Reina applied.")).toBeTruthy();
  });

  it("applies a second pick at the revision the first write produced", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    // Every accepted command raises the project's revision, exactly as packet 09's
    // `accept_command` does, so the window's second write has to carry the first one's answer.
    api.command
      .mockResolvedValueOnce(Promise.resolve(envelope({ revision: 8 })))
      .mockResolvedValueOnce(Promise.resolve(envelope({ revision: 9 })));
    openWindowAt(`${windowPath("character-picker")}?match_id=m_0001&slot=1`, api);

    await user.click(await screen.findByRole("button", { name: "Nina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    await screen.findByText("Nina applied.");

    await user.click(screen.getByRole("button", { name: "Reina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    await screen.findByText("Reina applied.");

    const sent = api.command.mock.calls.map((call: unknown[]) => call[0]);
    expect(sent).toEqual([7, 8]);
  });

  it("stops writing at a retired revision after a conflict, and starts again after a re-read", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    refused(api, "command", failure(409, "revision_conflict", "The project changed since that revision."));
    openWindowAt(`${windowPath("character-picker")}?match_id=m_0001&slot=1`, api);

    await user.click(await screen.findByRole("button", { name: "Nina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    await screen.findByRole("alert");

    // The refused number is retired and Apply goes dark rather than sending it out to be refused
    // a second time; the window still offers the re-read that gets a usable number.
    expect(isDisabled(screen.getByRole("button", { name: "Apply" }))).toBe(true);
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();

    api.command.mockResolvedValue(Promise.resolve(envelope({ revision: 13 })));
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.project).toHaveBeenCalledTimes(2));

    await user.click(await screen.findByRole("button", { name: "Reina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(api.command).toHaveBeenLastCalledWith(7, "update_details", {
      match_id: "m_0001",
      character1: "Reina",
    });
  });

  it("writes the other half of the row for slot one", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(`${windowPath("character-picker")}?match_id=m_0004&slot=1`, api);

    await user.click(await screen.findByRole("button", { name: "Nina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(api.command).toHaveBeenCalledWith(7, "update_details", {
      match_id: "m_0004",
      character1: "Nina",
    });
  });

  it("tells the window that opened it what was picked, and writes no row of its own", async () => {
    const user = userEvent.setup();
    const postMessage = fakeOpener();
    const api = fakeWindows();
    openWindowAt(windowPath("character-picker"), api);

    await user.click(await screen.findByRole("button", { name: "Nina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(postMessage).toHaveBeenCalledWith(
      { type: "tvh:character", character: "Nina", cancelled: false, match_id: null, slot: null },
      window.location.origin,
    );
    expect(api.command).not.toHaveBeenCalled();
  });

  it("reports a cancelled pick instead of a character", async () => {
    const user = userEvent.setup();
    const postMessage = fakeOpener();
    const api = fakeWindows();
    openWindowAt(`${windowPath("character-picker")}?match_id=m_0001&slot=1`, api);

    await user.click(await screen.findByRole("button", { name: "Nina" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(postMessage).toHaveBeenLastCalledWith(
      {
        type: "tvh:character",
        character: null,
        cancelled: true,
        match_id: "m_0001",
        slot: 1,
      },
      window.location.origin,
    );
    expect(await screen.findByText("Nothing was changed.")).toBeTruthy();
    expect(api.command).not.toHaveBeenCalled();
  });

  it("shows the conflict a row that moved in another window answers with", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    refused(api, "command", failure(409, "revision_conflict", "The project changed since that revision."));
    openWindowAt(`${windowPath("character-picker")}?match_id=m_0001&slot=1`, api);

    await user.click(await screen.findByRole("button", { name: "Nina" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The project changed since that revision.");
    expect(alert.textContent).toContain("revision_conflict");
  });

  it("says so when there is no project to read a roster from", async () => {
    const api = fakeWindows();
    refused(api, "project", failure(422, "save_path_required", "There is no path to save this project to."));
    openWindowAt(windowPath("character-picker"), api);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("save_path_required");
    expect(screen.queryByRole("button", { name: "Nina" })).toBeNull();
  });

  it("names the row and slot it was opened for, and nothing else", () => {
    expect(pickTarget("?match_id=m_1&slot=1")).toEqual({ matchId: "m_1", slot: 1 });
    expect(pickTarget("?match_id=m_1&slot=2")).toEqual({ matchId: "m_1", slot: 2 });
    // A slot that is neither of the two is a caller's typo, not a licence to guess at a row.
    expect(pickTarget("?match_id=m_1&slot=3")).toBeNull();
    expect(pickTarget("?slot=1")).toBeNull();
    expect(pickTarget("")).toBeNull();
  });

  it("draws an avatar out of initials, which is all a window with no assets can", () => {
    expect(initials("Armor King")).toBe("AK");
    expect(initials("Xiaoyu")).toBe("X");
    expect(initials("Jack-8")).toBe("J8");
    expect(initials("ROGER Jr.")).toBe("RJ");
    expect(initials("")).toBe("?");
  });
});

describe("the character picker's own Close button", () => {
  const realClose = window.close;

  afterEach(() => {
    window.close = realClose;
  });

  it("draws one Close in its action bar and asks the shell to close its own window", async () => {
    const user = userEvent.setup();
    const closeWindow = vi.fn();
    window.tvhDesktop = { openWindow: vi.fn(), closeWindow };
    const api = fakeWindows();
    openWindowAt(windowPath("character-picker"), api);

    await screen.findByRole("heading", { name: "Choose Character", level: 1 });
    const close = screen.getByRole("button", { name: "Close" });
    expect(screen.getAllByRole("button", { name: "Close" })).toHaveLength(1);

    // The button belongs to the picker's own action bar, beside the two answers.
    const bar = close.closest(".window__actions");
    expect(bar).toBeTruthy();
    expect(within(bar as HTMLElement).getByRole("button", { name: "Cancel" })).toBeTruthy();
    expect(within(bar as HTMLElement).getByRole("button", { name: "Apply" })).toBeTruthy();

    await user.click(close);
    // The message carries no name: the shell works out which window the sender is.
    expect(closeWindow).toHaveBeenCalledTimes(1);
    expect(closeWindow).toHaveBeenCalledWith();
  });

  it("falls back to window.close() when there is no shell to ask", async () => {
    const user = userEvent.setup();
    const close = vi.fn();
    window.close = close;
    const api = fakeWindows();
    openWindowAt(windowPath("character-picker"), api);

    await user.click(await screen.findByRole("button", { name: "Close" }));

    expect(close).toHaveBeenCalledTimes(1);
  });

  it("renders exactly one Close button when the real picker is mounted", async () => {
    const api = fakeWindows();
    openWindowAt(windowPath("character-picker"), api);

    await screen.findByRole("heading", { name: "Choose Character", level: 1 });
    // The frame stops drawing its placeholder copy the moment the screen owns the button.
    expect(screen.getAllByRole("button", { name: "Close" })).toHaveLength(1);
  });
});

// --------------------------------------------------------------------- match json

describe("the match json window", () => {
  it("shows the open project's rows as the file holds them, and none of the session's", async () => {
    const api = fakeWindows();
    openWindowAt(windowPath("match-json"), api);

    expect(await screen.findByRole("heading", { name: "Match JSON", level: 1 })).toBeTruthy();
    expect(document.title).toBe("Match JSON");
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
    expect(api.project).toHaveBeenCalledTimes(1);

    const text = valueOf(await screen.findByRole("textbox", { name: "Match JSON" }));
    expect(text).toContain('"player1": "googy"');
    expect(text).toContain('"round_name": "Winners QF"');
    expect(text).toContain('"end": 120.5');
    expect(text).not.toContain("match_id");
    expect(text).not.toContain("has_review");
    expect(screen.getByText("1 matches · revision 7")).toBeTruthy();
    expect(screen.getByRole("cell", { name: "googy vs Ariz" })).toBeTruthy();
  });

  it("copies the document it is showing", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const api = fakeWindows();
    openWindowAt(windowPath("match-json"), api);

    await user.click(await screen.findByRole("button", { name: "Copy JSON" }));

    expect(writeText).toHaveBeenCalledWith(documentFor(envelope().matches));
    expect(await screen.findByText("The document is on the clipboard.")).toBeTruthy();
  });

  it("applies an edited document with the raw JSON import command", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("match-json"), api);

    const field = await screen.findByRole("textbox", { name: "Match JSON" });
    const edited = documentFor(envelope().matches).replace("Winners QF", "Winners SF");
    // An untouched document is not an edit, so there is nothing to apply.
    expect(isDisabled(screen.getByRole("button", { name: "Apply JSON" }))).toBe(true);

    fireEvent.change(field, { target: { value: edited } });
    expect(api.command).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "Apply JSON" }));
    expect(api.command).toHaveBeenCalledWith(7, "import_matches_json", { text: edited });
    expect(await screen.findByText("Imported 1 matches.")).toBeTruthy();
    // The adopted answer is what the field shows next, at the revision it named.
    expect(screen.getByText("1 matches · revision 8")).toBeTruthy();
    expect(isDisabled(screen.getByRole("button", { name: "Apply JSON" }))).toBe(true);
  });

  it("refuses something that is not a list before the server is asked", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("match-json"), api);

    const field = await screen.findByRole("textbox", { name: "Match JSON" });
    fireEvent.change(field, { target: { value: '{"player1": "googy"}' } });
    await user.click(screen.getByRole("button", { name: "Apply JSON" }));

    expect(await screen.findByText("The document has to be a list of matches.")).toBeTruthy();
    expect(api.command).not.toHaveBeenCalled();
  });

  it("shows the service's own refusal for a row it will not build", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    refused(api, "command", failure(422, "invalid_match_json", "The match data is not valid."));
    openWindowAt(windowPath("match-json"), api);

    const field = await screen.findByRole("textbox", { name: "Match JSON" });
    fireEvent.change(field, { target: { value: '[{"start": "early"}]' } });
    await user.click(screen.getByRole("button", { name: "Apply JSON" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The match data is not valid.");
    expect(alert.textContent).toContain("invalid_match_json");
  });

  it("asks for a reload when another window moved the project, and takes one", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    refused(api, "command", failure(409, "revision_conflict", "The project changed since that revision."));
    openWindowAt(windowPath("match-json"), api);

    const field = await screen.findByRole("textbox", { name: "Match JSON" });
    fireEvent.change(field, { target: { value: "[]" } });
    await user.click(screen.getByRole("button", { name: "Apply JSON" }));

    expect(await screen.findByText("The project moved")).toBeTruthy();
    expect(screen.getByText(/Another window edited this project/)).toBeTruthy();

    // What the other window's edit looks like from here: a project that answers at 8.
    api.project.mockResolvedValue(Promise.resolve(envelope({ revision: 8 })));
    await user.click(screen.getByRole("button", { name: "Reload" }));
    await waitFor(() => expect(api.project).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("The project moved")).toBeNull();

    // A conflict reload moves the revision and keeps the document: what to throw away after a
    // refusal is the operator's decision, and packet 09 refuses a stale view precisely so a
    // screen can offer reapply rather than only overwrite.
    expect(valueOf(field)).toBe("[]");
    expect(screen.getByText("1 matches · revision 8")).toBeTruthy();

    api.command.mockResolvedValue(Promise.resolve(envelope({ revision: 9 })));
    await user.click(screen.getByRole("button", { name: "Apply JSON" }));
    expect(api.command).toHaveBeenLastCalledWith(8, "import_matches_json", { text: "[]" });
    expect(await screen.findByText("Imported 1 matches.")).toBeTruthy();
  });

  it("reads the project again on refresh, and a refresh is the one that takes the rows", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    openWindowAt(windowPath("match-json"), api);

    const field = await screen.findByRole("textbox", { name: "Match JSON" });
    fireEvent.change(field, { target: { value: "[{\"start\": 9}]" } });

    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(api.project).toHaveBeenCalledTimes(2));

    // Refresh is the explicit "show me the project again", so the draft it discards is the one
    // the operator chose to discard.
    expect(valueOf(field)).toBe(documentFor(envelope().matches));
  });

  it("says so when there is no project to read, and offers no write", async () => {
    const api = fakeWindows();
    refused(api, "project", failure(422, "save_path_required", "There is no path to save this project to."));
    openWindowAt(windowPath("match-json"), api);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("save_path_required");
    expect(await screen.findByText("No project is open.")).toBeTruthy();
    expect(isDisabled(screen.getByRole("button", { name: "Apply JSON" }))).toBe(true);
    expect(api.command).not.toHaveBeenCalled();
  });

  it("checks only what a browser can decide on its own", () => {
    expect(validate("[]")).toBeNull();
    expect(validate('[{"start": 1}]')).toBeNull();
    expect(validate("")).toContain("empty");
    expect(validate("{")).toContain("not valid JSON");
    expect(validate("{}")).toContain("list");
    expect(validate('["a"]')).toContain("has to be a match");
  });
});

// ----------------------------------------------------------------- recover project

describe("the recover project window", () => {
  it("says which copy is waiting, in a window that offers no mode switch", async () => {
    const api = fakeWindows();
    api.project.mockResolvedValue(Promise.resolve(withCopy(true)));
    openWindowAt(windowPath("recover-project"), api);

    expect(await screen.findByRole("heading", { name: "Recover Project", level: 1 })).toBeTruthy();
    expect(document.title).toBe("Recover Project");
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
    expect(await screen.findByText("Unsaved work from a previous session was found")).toBeTruthy();
    expect(screen.getByText("1 matches in the open project · revision 7")).toBeTruthy();
    expect(isDisabled(screen.getByRole("button", { name: "Load" }))).toBe(false);
  });

  it("has a no-pending-recovery state with nothing to click", async () => {
    const api = fakeWindows();
    openWindowAt(windowPath("recover-project"), api);

    expect(await screen.findByText("No pending recovery")).toBeTruthy();
    expect(isDisabled(screen.getByRole("button", { name: "Load" }))).toBe(true);
    expect(isDisabled(screen.getByRole("button", { name: "Skip" }))).toBe(true);
    expect(isDisabled(screen.getByRole("button", { name: "Delete" }))).toBe(true);
    expect(api.recovery).not.toHaveBeenCalled();
  });

  it("loads the copy through the recovery route", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    api.project.mockResolvedValue(Promise.resolve(withCopy(true)));
    openWindowAt(windowPath("recover-project"), api);
    await screen.findByText("Unsaved work from a previous session was found");

    await user.click(screen.getByRole("button", { name: "Load" }));

    expect(api.recovery).toHaveBeenCalledWith("accept", 7);
    expect(await screen.findByText("The recovery copy is loaded.")).toBeTruthy();
    // The envelope the write answered with is the screen's new state: no copy, moved revision.
    expect(screen.getByText("No pending recovery")).toBeTruthy();
    expect(isDisabled(screen.getByRole("button", { name: "Load" }))).toBe(true);
  });

  it("skips a copy through the same route", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    api.project.mockResolvedValue(Promise.resolve(withCopy(true)));
    openWindowAt(windowPath("recover-project"), api);
    await screen.findByText("Unsaved work from a previous session was found");

    await user.click(screen.getByRole("button", { name: "Skip" }));

    expect(api.recovery).toHaveBeenCalledWith("dismiss", 7);
    expect(await screen.findByText("The recovery copy is left where it is.")).toBeTruthy();
  });

  it("deletes a copy through the same route", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    api.project.mockResolvedValue(Promise.resolve(withCopy(true)));
    openWindowAt(windowPath("recover-project"), api);
    await screen.findByText("Unsaved work from a previous session was found");

    await user.click(screen.getByRole("button", { name: "Delete" }));

    expect(api.recovery).toHaveBeenCalledWith("delete", 7);
    expect(await screen.findByText("The recovery copy is deleted.")).toBeTruthy();
  });

  it("says when a copy it was told about has already gone", async () => {
    const user = userEvent.setup();
    const api = fakeWindows();
    api.project.mockResolvedValue(Promise.resolve(withCopy(true)));
    refused(api, "recovery", failure(404, "recovery_not_found", "There is no recovery copy to dismiss."));
    openWindowAt(windowPath("recover-project"), api);
    await screen.findByText("Unsaved work from a previous session was found");

    await user.click(screen.getByRole("button", { name: "Skip" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("There is no recovery copy to dismiss.");
    expect(alert.textContent).toContain("recovery_not_found");
  });

  it("notes a copy this project was already shown", async () => {
    const api = fakeWindows();
    api.project.mockResolvedValue(Promise.resolve(withCopy(true, true)));
    openWindowAt(windowPath("recover-project"), api);

    expect(await screen.findByText(/this copy was skipped before/)).toBeTruthy();
  });

  it("says so when there is no project to compare a copy with", async () => {
    const api = fakeWindows();
    refused(api, "project", failure(422, "save_path_required", "There is no path to save this project to."));
    openWindowAt(windowPath("recover-project"), api);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("save_path_required");
    expect(await screen.findByText("There is no project open to compare a copy with.")).toBeTruthy();
    expect(isDisabled(screen.getByRole("button", { name: "Load" }))).toBe(true);
  });
});

// ------------------------------------------------------------------- every window

describe("the four windows together", () => {
  const BUILT = [
    ["settings", "Settings"],
    ["character-picker", "Choose Character"],
    ["match-json", "Match JSON"],
    ["recover-project", "Recover Project"],
  ] as const;

  it("keeps the frame's heading and the table's title on each route", async () => {
    for (const [name, heading] of BUILT) {
      window.history.replaceState(null, "", windowPath(name));
      const { unmount } = render(<App client={readyClient()} windowsApi={fakeWindows()} />);

      expect(await screen.findByRole("heading", { name: heading, level: 1 })).toBeTruthy();
      expect(document.title).toBe(heading);
      expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
      expect(screen.queryByRole("banner")).toBeNull();
      expect(screen.getByRole("main")).toBeTruthy();
      // A built window says what it holds, not what a later packet will.
      expect(screen.queryByText("Not available in this build yet.")).toBeNull();

      unmount();
    }
  });

  it("adds no eyebrow, subtitle, tagline or caption to any of them", async () => {
    for (const [name] of BUILT) {
      window.history.replaceState(null, "", windowPath(name));
      const { unmount } = render(<App client={readyClient()} windowsApi={fakeWindows()} />);
      await screen.findByRole("heading", { level: 1 });

      expect([...document.body.querySelectorAll(BANNED)]).toHaveLength(0);
      expect(document.querySelectorAll("caption")).toHaveLength(0);

      unmount();
    }
  });

  it("still leaves the two windows this packet does not own on their placeholder", async () => {
    for (const name of ["bracket-picker", "match-youtube-video"]) {
      window.history.replaceState(null, "", windowPath(name));
      const { unmount } = render(<App client={readyClient()} windowsApi={fakeWindows()} />);

      expect(await screen.findByRole("heading", { level: 1 })).toBeTruthy();
      expect(screen.getByText("Not available in this build yet.")).toBeTruthy();

      unmount();
    }
  });

  it("shows that same placeholder rather than a half-built form when no window api is wired", async () => {
    window.history.replaceState(null, "", windowPath("settings"));
    render(<App client={readyClient()} />);

    expect(await screen.findByRole("heading", { name: "Settings", level: 1 })).toBeTruthy();
    expect(screen.getByText("Not available in this build yet.")).toBeTruthy();
  });
});

// --------------------------------------------------------------------- the client

describe("the window api", () => {
  /** Every call counted at the seam the real client exposes: method, path, body. */
  function recording(): { api: WindowsApi; calls: [string, string, unknown][] } {
    const calls: [string, string, unknown][] = [];
    const request = vi.fn((method: string, path: string, body?: unknown) => {
      calls.push([method, path, body]);
      return Promise.resolve({} as never);
    });
    return { api: new HttpWindowsApi({ request } as never), calls };
  }

  it("puts every integration call on the path the frozen route answers on", async () => {
    const { api, calls } = recording();

    await api.credentials();
    await api.saveStartggToken("t");
    await api.deleteStartggToken();
    await api.startYouTubeAuthorization(false);
    await api.completeYouTubeAuthorization("http://127.0.0.1/cb?state=1&code=2");
    await api.revokeYouTubeAuthorization();
    await api.obsSettings();
    await api.checkObs(3);

    expect(calls.map(([method, path]) => [method, path])).toEqual([
      ["GET", "/integrations/credentials"],
      ["PUT", "/integrations/startgg/token"],
      ["DELETE", "/integrations/startgg/token"],
      ["POST", "/integrations/youtube/authorize"],
      ["POST", "/integrations/youtube/authorize/complete"],
      ["DELETE", "/integrations/youtube/authorization"],
      ["GET", "/integrations/obs/settings"],
      ["POST", "/integrations/obs/check"],
    ]);
    expect(calls[3]?.[2]).toEqual({ open_system_browser: false });
    expect(calls[4]?.[2]).toEqual({ redirect_url: "http://127.0.0.1/cb?state=1&code=2" });
    expect(calls[7]?.[2]).toEqual({ expected_revision: 3 });
  });

  it("keeps an OBS write to the fields that were offered", async () => {
    const { api, calls } = recording();

    await api.saveObsSettings({ host: "localhost" }, 4);
    await api.saveObsSettings({ password: "" }, 5);
    await api.saveObsSettings({ port: 4455 }, 6);

    expect(calls[0]?.[2]).toEqual({ expected_revision: 4, host: "localhost" });
    expect(calls[1]?.[2]).toEqual({ expected_revision: 5, password: "" });
    expect(calls[2]?.[2]).toEqual({ expected_revision: 6, port: 4455 });
  });

  it("sends one client shape per write, the way the route reads it", async () => {
    const { api, calls } = recording();

    await api.saveYouTubeClient({ clientJson: "{}" });
    await api.saveYouTubeClient({ clientId: "id", clientSecret: "secret" });

    expect(calls[0]?.[2]).toEqual({ client_json: "{}" });
    expect(calls[1]?.[2]).toEqual({ client_id: "id", client_secret: "secret" });
  });

  it("carries the revision a project write was built on", async () => {
    const { api, calls } = recording();
    const command: EditorCommand = "import_matches_json";
    const fields: CommandFields = { text: "[]" };
    const action: RecoveryAction = "accept";

    await api.project();
    await api.command(9, command, fields);
    await api.recovery(action);

    expect(calls[0]).toEqual(["GET", "/project", undefined]);
    expect(calls[1]).toEqual([
      "POST",
      "/project/commands",
      { expected_revision: 9, command, text: "[]" },
    ]);
    expect(calls[2]).toEqual(["POST", "/project/recovery", { action: "accept" }]);
  });
});
