/** The editor's own view of the frozen project API (packets 03, 06 and 09).

  Every path here already exists on the server and every type mirrors a schema in
  `tekken_vod_helper/server/schemas.py` field for field, because the editor is a client of
  that contract and not a second opinion on it. One consequence is worth naming: this module
  is the only place the editor learns a URL, so a test can substitute the whole API with an
  object and no test has to reach a socket.

  Failures are the packet 04 `ApiError` unchanged. The editor needs the status and the code
  — a `409 revision_conflict` is a different screen from a refused edit — and `ApiClient`
  already carries both, so there is no mapping layer here to drift out of date.

  The playback-preparation family packet 12b added rides the same module: `preparePlayback`
  queues a preparation and `playbackState` reads it, both answered with the one state shape
  the family speaks, and cancellation is packet 10's jobs route — the path builders are
  imported from the detection module for the reason it states, because a second module that
  rebuilt those strings would be a second opinion on `encodeURIComponent`.
*/

import { API_PREFIX, type HttpMethod } from "../../api/client";
import { jobCancelPath, type JobError, type JobView } from "../detection/api";

/** The part of `ApiClient` this module needs; a test may hand it anything shaped alike. */
export interface RequestClient {
  request<T>(method: HttpMethod, path: string, body?: unknown): Promise<T>;
}

/** One shared folder, as packet 03 allows a browser to see it: an id and a label. */
export interface Root {
  root_id: string;
  label: string;
}

/** A file or directory the server agreed it may open, described without its path. */
export interface Grant {
  grant_id: string;
  name: string;
  kind: "file" | "directory";
  size: number | null;
}

/** The OBS endpoint, minus the credential: packet 09 answers presence, never the secret. */
export interface ProjectObs {
  host: string;
  port: number;
  has_password: boolean;
}

export interface ProjectStartgg {
  tournament_slug: string;
}

/** The working project as the API describes it.

  `paths` is a presence map, and it is the reason no screen here can show where a recording
  lives: the server never sends one.
*/
export interface ProjectStateView {
  event_name: string;
  description_boilerplate: string;
  reencode: boolean;
  duration: number;
  players: string[];
  characters: string[];
  player_characters: Record<string, string>;
  paths: Record<string, boolean>;
  overlay: Record<string, unknown>;
  obs: ProjectObs;
  startgg: ProjectStartgg;
}

/** One row of the timeline, addressed by the runtime id the server's session minted. */
export interface ProjectMatch {
  match_id: string;
  start: number;
  end: number | null;
  player1: string;
  player2: string;
  character1: string;
  character2: string;
  round_name: string;
  notes: string;
  has_recovery: boolean;
  has_review: boolean;
}

export interface ProjectRecovery {
  available: boolean;
  dismissed_copy: boolean;
}

/** The active project: what it holds, which revision it is at, and what it is missing. */
export interface ProjectEnvelope {
  project_id: string;
  revision: number;
  has_source_path: boolean;
  missing_media: string[];
  recovery: ProjectRecovery;
  state: ProjectStateView;
  matches: ProjectMatch[];
}

/** The four recovery actions packet 09 accepts. */
export type RecoveryAction = "accept" | "dismiss" | "delete" | "write";

/** The three strategies a ready preparation decided: the original file itself, a
  stream-copied remux, or a transcoded preview proxy. */
export type PlaybackStrategy = "direct" | "remux" | "proxy";

/** The playback family's own vocabulary over the lane's six states: `ready` is the only
  state that carries a playable URL, and there is no `interrupted` — a restart's orphans
  are reported as failures. */
export type PlaybackStatus =
  | "not_prepared"
  | "queued"
  | "running"
  | "ready"
  | "failed"
  | "cancelled";

/** `PlaybackSourceTimeMapping`: how preview seconds turn back into source seconds.

  `source_start_time` is the timestamp origin of the original recording and
  `artifact_origin` the origin of the playable file as measured from that file, so a
  preview mark at `p` names source time `p - artifact_origin + source_start_time`.
  `is_vfr` is the source's own variable-frame-rate verdict; the exact review frames
  always come from the original source.
*/
export interface PlaybackSourceTimeMapping {
  source_start_time: number;
  artifact_origin: number;
  is_vfr: boolean;
}

/** `PlaybackStateView`: one grant's prepared playback state, the same shape a submission
  and a read answer with. Nothing here is a filesystem location: the state is addressed by
  the grant id and the artifact by its cache key, and the explanation is the preparation's
  own reason in fixed, redacted text.
*/
export interface PlaybackStateView {
  grant_id: string;
  status: PlaybackStatus;
  strategy: PlaybackStrategy | null;
  explanation: string;
  playback_url: string | null;
  source_time_mapping: PlaybackSourceTimeMapping | null;
  job_id: string | null;
  error: JobError | null;
}

/** Everything the playback-preparation family asks of the server for one grant.

  `preparePlayback` queues a preparation and answers 202 with the state it started from —
  never with a result; a grant whose job is still queued or running is answered with that
  job, and a lane busy with other work answers 409 `job_conflict` naming it.
  `playbackState` reads the state at any moment. Cancellation is not this family's: it is
  packet 10's jobs route over the same record, so `cancelJob` is the lane's own cancel.
*/
export interface PlaybackApi {
  preparePlayback(grantId: string): Promise<PlaybackStateView>;
  playbackState(grantId: string): Promise<PlaybackStateView>;
  cancelJob(jobId: string): Promise<JobView>;
}

/** The eight commands the project API runs. */
export type EditorCommand =
  | "mark_start"
  | "set_start"
  | "set_end"
  | "update_details"
  | "swap_players"
  | "delete_match"
  | "import_matches_json"
  | "update_project_meta";

/** A command's arguments. An omitted key means "not offered"; `null` means "cleared". */
export interface CommandFields {
  match_id?: string;
  start?: number | string;
  end?: number | string | null;
  player1?: string | null;
  player2?: string | null;
  character1?: string | null;
  character2?: string | null;
  round_name?: string | null;
  notes?: string | null;
  text?: string;
  event_name?: string;
  duration?: number;
}

/** Everything the editor screen asks the server to do. */
export interface EditorApi {
  project(): Promise<ProjectEnvelope>;
  roots(): Promise<Root[]>;
  grant(rootId: string, path: string): Promise<Grant>;
  load(grantId: string): Promise<ProjectEnvelope>;
  save(expectedRevision: number, grantId?: string, allowReplace?: boolean): Promise<ProjectEnvelope>;
  recovery(action: RecoveryAction, expectedRevision?: number): Promise<ProjectEnvelope>;
  command(
    expectedRevision: number,
    command: EditorCommand,
    fields?: CommandFields,
  ): Promise<ProjectEnvelope>;
  mediaUrl(grantId: string): string;
  /**
   * The playback-preparation family, when the caller wires one.
   *
   * Optional for the reason packet 13b stated for the export controls: a caller that
   * wires no playback family gets a screen that prepares nothing and points no video at
   * anything, which is how a check replays the project contract alone. Every real build
   * wires one — `HttpEditorApi` always carries it — and then a granted recording is
   * prepared before the video element is pointed at anything, because the raw granted
   * file is what an MKV or an unsupported codec cannot play.
   */
  playback?: PlaybackApi;
}

/** The URL a `<video>` element is pointed at for one granted file. */
export function mediaUrl(grantId: string): string {
  return `${API_PREFIX}/media/${encodeURIComponent(grantId)}`;
}

/**
 * `EditorApi` over the real HTTP client.
 *
 * A write carries the revision it was built on, so the server can refuse a stale one before
 * it interprets the command; a read needs no such argument. Optional keys are dropped rather
 * than sent as `undefined`, because the server reads which fields a document carried to tell
 * "not offered" from "offered as empty".
 */
export class HttpEditorApi implements EditorApi {
  private readonly client: RequestClient;

  /** The playback-preparation family, over the same client and the same CSRF rule. */
  readonly playback: PlaybackApi;

  constructor(client: RequestClient) {
    this.client = client;
    this.playback = {
      preparePlayback: (grantId) =>
        this.client.request<PlaybackStateView>("POST", "/playback/prepare", {
          grant_id: grantId,
        }),
      playbackState: (grantId) =>
        this.client.request<PlaybackStateView>(
          "GET",
          `/playback/${encodeURIComponent(grantId)}`,
        ),
      cancelJob: (jobId) => this.client.request<JobView>("POST", jobCancelPath(jobId)),
    };
  }

  project(): Promise<ProjectEnvelope> {
    return this.client.request<ProjectEnvelope>("GET", "/project");
  }

  roots(): Promise<Root[]> {
    return this.client.request<Root[]>("GET", "/files/roots");
  }

  grant(rootId: string, path: string): Promise<Grant> {
    return this.client.request<Grant>("POST", "/files/grants", { root_id: rootId, path });
  }

  load(grantId: string): Promise<ProjectEnvelope> {
    return this.client.request<ProjectEnvelope>("POST", "/project/load", {
      grant_id: grantId,
    });
  }

  save(expectedRevision: number, grantId?: string, allowReplace?: boolean): Promise<ProjectEnvelope> {
    return this.client.request<ProjectEnvelope>(
      "POST",
      "/project/save",
      defined({ expected_revision: expectedRevision, grant_id: grantId, allow_replace: allowReplace }),
    );
  }

  recovery(action: RecoveryAction, expectedRevision?: number): Promise<ProjectEnvelope> {
    return this.client.request<ProjectEnvelope>(
      "POST",
      "/project/recovery",
      defined({ action, expected_revision: expectedRevision }),
    );
  }

  command(
    expectedRevision: number,
    command: EditorCommand,
    fields: CommandFields = {},
  ): Promise<ProjectEnvelope> {
    return this.client.request<ProjectEnvelope>("POST", "/project/commands", {
      expected_revision: expectedRevision,
      command,
      ...fields,
    });
  }

  mediaUrl(grantId: string): string {
    return mediaUrl(grantId);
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
