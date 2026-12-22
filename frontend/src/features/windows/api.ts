/** What the four utility windows ask of the frozen API (packets 09, 18a and 20).

  Every path here already exists on the server, and every type mirrors a schema in
  `tekken_vod_helper/server/schemas.py` field for field — the same promise
  `features/editor/api.ts` makes for the editor. These windows are clients of that
  contract and not a second opinion on it, which is why the three project calls are
  `EditorApi`'s own methods taken by `Pick` instead of restated: an import command or a
  recovery action cannot mean two things inside one application.

  Keeping the URLs in this one module is also what lets a test substitute the whole API
  with a plain object and never reach a socket. Failures stay packet 04's `ApiError`,
  because a window has to tell a `409 revision_conflict` from a refused edit, and
  `ApiClient` already carries the status and the code.

  Nothing here can read a secret back, because nothing on the server answers with one:
  `CredentialStatusView` is three booleans and a provider kind, and the OBS endpoint is
  answered as host, port and `has_password`. A settings screen therefore has no stored
  value to pre-fill, and no field of this module's could carry one into a render.
*/

import {
  HttpEditorApi,
  type CommandFields,
  type EditorApi,
  type EditorCommand,
  type ProjectEnvelope,
  type RecoveryAction,
  type RequestClient,
} from "../editor/api";

/** What is configured, as packet 20 answers it: three booleans and a provider kind. */
export interface CredentialStatus {
  provider_kind: string;
  startgg_token: boolean;
  youtube_client: boolean;
  youtube_authorized: boolean;
}

/** One consent this server just started: the link and the moment it stops working. */
export interface YouTubeAuthorization {
  authorization_url: string;
  expires_at: number;
}

/** The OBS endpoint, minus the credential, and the revision it was read at. */
export interface ObsSettings {
  host: string;
  port: number;
  has_password: boolean;
}

export interface ObsView {
  obs: ObsSettings;
  revision: number;
}

/** What OBS said about itself. `connected: false` is an answer, not a failure. */
export interface ObsCheck {
  connected: boolean;
  recording: boolean;
  paused: boolean;
  duration_seconds: number;
  timecode: string;
  message: string;
  revision: number;
}

/** A Google OAuth client, in exactly one of the two shapes the route accepts. */
export interface YouTubeClientDraft {
  clientId?: string;
  clientSecret?: string;
  clientJson?: string;
}

/** An OBS write. A field left out keeps what the project holds. */
export interface ObsDraft {
  host?: string;
  port?: number;
  /** `undefined` keeps the saved password, `""` clears it, a value replaces it. */
  password?: string;
}

/** Everything the Settings, Character Picker, Match JSON and Recover windows call. */
export interface WindowsApi extends Pick<EditorApi, "project" | "command" | "recovery"> {
  credentials(): Promise<CredentialStatus>;
  saveStartggToken(token: string): Promise<CredentialStatus>;
  deleteStartggToken(): Promise<CredentialStatus>;
  saveYouTubeClient(draft: YouTubeClientDraft): Promise<CredentialStatus>;
  startYouTubeAuthorization(openSystemBrowser: boolean): Promise<YouTubeAuthorization>;
  completeYouTubeAuthorization(redirectUrl: string): Promise<CredentialStatus>;
  revokeYouTubeAuthorization(): Promise<CredentialStatus>;
  obsSettings(): Promise<ObsView>;
  saveObsSettings(draft: ObsDraft, expectedRevision: number): Promise<ObsView>;
  checkObs(expectedRevision: number): Promise<ObsCheck>;
}

/**
 * `WindowsApi` over the real HTTP client.
 *
 * A write carries the revision it was built on so the server can refuse a stale one
 * before it interprets the command; a read needs no such argument. Optional keys are
 * dropped rather than sent as `undefined`, because the project routes read which fields
 * a document actually carried to tell "not offered" from "offered as empty" — the one
 * difference that decides whether an OBS password is kept or cleared.
 */
export class HttpWindowsApi implements WindowsApi {
  private readonly client: RequestClient;
  private readonly editor: EditorApi;

  constructor(client: RequestClient) {
    this.client = client;
    this.editor = new HttpEditorApi(client);
  }

  project(): Promise<ProjectEnvelope> {
    return this.editor.project();
  }

  command(
    expectedRevision: number,
    command: EditorCommand,
    fields?: CommandFields,
  ): Promise<ProjectEnvelope> {
    return this.editor.command(expectedRevision, command, fields);
  }

  recovery(action: RecoveryAction, expectedRevision?: number): Promise<ProjectEnvelope> {
    return this.editor.recovery(action, expectedRevision);
  }

  credentials(): Promise<CredentialStatus> {
    return this.client.request<CredentialStatus>("GET", "/integrations/credentials");
  }

  saveStartggToken(token: string): Promise<CredentialStatus> {
    return this.client.request<CredentialStatus>("PUT", "/integrations/startgg/token", { token });
  }

  deleteStartggToken(): Promise<CredentialStatus> {
    return this.client.request<CredentialStatus>("DELETE", "/integrations/startgg/token");
  }

  /** Sends one shape only: a document that carried both halves and a file is two
    different answers, and packet 20 refuses rather than guessing which one was meant. */
  saveYouTubeClient(draft: YouTubeClientDraft): Promise<CredentialStatus> {
    const body =
      draft.clientJson !== undefined && draft.clientJson !== ""
        ? { client_json: draft.clientJson }
        : defined({ client_id: draft.clientId, client_secret: draft.clientSecret });
    return this.client.request<CredentialStatus>("PUT", "/integrations/youtube/client", body);
  }

  startYouTubeAuthorization(openSystemBrowser: boolean): Promise<YouTubeAuthorization> {
    return this.client.request<YouTubeAuthorization>("POST", "/integrations/youtube/authorize", {
      open_system_browser: openSystemBrowser,
    });
  }

  completeYouTubeAuthorization(redirectUrl: string): Promise<CredentialStatus> {
    return this.client.request<CredentialStatus>(
      "POST",
      "/integrations/youtube/authorize/complete",
      { redirect_url: redirectUrl },
    );
  }

  revokeYouTubeAuthorization(): Promise<CredentialStatus> {
    return this.client.request<CredentialStatus>("DELETE", "/integrations/youtube/authorization");
  }

  obsSettings(): Promise<ObsView> {
    return this.client.request<ObsView>("GET", "/integrations/obs/settings");
  }

  saveObsSettings(draft: ObsDraft, expectedRevision: number): Promise<ObsView> {
    // `password` is kept out of `defined()` on purpose: an offered empty password is the
    // request's way of clearing the credential, and dropping it would silently keep it.
    const body: Record<string, unknown> = { expected_revision: expectedRevision };
    if (draft.host !== undefined) {
      body.host = draft.host;
    }
    if (draft.port !== undefined) {
      body.port = draft.port;
    }
    if (draft.password !== undefined) {
      body.password = draft.password;
    }
    return this.client.request<ObsView>("PUT", "/integrations/obs/settings", body);
  }

  checkObs(expectedRevision: number): Promise<ObsCheck> {
    return this.client.request<ObsCheck>("POST", "/integrations/obs/check", {
      expected_revision: expectedRevision,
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
