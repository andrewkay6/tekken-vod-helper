/** The Settings window: what is configured, and the ways to change it.

  The shape is `#settings` in `prototypes/desktop-mockups/mockups.html` — a section list down
  the left and one section of fields on the right — over the routes packets 18a and 20 already
  ship. Nothing here invents an endpoint: the controls are exactly what
  `GET /api/v1/integrations/credentials`, `GET/PUT /api/v1/integrations/obs/settings`,
  `POST /api/v1/integrations/obs/check` and the six integration writes can answer and change.
  A field whose route does not exist in this build is left out of the form rather than drawn as
  a control that would have to lie about saving something.

  **No stored value is ever shown.** The server answers credentials with three booleans and the
  OBS endpoint with host, port and `has_password` — deliberately, because a response is
  something a cache, a log and a screenshot all keep — so this screen has nothing to pre-fill
  and nowhere to leak it. Each secret is a password input that starts empty, and every write
  blanks the draft it just sent: the operator reads `Saved`, never a value.

  A window is not a mode, so this screen owns no navigation of the app's kinds, no banner and no
  mode switch; the frame in `App.tsx` draws its heading and `windows.ts` owns its title.
*/

import { useCallback, useEffect, useId, useRef, useState, type ChangeEvent, type ReactNode } from "react";

import { ApiError } from "../../api/client";
import { ErrorNotice } from "../../ErrorNotice";
import {
  type CredentialStatus,
  type ObsCheck,
  type ObsView,
  type WindowsApi,
  type YouTubeAuthorization,
} from "./api";
import "./windows.css";

/** The sections `#settings` lists. All three have routes in this build. */
type Section = "general" | "stream" | "youtube";

const SECTIONS: readonly { id: Section; label: string }[] = [
  { id: "general", label: "General" },
  { id: "stream", label: "Stream Visual Settings" },
  { id: "youtube", label: "YouTube" },
];

/** The two documents this screen reads, each allowed to fail on its own. */
interface Loaded {
  status: CredentialStatus | null;
  statusError: ApiError | null;
  obs: ObsView | null;
  obsError: ApiError | null;
}

const EMPTY: Loaded = { status: null, statusError: null, obs: null, obsError: null };

function asApiError(error: unknown): ApiError {
  if (error instanceof ApiError) {
    return error;
  }
  return new ApiError({
    status: 0,
    code: "settings_failed",
    message: "The settings could not be read.",
    retryable: true,
  });
}

/** A refusal this screen can name better than the server can, because nothing was sent. */
function localFailure(code: string, message: string): ApiError {
  return new ApiError({ status: 422, code, message, retryable: false });
}

/** Where a stored value would have been painted: a tick, and nothing else. */
function SavedPill({ set, label }: { set: boolean; label: string }) {
  return <span className={set ? "pill ok" : "pill"}>{set ? `${label}: Saved` : `${label}: Not set`}</span>;
}

export interface SettingsWindowProps {
  api: WindowsApi;
}

export function SettingsWindow({ api }: SettingsWindowProps) {
  const [section, setSection] = useState<Section>("general");
  const [loaded, setLoaded] = useState<Loaded>(EMPTY);
  const [attempt, setAttempt] = useState(0);
  const [notice, setNotice] = useState<string | null>(null);
  const [failure, setFailure] = useState<ApiError | null>(null);
  const [busy, setBusy] = useState(false);

  const [token, setToken] = useState("");
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [clientJson, setClientJson] = useState("");
  const [redirectUrl, setRedirectUrl] = useState("");
  const [authorization, setAuthorization] = useState<YouTubeAuthorization | null>(null);
  const [host, setHost] = useState("");
  const [port, setPort] = useState("");
  const [password, setPassword] = useState("");
  const [clearPassword, setClearPassword] = useState(false);
  const [check, setCheck] = useState<ObsCheck | null>(null);

  const ids = useId();
  // The OBS writes carry the revision the last OBS answer named, not the one this page
  // opened on, so a save made from this window never re-uses a retired number.
  const obsRevision = useRef<number | null>(null);

  useEffect(() => {
    let active = true;
    void api
      .credentials()
      .then((status) => {
        if (active) {
          setLoaded((held) => ({ ...held, status, statusError: null }));
        }
      })
      .catch((error: unknown) => {
        if (active) {
          setLoaded((held) => ({ ...held, status: null, statusError: asApiError(error) }));
        }
      });
    void api
      .obsSettings()
      .then((obs) => {
        if (!active) {
          return;
        }
        obsRevision.current = obs.revision;
        setHost(obs.obs.host);
        setPort(String(obs.obs.port));
        setLoaded((held) => ({ ...held, obs, obsError: null }));
      })
      .catch((error: unknown) => {
        if (active) {
          setLoaded((held) => ({ ...held, obs: null, obsError: asApiError(error) }));
        }
      });
    return () => {
      active = false;
    };
  }, [api, attempt]);

  /**
   * One write, answered by what the server says is now configured.
   *
   * Every integration mutation answers the whole credential status and every OBS mutation the
   * whole endpoint, so this adopts the answer instead of editing a remembered copy — and the
   * sentence it shows is the caller's, because "saved" and "cleared" are different facts.
   */
  const write = useCallback(
    async (message: string, call: () => Promise<CredentialStatus | ObsView>): Promise<boolean> => {
      setBusy(true);
      setFailure(null);
      setNotice(null);
      try {
        const answer = await call();
        if ("obs" in answer) {
          obsRevision.current = answer.revision;
          setHost(answer.obs.host);
          setPort(String(answer.obs.port));
          setLoaded((held) => ({ ...held, obs: answer, obsError: null }));
        } else {
          setLoaded((held) => ({ ...held, status: answer, statusError: null }));
        }
        setNotice(message);
        return true;
      } catch (error) {
        setFailure(asApiError(error));
        return false;
      } finally {
        setBusy(false);
      }
    },
    [],
  );

  const saveToken = useCallback(async () => {
    const sent = token;
    if (sent.trim() === "") {
      setFailure(localFailure("invalid_request", "Type a token before saving it."));
      return;
    }
    setToken("");
    await write("The start.gg token is saved.", () => api.saveStartggToken(sent));
  }, [api, token, write]);

  const clearToken = useCallback(async () => {
    setToken("");
    await write("The start.gg token is cleared.", () => api.deleteStartggToken());
  }, [api, write]);

  /** Sends the one shape the operator filled in: a downloaded file, or an id and a secret. */
  const saveClient = useCallback(async () => {
    const json = clientJson;
    const id = clientId;
    const secret = clientSecret;
    const hasJson = json.trim() !== "";
    const hasPair = id.trim() !== "" && secret.trim() !== "";
    if (!hasJson && !hasPair) {
      setFailure(
        localFailure("youtube_client_invalid", "Paste the client file, or fill in both halves."),
      );
      return;
    }
    setClientJson("");
    setClientId("");
    setClientSecret("");
    await write("The YouTube client is saved.", () =>
      api.saveYouTubeClient(hasJson ? { clientJson: json } : { clientId: id, clientSecret: secret }),
    );
  }, [api, clientJson, clientId, clientSecret, write]);

  /**
   * Starts one consent and shows the link, without opening a browser from this page.
   *
   * `open_system_browser` stays false: the server may be running where no desktop answers, and
   * a window that renders the link has already done the one thing opening a browser would have
   * done. The paste-back half is the flow that has to work here, because the browser this
   * link reaches may not be able to reach the server back.
   */
  const startAuthorization = useCallback(async () => {
    setBusy(true);
    setFailure(null);
    setNotice(null);
    try {
      setAuthorization(await api.startYouTubeAuthorization(false));
      setNotice("Open the link, then paste back the address the browser lands on.");
    } catch (error) {
      setFailure(asApiError(error));
    } finally {
      setBusy(false);
    }
  }, [api]);

  const completeAuthorization = useCallback(async () => {
    const pasted = redirectUrl;
    if (pasted.trim() === "") {
      setFailure(localFailure("invalid_request", "Paste the address the browser landed on."));
      return;
    }
    setRedirectUrl("");
    if (await write("YouTube is connected.", () => api.completeYouTubeAuthorization(pasted))) {
      setAuthorization(null);
    }
  }, [api, redirectUrl, write]);

  const revokeAuthorization = useCallback(async () => {
    setAuthorization(null);
    setRedirectUrl("");
    await write("The YouTube authorization is revoked.", () => api.revokeYouTubeAuthorization());
  }, [api, write]);

  /**
   * Writes the endpoint, offering only what the operator touched.
   *
   * A blank password field means "keep what is saved" and is left out of the document; the
   * checkbox above it is the only way to say "clear it", which the route reads as an offered
   * empty password. That asymmetry is the server's, and this is the screen that has to honour
   * it — a form that re-typed a password on every host change would be how an operator loses
   * their own credential.
   */
  const saveObs = useCallback(async () => {
    const revision = obsRevision.current;
    if (revision === null) {
      return;
    }
    const number = Number(port);
    if (port.trim() !== "" && !Number.isFinite(number)) {
      setFailure(localFailure("invalid_request", "The port must be a number."));
      return;
    }
    const draft = {
      host,
      // A blank port is "keep what is saved"; only a typed number is offered.
      ...(port.trim() === "" ? {} : { port: number }),
      ...(clearPassword ? { password: "" } : password === "" ? {} : { password }),
    };
    setPassword("");
    setClearPassword(false);
    if (await write("The OBS endpoint is saved.", () => api.saveObsSettings(draft, revision))) {
      setCheck(null);
    }
  }, [api, clearPassword, host, password, port, write]);

  const testObs = useCallback(async () => {
    const revision = obsRevision.current;
    if (revision === null) {
      return;
    }
    setBusy(true);
    setFailure(null);
    // The check result is the current answer about this endpoint, so the line that said the
    // endpoint was saved has nothing left to contribute beside it.
    setNotice(null);
    try {
      setCheck(await api.checkObs(revision));
    } catch (error) {
      setCheck(null);
      setFailure(asApiError(error));
    } finally {
      setBusy(false);
    }
  }, [api]);

  const retry = useCallback(() => setAttempt((value) => value + 1), []);

  const status = loaded.status;
  const obs = loaded.obs;

  return (
    <div className="settings">
      <nav className="settings__nav" aria-label="Settings sections">
        {SECTIONS.map((entry) => (
          <button
            key={entry.id}
            type="button"
            className={
              entry.id === section
                ? "settings__nav__item settings__nav__item--current"
                : "settings__nav__item"
            }
            aria-current={entry.id === section ? "true" : undefined}
            onClick={() => {
              setSection(entry.id);
              setNotice(null);
              setFailure(null);
            }}
          >
            {entry.label}
          </button>
        ))}
      </nav>
      <div className="settings__panes">
        {loaded.statusError !== null && (
          <ErrorNotice error={loaded.statusError} heading="Credentials" onRetry={retry} />
        )}
        {failure !== null && <ErrorNotice error={failure} heading="Settings" onRetry={retry} />}
        {notice !== null && (
          <p className="settings__notice" role="status">
            {notice}
          </p>
        )}
        {status !== null && (
          <div className="settings__status">
            <SavedPill set={status.startgg_token} label="start.gg token" />
            <SavedPill set={status.youtube_client} label="YouTube client" />
            <SavedPill set={status.youtube_authorized} label="YouTube account" />
          </div>
        )}

        <WindowSection
          shown={section === "general"}
          label="General"
          heading="start.gg"
        >
          <div className="settings__field">
            <label className="l" htmlFor={`${ids}-token`}>
              API token
            </label>
            <input
              className="input"
              id={`${ids}-token`}
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={token}
              onChange={(event: ChangeEvent<HTMLInputElement>) => setToken(event.target.value)}
            />
          </div>
          <div className="row">
            <button type="button" className="btn primary" disabled={busy} onClick={() => void saveToken()}>
              Save token
            </button>
            <button
              type="button"
              className="btn ghost"
              disabled={busy || status?.startgg_token !== true}
              onClick={() => void clearToken()}
            >
              Clear
            </button>
          </div>
        </WindowSection>

        <WindowSection
          shown={section === "stream"}
          label="Stream Visual Settings"
          heading="OBS"
        >
          {loaded.obsError !== null && (
            <ErrorNotice error={loaded.obsError} heading="OBS endpoint" onRetry={retry} />
          )}
          {obs !== null && (
            <>
              <div className="settings__field">
                <label className="l" htmlFor={`${ids}-host`}>
                  Host
                </label>
                <input
                  className="input"
                  id={`${ids}-host`}
                  value={host}
                  onChange={(event: ChangeEvent<HTMLInputElement>) => setHost(event.target.value)}
                />
              </div>
              <div className="settings__field">
                <label className="l" htmlFor={`${ids}-port`}>
                  Port
                </label>
                <input
                  className="input"
                  id={`${ids}-port`}
                  inputMode="numeric"
                  value={port}
                  onChange={(event: ChangeEvent<HTMLInputElement>) => setPort(event.target.value)}
                />
              </div>
              <div className="settings__field">
                <label className="l" htmlFor={`${ids}-password`}>
                  Password
                </label>
                <input
                  className="input"
                  id={`${ids}-password`}
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  disabled={clearPassword}
                  value={password}
                  onChange={(event: ChangeEvent<HTMLInputElement>) => setPassword(event.target.value)}
                />
                <SavedPill set={obs.obs.has_password} label="Password" />
              </div>
              <label className="settings__check">
                <input
                  type="checkbox"
                  checked={clearPassword}
                  onChange={(event: ChangeEvent<HTMLInputElement>) => {
                    setClearPassword(event.target.checked);
                    if (event.target.checked) {
                      setPassword("");
                    }
                  }}
                />
                Clear the saved password
              </label>
              <div className="row">
                <button
                  type="button"
                  className="btn primary"
                  disabled={busy}
                  onClick={() => void saveObs()}
                >
                  Save endpoint
                </button>
                <button type="button" className="btn" disabled={busy} onClick={() => void testObs()}>
                  Test connection
                </button>
              </div>
              {check !== null && (
                <p className="status" role="status">
                  <span className={check.connected ? "dot" : "dot off"} />
                  {check.message}
                </p>
              )}
            </>
          )}
        </WindowSection>

        <WindowSection
          shown={section === "youtube"}
          label="YouTube"
          heading="Google OAuth client"
        >
          <div className="settings__field settings__field--stack">
            <label className="l" htmlFor={`${ids}-clientjson`}>
              client_secret.json
            </label>
            <textarea
              className="input"
              id={`${ids}-clientjson`}
              rows={4}
              spellCheck={false}
              value={clientJson}
              onChange={(event: ChangeEvent<HTMLTextAreaElement>) => setClientJson(event.target.value)}
            />
          </div>
          <div className="settings__field">
            <label className="l" htmlFor={`${ids}-clientid`}>
              Client id
            </label>
            <input
              className="input"
              id={`${ids}-clientid`}
              autoComplete="off"
              spellCheck={false}
              value={clientId}
              onChange={(event: ChangeEvent<HTMLInputElement>) => setClientId(event.target.value)}
            />
          </div>
          <div className="settings__field">
            <label className="l" htmlFor={`${ids}-clientsecret`}>
              Client secret
            </label>
            <input
              className="input"
              id={`${ids}-clientsecret`}
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={clientSecret}
              onChange={(event: ChangeEvent<HTMLInputElement>) => setClientSecret(event.target.value)}
            />
          </div>
          <div className="row">
            <button type="button" className="btn primary" disabled={busy} onClick={() => void saveClient()}>
              Save client
            </button>
          </div>
          <h2 className="window__section">Sign in</h2>
          <div className="row">
            <button type="button" className="btn" disabled={busy} onClick={() => void startAuthorization()}>
              Start sign-in
            </button>
            <button
              type="button"
              className="btn danger"
              disabled={busy || status?.youtube_authorized !== true}
              onClick={() => void revokeAuthorization()}
            >
              Revoke
            </button>
          </div>
          {authorization !== null && (
            <div className="settings__field settings__field--stack">
              <label className="l" htmlFor={`${ids}-authurl`}>
                Sign-in link
              </label>
              <input
                className="input mono"
                id={`${ids}-authurl`}
                readOnly
                value={authorization.authorization_url}
              />
            </div>
          )}
          <div className="settings__field settings__field--stack">
            <label className="l" htmlFor={`${ids}-redirect`}>
              Address the browser landed on
            </label>
            <input
              className="input"
              id={`${ids}-redirect`}
              spellCheck={false}
              value={redirectUrl}
              onChange={(event: ChangeEvent<HTMLInputElement>) => setRedirectUrl(event.target.value)}
            />
          </div>
          <div className="row">
            <button
              type="button"
              className="btn primary"
              disabled={busy}
              onClick={() => void completeAuthorization()}
            >
              Complete sign-in
            </button>
          </div>
        </WindowSection>
      </div>
    </div>
  );
}

/**
 * One section of the mockup's right-hand column.
 *
 * Only the chosen section is mounted, so a query can never reach a control the operator is not
 * looking at and a browser cannot tab into it by accident. The field values themselves are safe
 * with that: they belong to this window's state and not to the section that happens to be drawn,
 * so a half-typed token survives a visit to the OBS pane and comes back untouched.
 *
 * The region takes its name from the pane the operator chose in the section list, which is also
 * the thing the nav marks current. One name, one attribute: a visible heading and an
 * `aria-labelledby` would have made the pane's own name unannouncable.
 */
function WindowSection({
  shown,
  label,
  heading,
  children,
}: {
  shown: boolean;
  label: string;
  heading: string;
  children: ReactNode;
}) {
  if (!shown) {
    return null;
  }
  return (
    <section className="card settings__section" aria-label={label}>
      <h2 className="window__section">{heading}</h2>
      {children}
    </section>
  );
}
