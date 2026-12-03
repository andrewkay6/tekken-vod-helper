/** The start.gg Bracket Picker window: a tournament, its bracket, and the two ways in.

  The layout is `#bracket` in `prototypes/desktop-mockups/mockups.html` and the legacy Tk bracket
  window it stands for: the tournament list with its search on the left, the section tabs, the
  round columns of set cards, and the action bar across the bottom. Everything the window asks is
  a packet 18a route, so it holds no bracket logic of its own — the board arrives from `grouped`
  already arranged event -> section -> round -> set, and a set is addressed by the label the
  provider gave it rather than by anything this screen could invent.

  Three rules shape the rest.

  **The revision is borrowed, never held.** Every write carries the revision this window last
  read, and every answer returns the one to write against next — including `GET .../sets`, which
  moves it when loading a bracket grew the player roster. A `409 revision_conflict` is a screen
  rather than a message, and it retries nothing: a set applied twice because a reload was quick
  enough is a scoreboard nobody asked for.

  **Nothing is repeated for the user.** No path, no token, no provider payload. A start.gg
  failure comes back as the server's own sentence and code, and a missing credential comes back
  as guidance toward Settings, because the token lives in the desktop app's keyring and the most
  this page can do is point at it.

  **The two applies are not the same action.** Overlay fills the scoreboard and publishes
  nothing — Apply on the Overlay Control mode is the click that means it — while Match writes
  into one row of the open project. Each therefore offers its own evidence: the characters this
  window last put beside the two names, and the pairs currently sitting on the target row.
*/

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { announceOverlayChange } from "../../overlaySync";
import type { ProjectEnvelope, ProjectMatch } from "../editor/api";
import {
  type BracketApi,
  type OverlayStateView,
  type StartggEvent,
  type StartggSet,
  type StartggTournament,
} from "./api";
import "./bracket.css";

/** The mockup's refresh glyph, drawn by both icon buttons. */
const REFRESH = "↻";

/** One tournament's loaded bracket, kept together because its three parts change together. */
interface Board {
  slug: string;
  sets: StartggSet[];
  grouped: StartggEvent[];
}

/** One rendered column of the board: a round, already narrowed by the tab and the filter. */
interface Column {
  key: string;
  event: string;
  round: string;
  sets: StartggSet[];
}

export interface BracketPickerProps {
  api: BracketApi;
  /**
   * The row an apply-match should aim at.
   *
   * Omitting it means "read the address": the shell opens this window as
   * `/window/bracket-picker?match_id=...` from the row the operator was on, and that query is
   * how one window tells another which row it meant.
   */
  matchId?: string | null;
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "bracket_failed",
    message: "The bracket picker could not finish that.",
    retryable: true,
  });
}

/** The one failure this screen answers with its own screen rather than a message. */
function isConflict(error: ApiError): boolean {
  return error.status === 409 && error.code === "revision_conflict";
}

/** Packet 20's answer for "no token in the keyring": a setting to make, not a bug. */
function isMissingToken(error: ApiError): boolean {
  return error.status === 503 && error.code === "credentials_unavailable";
}

/** Packet 09's answer for "no project file yet", which every write here depends on. */
function isMissingProject(error: ApiError): boolean {
  return error.status === 422 && error.code === "save_path_required";
}

function playersOf(entry: { player1: string; player2: string }): string {
  return `${entry.player1 || "TBD"} vs ${entry.player2 || "TBD"}`;
}

/** The two names a scoreboard is holding, in the same words the set cards use. */
function namesOn(entry: OverlayStateView): string {
  return `${entry.p1name || "TBD"} vs ${entry.p2name || "TBD"}`;
}

/** The line the mockup puts in its status bar: which set this is, in the operator's words. */
export function setSummary(entry: StartggSet): string {
  const which = entry.identifier !== "" ? `Set ${entry.identifier}` : `Set ${entry.id}`;
  const round =
    entry.round_name !== "" ? entry.round_name : entry.round > 0 ? `Round ${entry.round}` : "";
  return [which, playersOf(entry), round].filter((part) => part !== "").join(" · ");
}

/** The characters this project remembers for the two names, or nothing when it knows neither. */
function charactersOf(entry: StartggSet): string {
  if (entry.character1 === "" && entry.character2 === "") {
    return "";
  }
  return `${entry.character1 || "?"} / ${entry.character2 || "?"}`;
}

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

/** The mockup's `Nov 19`, from the epoch second the provider reports. */
export function formatTournamentDate(startAt: number): string {
  if (!Number.isFinite(startAt) || startAt <= 0) {
    return "";
  }
  const date = new Date(startAt * 1000);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  return `${MONTHS[date.getMonth()]} ${date.getDate()}`;
}

/** Whether one set survives the filter: names, characters, round, event, identifier, state. */
function matchesNeedle(entry: StartggSet, needle: string): boolean {
  if (needle === "") {
    return true;
  }
  const haystack = [
    entry.player1,
    entry.player2,
    entry.character1,
    entry.character2,
    entry.identifier,
    entry.round_name,
    entry.event_name,
    entry.state_label,
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(needle);
}

/** The provider's state word, coloured the way the mockup colours a finished set. */
function statePill(entry: StartggSet): string {
  if (entry.state === 3) {
    return "pill ok";
  }
  if (entry.state === 2) {
    return "pill acc";
  }
  return "pill";
}

/** One option of the target selector, numbered the way the editor's table numbers its rows. */
function matchOption(row: ProjectMatch, index: number): string {
  return `${index + 1} · ${
    row.player1 === "" && row.player2 === "" ? "No players yet" : playersOf(row)
  }`;
}

/** The `?match_id=` this window was opened for, read once off the address bar. */
function openedForMatch(): string {
  return new URLSearchParams(window.location.search).get("match_id") ?? "";
}

/** The section names in bracket order, first appearance winning, straight off the server's board. */
function sectionNamesOf(board: Board | null): string[] {
  const found: string[] = [];
  for (const event of board?.grouped ?? []) {
    for (const section of event.sections) {
      if (!found.includes(section.section_name)) {
        found.push(section.section_name);
      }
    }
  }
  return found;
}

export function BracketPicker({ api, matchId }: BracketPickerProps) {
  const [revision, setRevision] = useState<number | null>(null);
  const [tournaments, setTournaments] = useState<StartggTournament[] | null>(null);
  const [board, setBoard] = useState<Board | null>(null);
  const [matches, setMatches] = useState<ProjectMatch[]>([]);
  const [selectedLabel, setSelectedLabel] = useState<string | null>(null);
  const [section, setSection] = useState("");
  const [tournamentQuery, setTournamentQuery] = useState("");
  const [filter, setFilter] = useState("");
  const [wantedMatchId, setWantedMatchId] = useState<string>(() => matchId ?? openedForMatch());
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [startupError, setStartupError] = useState<ApiError | null>(null);
  const [actionError, setActionError] = useState<ApiError | null>(null);
  const [conflict, setConflict] = useState(false);
  const [noProject, setNoProject] = useState(false);
  const [noToken, setNoToken] = useState(false);
  const [attempt, setAttempt] = useState(0);

  // A write reads the revision as it stands when the button is pressed, not as it was when the
  // screen last rendered, and only one request is in flight at a time: a second apply would
  // otherwise carry a revision the first has already spent.
  const revisionRef = useRef<number | null>(null);
  const busyRef = useRef(false);
  // The characters this window last set beside the two names on the scoreboard — the only
  // current observation a bracket picker can honestly offer `apply-overlay`.
  const overlayRef = useRef<{ character1: string; character2: string } | null>(null);

  const hold = useCallback((next: number) => {
    revisionRef.current = next;
    setRevision(next);
  }, []);

  /**
   * Adopts one tournament's board and the revision it was answered at.
   *
   * A label identifies a set within a single tournament's board, so a selection that the new
   * board does not contain is dropped rather than carried across: applying last night's set to
   * tonight's bracket is exactly the stale write the revision rules exist to stop.
   */
  const adopt = useCallback(
    (next: Board, nextRevision: number) => {
      setBoard(next);
      hold(nextRevision);
      setSection("");
      setSelectedLabel((held) =>
        held === null || next.sets.some((entry) => entry.label === held) ? held : null,
      );
    },
    [hold],
  );

  const loadBoard = useCallback(
    async (slug: string, refresh: boolean) => {
      const answer = await api.sets(slug, refresh);
      adopt({ slug, sets: answer.sets, grouped: answer.grouped }, answer.revision);
      return answer;
    },
    [adopt, api],
  );

  /** One request, one flight, and the one place where a failure becomes a screen. */
  const guard = useCallback(async (run: () => Promise<void>) => {
    if (busyRef.current) {
      return;
    }
    busyRef.current = true;
    setBusy(true);
    setActionError(null);
    setNotice(null);
    try {
      await run();
    } catch (error) {
      const apiError = asApiError(error);
      if (isConflict(apiError)) {
        setConflict(true);
      } else {
        setActionError(apiError);
        // Guidance is added, never taken away: a read that still fails for want of a token has
        // not become a different failure just because the operator tried another button.
        if (isMissingToken(apiError)) {
          setNoToken(true);
        }
        if (isMissingProject(apiError)) {
          setNoProject(true);
        }
      }
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }, []);

  /**
   * The read that opens the window: which project we are in, and what the token administers.
   *
   * Both at once, because they are independent and neither is free: a machine with no start.gg
   * token still has a project, and a machine with no project still has a credential. Each half
   * answers its own absence with guidance rather than with the server's sentence alone, and a
   * project that already points at a tournament loads that bracket on the way in — which is the
   * difference between re-opening a window and starting one over.
   */
  useEffect(() => {
    let active = true;
    setLoading(true);
    setStartupError(null);
    void (async () => {
      const [opened, list] = await Promise.allSettled([api.project(), api.tournaments()]);
      if (!active) {
        return;
      }
      const failures: ApiError[] = [];

      if (opened.status === "fulfilled") {
        setNoProject(false);
      } else {
        const error = asApiError(opened.reason);
        setNoProject(isMissingProject(error));
        if (!isMissingProject(error)) {
          failures.push(error);
        }
      }
      if (list.status === "fulfilled") {
        setTournaments(list.value.tournaments);
        setNoToken(false);
      } else {
        const error = asApiError(list.reason);
        setNoToken(isMissingToken(error));
        if (!isMissingToken(error)) {
          failures.push(error);
        }
      }
      setStartupError(failures[0] ?? null);

      if (opened.status !== "fulfilled") {
        setLoading(false);
        return;
      }
      const project: ProjectEnvelope = opened.value;
      hold(project.revision);
      setMatches(project.matches);
      const slug = project.state.startgg.tournament_slug;
      if (slug !== "") {
        try {
          await loadBoard(slug, false);
        } catch (error) {
          const apiError = asApiError(error);
          setNoToken(isMissingToken(apiError));
          if (!isMissingToken(apiError)) {
            setStartupError(apiError);
          }
        }
      }
      if (active) {
        setLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [api, attempt, hold, loadBoard]);

  const retryStartup = useCallback(() => setAttempt((value) => value + 1), []);

  /**
   * Comes back to the project as it now is, and asks for nothing.
   *
   * A conflict says another window wrote, so the only honest move is to re-read: the revision,
   * the rows, and the bracket those rows belong to. Whether to apply again is the operator's
   * call, and a window that decided it on their behalf could put the wrong set on a scoreboard.
   */
  const reloadAfterConflict = useCallback(() => {
    void guard(async () => {
      const project = await api.project();
      hold(project.revision);
      setMatches(project.matches);
      setConflict(false);
      const slug = project.state.startgg.tournament_slug;
      if (slug !== "") {
        await loadBoard(slug, false);
      }
      setNotice(`This window is on revision ${project.revision} now. Apply the set again.`);
    });
  }, [api, guard, hold, loadBoard]);

  const refreshTournaments = useCallback(() => {
    void guard(async () => {
      const answer = await api.tournaments();
      setTournaments(answer.tournaments);
      setNoToken(false);
      setNotice(`Reloaded ${answer.tournaments.length} tournaments from start.gg.`);
    });
  }, [api, guard]);

  /**
   * Points the project at one tournament.
   *
   * Selection is the browse step: the server answers it without a provider call, so the sets
   * come back from a cache or not at all, and "not at all" is what `GET .../sets` is for. The
   * two paths look the same on screen and differ by one round trip to start.gg.
   */
  const chooseTournament = useCallback(
    (tournament: StartggTournament) => {
      const current = revisionRef.current;
      if (current === null) {
        return;
      }
      void guard(async () => {
        const answer = await api.select(current, tournament.label);
        adopt({ slug: answer.slug, sets: answer.sets, grouped: answer.grouped }, answer.revision);
        if (answer.sets.length > 0) {
          setNotice(`Loaded ${answer.sets.length} cached sets for ${tournament.name}.`);
          return;
        }
        const loaded = await loadBoard(answer.slug, false);
        setNotice(`Loaded ${loaded.sets.length} sets for ${tournament.name}.`);
      });
    },
    [adopt, api, guard, loadBoard],
  );

  const refreshSets = useCallback(() => {
    if (board === null) {
      return;
    }
    void guard(async () => {
      const answer = await loadBoard(board.slug, true);
      setNotice(`Reloaded ${answer.sets.length} sets from start.gg.`);
    });
  }, [board, guard, loadBoard]);

  const applyToOverlay = useCallback(() => {
    const current = revisionRef.current;
    if (current === null || selectedLabel === null || board === null) {
      return;
    }
    const label = selectedLabel;
    const held = overlayRef.current;
    void guard(async () => {
      const answer = await api.applyOverlay(current, {
        label,
        currentCharacter1: held?.character1,
        currentCharacter2: held?.character2,
      });
      overlayRef.current = { character1: answer.character1, character2: answer.character2 };
      hold(answer.revision);
      announceOverlayChange();
      const names = namesOn(answer.overlay);
      const characters = [answer.character1, answer.character2].filter((name) => name !== "");
      setNotice(
        `Loaded ${names}${
          characters.length === 0 ? "" : ` (${characters.join(" / ")})`
        } onto the scoreboard. It is on stream now.`,
      );
    });
  }, [api, board, guard, hold, selectedLabel]);

  /** Loads the set into one row, offering that row's own pairs as the current observation. */
  const applyToMatch = useCallback(() => {
    const current = revisionRef.current;
    const row = matches.find((entry) => entry.match_id === wantedMatchId);
    if (current === null || selectedLabel === null || row === undefined) {
      return;
    }
    const label = selectedLabel;
    const number = matches.findIndex((entry) => entry.match_id === row.match_id) + 1;
    void guard(async () => {
      const answer = await api.applyMatch(current, {
        label,
        matchId: row.match_id,
        currentSlots: [
          { player: row.player1, character: row.character1 },
          { player: row.player2, character: row.character2 },
        ],
      });
      hold(answer.revision);
      // The row the answer describes is now what is on screen, so the next apply offers the
      // pairs this one wrote rather than the ones it replaced.
      setMatches((held) =>
        held.map((entry) =>
          entry.match_id === answer.match.match_id ? { ...entry, ...answer.match } : entry,
        ),
      );
      const kept =
        answer.kept_observed_players.length === 0
          ? ""
          : ` Kept ${answer.kept_observed_players.join(", ")} as the recording showed them.`;
      setNotice(
        `Loaded ${playersOf(answer.match)} onto match ${number}${
          answer.event_name === "" ? "" : ` of ${answer.event_name}`
        }.${kept}`,
      );
    });
  }, [api, guard, hold, matches, selectedLabel, wantedMatchId]);

  const selected = useMemo(
    () => board?.sets.find((entry) => entry.label === selectedLabel) ?? null,
    [board, selectedLabel],
  );

  const sectionNames = useMemo(() => sectionNamesOf(board), [board]);
  const activeSection = section === "" ? (sectionNames[0] ?? "") : section;

  const columns = useMemo<Column[]>(() => {
    const needle = filter.trim().toLowerCase();
    const built: Column[] = [];
    for (const event of board?.grouped ?? []) {
      for (const entry of event.sections) {
        if (entry.section_name !== activeSection) {
          continue;
        }
        for (const round of entry.rounds) {
          const sets = round.sets.filter((item) => matchesNeedle(item, needle));
          if (sets.length === 0) {
            continue;
          }
          built.push({
            key: `${event.event_name} ${round.round_name} ${sets.map((item) => item.id).join(",")}`,
            event: event.event_name,
            round:
              round.round_name !== ""
                ? round.round_name
                : sets[0].round > 0
                  ? `Round ${sets[0].round}`
                  : "Unnumbered round",
            sets,
          });
        }
      }
    }
    return built;
  }, [activeSection, board, filter]);

  const visibleTournaments = useMemo(() => {
    const needle = tournamentQuery.trim().toLowerCase();
    const list = tournaments ?? [];
    return needle === ""
      ? list
      : list.filter((entry) => `${entry.name} ${entry.slug}`.toLowerCase().includes(needle));
  }, [tournamentQuery, tournaments]);

  const shownSets = columns.reduce((total, column) => total + column.sets.length, 0);
  const entrants = useMemo(() => {
    const names = new Set<string>();
    for (const entry of board?.sets ?? []) {
      if (entry.player1 !== "") {
        names.add(entry.player1);
      }
      if (entry.player2 !== "") {
        names.add(entry.player2);
      }
    }
    return names.size;
  }, [board]);

  const multiEvent = new Set(columns.map((column) => column.event)).size > 1;
  const tournament =
    board === null
      ? null
      : (tournaments?.find(
          (entry) => entry.slug === board.slug || entry.label === board.slug,
        ) ?? null);
  const targetRow = matches.find((entry) => entry.match_id === wantedMatchId) ?? null;
  const canWrite = revision !== null && !busy;
  const events = board?.grouped.length ?? 0;

  return (
    <div className="bracket">
      {startupError !== null ||
      noToken ||
      noProject ||
      conflict ||
      actionError !== null ||
      notice !== null ? (
        <div className="bracket__alerts">
          {startupError !== null ? (
            <ErrorNotice
              error={startupError}
              heading="start.gg could not answer"
              onRetry={retryStartup}
              alwaysRetry
            />
          ) : null}
          {noToken ? (
            <div className="card bracket__guidance" role="status">
              <p className="row">
                <span className="dot warn" />
                No start.gg API token is saved on this machine. Enter it in the app&apos;s
                settings, then reload this list.
              </p>
              <div className="row">
                <button
                  type="button"
                  className="btn"
                  onClick={refreshTournaments}
                  disabled={busy}
                >
                  Reload tournaments
                </button>
              </div>
            </div>
          ) : null}
          {noProject ? (
            <div className="card bracket__guidance" role="status">
              <p className="row">
                <span className="dot warn" />
                There is no open project to point at a bracket. Open one in the VOD Editor and
                reload this window.
              </p>
              <div className="row">
                <button type="button" className="btn" onClick={retryStartup} disabled={busy}>
                  Reload window
                </button>
              </div>
            </div>
          ) : null}
          {conflict ? (
            <div className="card bracket__conflict" role="alert">
              <p>This project changed in another window, so nothing here was written.</p>
              <div className="row">
                <button
                  type="button"
                  className="btn"
                  onClick={reloadAfterConflict}
                  disabled={busy}
                >
                  Reload project
                </button>
              </div>
            </div>
          ) : null}
          {actionError !== null ? <ErrorNotice error={actionError} /> : null}
          {notice !== null ? (
            <p className="status" role="status">
              {notice}
            </p>
          ) : null}
        </div>
      ) : null}

      <div className="bracket__columns">
        <section className="bracket__picker" aria-label="Tournaments">
          <div className="row">
            <input
              className="input grow"
              type="search"
              placeholder="Search tournaments"
              aria-label="Search tournaments"
              autoComplete="off"
              value={tournamentQuery}
              onChange={(event) => setTournamentQuery(event.target.value)}
            />
            <button
              type="button"
              className="btn icon"
              aria-label="Refresh tournaments"
              title="Refresh tournaments"
              onClick={refreshTournaments}
              disabled={busy}
            >
              <span aria-hidden="true">{REFRESH}</span>
            </button>
          </div>
          <p className="status">
            <span className={tournaments === null ? "dot off" : "dot"} />
            {tournaments === null
              ? loading
                ? "Loading tournaments…"
                : "No tournaments loaded."
              : `${visibleTournaments.length} of ${tournaments.length} tournaments`}
          </p>
          <div className="tablewrap bracket__list">
            <table aria-label="Tournaments">
              <thead>
                <tr>
                  <th scope="col">Tournament</th>
                  <th scope="col">Date</th>
                </tr>
              </thead>
              <tbody>
                {visibleTournaments.map((entry) => {
                  const isSelected = board?.slug === entry.slug;
                  const pick = () => {
                    if (revision !== null && !busyRef.current) {
                      chooseTournament(entry);
                    }
                  };
                  return (
                    <tr
                      key={entry.label}
                      tabIndex={revision === null ? -1 : 0}
                      role="button"
                      aria-label={entry.name}
                      aria-pressed={isSelected}
                      aria-disabled={revision === null ? "true" : undefined}
                      className={isSelected ? "bracket__row sel" : "bracket__row"}
                      onClick={pick}
                      onKeyDown={(event: KeyboardEvent<HTMLTableRowElement>) => {
                        // Only a key the row itself was given; a control inside the row owns its
                        // own Enter and Space.
                        if (event.target !== event.currentTarget) {
                          return;
                        }
                        if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
                          event.preventDefault();
                          pick();
                        }
                      }}
                    >
                      <td>{entry.name}</td>
                      <td className="muted">{formatTournamentDate(entry.start_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {tournaments !== null && visibleTournaments.length === 0 ? (
              <p className="bracket__empty muted">
                {tournaments.length === 0
                  ? "This token administers no tournaments."
                  : "No tournament matches that search."}
              </p>
            ) : null}
          </div>
        </section>

        <section className="bracket__board" aria-label="Bracket">
          <div className="row bracket__title">
            <div className="grow col">
              <h2 className="bracket__event">
                {board === null
                  ? "No tournament selected"
                  : (tournament?.name ?? board.slug)}
              </h2>
              <p className="status">
                <span className={board === null ? "dot off" : "dot"} />
                {board === null
                  ? "Pick a tournament to load its bracket."
                  : `${events === 1 ? "1 event" : `${events} events`} · ${entrants} entrants · ${shownSets} of ${board.sets.length} sets shown`}
              </p>
            </div>
            {sectionNames.length > 1 ? (
              <div className="tabs" role="tablist" aria-label="Bracket sections">
                {sectionNames.map((entry) => (
                  <button
                    key={entry}
                    type="button"
                    role="tab"
                    aria-selected={entry === activeSection}
                    onClick={() => setSection(entry)}
                  >
                    {entry}
                  </button>
                ))}
              </div>
            ) : null}
            <button
              type="button"
              className="btn icon"
              aria-label="Refresh sets"
              title="Refresh sets"
              onClick={refreshSets}
              disabled={board === null || busy}
            >
              <span aria-hidden="true">{REFRESH}</span>
            </button>
          </div>

          <div className="row">
            <input
              className="input grow"
              type="search"
              placeholder="Filter sets by player, character or round"
              aria-label="Filter sets"
              autoComplete="off"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
              disabled={board === null}
            />
          </div>

          <div className="card bracket__canvas">
            {loading ? (
              <p className="status" role="status">
                Loading the bracket…
              </p>
            ) : columns.length === 0 ? (
              <p className="status">
                {board === null
                  ? "No tournament is selected."
                  : filter.trim() === ""
                    ? "This tournament has no sets to show."
                    : "No set matches that filter."}
              </p>
            ) : (
              <div className="bracket__rounds">
                {columns.map((column) => (
                  <div
                    key={column.key}
                    className="bracket__round"
                    role="group"
                    aria-label={column.round}
                  >
                    <p className="bracket__round-heading">
                      {multiEvent ? `${column.event} · ${column.round}` : column.round}
                    </p>
                    {column.sets.map((entry) => (
                      <button
                        key={entry.label}
                        type="button"
                        className={
                          entry.label === selectedLabel
                            ? "bracket__set bracket__set--sel"
                            : "bracket__set"
                        }
                        aria-pressed={entry.label === selectedLabel}
                        title={setSummary(entry)}
                        onClick={() => setSelectedLabel(entry.label)}
                      >
                        <span className="bracket__set-players">{playersOf(entry)}</span>
                        {charactersOf(entry) === "" ? null : (
                          <span className="bracket__set-characters muted">
                            {charactersOf(entry)}
                          </span>
                        )}
                        <span className="bracket__set-foot row">
                          {entry.identifier === "" ? null : (
                            <span className="mono dim">{entry.identifier}</span>
                          )}
                          <span className={statePill(entry)}>
                            {entry.state_label || "Unknown"}
                          </span>
                        </span>
                      </button>
                    ))}
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="row bracket__actions">
            <p className="status grow" role="status">
              {selected === null
                ? "Select a set to load it onto the scoreboard or into a match."
                : `Selected: ${setSummary(selected)}`}
            </p>
            <label className="l" htmlFor="bracket-target-match">
              Match
            </label>
            <select
              id="bracket-target-match"
              className="input bracket__target"
              value={targetRow === null ? "" : wantedMatchId}
              onChange={(event) => setWantedMatchId(event.target.value)}
              disabled={matches.length === 0}
            >
              <option value="">
                {matches.length === 0 ? "No matches open" : "Choose a match"}
              </option>
              {matches.map((entry, index) => (
                <option key={entry.match_id} value={entry.match_id}>
                  {matchOption(entry, index)}
                </option>
              ))}
            </select>
            <button type="button" className="btn" onClick={() => window.close()}>
              Close
            </button>
            <button
              type="button"
              className="btn"
              onClick={applyToOverlay}
              disabled={!canWrite || selected === null}
            >
              Apply to Overlay
            </button>
            <button
              type="button"
              className="btn primary"
              onClick={applyToMatch}
              disabled={!canWrite || selected === null || targetRow === null}
            >
              Apply to Match
            </button>
          </div>
        </section>
      </div>
    </div>
  );
}
