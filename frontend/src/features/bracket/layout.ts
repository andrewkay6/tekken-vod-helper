/** The unified bracket canvas's geometry, as pure functions over the server's own grouping.

  The board is one start.gg-style canvas: the Winners Bracket track on top, the Losers Bracket
  track below it, and the Finals column aligned to the right and centred between the two — the
  way a double-elimination bracket is actually read. Nothing here measures a DOM node: every
  coordinate is computed from the card and gap constants below, so the SVG connectors and the
  absolutely-positioned cards are drawn from the same numbers and can never disagree, and the
  whole module is unit-testable without a layout engine.

  The server's grouping (`group_sets_by_event_and_section` in packet 17) carries no set-to-set
  links, so the feeds between rounds are derived the way an elimination bracket always resolves:
  a round of `n` sets feeds a next round of `k` sets by `floor(j * k / n)`, which halves cleanly
  for a full bracket, folds byes onto the set that receives them, and is deterministic for any
  counts the provider sends. A section is drawn as a track by its name — anything winners-shaped
  on top, anything losers-shaped below, the rest as tracks of their own in the server's order —
  and the rounds that conclude the bracket gather into the right-hand column: a board that
  carries a Finals section uses it as it stands, and because the real provider data groups
  "Grand Final" rounds into the Winners section, grand-final-named rounds are lifted out of
  their side track to join the column.
*/

import type { StartggEvent, StartggRound, StartggSection, StartggSet } from "./api";

/** Card and gap geometry, in pixels. Every placed coordinate is derived from these. */
export const CARD_W = 240;
export const CARD_H = 62;
export const ROW_GAP = 12;
export const ROUND_GAP = 56;
export const SECTION_HEAD_H = 26;
export const ROUND_HEAD_H = 24;
export const TRACK_GAP = 30;
export const FINALS_GAP = 72;
export const CANVAS_PAD = 12;

/** Which side of the bracket a section belongs to, read off its name. */
export type SectionRole = "winners" | "losers" | "finals" | "other";

/** One set as the canvas draws it: the server's set at its computed spot. */
export interface PlacedSet {
  set: StartggSet;
  x: number;
  y: number;
}

/** One round column: its heading spot, its cards, all in canvas coordinates. */
export interface PlacedRound {
  key: string;
  name: string;
  x: number;
  y: number;
  sets: PlacedSet[];
}

/** One track of the canvas: Winners, Losers, Finals or a section of its own. */
export interface PlacedSection {
  name: string;
  heading: string;
  x: number;
  y: number;
  width: number;
  height: number;
  rounds: PlacedRound[];
}

/** One connector: the labels it joins and the orthogonal SVG path between them. */
export interface Connector {
  id: string;
  from: string;
  to: string;
  d: string;
}

export interface BracketLayout {
  width: number;
  height: number;
  sections: PlacedSection[];
  connectors: Connector[];
}

/** Winners, Losers, Finals or Other, from the section's own name. */
export function sectionRole(sectionName: string): SectionRole {
  const lowered = sectionName.toLowerCase();
  if (lowered.includes("winner")) {
    return "winners";
  }
  if (lowered.includes("loser")) {
    return "losers";
  }
  if (lowered.includes("final")) {
    return "finals";
  }
  return "other";
}

/** Whether a round's own name makes it a grand final round rather than a side's. */
export function roundIsFinals(roundName: string): boolean {
  return roundName.toLowerCase().includes("grand final");
}

/** The heading a track carries on the canvas. */
export function sectionHeading(sectionName: string): string {
  switch (sectionRole(sectionName)) {
    case "winners":
      return "Winners Bracket";
    case "losers":
      return "Losers Bracket";
    case "finals":
      return "Finals";
    default:
      return sectionName;
  }
}

/** The round's column heading, in the operator's words. */
function roundName(round: StartggRound): string {
  if (round.round_name !== "") {
    return round.round_name;
  }
  const first = round.sets[0];
  return first !== undefined && first.round > 0 ? `Round ${first.round}` : "Unnumbered round";
}

/** The orthogonal path from one card's right edge to the next card's left edge. */
function connectorPath(from: PlacedSet, to: PlacedSet): Connector {
  const x1 = from.x + CARD_W;
  const y1 = from.y + CARD_H / 2;
  const x2 = to.x;
  const y2 = to.y + CARD_H / 2;
  const middle = Math.round((x1 + x2) / 2);
  return {
    id: `${from.set.label} -> ${to.set.label}`,
    from: from.set.label,
    to: to.set.label,
    d: `M ${x1} ${y1} H ${middle} V ${y2} H ${x2}`,
  };
}

/** One card of one round at its computed offset inside the track. */
function placeTrack(
  name: string,
  heading: string,
  sections: StartggSection[],
  x: number,
  y: number,
): PlacedSection | null {
  const rounds = sections
    .flatMap((section) => section.rounds)
    .filter((round) => round.sets.length > 0);
  if (rounds.length === 0) {
    return null;
  }
  const rowStep = CARD_H + ROW_GAP;
  const rows: number[][] = [];
  const placedRounds: PlacedRound[] = [];
  let roundHeight = 0;
  rounds.forEach((round, index) => {
    const columnX = x + index * (CARD_W + ROUND_GAP);
    const headerY = y + SECTION_HEAD_H;
    const contentTop = headerY + ROUND_HEAD_H;
    const previous: number[] | null = index === 0 ? null : rows[index - 1];
    const count = round.sets.length;
    // Each set of this round is centred on the sets of the round before it that feed it:
    // `floor(j * n / k)` maps the previous round's positions onto this one's, so a full
    // bracket halves and a bye folds onto the single set that receives it. The clamp keeps
    // a round that grew after filtering (more sets than the round before it) on the one
    // spot it is centred on rather than off the end of the array.
    const offsets = round.sets.map((_, position) => {
      if (previous === null) {
        return position * rowStep;
      }
      const first = Math.min(
        previous.length - 1,
        Math.floor((position * previous.length) / count),
      );
      const last = Math.max(
        first,
        Math.floor(((position + 1) * previous.length) / count) - 1,
      );
      return Math.round((previous[first] + previous[last]) / 2);
    });
    rows.push(offsets);
    roundHeight = Math.max(
      roundHeight,
      Math.max(...offsets.map((offset) => offset + CARD_H)),
    );
    placedRounds.push({
      key: `${index}:${round.round_name}`,
      name: roundName(round),
      x: columnX,
      y: headerY,
      sets: round.sets.map((set, position) => ({
        set,
        x: columnX,
        y: contentTop + (offsets[position] as number),
      })),
    });
  });
  return {
    name,
    heading,
    x,
    y,
    width: rounds.length * CARD_W + (rounds.length - 1) * ROUND_GAP,
    height: SECTION_HEAD_H + ROUND_HEAD_H + roundHeight,
    rounds: placedRounds,
  };
}

/** One connector per feeding pair of two consecutive rounds of one track. */
function connectorsWithin(track: PlacedSection): Connector[] {
  const connectors: Connector[] = [];
  for (let index = 0; index < track.rounds.length - 1; index += 1) {
    const previous = track.rounds[index].sets;
    const current = track.rounds[index + 1].sets;
    previous.forEach((from, position) => {
      const target = current[Math.floor((position * current.length) / previous.length)];
      if (target !== undefined) {
        connectors.push(connectorPath(from, target));
      }
    });
  }
  return connectors;
}

/**
 * The whole canvas for one event, or nothing at all.
 *
 * Sections become tracks by role — winners on top, losers below, each "other" section under
 * them in the server's order — and grand-final-named rounds leave their side track to join the
 * finals bucket, so the finals column — right of every track, centred between the tracks, fed
 * by the last round of each side that has one — is drawn whether the server sent a Finals
 * section or grouped the grand final into Winners. An event with no drawn sets answers with an
 * empty layout rather than a zero-pixel canvas.
 */
export function layoutBracket(event: StartggEvent | null): BracketLayout {
  const empty: BracketLayout = { width: 0, height: 0, sections: [], connectors: [] };
  if (event === null) {
    return empty;
  }
  const buckets: Record<SectionRole, StartggSection[]> = {
    winners: [],
    losers: [],
    finals: [],
    other: [],
  };
  // The server groups "Grand Final" rounds into the Winners section, so the rounds that
  // conclude the bracket leave their side track here and join the finals column. The server
  // orders rounds bracket-wise, so they arrive as Grand Final before Grand Final Reset.
  const promoted: StartggRound[] = [];
  for (const section of event.sections) {
    const role = sectionRole(section.section_name);
    if (role !== "winners" && role !== "losers") {
      buckets[role].push(section);
      continue;
    }
    const side: StartggRound[] = [];
    for (const round of section.rounds) {
      if (roundIsFinals(round.round_name)) {
        promoted.push(round);
      } else {
        side.push(round);
      }
    }
    if (side.length > 0) {
      buckets[role].push({ section_name: section.section_name, rounds: side });
    }
  }
  if (promoted.length > 0) {
    buckets.finals.push({ section_name: "Finals", rounds: promoted });
  }

  const tracks: PlacedSection[] = [];
  const connectors: Connector[] = [];
  let cursor = CANVAS_PAD;
  const addVertical = (name: string, heading: string, sections: StartggSection[]) => {
    const track = placeTrack(name, heading, sections, CANVAS_PAD, cursor);
    if (track === null) {
      return;
    }
    tracks.push(track);
    connectors.push(...connectorsWithin(track));
    cursor += track.height + TRACK_GAP;
  };

  const sides: PlacedSection[] = [];
  const addSide = (name: string, heading: string, sections: StartggSection[]) => {
    const before = tracks.length;
    addVertical(name, heading, sections);
    if (tracks.length > before) {
      sides.push(tracks[tracks.length - 1] as PlacedSection);
    }
  };
  addSide("winners", "Winners Bracket", buckets.winners);
  addSide("losers", "Losers Bracket", buckets.losers);
  for (const section of buckets.other) {
    addVertical(section.section_name, sectionHeading(section.section_name), [section]);
  }

  const rightmost = Math.max(CANVAS_PAD, ...tracks.map((track) => track.x + track.width));
  const bottomEdge = Math.max(CANVAS_PAD, ...tracks.map((track) => track.y + track.height));
  const tracksHeight = bottomEdge - CANVAS_PAD;

  if (buckets.finals.length > 0) {
    const measured = placeTrack(
      "finals",
      "Finals",
      buckets.finals,
      tracks.length === 0 ? CANVAS_PAD : rightmost + FINALS_GAP,
      CANVAS_PAD,
    );
    if (measured !== null) {
      const centeredY =
        tracks.length === 0
          ? CANVAS_PAD
          : Math.max(CANVAS_PAD, Math.round(CANVAS_PAD + (tracksHeight - measured.height) / 2));
      const finals = placeTrack("finals", "Finals", buckets.finals, measured.x, centeredY);
      if (finals !== null) {
        tracks.push(finals);
        connectors.push(...connectorsWithin(finals));
        // The two sides of the bracket meet in the finals: the last set of each side track
        // feeds the first set of the finals' first round, the way a double elimination ends.
        const target = finals.rounds[0].sets[0];
        for (const track of sides) {
          const lastRound = track.rounds[track.rounds.length - 1];
          const from = lastRound.sets[lastRound.sets.length - 1];
          if (from !== undefined && target !== undefined) {
            connectors.push(connectorPath(from, target));
          }
        }
      }
    }
  }

  if (tracks.length === 0) {
    return empty;
  }
  return {
    width:
      Math.max(CANVAS_PAD, ...tracks.map((track) => track.x + track.width)) + CANVAS_PAD,
    height:
      Math.max(CANVAS_PAD, ...tracks.map((track) => track.y + track.height)) + CANVAS_PAD,
    sections: tracks,
    connectors,
  };
}