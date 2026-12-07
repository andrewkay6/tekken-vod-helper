/** The unified bracket canvas's geometry, checked as pure functions.

  Every assertion here is arithmetic over the exported constants: the cards stack from the top
  of their track, each later round centres on the sets that feed it (`floor(j * n / k)`), the
  Finals column sits to the right of every track and centred between them, and the connector
  paths are orthogonal runs between card edges. The module touches no DOM and no clock, so
  these tests are the whole contract — the component draws what they pin down.
*/

import { describe, expect, it } from "vitest";

import type { StartggEvent, StartggRound, StartggSection, StartggSet } from "./api";
import {
  CARD_H,
  CARD_W,
  CANVAS_PAD,
  FINALS_GAP,
  ROUND_GAP,
  ROW_GAP,
  TRACK_GAP,
  layoutBracket,
  roundIsFinals,
  sectionHeading,
  sectionRole,
} from "./layout";

function makeSet(id: string, overrides: Partial<StartggSet> = {}): StartggSet {
  return {
    label: id,
    id,
    event_name: "Tekken 8 Singles",
    round_name: "",
    round: 0,
    identifier: "",
    player1: `P-${id}`,
    player2: `Q-${id}`,
    character1: "",
    character2: "",
    state: 0,
    state_label: "",
    ...overrides,
  };
}

function makeRound(name: string, ids: string[]): StartggRound {
  return { round_name: name, sets: ids.map((id) => makeSet(id)) };
}

function makeSection(name: string, rounds: StartggRound[]): StartggSection {
  return { section_name: name, rounds };
}

const ROW_STEP = CARD_H + ROW_GAP;
const COLUMN_STEP = CARD_W + ROUND_GAP;

describe("section roles and headings", () => {
  it("reads the side of the bracket off the section's own name", () => {
    expect(sectionRole("Winners")).toBe("winners");
    expect(sectionRole("Winners Bracket")).toBe("winners");
    expect(sectionRole("Losers")).toBe("losers");
    // A losers-side final is still the losers' side; a finals section is the finals.
    expect(sectionRole("Losers Final")).toBe("losers");
    expect(sectionRole("Finals")).toBe("finals");
    expect(sectionRole("Grand Finals")).toBe("finals");
    expect(sectionRole("Other")).toBe("other");
    expect(sectionRole("Exhibition")).toBe("other");
  });

  it("names the track the way the canvas labels it", () => {
    expect(sectionHeading("Winners")).toBe("Winners Bracket");
    expect(sectionHeading("Losers")).toBe("Losers Bracket");
    expect(sectionHeading("Finals")).toBe("Finals");
    expect(sectionHeading("Exhibition")).toBe("Exhibition");
  });

  it("recognises a grand final round by its own name", () => {
    expect(roundIsFinals("Grand Final")).toBe(true);
    expect(roundIsFinals("Grand Final Reset")).toBe(true);
    // A side's own final is still the side's; only the grand final concludes the bracket.
    expect(roundIsFinals("Winners Final")).toBe(false);
    expect(roundIsFinals("Losers Final")).toBe(false);
    expect(roundIsFinals("Losers Round 1")).toBe(false);
    expect(roundIsFinals("")).toBe(false);
  });
});

describe("round placement", () => {
  it("stacks the first round and centres each later round on the sets that feed it", () => {
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [
          makeRound("Winners Round 1", ["a", "b", "c", "d"]),
          makeRound("Winners Round 2", ["e", "f"]),
        ]),
      ],
    });

    const first = layout.sections[0].rounds[0];
    const second = layout.sections[0].rounds[1];
    const top = first.sets[0].y;
    expect(first.sets.map((placed) => placed.y - top)).toEqual([0, ROW_STEP, 2 * ROW_STEP, 3 * ROW_STEP]);
    // Round two halves: each set centres on the pair that feeds it.
    expect(second.sets[0].y - top).toBe(ROW_STEP / 2);
    expect(second.sets[1].y - top).toBe(2.5 * ROW_STEP);
    // Columns step by one card plus the gap the connectors run through.
    expect(second.x - first.x).toBe(COLUMN_STEP);
    expect(first.sets[0].x).toBe(CANVAS_PAD);
  });

  it("folds a round of byes onto the single set that receives them", () => {
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [
          makeRound("Winners Quarter-Final", ["a", "b", "c"]),
          makeRound("Winners Semi-Final", ["d"]),
        ]),
      ],
    });

    const fed = layout.sections[0].rounds[1].sets[0];
    const top = layout.sections[0].rounds[0].sets[0].y;
    // Three sets feed one: it centres on the span they cover.
    expect(fed.y - top).toBe(ROW_STEP);
    const pairs = layout.connectors.map((connector) => `${connector.from}->${connector.to}`);
    expect(pairs).toEqual(["a->d", "b->d", "c->d"]);
  });

  it("keeps a round that grew after filtering on the spot it centres on", () => {
    // A filter can leave a later round with more sets than the round before it; the geometry
    // must stay finite rather than index off the end of the previous round.
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [
          makeRound("Winners Round 1", ["a"]),
          makeRound("Winners Round 2", ["b", "c"]),
        ]),
      ],
    });

    const second = layout.sections[0].rounds[1];
    const top = layout.sections[0].rounds[0].sets[0].y;
    for (const placed of second.sets) {
      expect(Number.isFinite(placed.y)).toBe(true);
      expect(placed.y).toBe(top);
    }
    // One feeding set draws one connector, to the first set the mapping lands on: the
    // geometry stays finite and the feed count follows the round that feeds.
    expect(layout.connectors.map((connector) => `${connector.from}->${connector.to}`)).toEqual([
      "a->b",
    ]);
  });

  it("names a round by its own name, or by the sets' number when it has none", () => {
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [
          { round_name: "", sets: [makeSet("a", { round: 2 })] },
          { round_name: "", sets: [makeSet("b", { round: 0 })] },
        ]),
      ],
    });

    expect(layout.sections[0].rounds.map((round) => round.name)).toEqual([
      "Round 2",
      "Unnumbered round",
    ]);
  });
});

describe("connector paths", () => {
  it("runs each connector orthogonally from card edge to card edge", () => {
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [
          makeRound("Winners Round 1", ["a", "b"]),
          makeRound("Winners Round 2", ["c"]),
        ]),
      ],
    });

    const from = layout.sections[0].rounds[0].sets[0];
    const to = layout.sections[0].rounds[1].sets[0];
    const connector = layout.connectors[0];
    expect(connector.from).toBe("a");
    expect(connector.to).toBe("c");
    const x1 = from.x + CARD_W;
    const x2 = to.x;
    const middle = Math.round((x1 + x2) / 2);
    expect(connector.d).toBe(
      `M ${x1} ${from.y + CARD_H / 2} H ${middle} V ${to.y + CARD_H / 2} H ${x2}`,
    );
  });
});

describe("the unified canvas", () => {
  const unified = (): StartggEvent => ({
    event_name: "Tekken 8 Singles",
    sections: [
      makeSection("Winners", [
        makeRound("Winners Quarter-Final", ["a", "b", "c"]),
        makeRound("Winners Semi-Final", ["d"]),
      ]),
      makeSection("Losers", [makeRound("Losers Round 1", ["e"])]),
      makeSection("Finals", [makeRound("Grand Final", ["f"])]),
    ],
  });

  it("draws the winners track above the losers track with the finals column to the right", () => {
    const layout = layoutBracket(unified());

    expect(layout.sections.map((section) => section.name)).toEqual(["winners", "losers", "finals"]);
    const winners = layout.sections[0];
    const losers = layout.sections[1];
    const finals = layout.sections[2];
    expect(winners.heading).toBe("Winners Bracket");
    expect(losers.heading).toBe("Losers Bracket");
    expect(losers.y).toBe(winners.y + winners.height + TRACK_GAP);
    // The finals column clears every track to the right, by the finals gap.
    const rightmost = Math.max(winners.x + winners.width, losers.x + losers.width);
    expect(finals.x).toBe(rightmost + FINALS_GAP);
    // ...and is centred between the two tracks it concludes.
    const tracksMid = (winners.y + losers.y + losers.height) / 2;
    const finalsMid = finals.y + finals.height / 2;
    expect(Math.abs(finalsMid - tracksMid)).toBeLessThanOrEqual(0.5);
    // The canvas is exactly as large as everything placed on it.
    expect(layout.width).toBe(finals.x + finals.width + CANVAS_PAD);
    expect(layout.height).toBe(
      Math.max(losers.y + losers.height, finals.y + finals.height) + CANVAS_PAD,
    );
  });

  it("feeds the finals from the last round of each side that has one", () => {
    const layout = layoutBracket(unified());

    const pairs = layout.connectors.map((connector) => `${connector.from}->${connector.to}`);
    // The winners' quarter-final folds into the semi-final, and both sides meet in the grand
    // final: five feeds for this board and no more.
    expect(pairs).toEqual(["a->d", "b->d", "c->d", "d->f", "e->f"]);
  });

  it("lifts a Grand Final the server grouped into the Winners section into the finals column", () => {
    // The real provider data puts "Grand Final" rounds in the winners section, so they leave
    // the winners track for the right-hand column and stay chained to the rounds that feed
    // them: the winners' final to the grand final, the grand final to its reset.
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [
          makeRound("Winners Final", ["a"]),
          makeRound("Grand Final", ["b"]),
          makeRound("Grand Final Reset", ["c"]),
        ]),
      ],
    });

    expect(layout.sections.map((section) => section.name)).toEqual(["winners", "finals"]);
    expect(layout.sections[0].rounds.map((round) => round.name)).toEqual(["Winners Final"]);
    const finals = layout.sections[1];
    expect(finals.rounds.map((round) => round.name)).toEqual(["Grand Final", "Grand Final Reset"]);
    // The finals column clears the side track, by the finals gap.
    expect(finals.x).toBe(layout.sections[0].x + layout.sections[0].width + FINALS_GAP);
    expect(layout.connectors.map((connector) => `${connector.from}->${connector.to}`)).toEqual([
      "b->c",
      "a->b",
    ]);
  });

  it("centres the promoted finals column between the winners and losers tracks", () => {
    // The losers side carries more rounds than the winners side, so without the lift the grand
    // final would sit out at the losers track's right edge; with it, the column stays aligned
    // right and centred, fed by the last round of each side.
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [
          makeRound("Winners Semi-Final", ["a", "b"]),
          makeRound("Winners Final", ["c"]),
          makeRound("Grand Final", ["d"]),
        ]),
        makeSection("Losers", [
          makeRound("Losers Semi-Final", ["e", "f"]),
          makeRound("Losers Final", ["g"]),
        ]),
      ],
    });

    expect(layout.sections.map((section) => section.name)).toEqual(["winners", "losers", "finals"]);
    const winners = layout.sections[0];
    const losers = layout.sections[1];
    const finals = layout.sections[2];
    const rightmost = Math.max(winners.x + winners.width, losers.x + losers.width);
    expect(finals.x).toBe(rightmost + FINALS_GAP);
    const tracksMid = (winners.y + losers.y + losers.height) / 2;
    const finalsMid = finals.y + finals.height / 2;
    expect(Math.abs(finalsMid - tracksMid)).toBeLessThanOrEqual(0.5);
    // The sides fold into their own finals within their tracks, then both meet in the grand
    // final: the winners' final and the losers' final feed it, and nothing else crosses.
    expect(layout.connectors.map((connector) => `${connector.from}->${connector.to}`)).toEqual([
      "a->c",
      "b->c",
      "e->g",
      "f->g",
      "c->d",
      "g->d",
    ]);
  });

  it("gives a section of its own its own track below the losers", () => {
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [
        makeSection("Winners", [makeRound("Winners Round 1", ["a"])]),
        makeSection("Losers", [makeRound("Losers Round 1", ["b"])]),
        makeSection("Exhibition", [makeRound("Exhibition Round 1", ["c"])]),
      ],
    });

    expect(layout.sections.map((section) => section.heading)).toEqual([
      "Winners Bracket",
      "Losers Bracket",
      "Exhibition",
    ]);
    // Nothing concludes in a finals column, so nothing crosses between the tracks.
    expect(layout.connectors).toEqual([]);
  });

  it("answers an event with nothing to draw with an empty layout", () => {
    const empty = { width: 0, height: 0, sections: [], connectors: [] };
    expect(layoutBracket(null)).toEqual(empty);
    expect(layoutBracket({ event_name: "Tekken 8 Singles", sections: [] })).toEqual(empty);
    expect(
      layoutBracket({
        event_name: "Tekken 8 Singles",
        sections: [makeSection("Winners", [makeRound("Winners Round 1", [])])],
      }),
    ).toEqual(empty);
  });

  it("places the finals alone at the canvas origin when no side track exists", () => {
    const layout = layoutBracket({
      event_name: "Tekken 8 Singles",
      sections: [makeSection("Finals", [makeRound("Grand Final", ["a"])])],
    });

    expect(layout.sections).toHaveLength(1);
    expect(layout.sections[0].x).toBe(CANVAS_PAD);
    expect(layout.sections[0].y).toBe(CANVAS_PAD);
  });

  it("is deterministic: the same board answers with the same numbers twice", () => {
    expect(layoutBracket(unified())).toEqual(layoutBracket(unified()));
  });
});