/** The Match JSON window: the project's matches as the file holds them, editable in place.

  The mockup (`#matchjson`) shows the rows and their timestamps; what this window adds is the
  thing its legacy equivalent has always been for — the raw paste. The list on top is the
  envelope read, and the monospace field below is the same rows in the shape
  `services/editing.py` writes and reads: `start`, `end`, `player1`, `player2`, `character1`,
  `character2`, `round_name`, `notes`. That is why the row id and the two evidence flags are
  left out of the document: they are how this session addresses a row, and no project file has
  ever carried them.

  **Apply is the server's command, not a local rewrite.** The write is
  `POST /api/v1/project/commands` running `import_matches_json` at the revision this window
  read, which is the one bulk edit the frozen API offers — it replaces the whole list, refuses
  a bad row before it touches anything, and retires every runtime id. A `409` therefore means
  somebody else moved the project while this document was open, and the window says so with a
  reload rather than re-sending what the operator typed against a timeline that is no longer
  there.

  The field is checked locally only for the two things the browser can decide on its own — that
  it is JSON at all, and that it is a list. A row that is a list of strings, a start that is a
  word, an end before its start: those are packet 08's refusals, and it answers them with its
  own message, which is shown unchanged.
*/

import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { formatElapsed } from "../editor/Editor";
import type { ProjectMatch } from "../editor/api";
import { type WindowsApi } from "./api";
import "./windows.css";

/** The eight fields a project file holds for one match, in the legacy order. */
const EXPORT_FIELDS = [
  "start",
  "end",
  "player1",
  "player2",
  "character1",
  "character2",
  "round_name",
  "notes",
] as const;

/** One row of the envelope, rendered as the file would write it. */
function exportRow(match: ProjectMatch): Record<string, unknown> {
  const row: Record<string, unknown> = {};
  for (const field of EXPORT_FIELDS) {
    row[field] = match[field];
  }
  return row;
}

/** The whole list as the legacy raw-JSON editor shows it: sorted by nothing, indented by two. */
export function documentFor(matches: ProjectMatch[]): string {
  return `${JSON.stringify(matches.map(exportRow), null, 2)}\n`;
}

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "match_json_failed",
    message: "The match list could not be read.",
    retryable: true,
  });
}

function isConflict(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409 && error.code === "revision_conflict";
}

/**
 * What the field holds, decided by the browser alone.
 *
 * Only the two shapes the server cannot be blamed for are refused here: something that is not
 * JSON, and something that parses but is not a list of objects. Everything past that is the
 * service's own refusal, shown in its own words.
 */
export function validate(text: string): string | null {
  if (text.trim() === "") {
    return "The editor is empty. An empty list would delete every match.";
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return "This is not valid JSON.";
  }
  if (!Array.isArray(parsed)) {
    return "The document has to be a list of matches.";
  }
  if (parsed.some((entry) => typeof entry !== "object" || entry === null || Array.isArray(entry))) {
    return "Every entry in the list has to be a match.";
  }
  return null;
}

/**
 * Copies the document, when the browser lets this window.
 *
 * `navigator.clipboard` is the only honest route — a synthetic selection and `execCommand` are
 * refused in a window that did not come from a user gesture — so a window without the API says
 * so and leaves the text selected for the operator to copy themselves.
 */
async function copyDocument(text: string, field: HTMLTextAreaElement | null): Promise<boolean> {
  const clipboard = navigator.clipboard;
  if (clipboard !== undefined && typeof clipboard.writeText === "function") {
    try {
      await clipboard.writeText(text);
      return true;
    } catch {
      // Fall through: the permission was refused, which is a normal answer.
    }
  }
  field?.focus();
  field?.select();
  return false;
}

export interface MatchJsonWindowProps {
  api: WindowsApi;
}

export function MatchJsonWindow({ api }: MatchJsonWindowProps) {
  const [matches, setMatches] = useState<ProjectMatch[]>([]);
  const [revision, setRevision] = useState<number | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [text, setText] = useState("");
  const [touched, setTouched] = useState(false);
  const [failure, setFailure] = useState<ApiError | null>(null);
  const [invalid, setInvalid] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const fieldRef = useRef<HTMLTextAreaElement | null>(null);

  /**
   * Reads the project, and decides what happens to the document on screen.
   *
   * A first read and a plain Refresh take the server's rows into the field. A reload asked for
   * from a conflict does not: the operator's document is their work, and packet 09's rule is that
   * a stale view is refused so the frontend can offer reload *or* reapply rather than silently
   * overwrite the other window. Keeping the text and moving the revision is what makes that
   * second Apply a deliberate write at the number the server is at now.
   */
  const load = useCallback(
    async (keepDraft: boolean) => {
      setBusy(true);
      setFailure(null);
      setConflict(false);
      try {
        const envelope = await api.project();
        setMatches(envelope.matches);
        setRevision(envelope.revision);
        if (!keepDraft) {
          setText(documentFor(envelope.matches));
          setTouched(false);
          setInvalid(null);
        }
        setLoaded(true);
      } catch (error) {
        setFailure(asApiError(error));
        setLoaded(true);
      } finally {
        setBusy(false);
      }
    },
    [api],
  );

  useEffect(() => {
    void load(false);
  }, [load]);

  const shown = useMemo(() => (touched ? text : documentFor(matches)), [matches, text, touched]);

  /** Replaces the whole list with what the field holds. */
  const apply = useCallback(async () => {
    if (revision === null || busy) {
      return;
    }
    const problem = validate(text);
    if (problem !== null) {
      setInvalid(problem);
      setNotice(null);
      return;
    }
    setInvalid(null);
    setBusy(true);
    setFailure(null);
    setConflict(false);
    setNotice(null);
    try {
      const envelope = await api.command(revision, "import_matches_json", { text });
      setMatches(envelope.matches);
      setRevision(envelope.revision);
      setText(documentFor(envelope.matches));
      setTouched(false);
      setNotice(`Imported ${envelope.matches.length} matches.`);
    } catch (error) {
      if (isConflict(error)) {
        setConflict(true);
      } else {
        setFailure(asApiError(error));
      }
    } finally {
      setBusy(false);
    }
  }, [api, busy, revision, text]);

  const copy = useCallback(async () => {
    const copied = await copyDocument(shown, fieldRef.current);
    setNotice(copied ? "The document is on the clipboard." : "Copy the selected text to take it out.");
    if (!copied) {
      setFailure(null);
    }
  }, [shown]);

  if (!loaded && failure === null) {
    return (
      <p className="window__body" role="status">
        Reading the project…
      </p>
    );
  }

  return (
    <div className="matchjson">
      <p className="status">
        <span className={failure === null ? "dot" : "dot off"} />
        {revision === null ? "No project is open." : `${matches.length} matches · revision ${revision}`}
      </p>
      {failure !== null && <ErrorNotice error={failure} heading="Match list" onRetry={() => void load(false)} />}
      {conflict && (
        <div className="card matchjson__conflict" role="alert">
          <h2 className="window__section">The project moved</h2>
          <p className="window__body">
            Another window edited this project since this document was read. Reloading brings the
            rows and the revision up to date and leaves this document exactly as it is, so Apply
            becomes a write against what the project holds now.
          </p>
          <div className="row">
            <button type="button" className="btn primary" onClick={() => void load(true)}>
              Reload
            </button>
          </div>
        </div>
      )}
      {invalid !== null && (
        <p className="matchjson__invalid" role="alert">
          {invalid}
        </p>
      )}
      {notice !== null && (
        <p className="window__notice" role="status">
          {notice}
        </p>
      )}
      <div className="tablewrap matchjson__table">
        <table>
          <thead>
            <tr>
              <th scope="col">#</th>
              <th scope="col">Start</th>
              <th scope="col">End</th>
              <th scope="col">Players</th>
              <th scope="col">Characters</th>
            </tr>
          </thead>
          <tbody>
            {matches.map((match, index) => (
              <tr key={match.match_id}>
                <td>{index + 1}</td>
                <td className="mono">{formatElapsed(match.start)}</td>
                <td className="mono">{match.end === null ? "—" : formatElapsed(match.end)}</td>
                <td>
                  {match.player1} vs {match.player2}
                </td>
                <td>
                  {match.character1} / {match.character2}
                </td>
              </tr>
            ))}
            {matches.length === 0 && (
              <tr>
                <td colSpan={5}>No matches in this project yet.</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <label className="sr-only" htmlFor="match-json-document">
        Match JSON
      </label>
      <textarea
        className="input mono matchjson__editor"
        id="match-json-document"
        spellCheck={false}
        ref={fieldRef}
        value={shown}
        onChange={(event: ChangeEvent<HTMLTextAreaElement>) => {
          setText(event.target.value);
          setTouched(true);
          setInvalid(null);
        }}
      />
      <div className="window__actions">
        <button type="button" className="btn ghost" disabled={busy} onClick={() => void load(false)}>
          Refresh
        </button>
        <span className="grow" />
        <button type="button" className="btn" disabled={busy} onClick={() => void copy()}>
          Copy JSON
        </button>
        <button
          type="button"
          className="btn primary"
          disabled={busy || revision === null || !touched}
          onClick={() => void apply()}
        >
          Apply JSON
        </button>
      </div>
    </div>
  );
}
