/** The Bracket Picker's own view of the frozen start.gg routes (packet 18a).

  Every path and every field here mirrors `tekken_vod_helper/server/live_routes.py` and
  `server/schemas.py` exactly, because this window is a client of that contract and not a
  second opinion on it: the board arrives already grouped event -> section -> round -> sets so
  that packet 17's layout rules are not restated in TypeScript, and the two apply routes take
  the label the list showed rather than an id this screen would have to invent.

  The project read is packet 09's envelope and is typed as such — imported from the editor's
  mirror of it rather than copied, since two copies of one envelope is how two windows stop
  agreeing about which revision they are holding. The window needs three things from it: the
  revision every write here is admitted against, the tournament the project already points at,
  and the match rows an apply-match can be aimed at.

  Failures stay the packet 04 `ApiError` unchanged. `409 revision_conflict` and
  `503 credentials_unavailable` are different screens rather than different messages, and the
  status and code the client carries is what tells them apart.
*/

import type { HttpMethod } from "../../api/client";
import type { ProjectEnvelope, ProjectMatch } from "../editor/api";

/** The part of `ApiClient` this module needs; a test may hand it anything shaped alike. */
export interface RequestClient {
  request<T>(method: HttpMethod, path: string, body?: unknown): Promise<T>;
}

/** One tournament the token administers. `label` is `"Name (slug)"` and is what `select` takes. */
export interface StartggTournament {
  name: string;
  slug: string;
  start_at: number;
  label: string;
}

export interface StartggTournamentsView {
  tournaments: StartggTournament[];
}

/**
 * One bracket set, as the board draws its card.
 *
 * `label` is the disambiguated pick text both apply routes take back — it is the set's
 * identity, not a display string, which is why a selection is remembered by it and not by
 * `id`. `character1`/`character2` are what *this project* remembers for those two names, so
 * an empty one honestly means "not known" rather than "no character".
 */
export interface StartggSet {
  label: string;
  id: string;
  event_name: string;
  round_name: string;
  round: number;
  identifier: string;
  player1: string;
  player2: string;
  character1: string;
  character2: string;
  state: number;
  state_label: string;
}

/** One column of the board. */
export interface StartggRound {
  round_name: string;
  sets: StartggSet[];
}

/** Winners, Losers, Finals or Other. */
export interface StartggSection {
  section_name: string;
  rounds: StartggRound[];
}

/** One event's whole bracket, in the order packet 17 arranged it. */
export interface StartggEvent {
  event_name: string;
  sections: StartggSection[];
}

export interface StartggSetsView {
  slug: string;
  sets: StartggSet[];
  grouped: StartggEvent[];
  revision: number;
}

/** `tournament` is null for a bare slug no fetched tournament matched, which is a success. */
export interface StartggSelectionView {
  tournament: StartggTournament | null;
  slug: string;
  sets: StartggSet[];
  grouped: StartggEvent[];
  revision: number;
}

/** The published scoreboard, field for field as `OverlayState.to_dict` writes it. */
export interface OverlayStateView {
  description: string;
  subtitle: string;
  p1name: string;
  p1country: string;
  p1score: number;
  p1team: string;
  p2name: string;
  p2country: string;
  p2score: number;
  p2team: string;
  font: string;
  accent_color: string;
  opacity: number;
}

/** What the set put on the scoreboard. The route fills the form; publishing is Overlay Control. */
export interface StartggAppliedOverlayView {
  label: string;
  overlay: OverlayStateView;
  character1: string;
  character2: string;
  revision: number;
}

/** The row as the set filled it. */
export type StartggAppliedMatch = Omit<ProjectMatch, "has_recovery" | "has_review">;

export interface StartggAppliedMatchView {
  label: string;
  event_name: string;
  kept_observed_players: string[];
  match: StartggAppliedMatch;
  revision: number;
}

/** One (player, character) pair offered as evidence about the recording. */
export interface StartggSlot {
  player: string;
  character: string;
}

export interface ApplyOverlayFields {
  label: string;
  /**
   * The characters beside the two names already on the scoreboard.
   *
   * This window never reads the overlay — that is Overlay Control's route — so the only
   * observation it can honestly offer is the one its own last apply returned. Omitting the
   * pair says "nothing known here" and leaves packet 17's remembered-default rule to run.
   */
  currentCharacter1?: string;
  currentCharacter2?: string;
}

export interface ApplyMatchFields {
  label: string;
  matchId: string;
  currentSlots?: StartggSlot[];
}

/** Everything the Bracket Picker asks the server to do. */
export interface BracketApi {
  project(): Promise<ProjectEnvelope>;
  tournaments(): Promise<StartggTournamentsView>;
  select(expectedRevision: number, slugOrLabel: string): Promise<StartggSelectionView>;
  sets(slug: string, refresh: boolean): Promise<StartggSetsView>;
  applyOverlay(expectedRevision: number, fields: ApplyOverlayFields): Promise<StartggAppliedOverlayView>;
  applyMatch(expectedRevision: number, fields: ApplyMatchFields): Promise<StartggAppliedMatchView>;
}

/** The start.gg family, one segment under the frozen API prefix. */
const STARTGG = "/integrations/startgg";

/**
 * `BracketApi` over the real HTTP client.
 *
 * `sets` carries its two arguments in the query string because that is what packet 18a froze:
 * a bookmarkable read of a provider's board, with `refresh` as the explicit way to pay for a
 * second round trip. A write sends the revision this screen read, and the whole answer comes
 * back with the revision to write against next.
 */
export class HttpBracketApi implements BracketApi {
  private readonly client: RequestClient;

  constructor(client: RequestClient) {
    this.client = client;
  }

  project(): Promise<ProjectEnvelope> {
    return this.client.request<ProjectEnvelope>("GET", "/project");
  }

  tournaments(): Promise<StartggTournamentsView> {
    return this.client.request<StartggTournamentsView>("GET", `${STARTGG}/tournaments`);
  }

  select(expectedRevision: number, slugOrLabel: string): Promise<StartggSelectionView> {
    return this.client.request<StartggSelectionView>("POST", `${STARTGG}/select`, {
      expected_revision: expectedRevision,
      slug_or_label: slugOrLabel,
    });
  }

  sets(slug: string, refresh: boolean): Promise<StartggSetsView> {
    const query = new URLSearchParams({ slug, refresh: refresh ? "true" : "false" });
    return this.client.request<StartggSetsView>("GET", `${STARTGG}/sets?${query.toString()}`);
  }

  applyOverlay(expectedRevision: number, fields: ApplyOverlayFields): Promise<StartggAppliedOverlayView> {
    return this.client.request<StartggAppliedOverlayView>("POST", `${STARTGG}/apply-overlay`, {
      expected_revision: expectedRevision,
      label: fields.label,
      ...defined({
        current_character1: fields.currentCharacter1,
        current_character2: fields.currentCharacter2,
      }),
    });
  }

  applyMatch(expectedRevision: number, fields: ApplyMatchFields): Promise<StartggAppliedMatchView> {
    return this.client.request<StartggAppliedMatchView>("POST", `${STARTGG}/apply-match`, {
      expected_revision: expectedRevision,
      label: fields.label,
      match_id: fields.matchId,
      ...(fields.currentSlots === undefined
        ? {}
        : { current_slots: fields.currentSlots.map((slot) => ({ ...slot })) }),
    });
  }
}

/** The same object with its `undefined` keys removed, so nothing is offered by accident. */
function defined<T extends Record<string, unknown>>(value: T): Partial<T> {
  const kept: Partial<T> = {};
  for (const [key, entry] of Object.entries(value) as [keyof T, T[keyof T]][]) {
    if (entry !== undefined) {
      kept[key] = entry;
    }
  }
  return kept;
}
