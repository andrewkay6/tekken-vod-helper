/** The Live screen's own view of the packet 18a overlay and OBS API.

  Every path here already exists on the server (`tekken_vod_helper/server/live_routes.py`) and
  every type mirrors a schema in `tekken_vod_helper/server/schemas.py` field for field, because
  this screen is a client of that contract and not a second opinion on it. Two consequences are
  worth naming. This module is the only place the Live screen learns a URL, so a test can
  substitute the whole API with a plain object and no test has to reach a socket. And no type
  this module reads carries an OBS password: the route answers with `has_password`, so a
  credential cannot reach the page even by accident.

  Failures are the packet 04 `ApiError` unchanged. The screen needs the status and the code —
  a `409 revision_conflict` is a reload and a `422 save_path_required` is an explanation — and
  `ApiClient` already carries both, so there is no mapping layer here to drift out of date.
*/

import type { HttpMethod } from "../../api/client";

/** The part of `ApiClient` this module needs; a test may hand it anything shaped alike. */
export interface LiveRequestClient {
  request<T>(method: HttpMethod, path: string, body?: unknown): Promise<T>;
}

/** The routes, relative to `API_PREFIX`, exactly as packet 18a registered them. */
export const OVERLAY_PATH = "/overlay";
export const OVERLAY_START_PATH = `${OVERLAY_PATH}/start`;
export const OVERLAY_STOP_PATH = `${OVERLAY_PATH}/stop`;
export const OVERLAY_SWAP_PATH = `${OVERLAY_PATH}/swap`;
export const OVERLAY_RESET_SCORES_PATH = `${OVERLAY_PATH}/reset-scores`;
export const OVERLAY_CAPTURE_PATH = `${OVERLAY_PATH}/capture`;
export const OBS_SETTINGS_PATH = "/integrations/obs/settings";
export const OBS_CHECK_PATH = "/integrations/obs/check";

/** What the listener says about itself. `error` is a machine code, never the bind text. */
export interface OverlayStatusView {
  running: boolean;
  url: string | null;
  port: number;
  error: string | null;
}

/** The published scoreboard: the thirteen `OverlayState` fields, as the server writes them. */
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

/** `GET /overlay`: the listener, the snapshot, the two remembered characters, the revision. */
export interface OverlayView {
  status: OverlayStatusView;
  overlay: OverlayStateView;
  character1: string;
  character2: string;
  revision: number;
}

/** A scoreboard change, answered as the normalized snapshot the service published. */
export interface OverlayAppliedView {
  overlay: OverlayStateView;
  character1: string;
  character2: string;
  revision: number;
}

/** `POST /overlay/start` and `POST /overlay/stop`: what the listener is doing now. */
export interface OverlayLifecycleView {
  status: OverlayStatusView;
  revision: number;
}

/** The one match row a capture appended, with the runtime id the session minted for it. */
export interface CapturedMatchView {
  match_id: string;
  start: number;
  end: number | null;
  player1: string;
  player2: string;
  character1: string;
  character2: string;
  round_name: string;
  notes: string;
}

/** `POST /overlay/capture`: the row, which clock timed it, and what OBS said. */
export interface OverlayCapturedView {
  match: CapturedMatchView;
  source: string;
  obs_message: string;
  revision: number;
}

/** The OBS endpoint without the credential: presence is all a page is ever told. */
export interface ObsSettingsView {
  host: string;
  port: number;
  has_password: boolean;
}

export interface ObsView {
  obs: ObsSettingsView;
  revision: number;
}

/** What OBS answered, every string in it already redacted by the service. */
export interface ObsCheckView {
  connected: boolean;
  recording: boolean;
  paused: boolean;
  duration_seconds: number;
  timecode: string;
  message: string;
  revision: number;
}

/** One whole scoreboard snapshot. Scores stay text so the server owns their parsing. */
export interface OverlayApplyRequest {
  expected_revision: number;
  description: string;
  subtitle: string;
  p1name: string;
  p1country: string;
  p1score: number | string;
  p1team: string;
  p2name: string;
  p2country: string;
  p2score: number | string;
  p2team: string;
  font: string;
  accent_color: string;
  opacity: number | string;
  character1: string;
  character2: string;
}

/** The two sides trade places, and the characters have to cross with them. */
export interface OverlaySwapRequest {
  expected_revision: number;
  character1: string;
  character2: string;
}

export interface OverlayResetRequest {
  expected_revision: number;
}

/** `current_vod_time` is offered only by a screen holding a playhead; this one has none. */
export interface OverlayCaptureRequest {
  expected_revision: number;
  current_vod_time?: number | string | null;
  character1: string;
  character2: string;
}

/**
 * The OBS endpoint, field by field.
 *
 * An absent field keeps what the project holds. That is the whole password rule: leaving the
 * field blank sends no `password` key at all, so a saved credential survives a settings save,
 * and `""` is the one value that means "remove it" — offered only when the operator asked.
 */
export interface ObsUpdateRequest {
  expected_revision: number;
  host?: string;
  port?: number;
  password?: string;
}

export interface ObsCheckRequest {
  expected_revision: number;
}

/** Lifecycle calls take the revision and change no project, so the answer carries a status. */
export interface OverlayLifecycleRequest {
  expected_revision: number;
}

/** Everything the Overlay Control screen asks the server to do. */
export interface LiveApi {
  overlay(): Promise<OverlayView>;
  startOverlay(expectedRevision: number): Promise<OverlayLifecycleView>;
  stopOverlay(expectedRevision: number): Promise<OverlayLifecycleView>;
  applyOverlay(request: OverlayApplyRequest): Promise<OverlayAppliedView>;
  swapPlayers(request: OverlaySwapRequest): Promise<OverlayAppliedView>;
  resetScores(request: OverlayResetRequest): Promise<OverlayAppliedView>;
  captureMatch(request: OverlayCaptureRequest): Promise<OverlayCapturedView>;
  obsSettings(): Promise<ObsView>;
  saveObsSettings(request: ObsUpdateRequest): Promise<ObsView>;
  checkObs(request: ObsCheckRequest): Promise<ObsCheckView>;
}

/**
 * `LiveApi` over the real HTTP client.
 *
 * A write carries the revision it was built on, so the server refuses a stale view before it
 * interprets the command; a read needs no such argument. `CSRF_HEADER` and the JSON envelope are
 * `ApiClient`'s business, which is why nothing here mentions either.
 */
export class HttpLiveApi implements LiveApi {
  private readonly client: LiveRequestClient;

  constructor(client: LiveRequestClient) {
    this.client = client;
  }

  overlay(): Promise<OverlayView> {
    return this.client.request<OverlayView>("GET", OVERLAY_PATH);
  }

  startOverlay(expectedRevision: number): Promise<OverlayLifecycleView> {
    return this.client.request<OverlayLifecycleView>("POST", OVERLAY_START_PATH, {
      expected_revision: expectedRevision,
    });
  }

  stopOverlay(expectedRevision: number): Promise<OverlayLifecycleView> {
    return this.client.request<OverlayLifecycleView>("POST", OVERLAY_STOP_PATH, {
      expected_revision: expectedRevision,
    });
  }

  applyOverlay(request: OverlayApplyRequest): Promise<OverlayAppliedView> {
    return this.client.request<OverlayAppliedView>("PUT", OVERLAY_PATH, request);
  }

  swapPlayers(request: OverlaySwapRequest): Promise<OverlayAppliedView> {
    return this.client.request<OverlayAppliedView>("POST", OVERLAY_SWAP_PATH, request);
  }

  resetScores(request: OverlayResetRequest): Promise<OverlayAppliedView> {
    return this.client.request<OverlayAppliedView>("POST", OVERLAY_RESET_SCORES_PATH, request);
  }

  captureMatch(request: OverlayCaptureRequest): Promise<OverlayCapturedView> {
    return this.client.request<OverlayCapturedView>("POST", OVERLAY_CAPTURE_PATH, request);
  }

  obsSettings(): Promise<ObsView> {
    return this.client.request<ObsView>("GET", OBS_SETTINGS_PATH);
  }

  saveObsSettings(request: ObsUpdateRequest): Promise<ObsView> {
    return this.client.request<ObsView>("PUT", OBS_SETTINGS_PATH, defined(request));
  }

  checkObs(request: ObsCheckRequest): Promise<ObsCheckView> {
    return this.client.request<ObsCheckView>("POST", OBS_CHECK_PATH, request);
  }
}

/** The same object with its `undefined` keys removed, so nothing is offered by accident. */
function defined<T extends object>(value: T): Partial<T> {
  const kept: Record<string, unknown> = {};
  for (const [key, entry] of Object.entries(value)) {
    if (entry !== undefined) {
      kept[key] = entry;
    }
  }
  return kept as Partial<T>;
}
