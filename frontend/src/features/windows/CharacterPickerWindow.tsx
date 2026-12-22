/** The character picker: one search box, one grid, one answer.

  The shape is `#character` in `prototypes/desktop-mockups/mockups.html` — a focused search
  field with an `N of M` count beside it, then a five-column grid of tiles, the chosen one
  carried in the mockup's accent ring. The roster is read from the project the editor already
  holds (`GET /api/v1/project` → `state.characters`); a project that has never had a name typed
  into it has an empty roster, and this window still has to offer the operator something to
  pick, so it falls back to the bundled list in `./roster`, which is the same 43 names the
  legacy application loads from `characters.txt`.

  Two callers, and the window answers both without knowing which one it is talking to:

  * opened with `?match_id=…&slot=1|2` it writes the row itself, through the same
    `update_details` command the editor uses, at the revision it is currently at;
  * opened from another window it posts its answer to `window.opener`, so a caller that would
    rather apply the pick itself — the Overlay Control mode, or a match row in another page —
    can listen for `tvh:character` without sharing this window's state.

  It closes itself the one way a page may now: the `closeWindow` bridge message the shell
  added asks this window's *own* native window to close, and the button that sends it lives in
  this window's action bar beside Cancel and Apply - the screen owns its single Close button. In
  a browser there is no shell to ask, so the button falls back to `window.close()`, which only
  works for a window a script opened.

  Nothing is a portrait: the mockup's avatar circles are drawn with the character's initials,
  because a bundled or fetched image would be an asset this build may not add.
*/

import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { WindowCloseButton } from "../secondary/WindowCloseButton";
import { type WindowsApi } from "./api";
import { DEFAULT_CHARACTERS } from "./roster";
import type { ProjectEnvelope } from "../editor/api";
import "./windows.css";

/** The row and slot a caller asked this window to fill. */
export interface PickTarget {
  matchId: string;
  slot: 1 | 2;
}

/** The message handed to `window.opener` when this window was opened as a picker. */
export const CHARACTER_MESSAGE = "tvh:character";

/**
 * The target this window was opened for, read out of the address the shell was given.
 *
 * A slot that is not `1` or `2` is no slot at all: guessing that `p1` or `Player` was meant
 * would turn a caller's typo into a write against the wrong half of a match.
 */
export function pickTarget(search: string): PickTarget | null {
  const query = new URLSearchParams(search);
  const matchId = query.get("match_id");
  const slot = query.get("slot");
  if (matchId === null || matchId === "" || (slot !== "1" && slot !== "2")) {
    return null;
  }
  return { matchId, slot: Number(slot) as 1 | 2 };
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "character_picker_failed",
    message: "The character list could not be read.",
    retryable: true,
  });
}

/** The one refusal this window answers with a way back in rather than a message alone. */
function isConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409 && error.code === "revision_conflict";
}

/** One or two letters out of a name, which is what the mockup's avatar circle holds. */
export function initials(name: string): string {
  const parts = name
    .split(/[\s.\-]+/)
    .filter((part) => part !== "")
    .slice(0, 2);
  const letters = parts.map((part) => part.slice(0, 1).toUpperCase()).join("");
  return letters === "" ? "?" : letters;
}

/** What an envelope says about the roster and the revision, with the fallback rule applied. */
function rosterOf(envelope: ProjectEnvelope): readonly string[] {
  const roster = envelope.state.characters;
  return roster.length > 0 ? roster : DEFAULT_CHARACTERS;
}

export interface CharacterPickerWindowProps {
  api: WindowsApi;
  /** The address's query, injectable so a test need not move the page it stands on. */
  search?: string;
}

export function CharacterPickerWindow({ api, search }: CharacterPickerWindowProps) {
  const [characters, setCharacters] = useState<readonly string[]>([]);
  // The revision this window is at, which two of its own answers move: every accepted command
  // raises the server's number, and a conflict retires the number this window holds. It is state
  // rather than a remembered value because `Apply` has to go dark while there is no number to
  // write at, which is a fact about what is on the screen.
  const [revision, setRevision] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [failure, setFailure] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [term, setTerm] = useState("");
  const [selected, setSelected] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const searchRef = useRef<HTMLInputElement | null>(null);

  const target = pickTarget(search ?? window.location.search);

  useEffect(() => {
    let active = true;
    setLoading(true);
    void api
      .project()
      .then((envelope) => {
        if (!active) {
          return;
        }
        setCharacters(rosterOf(envelope));
        setRevision(envelope.revision);
        setFailure(null);
      })
      .catch((error: unknown) => {
        if (active) {
          setFailure(asApiError(error));
          setCharacters([]);
          setRevision(null);
        }
      })
      .finally(() => {
        if (active) {
          setLoading(false);
        }
      });
    return () => {
      active = false;
    };
  }, [api, attempt]);

  // The mockup opens with the caret already in the search box, which is the whole point of a
  // window whose only job is narrowing a list. It cannot happen on the first render: the box is
  // not on the page while the roster is still being read, so the rule runs when the list arrives.
  useEffect(() => {
    if (!loading) {
      searchRef.current?.focus();
    }
  }, [loading]);

  const matches = useMemo(() => {
    const needle = term.trim().toLowerCase();
    if (needle === "") {
      return characters;
    }
    return characters.filter((name) => name.toLowerCase().includes(needle));
  }, [characters, term]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  /** Hands the answer to whoever opened this window, when somebody did. */
  const announce = useCallback(
    (name: string | null) => {
      const opener = window.opener as Window | null;
      if (opener === null || typeof opener.postMessage !== "function") {
        return;
      }
      opener.postMessage(
        {
          type: CHARACTER_MESSAGE,
          character: name,
          cancelled: name === null,
          match_id: target?.matchId ?? null,
          slot: target?.slot ?? null,
        },
        window.location.origin,
      );
    },
    [target],
  );

  /**
   * Applies one pick: to the project when a row was named, to the caller either way.
   *
   * The name arrives as an argument rather than as `selected`, because the double click that
   * opens this path has already queued the state write and cannot read it back in the same
   * dispatch.
   *
   * **The answer is the next write's number.** Every accepted command raises the project's
   * revision, so a second Apply from this window — correcting a misclick, or the double click
   * that applies on the spot — has to be admitted against the revision the first was answered
   * with. Holding on to the number this window opened at would make it the "other window" that
   * moved the row, and answer its own second Apply with a `409` no operator could explain. The
   * roster comes back from the same answer, because writing a character is also how a project
   * learns one.
   *
   * A conflict from a genuinely different view is still the answer the operator has to see, so a
   * refused write retires this window's number: `Apply` goes dark until a re-read produces a new
   * one, rather than sending the stale number out again to be refused a second time.
   */
  const apply = useCallback(
    async (name: string) => {
      if (busy) {
        return;
      }
      announce(name);
      if (target === null || revision === null) {
        return;
      }
      setBusy(true);
      setFailure(null);
      setNotice(null);
      try {
        const field = target.slot === 1 ? "character1" : "character2";
        const next = await api.command(revision, "update_details", {
          match_id: target.matchId,
          [field]: name,
        });
        setRevision(next.revision);
        setCharacters(rosterOf(next));
        setNotice(`${name} applied.`);
        setSelected(null);
      } catch (error) {
        if (isConflict(error)) {
          setRevision(null);
        }
        setFailure(asApiError(error));
      } finally {
        setBusy(false);
      }
    },
    [api, announce, busy, revision, target],
  );

  const cancel = useCallback(() => {
    announce(null);
    setSelected(null);
    setNotice("Nothing was changed.");
  }, [announce]);

  if (loading && failure === null) {
    return (
      <p className="window__body" role="status">
        Reading the roster…
      </p>
    );
  }

  return (
    <div className="picker">
      {failure !== null && (
        <ErrorNotice
          error={failure}
          heading="Character list"
          onRetry={retry}
          alwaysRetry={isConflict(failure)}
        />
      )}
      {notice !== null && (
        <p className="window__notice" role="status">
          {notice}
        </p>
      )}
      <div className="picker__filter">
        <input
          className="input grow"
          ref={searchRef}
          type="search"
          placeholder="Search characters"
          aria-label="Search characters"
          value={term}
          onChange={(event: ChangeEvent<HTMLInputElement>) => setTerm(event.target.value)}
        />
        <span className="muted picker__count">
          {matches.length} of {characters.length}
        </span>
      </div>
      <div className="picker__scroll">
        <div className="picker__grid" role="group" aria-label="Characters">
          {matches.map((name) => (
            <button
              key={name}
              type="button"
              aria-pressed={selected === name}
              className={selected === name ? "picker__tile picker__tile--sel" : "picker__tile"}
              onClick={() => setSelected(name)}
              onDoubleClick={() => void apply(name)}
            >
              <span className="picker__av" aria-hidden="true">
                {initials(name)}
              </span>
              {name}
            </button>
          ))}
        </div>
        {matches.length === 0 && <p className="muted">No character matches that search.</p>}
      </div>
      <div className="window__actions">
        <button type="button" className="btn ghost" onClick={cancel}>
          Cancel
        </button>
        <button
          type="button"
          className="btn primary"
          disabled={selected === null || busy || revision === null}
          onClick={() => {
            if (selected !== null) {
              void apply(selected);
            }
          }}
        >
          Apply
        </button>
        <WindowCloseButton />
      </div>
    </div>
  );
}
