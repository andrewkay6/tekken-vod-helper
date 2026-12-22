/** The detection and job API, as packet 22b's screen sees it (packets 22a and 10).

  Every path here is one the server already answers and every type mirrors a schema in
  `tekken_vod_helper/server/schemas.py` field for field, for the reason packet 13a states for
  the editor's own module: this is a client of that contract and not a second opinion on it.
  A field the frozen schema does not carry is therefore absent here — most visibly a proposed
  row has no `confidence` and no `match_id`, because a proposal has no address in the session
  and the pipeline reports its reasons as `review_flags` and `review_items`.

  Two shapes are worth reading before using them.

  `DetectionProposal` answers a running job and a finished one from the same route: `status` is
  `"running"` until the job is terminal, and then it is the run's own verdict. A screen may
  poll one endpoint and never has to guess whether a field exists yet.

  `apply` returns packet 09's whole project envelope rather than a receipt, so the caller
  adopts the revision it just moved to instead of re-reading it. `reject` and `proposal` return
  the proposal document, whose `decision` field is then what says an operator already answered.
*/

import type { HttpMethod } from "../../api/client";
import type { ProjectEnvelope } from "../editor/api";

/** The part of `ApiClient` this module needs; a test may hand it anything shaped alike. */
export interface RequestClient {
  request<T>(method: HttpMethod, path: string, body?: unknown): Promise<T>;
}

/** What the lane says a job is doing, in the six states packet 10 freezes. */
export type JobState = "queued" | "running" | "succeeded" | "failed" | "cancelled" | "interrupted";

/** The two states a job can still be asked to stop in. */
const LIVE_STATES: ReadonlySet<JobState> = new Set(["queued", "running"]);

/** Whether this job may still be polled or cancelled — a guard, because "not live" is the four
  states a screen has to talk about differently. */
export function jobIsLive(state: JobState): state is "queued" | "running" {
  return LIVE_STATES.has(state);
}

/** The three job routes packet 10 owns, in the one spelling every feature screen needs.

  They live here because packet 10 answers them for *every* kind of job: a detection run and an
  export run are watched, paged and stopped by the same three paths, and a second module that
  rebuilt the strings would be a second opinion on `encodeURIComponent` and on where the log's
  cursor belongs.
*/
export function jobPath(jobId: string): string {
  return `/jobs/${encodeURIComponent(jobId)}`;
}

export function jobLogPath(jobId: string, cursor: number, limit?: number): string {
  const query = new URLSearchParams({ cursor: String(cursor) });
  if (limit !== undefined) {
    query.set("limit", String(limit));
  }
  return `${jobPath(jobId)}/log?${query.toString()}`;
}

export function jobCancelPath(jobId: string): string {
  return `${jobPath(jobId)}/cancel`;
}

export interface JobProgress {
  phase: string | null;
  fraction: number | null;
}

export interface JobError {
  code: string;
  message: string;
}

/** `GET /api/v1/jobs/{job_id}`: the record, with no snapshot and no host path. */
export interface JobView {
  job_id: string;
  kind: string;
  state: JobState;
  snapshot_digest: string;
  snapshot_revision: number | null;
  progress: JobProgress;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  cancel_requested: boolean;
  error: JobError | null;
  artifacts: string[];
  log_count: number;
  log_truncated: boolean;
}

/** One page of a job's log, plus where to ask for the next one. */
export interface JobLogPage {
  lines: string[];
  next_cursor: number;
  truncated: boolean;
}

/** The run's own verdict, read off the proposal rather than the job record. */
export type ProposalStatus = "running" | "complete" | "incomplete" | "failed" | "cancelled";

/** One proposed row: `ProjectMatch` without the id the session has not minted yet. */
export interface ProposalMatch {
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
  review_flags: string[];
}

/** Which project, at which revision, this proposal was made against. */
export interface ProposalBasedOn {
  project_id: string;
  project_revision: number | null;
}

/** How a proposal came to be, in the fields a reviewer can act on. */
export interface ProposalProvenance {
  policy_hash: string | null;
  model: string | null;
  proposal_algorithm: string | null;
  counts: Record<string, unknown>;
  model_calls: number | null;
  refinement_status: string | null;
  source_name: string | null;
  created_at: number;
  finished_at: number | null;
}

/** Which run outputs exist. Names, never locations, and none of them fetchable. */
export interface ProposalArtifacts {
  run: boolean;
  review: boolean;
  predictions: boolean;
  project: boolean;
}

export interface ProposalDecision {
  decision: "applied" | "rejected";
  at: number | null;
}

/** `GET /api/v1/detection/{job_id}/proposal`: what this run would change. */
export interface DetectionProposal {
  job_id: string;
  state: JobState;
  status: ProposalStatus;
  based_on: ProposalBasedOn;
  matches: ProposalMatch[];
  review_items: Record<string, unknown>[];
  provenance: ProposalProvenance;
  artifacts: ProposalArtifacts;
  decision: ProposalDecision | null;
  error: JobError | null;
}

/** The ten budget and cache options `detect` already takes, as the API accepts them.

  Every key is optional and an absent key is the pipeline's own default, so a form that leaves
  a field alone must drop the key rather than send `null` — packet 22a answers an unknown key
  with a 422 naming it, and `null` where an integer belongs is the same refusal.
*/
export interface DetectionOptions {
  interval?: number;
  fine_step?: number;
  max_frames?: number;
  batch_size?: number;
  max_requests?: number;
  cache_fine?: boolean;
  max_cache_frames?: number;
  temporal?: boolean;
  adjudication_requests?: number;
  duration?: number;
}

/** Everything the Boundary review screen asks the server to do. */
export interface DetectionApi {
  submit(grantId: string, options?: DetectionOptions): Promise<JobView>;
  job(jobId: string): Promise<JobView>;
  log(jobId: string, cursor: number, limit?: number): Promise<JobLogPage>;
  cancel(jobId: string): Promise<JobView>;
  proposal(jobId: string): Promise<DetectionProposal>;
  apply(jobId: string, expectedRevision: number): Promise<ProjectEnvelope>;
  reject(jobId: string): Promise<DetectionProposal>;
}

/**
 * `DetectionApi` over the real HTTP client.
 *
 * Optional keys are dropped rather than sent as `undefined` for the editor's reason and
 * packet 22a's sharper one: `parse_options` reports every key the payload carries that is not
 * one of its ten, so an `adjudication_requests: undefined` that survived JSON as `null` would
 * be refused as a field nobody typed.
 */
export class HttpDetectionApi implements DetectionApi {
  private readonly client: RequestClient;

  constructor(client: RequestClient) {
    this.client = client;
  }

  submit(grantId: string, options?: DetectionOptions): Promise<JobView> {
    return this.client.request<JobView>(
      "POST",
      "/detection",
      defined({ grant_id: grantId, options: options === undefined ? undefined : defined(options) }),
    );
  }

  job(jobId: string): Promise<JobView> {
    return this.client.request<JobView>("GET", jobPath(jobId));
  }

  log(jobId: string, cursor: number, limit?: number): Promise<JobLogPage> {
    return this.client.request<JobLogPage>("GET", jobLogPath(jobId, cursor, limit));
  }

  cancel(jobId: string): Promise<JobView> {
    return this.client.request<JobView>("POST", jobCancelPath(jobId));
  }

  proposal(jobId: string): Promise<DetectionProposal> {
    return this.client.request<DetectionProposal>(
      "GET",
      `/detection/${encodeURIComponent(jobId)}/proposal`,
    );
  }

  apply(jobId: string, expectedRevision: number): Promise<ProjectEnvelope> {
    return this.client.request<ProjectEnvelope>(
      "POST",
      `/detection/${encodeURIComponent(jobId)}/apply`,
      { expected_revision: expectedRevision },
    );
  }

  reject(jobId: string): Promise<DetectionProposal> {
    return this.client.request<DetectionProposal>(
      "POST",
      `/detection/${encodeURIComponent(jobId)}/reject`,
    );
  }
}

/** The same object with its `undefined` keys removed, so nothing is offered by accident. */
function defined<T extends object>(value: T): Partial<T> {
  const kept: Partial<T> = {};
  for (const [key, entry] of Object.entries(value) as [keyof T, T[keyof T]][]) {
    if (entry !== undefined) {
      kept[key] = entry;
    }
  }
  return kept;
}
