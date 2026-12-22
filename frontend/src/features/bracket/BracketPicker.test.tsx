/** The Bracket Picker window, driven against a model of the frozen start.gg routes.

  Nothing here reaches a network. The API block renders the screen over `HttpBracketApi` and
  asserts the method, path and body it actually sent, so the packet 18a contract is pinned by
  bytes rather than by intention. The screen blocks run over `FakeApi`, which keeps a revision,
  moves it on every accepted write exactly as the workspace does, and answers with the same
  shapes `server/schemas.py` defines — which is what makes a stale write and a recovered one
  distinguishable rather than theoretical.

  The board blocks pin the unified canvas: Winners, Losers and Finals on one surface with no
  tabs between them, one connector path per feeding pair, the event selector only when a
  tournament holds more than one event, and the overlay apply announcing itself on the
  BroadcastChannel — which this file mocks, because jsdom carries no BroadcastChannel and the
  announcement is the contract, not the channel.

  The last block puts the window back in the shell, because the rules that matter most here —
  no mode switch, the window's own title, no decorative furniture — are the frame's, not the
  screen's. There is no jest-dom in this project, so every assertion is a plain matcher over a
  real attribute.
*/

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App, type AppApiClient } from "../../App";
import {
  ApiError,
  type Capabilities,
  type Health,
  type HttpMethod,
  type Session,
} from "../../api/client";
import { announceOverlayChange } from "../../overlaySync";
import type { ProjectEnvelope, ProjectMatch, ProjectStateView } from "../editor/api";
import {
  HttpBracketApi,
  type ApplyMatchFields,
  type ApplyOverlayFields,
  type BracketApi,
  type OverlayStateView,
  type RequestClient,
  type StartggAppliedMatchView,
  type StartggAppliedOverlayView,
  type StartggEvent,
  type StartggSelectionView,
  type StartggSetsView,
  type StartggSet,
  type StartggTournamentsView,
  type StartggTournament,
} from "./api";
import { BracketPicker, formatTournamentDate, setSummary } from "./BracketPicker";

// The announce is a same-origin BroadcastChannel write jsdom does not carry, so the channel
// call is mocked and the assertion lands on the contract: an accepted overlay apply announces.
vi.mock("../../overlaySync", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../overlaySync")>();
  return {
    ...actual,
    announceOverlayChange: vi.fn(),
  };
});

// ----------------------------------------------------------------------- the fixture

const NOV_19 = Math.floor(new Date(2026, 10, 19, 12, 0, 0).getTime() / 1000);
const NOV_12 = Math.floor(new Date(2026, 10, 12, 12, 0, 0).getTime() / 1000);
const OCT_4 = Math.floor(new Date(2026, 9, 4, 12, 0, 0).getTime() / 1000);

const BASEMENT: StartggTournament = {
  name: "Basement Brawl #11 (CAFE EDITION)",
  slug: "basement-brawl-11-cafe-edition",
  start_at: NOV_19,
  label: "Basement Brawl #11 (CAFE EDITION) (basement-brawl-11-cafe-edition)",
};

const WEEKLY: StartggTournament = {
  name: "KW Tekken Weekly #42",
  slug: "kw-tekken-weekly-42",
  start_at: NOV_12,
  label: "KW Tekken Weekly #42 (kw-tekken-weekly-42)",
};

const FALL_CLASH: StartggTournament = {
  name: "Fall Clash 2026",
  slug: "fall-clash-2026",
  start_at: OCT_4,
  label: "Fall Clash 2026 (fall-clash-2026)",
};

function bracketSet(overrides: Partial<StartggSet> = {}): StartggSet {
  return {
    label: "Tekken 8 Singles - Winners Quarter-Final - googy vs PWDDA | Ariz",
    id: "18014",
    event_name: "Tekken 8 Singles",
    round_name: "Winners Quarter-Final",
    round: 3,
    identifier: "14",
    player1: "googy",
    player2: "PWDDA | Ariz",
    character1: "Nina",
    character2: "Reina",
    state: 3,
    state_label: "Done",
    ...overrides,
  };
}

const QF_GOOGY = bracketSet();
const QF_KAZUMI = bracketSet({
  label: "Tekken 8 Singles - Winners Quarter-Final - Kazumi vs Brisk",
  id: "18015",
  identifier: "15",
  player1: "Kazumi",
  player2: "Brisk",
  character1: "Lili",
  character2: "Bryan",
});
const QF_TETSU = bracketSet({
  label: "Tekken 8 Singles - Winners Quarter-Final - Tetsu vs Mochi",
  id: "18016",
  identifier: "16",
  player1: "Tetsu",
  player2: "Mochi",
  character1: "",
  character2: "",
  state: 1,
  state_label: "Pending",
});
const SF_GOOGY = bracketSet({
  label: "Tekken 8 Singles - Winners Semi-Final - googy vs Kazumi",
  id: "18017",
  identifier: "17",
  round_name: "Winners Semi-Final",
  round: 4,
  player2: "Kazumi",
  character1: "",
  character2: "",
  state: 2,
  state_label: "Active",
});
const LOSERS_FIRST = bracketSet({
  label: "Tekken 8 Singles - Losers Round 1 - ARK vs Lowkey",
  id: "18018",
  identifier: "24",
  round_name: "Losers Round 1",
  round: 1,
  player1: "ARK",
  player2: "Lowkey",
  character1: "King",
  character2: "Jin",
});
const GRAND_FINAL = bracketSet({
  label: "Tekken 8 Singles - Grand Final - TBD vs TBD",
  id: "18019",
  identifier: "31",
  round_name: "Grand Final",
  round: 6,
  player1: "",
  player2: "",
  character1: "",
  character2: "",
  state: 0,
  state_label: "",
});
const DOUBLES_FIRST = bracketSet({
  label: "Tekken 8 Doubles - Winners Round 1 - Ken & Steve vs Lee & Paul",
  id: "19001",
  event_name: "Tekken 8 Doubles",
  round_name: "Winners Round 1",
  round: 1,
  identifier: "A1",
  player1: "Ken & Steve",
  player2: "Lee & Paul",
  character1: "",
  character2: "",
  state: 1,
  state_label: "Pending",
});

const EVENT: StartggEvent = {
  event_name: "Tekken 8 Singles",
  sections: [
    {
      section_name: "Winners",
      rounds: [
        { round_name: "Winners Quarter-Final", sets: [QF_GOOGY, QF_KAZUMI, QF_TETSU] },
        { round_name: "Winners Semi-Final", sets: [SF_GOOGY] },
      ],
    },
    { section_name: "Losers", rounds: [{ round_name: "Losers Round 1", sets: [LOSERS_FIRST] }] },
    { section_name: "Finals", rounds: [{ round_name: "Grand Final", sets: [GRAND_FINAL] }] },
  ],
};

/** The whole bracket in the order the server groups it, for the fakes that hand out a board. */
function board(overrides: Partial<StartggSet> = {}): { sets: StartggSet[]; grouped: StartggEvent[] } {
  const sets = [QF_GOOGY, QF_KAZUMI, QF_TETSU, SF_GOOGY, LOSERS_FIRST, GRAND_FINAL].map((entry) =>
    Object.keys(overrides).length === 0 ? entry : { ...entry, ...overrides },
  );
  return {
    sets,
    grouped: [
      {
        event_name: EVENT.event_name,
        sections: EVENT.sections.map((section) => ({
          ...section,
          rounds: section.rounds.map((round) => ({
            ...round,
            sets: round.sets.map((entry) => ({ ...entry, ...overrides })),
          })),
        })),
      },
    ],
  };
}

/** The same tournament with a second event, which is what makes the event selector appear. */
function twoEventBoard(): { sets: StartggSet[]; grouped: StartggEvent[] } {
  const base = board();
  const doubles: StartggEvent = {
    event_name: "Tekken 8 Doubles",
    sections: [
      { section_name: "Winners", rounds: [{ round_name: "Winners Round 1", sets: [DOUBLES_FIRST] }] },
    ],
  };
  return {
    sets: [...base.sets, DOUBLES_FIRST],
    grouped: [...base.grouped, doubles],
  };
}

function matchRow(overrides: Partial<ProjectMatch> = {}): ProjectMatch {
  return {
    match_id: "m_0001",
    start: 330,
    end: 400,
    player1: "Mochi",
    player2: "ARK",
    character1: "Xiaoyu",
    character2: "King",
    round_name: "Winners Round 2",
    notes: "",
    has_recovery: false,
    has_review: false,
    ...overrides,
  };
}

const STATE: ProjectStateView = {
  event_name: BASEMENT.name,
  description_boilerplate: "",
  reencode: false,
  duration: 7200,
  players: ["Mochi", "ARK"],
  characters: ["Xiaoyu", "King"],
  player_characters: { Mochi: "Xiaoyu", ARK: "King" },
  paths: { source: true, project: true },
  overlay: { p1name: "Mochi", p2name: "ARK" },
  obs: { host: "127.0.0.1", port: 4455, has_password: false },
  startgg: { tournament_slug: BASEMENT.slug },
};

function envelope(overrides: Partial<ProjectEnvelope> = {}): ProjectEnvelope {
  return {
    project_id: "project-1",
    revision: 7,
    has_source_path: true,
    missing_media: [],
    recovery: { available: false, dismissed_copy: false },
    state: STATE,
    matches: [matchRow(), matchRow({ match_id: "m_0002", start: 420, end: 480 })],
    ...overrides,
  };
}

function scoreboard(entry: StartggSet): OverlayStateView {
  return {
    description: BASEMENT.name,
    subtitle: "",
    p1name: entry.player1,
    p1country: "",
    p1score: 2,
    p1team: "",
    p2name: entry.player2,
    p2country: "",
    p2score: 1,
    p2team: "",
    font: "default",
    accent_color: "#e8175d",
    opacity: 1,
  };
}

// ----------------------------------------------------------------------- the fake API

class FakeApi implements BracketApi {
  revision = 7;
  tournamentSlug = BASEMENT.slug;
  matches: ProjectMatch[] = envelope().matches;
  tournamentList: StartggTournament[] = [BASEMENT, WEEKLY, FALL_CLASH];
  bracket = board();
  /** What a selection answers with: empty is a cache miss, and a miss means a provider call. */
  selectSets: StartggSet[] = [];
  keptPlayers: string[] = [];
  /** When set, every write waits on it, which is how a single flight is measured. */
  gate: Promise<void> | null = null;

  projectError: ApiError | null = null;
  tournamentsError: ApiError | null = null;
  setsError: ApiError | null = null;
  selectError: ApiError | null = null;
  applyOverlayError: ApiError | null = null;
  applyMatchError: ApiError | null = null;

  projectCalls = 0;
  tournamentCalls = 0;
  readonly setsCalls: { slug: string; refresh: boolean }[] = [];
  readonly selectCalls: { revision: number; label: string }[] = [];
  readonly overlayCalls: { revision: number; fields: ApplyOverlayFields }[] = [];
  readonly matchCalls: { revision: number; fields: ApplyMatchFields }[] = [];

  async project(): Promise<ProjectEnvelope> {
    this.projectCalls += 1;
    if (this.projectError !== null) {
      throw this.projectError;
    }
    return envelope({
      revision: this.revision,
      matches: this.matches,
      state: { ...STATE, startgg: { tournament_slug: this.tournamentSlug } },
    });
  }

  async tournaments(): Promise<StartggTournamentsView> {
    this.tournamentCalls += 1;
    if (this.tournamentsError !== null) {
      throw this.tournamentsError;
    }
    return { tournaments: this.tournamentList };
  }

  async select(expectedRevision: number, slugOrLabel: string): Promise<StartggSelectionView> {
    await this.wait();
    this.selectCalls.push({ revision: expectedRevision, label: slugOrLabel });
    if (this.selectError !== null) {
      throw this.selectError;
    }
    const tournament = this.tournamentList.find((entry) => entry.label === slugOrLabel) ?? null;
    this.revision += 1;
    return {
      tournament,
      slug: tournament?.slug ?? slugOrLabel,
      sets: this.selectSets,
      grouped: this.selectSets.length === 0 ? [] : this.bracket.grouped,
      revision: this.revision,
    };
  }

  async sets(slug: string, refresh: boolean): Promise<StartggSetsView> {
    await this.wait();
    this.setsCalls.push({ slug, refresh });
    if (this.setsError !== null) {
      throw this.setsError;
    }
    return {
      slug,
      sets: this.bracket.sets,
      grouped: this.bracket.grouped,
      revision: this.revision,
    };
  }

  async applyOverlay(
    expectedRevision: number,
    fields: ApplyOverlayFields,
  ): Promise<StartggAppliedOverlayView> {
    await this.wait();
    this.overlayCalls.push({ revision: expectedRevision, fields });
    if (this.applyOverlayError !== null) {
      throw this.applyOverlayError;
    }
    const entry = this.bracket.sets.find((item) => item.label === fields.label) ?? QF_GOOGY;
    this.revision += 1;
    return {
      label: entry.label,
      overlay: scoreboard(entry),
      character1: entry.character1,
      character2: entry.character2,
      revision: this.revision,
    };
  }

  async applyMatch(
    expectedRevision: number,
    fields: ApplyMatchFields,
  ): Promise<StartggAppliedMatchView> {
    await this.wait();
    this.matchCalls.push({ revision: expectedRevision, fields });
    if (this.applyMatchError !== null) {
      throw this.applyMatchError;
    }
    const entry = this.bracket.sets.find((item) => item.label === fields.label) ?? QF_GOOGY;
    const row = this.matches.find((item) => item.match_id === fields.matchId);
    this.revision += 1;
    return {
      label: entry.label,
      event_name: entry.event_name,
      kept_observed_players: this.keptPlayers,
      match: {
        match_id: fields.matchId,
        start: row?.start ?? 0,
        end: row?.end ?? null,
        player1: entry.player1 || "TBD",
        player2: entry.player2 || "TBD",
        character1: entry.character1,
        character2: entry.character2,
        round_name: entry.round_name,
        notes: row?.notes ?? "",
      },
      revision: this.revision,
    };
  }

  private wait(): Promise<void> {
    return this.gate ?? Promise.resolve();
  }
}

// --------------------------------------------------------------------------- helpers

function missingToken(): ApiError {
  return new ApiError({
    status: 503,
    code: "credentials_unavailable",
    message: "Enter a start.gg token first.",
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

function conflict(): ApiError {
  return new ApiError({
    status: 409,
    code: "revision_conflict",
    message: "The project changed since this was read.",
    retryable: false,
  });
}

function providerFailure(): ApiError {
  return new ApiError({
    status: 502,
    code: "bracket_fetch_failed",
    message: "Could not fetch from start.gg.",
    retryable: false,
  });
}

/**
 * Opens the window and waits for both startup reads to settle.
 *
 * The list's loading line is the only text that is true before the reads and false after every
 * one of their outcomes — success, no token, no project — so waiting on it parks a test at the
 * same point whatever the fixture is about.
 */
async function openPicker(api: BracketApi): Promise<void> {
  render(<BracketPicker api={api} />);
  await waitFor(() => expect(screen.queryByText("Loading tournaments…")).toBeNull());
}

/** Opens the window and selects one set, which is the state both applies need. */
async function openAndPick(api: FakeApi, pair: RegExp): Promise<void> {
  const user = userEvent.setup();
  await openPicker(api);
  await user.click(setCard(pair));
}

function setCard(pair: RegExp): HTMLElement {
  return screen.getByRole("button", { name: pair });
}

function tournamentRows(): HTMLElement[] {
  return within(screen.getByRole("table", { name: "Tournaments" })).queryAllByRole("button");
}

function target(): HTMLSelectElement {
  return screen.getByRole("combobox", { name: "Match" }) as HTMLSelectElement;
}

function applyOverlay(): HTMLButtonElement {
  return screen.getByRole("button", { name: "Apply to Overlay" }) as HTMLButtonElement;
}

function applyMatch(): HTMLButtonElement {
  return screen.getByRole("button", { name: "Apply to Match" }) as HTMLButtonElement;
}

function connectors(): SVGPathElement[] {
  return [...document.querySelectorAll<SVGPathElement>("path.bracket__connector")];
}

function hotConnectors(): SVGPathElement[] {
  return [...document.querySelectorAll<SVGPathElement>("path.bracket__connector--hot")];
}

/** The decorative furniture the owner ruled out, recognised by class name and by element. */
const BANNED = '[class*="eyebrow"], [class*="subtitle"], [class*="tagline"], [class*="caption"]';

afterEach(() => {
  window.history.replaceState(null, "", "/");
  document.title = "";
  vi.mocked(announceOverlayChange).mockClear();
});

// ------------------------------------------------------------------------ the routes

describe("the start.gg API helpers", () => {
  /** Records what the window asked for and answers whatever it asked. */
  function recorder(): {
    api: BracketApi;
    calls: { method: HttpMethod; path: string; body?: unknown }[];
  } {
    const calls: { method: HttpMethod; path: string; body?: unknown }[] = [];
    const client: RequestClient = {
      async request<T>(method: HttpMethod, path: string, body?: unknown): Promise<T> {
        calls.push({ method, path, body });
        return {} as T;
      },
    };
    return { api: new HttpBracketApi(client), calls };
  }

  it("reads the tournament list and the project every write is aimed against", async () => {
    const { api, calls } = recorder();
    await api.tournaments();
    await api.project();

    expect(calls).toEqual([
      { method: "GET", path: "/integrations/startgg/tournaments", body: undefined },
      { method: "GET", path: "/project", body: undefined },
    ]);
  });

  it("selects a tournament by the label the list showed", async () => {
    const { api, calls } = recorder();
    await api.select(4, BASEMENT.label);

    expect(calls).toEqual([
      {
        method: "POST",
        path: "/integrations/startgg/select",
        body: { expected_revision: 4, slug_or_label: BASEMENT.label },
      },
    ]);
  });

  it("names the tournament and the refresh flag in the sets query", async () => {
    const { api, calls } = recorder();
    await api.sets("basement-brawl-11", false);
    await api.sets("basement-brawl-11", true);
    await api.sets("tournament/basement-brawl-11", false);

    expect(calls.map((call) => call.method)).toEqual(["GET", "GET", "GET"]);
    expect(calls.map((call) => call.path)).toEqual([
      "/integrations/startgg/sets?slug=basement-brawl-11&refresh=false",
      "/integrations/startgg/sets?slug=basement-brawl-11&refresh=true",
      "/integrations/startgg/sets?slug=tournament%2Fbasement-brawl-11&refresh=false",
    ]);
  });

  it("applies a set to the scoreboard by its label, at the revision it read", async () => {
    const { api, calls } = recorder();
    await api.applyOverlay(9, { label: QF_GOOGY.label });
    await api.applyOverlay(10, {
      label: QF_GOOGY.label,
      currentCharacter1: "Nina",
      currentCharacter2: "",
    });

    expect(calls.map((call) => call.path)).toEqual([
      "/integrations/startgg/apply-overlay",
      "/integrations/startgg/apply-overlay",
    ]);
    // An unoffered character is dropped rather than sent as a null the server would read as "cleared".
    expect(calls[0]?.body).toEqual({ expected_revision: 9, label: QF_GOOGY.label });
    expect(calls[1]?.body).toEqual({
      expected_revision: 10,
      label: QF_GOOGY.label,
      current_character1: "Nina",
      current_character2: "",
    });
  });

  it("applies a set to one match row with that row's own pairs", async () => {
    const { api, calls } = recorder();
    await api.applyMatch(3, {
      label: QF_GOOGY.label,
      matchId: "m_0002",
      currentSlots: [
        { player: "Mochi", character: "Xiaoyu" },
        { player: "ARK", character: "King" },
      ],
    });

    expect(calls[0]).toEqual({
      method: "POST",
      path: "/integrations/startgg/apply-match",
      body: {
        expected_revision: 3,
        label: QF_GOOGY.label,
        match_id: "m_0002",
        current_slots: [
          { player: "Mochi", character: "Xiaoyu" },
          { player: "ARK", character: "King" },
        ],
      },
    });
  });

  it("names a set the way the operator reads it, from the provider's own parts", () => {
    expect(setSummary(QF_GOOGY)).toBe("Set 14 · googy vs PWDDA | Ariz · Winners Quarter-Final");
    expect(setSummary(GRAND_FINAL)).toBe("Set 31 · TBD vs TBD · Grand Final");
    expect(setSummary(bracketSet({ identifier: "", id: "18099", round_name: "" }))).toBe(
      "Set 18099 · googy vs PWDDA | Ariz · Round 3",
    );
    expect(formatTournamentDate(NOV_19)).toBe("Nov 19");
    expect(formatTournamentDate(OCT_4)).toBe("Oct 4");
    expect(formatTournamentDate(0)).toBe("");
  });
});

// ------------------------------------------------------------------------- opening up

describe("opening the window", () => {
  it("lists the tournaments the token administers and dates them", async () => {
    await openPicker(new FakeApi());

    expect(tournamentRows().map((row) => row.textContent)).toEqual([
      "Basement Brawl #11 (CAFE EDITION)Nov 19",
      "KW Tekken Weekly #42Nov 12",
      "Fall Clash 2026Oct 4",
    ]);
    expect(screen.getByText("3 of 3 tournaments")).toBeTruthy();
    expect(screen.getByRole("heading", { name: BASEMENT.name, level: 2 })).toBeTruthy();
  });

  it("loads the bracket the project already points at and counts what it holds", async () => {
    const api = new FakeApi();
    await openPicker(api);

    expect(api.projectCalls).toBe(1);
    expect(api.tournamentCalls).toBe(1);
    expect(api.setsCalls).toEqual([{ slug: BASEMENT.slug, refresh: false }]);
    // The unified board draws every section at once, so every set is on the canvas.
    expect(
      screen.getByText("1 event · 8 entrants · 6 of 6 sets shown"),
    ).toBeTruthy();
    expect(tournamentRows()[0]?.getAttribute("aria-pressed")).toBe("true");
    expect(tournamentRows()[1]?.getAttribute("aria-pressed")).toBe("false");
  });

  it("says so when the project points at nothing yet", async () => {
    const api = new FakeApi();
    api.tournamentSlug = "";
    await openPicker(api);

    expect(api.setsCalls).toEqual([]);
    expect(screen.getByRole("heading", { name: "No tournament selected", level: 2 })).toBeTruthy();
    expect(screen.getByText("Pick a tournament to load its bracket.")).toBeTruthy();
    expect(screen.getByText("No tournament is selected.")).toBeTruthy();
    expect((screen.getByRole("searchbox", { name: "Filter sets" }) as HTMLInputElement).disabled).toBe(
      true,
    );
    expect((screen.getByRole("button", { name: "Refresh sets" }) as HTMLButtonElement).disabled).toBe(
      true,
    );
  });

  it("explains a machine with no start.gg token instead of failing at it", async () => {
    const api = new FakeApi();
    api.tournamentsError = missingToken();
    await openPicker(api);

    expect(
      await screen.findByText(/No start\.gg API token is saved on this machine/),
    ).toBeTruthy();
    expect(screen.getByText(/settings/).textContent).toContain("settings");
    // The token itself is never asked for: it belongs to the desktop app's keyring.
    expect(document.querySelector("input[type='password']")).toBeNull();
    expect(screen.queryByText("Enter a start.gg token first.")).toBeNull();
    expect(screen.getByRole("button", { name: "Reload tournaments" })).toBeTruthy();
    // The project half still came up, because the two reads are independent.
    expect(api.setsCalls).toEqual([{ slug: BASEMENT.slug, refresh: false }]);
    expect(api.tournamentCalls).toBe(1);
  });

  it("fills the list once a token has been saved, without reopening the window", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    api.tournamentsError = missingToken();
    await openPicker(api);

    await user.click(screen.getByRole("button", { name: "Reload tournaments" }));
    expect(api.tournamentCalls).toBe(2);
    expect(
      screen.getByText(/No start\.gg API token is saved on this machine/),
    ).toBeTruthy();

    api.tournamentsError = null;
    await user.click(screen.getByRole("button", { name: "Reload tournaments" }));

    await waitFor(() => expect(tournamentRows()).toHaveLength(3));
    expect(screen.queryByText(/No start\.gg API token/)).toBeNull();
    expect(screen.getByText("Reloaded 3 tournaments from start.gg.")).toBeTruthy();
  });

  it("explains a window with no project and sends no write", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    api.projectError = noProject();
    await openPicker(api);

    expect(
      await screen.findByText(/There is no open project to point at a bracket/),
    ).toBeTruthy();
    // Browsing the list is still honest work; selecting from it is not, so it says so.
    expect(tournamentRows()).toHaveLength(3);
    expect(tournamentRows()[0]?.getAttribute("aria-disabled")).toBe("true");
    expect((tournamentRows()[0] as HTMLElement).getAttribute("tabindex")).toBe("-1");

    await user.click(tournamentRows()[0] as HTMLElement);
    expect(api.selectCalls).toEqual([]);
    expect(api.setsCalls).toEqual([]);
    expect(screen.getByRole("button", { name: "Reload window" })).toBeTruthy();
  });

  it("shows the server's own sentence and code for anything else", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    api.tournamentsError = providerFailure();
    await openPicker(api);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("start.gg could not answer");
    expect(alert.textContent).toContain("Could not fetch from start.gg.");
    expect(alert.textContent).toContain("bracket_fetch_failed");

    // The token is saved, the Retry is the operator's, and the answer comes as if it had worked.
    api.tournamentsError = null;
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(api.tournamentCalls).toBe(2));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(tournamentRows()).toHaveLength(3);
  });
});

// --------------------------------------------------------------- choosing and filtering

describe("choosing a tournament", () => {
  it("selects one and then fetches the bracket its selection did not have", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openPicker(api);

    await user.click(screen.getByRole("button", { name: WEEKLY.name }));

    expect(api.selectCalls).toEqual([{ revision: 7, label: WEEKLY.label }]);
    expect(api.setsCalls).toEqual([
      { slug: BASEMENT.slug, refresh: false },
      { slug: WEEKLY.slug, refresh: false },
    ]);
    expect(
      await screen.findByText("Loaded 6 sets for KW Tekken Weekly #42."),
    ).toBeTruthy();
    expect(screen.getByRole("heading", { name: WEEKLY.name, level: 2 })).toBeTruthy();
  });

  it("shows the sets a cached selection already answered with, without a second read", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    api.selectSets = api.bracket.sets;
    await openPicker(api);

    await user.click(screen.getByRole("button", { name: WEEKLY.name }));

    expect(api.setsCalls).toEqual([{ slug: BASEMENT.slug, refresh: false }]);
    expect(await screen.findByText("Loaded 6 cached sets for KW Tekken Weekly #42.")).toBeTruthy();
    expect(tournamentRows()[1]?.getAttribute("aria-pressed")).toBe("true");
  });

  it("writes against the revision the selection just returned", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openPicker(api);

    await user.click(screen.getByRole("button", { name: WEEKLY.name }));
    await screen.findByText(/cached sets|Loaded 6 sets/);
    await user.click(screen.getByRole("button", { name: FALL_CLASH.name }));

    expect(api.selectCalls[1]?.revision).toBe(8);
  });

  it("keeps a keyboard traversal able to pick a tournament", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openPicker(api);

    (screen.getByRole("button", { name: FALL_CLASH.name }) as HTMLElement).focus();
    await user.keyboard("{Enter}");

    expect(api.selectCalls).toEqual([{ revision: 7, label: FALL_CLASH.label }]);
  });

  it("narrows the list as the operator types, without asking the server again", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openPicker(api);

    await user.type(
      screen.getByRole("searchbox", { name: "Search tournaments" }),
      "weekly",
    );

    expect(tournamentRows().map((row) => row.getAttribute("aria-label"))).toEqual([WEEKLY.name]);
    expect(screen.getByText("1 of 3 tournaments")).toBeTruthy();
    expect(api.tournamentCalls).toBe(1);

    await user.clear(screen.getByRole("searchbox", { name: "Search tournaments" }));
    await user.type(screen.getByRole("searchbox", { name: "Search tournaments" }), "nobody");
    expect(tournamentRows()).toHaveLength(0);
    expect(screen.getByText("No tournament matches that search.")).toBeTruthy();
  });

  it("says so when the token administers nothing", async () => {
    const api = new FakeApi();
    api.tournamentList = [];
    await openPicker(api);

    expect(await screen.findByText("This token administers no tournaments.")).toBeTruthy();
    expect(screen.getByText("0 of 0 tournaments")).toBeTruthy();
  });

  it("reloads the bracket from the provider only when the operator says to", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openPicker(api);

    await user.click(screen.getByRole("button", { name: "Refresh sets" }));

    expect(api.setsCalls).toEqual([
      { slug: BASEMENT.slug, refresh: false },
      { slug: BASEMENT.slug, refresh: true },
    ]);
    expect(await screen.findByText("Reloaded 6 sets from start.gg.")).toBeTruthy();
  });
});

// --------------------------------------------------------------- the unified board

describe("the unified board", () => {
  it("draws Winners, Losers and Finals together, with no tabs to switch between them", async () => {
    await openPicker(new FakeApi());

    // One canvas, every section: the whole reason the board is not a row of tabs.
    expect(screen.queryByRole("tab")).toBeNull();
    expect(screen.getByRole("group", { name: "Winners Quarter-Final" })).toBeTruthy();
    expect(screen.getByRole("group", { name: "Winners Semi-Final" })).toBeTruthy();
    expect(screen.getByRole("group", { name: "Losers Round 1" })).toBeTruthy();
    expect(screen.getByRole("group", { name: "Grand Final" })).toBeTruthy();
    expect(
      within(screen.getByRole("group", { name: "Winners Quarter-Final" })).getAllByRole("button"),
    ).toHaveLength(3);
    expect(
      within(screen.getByRole("group", { name: "Losers Round 1" })).getAllByRole("button"),
    ).toHaveLength(1);
    // Each track is named the way start.gg labels one, and the rounds carry their own headings.
    expect(screen.getByRole("heading", { name: "Winners Bracket", level: 3 })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Losers Bracket", level: 3 })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Finals", level: 3 })).toBeTruthy();
  });

  it("draws each card as two player slots with the badge, the tags and the state styling", async () => {
    await openPicker(new FakeApi());

    // Gutter badge first, then the two slots: name and known character per player.
    expect(setCard(/googy vs PWDDA/).textContent).toBe("14googyNinaPWDDA | ArizReina");
    expect(setCard(/Kazumi vs Brisk/).textContent).toBe("15KazumiLiliBriskBryan");
    // A set with no known characters draws the names only, and a TBD side says so.
    expect(setCard(/Tetsu vs Mochi/).textContent).toBe("16TetsuMochi");
    expect(setCard(/TBD vs TBD/).textContent).toBe("31TBDTBD");
    // The state is the card's own styling: a live set pulses, a done set keeps its names,
    // and a pending or TBD set stays muted.
    expect(setCard(/googy vs Kazumi/).className).toContain("bracket__set--live");
    expect(setCard(/googy vs PWDDA/).className).toContain("bracket__set--done");
    expect(setCard(/Tetsu vs Mochi/).className).toContain("bracket__set--pending");
    expect(setCard(/TBD vs TBD/).className).toContain("bracket__set--pending");
  });

  it("keeps the provider's state word on the card's own label", async () => {
    await openPicker(new FakeApi());

    expect(setCard(/googy vs PWDDA/).getAttribute("aria-label")).toContain("Done");
    expect(setCard(/googy vs Kazumi/).getAttribute("aria-label")).toContain("Active");
    expect(setCard(/Tetsu vs Mochi/).getAttribute("aria-label")).toContain("Pending");
    // A set whose provider state is 0 carries no word at all, and the label says no lie.
    expect(setCard(/TBD vs TBD/).getAttribute("aria-label")).toBe(
      "Set 31 · TBD vs TBD · Grand Final",
    );
  });

  it("draws one connector per feeding pair, from the round that feeds to the round it feeds", async () => {
    await openPicker(new FakeApi());

    // The winners' quarter-final folds into the semi-final, and both sides meet in the grand
    // final: five feeds for this board.
    expect(connectors()).toHaveLength(5);
    const pairs = connectors().map(
      (path) => `${path.getAttribute("data-from")}>${path.getAttribute("data-to")}`,
    );
    expect(pairs).toContain(`${QF_GOOGY.label}>${SF_GOOGY.label}`);
    expect(pairs).toContain(`${QF_KAZUMI.label}>${SF_GOOGY.label}`);
    expect(pairs).toContain(`${QF_TETSU.label}>${SF_GOOGY.label}`);
    expect(pairs).toContain(`${SF_GOOGY.label}>${GRAND_FINAL.label}`);
    expect(pairs).toContain(`${LOSERS_FIRST.label}>${GRAND_FINAL.label}`);
    // Every path is an orthogonal run from one card edge to the next.
    for (const path of connectors()) {
      expect(path.getAttribute("d")).toMatch(/^M \d+ \d+ H \d+ V \d+ H \d+$/);
    }
  });

  it("highlights the connectors of the selected set, and of the set under the pointer", async () => {
    const user = userEvent.setup();
    await openPicker(new FakeApi());

    await user.click(setCard(/googy vs PWDDA/));
    // The selected set's own feed lights up; the board's other four stay neutral.
    expect(hotConnectors()).toHaveLength(1);
    expect(hotConnectors()[0]?.getAttribute("data-from")).toBe(QF_GOOGY.label);

    const losersCard = setCard(/ARK vs Lowkey/);
    fireEvent.mouseEnter(losersCard);
    // The pointer wins while it is on the board: the hovered set's feed lights instead.
    expect(hotConnectors()).toHaveLength(1);
    expect(hotConnectors()[0]?.getAttribute("data-from")).toBe(LOSERS_FIRST.label);

    fireEvent.mouseLeave(losersCard);
    // And the selection's highlight comes back when the pointer leaves.
    expect(hotConnectors()[0]?.getAttribute("data-from")).toBe(QF_GOOGY.label);
  });

  it("hides the event selector when the tournament holds one event", async () => {
    await openPicker(new FakeApi());

    expect(screen.queryByRole("combobox", { name: "Event" })).toBeNull();
  });

  it("switches the unified board to the chosen event when there is more than one", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    api.bracket = twoEventBoard();
    await openPicker(api);

    const selector = screen.getByRole("combobox", { name: "Event" }) as HTMLSelectElement;
    expect([...selector.options].map((option) => option.value)).toEqual([
      "Tekken 8 Singles",
      "Tekken 8 Doubles",
    ]);
    // The first event is on the canvas, and the second is one pick away — still no tabs.
    expect(screen.queryByRole("tab")).toBeNull();
    expect(setCard(/googy vs PWDDA/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Ken & Steve/ })).toBeNull();
    expect(screen.getByText("2 events · 10 entrants · 6 of 7 sets shown")).toBeTruthy();

    await user.selectOptions(selector, "Tekken 8 Doubles");

    expect(setCard(/Ken & Steve vs Lee & Paul/).textContent).toBe("A1Ken & SteveLee & Paul");
    expect(screen.queryByRole("button", { name: /googy vs PWDDA/ })).toBeNull();
    expect(screen.getByText("2 events · 10 entrants · 1 of 7 sets shown")).toBeTruthy();
  });
});

// ------------------------------------------------------------- filtering the board

describe("the board's filter", () => {
  it("filters sets by player, character, round or state on the one canvas", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openPicker(api);
    const filter = screen.getByRole("searchbox", { name: "Filter sets" });

    await user.type(filter, "kazumi");
    expect(screen.getAllByRole("button", { name: /Kazumi/ })).toHaveLength(2);
    expect(screen.queryByRole("button", { name: /Tetsu vs Mochi/ })).toBeNull();
    expect(screen.getByText("1 event · 8 entrants · 2 of 6 sets shown")).toBeTruthy();
    // The rounds that lost every set lost their columns, and the connectors followed.
    expect(connectors()).toHaveLength(1);
    expect(
      connectors()[0]?.getAttribute("data-from"),
    ).toBe(QF_KAZUMI.label);

    await user.clear(filter);
    await user.type(filter, "grand final");
    // There is no tab owning the view: the Grand Final is right there on the one canvas.
    expect(screen.getAllByRole("button", { name: /TBD vs TBD/ })).toHaveLength(1);
    expect(screen.getByText("1 event · 8 entrants · 1 of 6 sets shown")).toBeTruthy();

    await user.clear(filter);
    await user.type(filter, "nobody is playing");
    expect(await screen.findByText("No set matches that filter.")).toBeTruthy();
    expect(connectors()).toHaveLength(0);
    expect(api.setsCalls).toHaveLength(1);
  });
});

// ---------------------------------------------------------------------------- applying

describe("applying a set", () => {
  it("keeps both applies shut until a set is chosen and a row is named", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openPicker(api);

    expect(applyOverlay().disabled).toBe(true);
    expect(applyMatch().disabled).toBe(true);
    expect(
      screen.getByText("Select a set to load it onto the scoreboard or into a match."),
    ).toBeTruthy();

    await user.click(setCard(/googy vs PWDDA/));

    expect(applyOverlay().disabled).toBe(false);
    // A match still has to be named: an apply is never aimed at a row by guesswork.
    expect(applyMatch().disabled).toBe(true);
    expect(
      screen.getByText("Selected: Set 14 · googy vs PWDDA | Ariz · Winners Quarter-Final"),
    ).toBeTruthy();

    await user.selectOptions(target(), "m_0001");
    expect(applyMatch().disabled).toBe(false);
  });

  it("loads the set onto the scoreboard, announces it to the other windows, and says it is on stream", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);

    expect(announceOverlayChange).not.toHaveBeenCalled();
    await user.click(applyOverlay());

    expect(api.overlayCalls).toEqual([
      {
        revision: 7,
        fields: {
          label: QF_GOOGY.label,
          currentCharacter1: undefined,
          currentCharacter2: undefined,
        },
      },
    ]);
    expect(
      await screen.findByText(
        "Loaded googy vs PWDDA | Ariz (Nina / Reina) onto the scoreboard. It is on stream now.",
      ),
    ).toBeTruthy();
    // Overlay Control is a different window with no push channel of its own: the picker's
    // announce on the BroadcastChannel is what makes it follow.
    expect(announceOverlayChange).toHaveBeenCalledTimes(1);
  });

  it("offers the characters it last set as the next apply's current observation", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);

    await user.click(applyOverlay());
    await screen.findByText(/onto the scoreboard/);
    await user.click(applyOverlay());

    await waitFor(() => expect(api.overlayCalls).toHaveLength(2));
    expect(api.overlayCalls[1]?.fields.currentCharacter1).toBe("Nina");
    expect(api.overlayCalls[1]?.fields.currentCharacter2).toBe("Reina");
    // And the revision the first apply returned is the one the second wrote against.
    expect(api.overlayCalls[1]?.revision).toBe(8);
    expect(announceOverlayChange).toHaveBeenCalledTimes(2);
  });

  it("loads the set into the row the operator chose, with that row's own pairs", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);

    await user.selectOptions(target(), "m_0002");
    await user.click(applyMatch());

    expect(api.matchCalls).toEqual([
      {
        revision: 7,
        fields: {
          label: QF_GOOGY.label,
          matchId: "m_0002",
          currentSlots: [
            { player: "Mochi", character: "Xiaoyu" },
            { player: "ARK", character: "King" },
          ],
        },
      },
    ]);
    expect(
      await screen.findByText("Loaded googy vs PWDDA | Ariz onto match 2 of Tekken 8 Singles."),
    ).toBeTruthy();
    expect(target().value).toBe("m_0002");
    // The match apply writes one row of the project; it is not the scoreboard, and announces
    // nothing on the overlay channel.
    expect(announceOverlayChange).not.toHaveBeenCalled();
  });

  it("settles the row it wrote so the next apply offers the pairs it put there", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);
    await user.selectOptions(target(), "m_0002");

    await user.click(applyMatch());
    await screen.findByText(/onto match 2/);
    await user.click(applyMatch());

    await waitFor(() => expect(api.matchCalls).toHaveLength(2));
    expect(api.matchCalls[1]?.revision).toBe(8);
    expect(api.matchCalls[1]?.fields.currentSlots).toEqual([
      { player: "googy", character: "Nina" },
      { player: "PWDDA | Ariz", character: "Reina" },
    ]);
    // The selector's own text followed the write.
    expect(target().options[2]?.textContent).toBe("2 · googy vs PWDDA | Ariz");
  });

  it("says which players kept the characters the recording showed", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    api.keptPlayers = ["googy", "PWDDA | Ariz"];
    await openAndPick(api, /googy vs PWDDA/);
    await user.selectOptions(target(), "m_0001");

    await user.click(applyMatch());

    // The kept names ride on the same sentence the apply wrote, because they are part of it.
    const notice = await screen.findByText(/onto match 1/);
    expect(notice.textContent).toBe(
      "Loaded googy vs PWDDA | Ariz onto match 1 of Tekken 8 Singles. " +
        "Kept googy, PWDDA | Ariz as the recording showed them.",
    );
  });

  it("aims at the match the window was opened for", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    window.history.replaceState(null, "", "/window/bracket-picker?match_id=m_0002");
    render(<BracketPicker api={api} />);
    await waitFor(() => expect(screen.queryByText("Loading tournaments…")).toBeNull());

    expect(target().value).toBe("m_0002");

    await user.click(setCard(/googy vs PWDDA/));
    await user.click(applyMatch());

    expect(api.matchCalls[0]?.fields.matchId).toBe("m_0002");
    expect(api.matchCalls[0]?.fields.currentSlots).toEqual([
      { player: "Mochi", character: "Xiaoyu" },
      { player: "ARK", character: "King" },
    ]);
  });

  it("ignores a match the project does not have", async () => {
    const api = new FakeApi();
    render(<BracketPicker api={api} matchId="m_9999" />);
    await waitFor(() => expect(tournamentRows()).toHaveLength(3));

    // An address cannot invent a row, so nothing is aimed at and the apply stays shut.
    expect(target().value).toBe("");
    expect(applyMatch().disabled).toBe(true);
    expect(api.matchCalls).toEqual([]);
  });

  it("sends one write at a time", async () => {
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);
    let release: () => void = () => {};
    api.gate = new Promise<void>((resolve) => {
      release = resolve;
    });

    fireEvent.click(applyOverlay());
    await waitFor(() => expect(applyOverlay().disabled).toBe(true));
    fireEvent.click(applyOverlay());

    release();
    await screen.findByText(/onto the scoreboard/);
    expect(api.overlayCalls).toHaveLength(1);
  });

  it("closes the window the shell opened", async () => {
    const user = userEvent.setup();
    const close = vi.fn();
    window.close = close;
    const api = new FakeApi();
    await openPicker(api);

    await user.click(screen.getByRole("button", { name: "Close" }));

    expect(close).toHaveBeenCalled();
    expect(api.overlayCalls).toHaveLength(0);
  });
});

// --------------------------------------------------------------------------- refusing

describe("a refusal is a screen, not a retry", () => {
  it("recovers from a revision conflict and writes against the revision now", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);
    api.applyOverlayError = conflict();
    // Another window wrote, which is the one thing this screen's number cannot be trusted for.
    api.revision = 11;

    await user.click(applyOverlay());

    expect(await screen.findByText(/This project changed in another window/)).toBeTruthy();
    // Nothing is repeated on the operator's behalf, and nothing announced: the write was refused.
    expect(api.overlayCalls).toHaveLength(1);
    expect(announceOverlayChange).not.toHaveBeenCalled();

    api.applyOverlayError = null;
    await user.click(screen.getByRole("button", { name: "Reload project" }));

    expect(await screen.findByText(/This window is on revision 11 now/)).toBeTruthy();
    expect(api.projectCalls).toBe(2);
    expect(screen.queryByText(/This project changed in another window/)).toBeNull();

    await user.click(applyOverlay());
    await waitFor(() => expect(api.overlayCalls).toHaveLength(2));
    expect(api.overlayCalls[1]?.revision).toBe(11);
    expect(announceOverlayChange).toHaveBeenCalledTimes(1);
  });

  it("keeps a refused label an error rather than a conflict", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);
    api.applyOverlayError = new ApiError({
      status: 404,
      code: "set_not_found",
      message: "No start.gg set matches that label.",
      retryable: false,
    });

    await user.click(applyOverlay());

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("No start.gg set matches that label.");
    expect(alert.textContent).toContain("set_not_found");
    expect(alert.textContent).not.toContain("changed in another window");
    expect(screen.queryByRole("button", { name: "Reload project" })).toBeNull();
    // Not retryable: repeating it would only ask again to be refused.
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(announceOverlayChange).not.toHaveBeenCalled();
  });

  it("answers a token that went away mid-session with the same guidance", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);
    api.applyOverlayError = missingToken();

    await user.click(applyOverlay());

    expect(await screen.findByText(/No start\.gg API token is saved/)).toBeTruthy();
    expect(screen.queryByText(/changed in another window/)).toBeNull();
    expect(announceOverlayChange).not.toHaveBeenCalled();
  });

  it("answers a board that cannot be fetched with the server's sentence", async () => {
    const api = new FakeApi();
    api.setsError = providerFailure();
    render(<BracketPicker api={api} />);

    expect(await screen.findByText("Could not fetch from start.gg.")).toBeTruthy();
    expect(screen.getByText("bracket_fetch_failed")).toBeTruthy();
    // The tournament list is unaffected: it came from a different read.
    expect(tournamentRows()).toHaveLength(3);
  });

  it("keeps a project that vanished mid-session on the guidance card", async () => {
    const user = userEvent.setup();
    const api = new FakeApi();
    await openAndPick(api, /googy vs PWDDA/);
    api.applyMatchError = noProject();
    await user.selectOptions(target(), "m_0001");

    await user.click(applyMatch());

    expect(await screen.findByText(/There is no open project to point at a bracket/)).toBeTruthy();
  });
});

// ------------------------------------------------------------------ the window frame

function readyClient(): AppApiClient {
  const capabilities: Capabilities = {
    mode: "server",
    features: { project: true, editing: true, jobs: true, file_grants: true },
    has_roots: false,
  };
  const health: Health = {
    status: "ok",
    api_version: 1,
    instance_id: "instance-1",
    build_id: "web-0123456789ab",
  };
  const session: Session = { csrf_token: "csrf-token-never-shown" };
  return {
    health: () => Promise.resolve(health),
    session: () => Promise.resolve(session),
    capabilities: () => Promise.resolve(capabilities),
  };
}

describe("the bracket window in the desktop shell", () => {
  it("replaces the placeholder with the picker and keeps the mode switch out", async () => {
    const api = new FakeApi();
    window.history.replaceState(null, "", "/window/bracket-picker");
    render(<App client={readyClient()} bracketApi={api} />);

    expect(
      await screen.findByRole("heading", { name: "start.gg Bracket Picker", level: 1 }),
    ).toBeTruthy();
    expect(document.title).toBe("start.gg Bracket Picker");
    expect(screen.queryByText("Not available in this build yet.")).toBeNull();
    // A dialog is not a mode: no switch, and no banner above it.
    expect(screen.queryByRole("navigation", { name: "Modes" })).toBeNull();
    expect(screen.queryByRole("banner")).toBeNull();
    expect(screen.getByRole("main")).toBeTruthy();

    await waitFor(() => expect(tournamentRows()).toHaveLength(3));
    expect(window.location.pathname).toBe("/window/bracket-picker");
  });

  it("leaves the decorative furniture out of the window", async () => {
    await openAndPick(new FakeApi(), /googy vs PWDDA/);

    expect(document.querySelectorAll(BANNED)).toHaveLength(0);
    expect(document.querySelectorAll("caption")).toHaveLength(0);
    // The frame owns the one heading; the board names itself and everything else is a control.
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(screen.getAllByRole("heading", { level: 2 })).toHaveLength(1);
  });

  it("never renders a token, a path or a CSRF secret", async () => {
    await openAndPick(new FakeApi(), /googy vs PWDDA/);

    expect(document.body.textContent).not.toContain("csrf");
    expect(document.body.textContent).not.toContain("token-never-shown");
    expect(document.body.textContent).not.toContain("/home/");
  });
});