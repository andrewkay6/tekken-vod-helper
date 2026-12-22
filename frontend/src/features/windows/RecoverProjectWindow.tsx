/** The Recover Project window: one question, and the three ways to answer it.

  `#recover` is the smallest approved window — 520 by 210, a sentence, a line of detail and
  three buttons — and it is the only one of the four whose whole subject is a fact the server
  already knows. `GET /api/v1/project` answers `recovery.available` and
  `recovery.dismissed_copy`, and `POST /api/v1/project/recovery` is the one route that acts on
  them, so this screen adds no state of its own beyond the answer it just got.

  **The copy's details are not this API's to tell.** A recovery copy is a project file, and a
  project file names recording directories on the machine the server runs on, so packet 09
  answers presence for paths and never a value. The mockup's line naming a file and a time
  therefore becomes the honest version of itself here: how many matches the open project holds
  and which revision it is at, which is what an operator needs in order to decide whether the
  copy is worth more than the work in front of them.

  The three buttons carry the mockup's words, and they are the contract's three actions:
  `Load` accepts the copy, `Delete` removes it, and `Skip` leaves it on disk but stops this
  project from asking again. A prompt opened against a view that has since moved is refused by
  the revision it was drawn at, so the write carries that revision rather than none.
*/

import { useCallback, useEffect, useState } from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import { type WindowsApi } from "./api";
import type { ProjectEnvelope } from "../editor/api";
import "./windows.css";

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "recovery_failed",
    message: "The recovery status could not be read.",
    retryable: true,
  });
}

export interface RecoverProjectWindowProps {
  api: WindowsApi;
}

export function RecoverProjectWindow({ api }: RecoverProjectWindowProps) {
  const [envelope, setEnvelope] = useState<ProjectEnvelope | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [failure, setFailure] = useState<ApiError | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    setBusy(true);
    setFailure(null);
    try {
      setEnvelope(await api.project());
      setLoaded(true);
    } catch (error) {
      setFailure(asApiError(error));
      setLoaded(true);
    } finally {
      setBusy(false);
    }
  }, [api]);

  useEffect(() => {
    void load();
  }, [load]);

  /** One of the three answers, adopted from the envelope the server replies with. */
  const act = useCallback(
    async (message: string, action: "accept" | "dismiss" | "delete") => {
      if (envelope === null || busy) {
        return;
      }
      setBusy(true);
      setFailure(null);
      setNotice(null);
      try {
        const next = await api.recovery(action, envelope.revision);
        setEnvelope(next);
        setNotice(message);
      } catch (error) {
        setFailure(asApiError(error));
      } finally {
        setBusy(false);
      }
    },
    [api, busy, envelope],
  );

  if (!loaded && failure === null) {
    return (
      <p className="window__body" role="status">
        Checking for a recovery copy…
      </p>
    );
  }

  const available = envelope?.recovery.available ?? false;
  const dismissed = envelope?.recovery.dismissed_copy ?? false;

  return (
    <div className="recover">
      <p className="recover__lead">
        {available
          ? "Unsaved work from a previous session was found"
          : "No pending recovery"}
      </p>
      <p className="muted recover__detail">
        {envelope === null
          ? "There is no project open to compare a copy with."
          : available
            ? `${envelope.matches.length} matches in the open project · revision ${envelope.revision}${dismissed ? " · this copy was skipped before" : ""}`
            : "This project has no recovery copy waiting."}
      </p>
      {failure !== null && <ErrorNotice error={failure} heading="Recovery" onRetry={() => void load()} />}
      {notice !== null && (
        <p className="window__notice" role="status">
          {notice}
        </p>
      )}
      <div className="grow" />
      <div className="window__actions">
        <button
          type="button"
          className="btn danger"
          disabled={busy || !available}
          onClick={() => void act("The recovery copy is deleted.", "delete")}
        >
          Delete
        </button>
        <span className="grow" />
        <button
          type="button"
          className="btn"
          disabled={busy || !available}
          onClick={() => void act("The recovery copy is left where it is.", "dismiss")}
        >
          Skip
        </button>
        <button
          type="button"
          className="btn primary"
          disabled={busy || !available}
          onClick={() => void act("The recovery copy is loaded.", "accept")}
        >
          Load
        </button>
      </div>
    </div>
  );
}
