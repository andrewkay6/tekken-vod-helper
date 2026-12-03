/** The export API, as packet 15b's screen sees it (packets 15a and 10).

  Every path here is one the server already answers and every type mirrors a schema in
  `tekken_vod_helper/server/schemas.py` field for field, for the reason packet 13a states for the
  editor's own module: this is a client of that contract and not a second opinion on it. A field the
  frozen schema does not carry is therefore absent here — most visibly a planned clip has no
  `match_id`, because an export is addressed by the 1-based row it came from and a runtime id is a
  fact about a workspace that no longer owns the job once it is submitted. And no field here is a
  path: `output_name` and `upload_directory` are base names, which is all packet 15a answers.

  The job half is imported rather than restated. `GET /jobs/{id}`, `GET /jobs/{id}/log` and
  `POST /jobs/{id}/cancel` belong to packet 10 and answer a job of kind `export` in exactly the shape
  they answer a detection run in, so the record type, the log page, the live-state guard and the three
  path builders all come from packet 22b's module.

  Two rules are worth reading before using the client.

  `submit` answers **202 with a job record, never a result**. The export is what the lane does later;
  what this call owns is the queueing. `GET /export/{job_id}/result` is the only route that says what
  was written, and 15a answers it for a queued, running or finished job in one shape.

  `output_dir_grant_id` is deliberately not sent. Omitted, the export root is the project's own
  output folder, which is what the desktop app has always cut into; naming another directory is a
  grant the picker packet 15a left as a follow-up would mint, and this packet offers no picker.
*/

import type {
  JobError,
  JobLogPage,
  JobState,
  JobView,
  RequestClient,
} from "../detection/api";
import { jobCancelPath, jobLogPath, jobPath } from "../detection/api";

export type { JobError, JobLogPage, JobState, JobView };

/** What the export route says a job did, over the lane's six states. */
export type ExportStatus = "running" | "complete" | "failed" | "cancelled" | "interrupted";

/** Why a stopped export is not finished, in the three words the schema allows. */
export type IncompleteReason = "cancelled" | "failed" | "interrupted";

/** `ExportOutputView`: where an export writes, as a response is allowed to say. */
export interface ExportOutput {
  has_output_dir: boolean;
  output_name: string | null;
  upload_directory: string;
}

/** `ExportPlannedClip`: one clip a dry run would write, by name and by bounds. */
export interface ExportPlannedClip {
  match_index: number;
  upload_id: string;
  folder_name: string;
  clip_name: string;
  thumbnail_name: string;
  metadata_name: string;
  title_name: string;
  description_name: string;
  youtube_metadata_name: string;
  start: number;
  end: number;
  duration: number;
}

/** `ExportWrittenClip`: a planned clip plus what the job actually left on disk. */
export interface ExportWrittenClip extends ExportPlannedClip {
  cut: boolean;
  metadata_written: boolean;
}

/** `ExportHeldClip`: a clip the plan refuses to cut, with the reasons it gives. */
export interface ExportHeldClip {
  match_index: number;
  start: number | null;
  end: number | null;
  reasons: string[];
  severity: string | null;
  review_kind: string | null;
}

/** `ExportSkippedClip`: a row the plan offered and no clip could be built for. */
export interface ExportSkippedClip {
  match_index: number;
  start: number | null;
  end: number | null;
  reason: string;
}

/** `ExportUnplacedInterval`: a stretch of the recording no clip claims. */
export interface ExportUnplacedInterval {
  start: number;
  end: number;
  seconds: number;
}

/** `ExportCounts`: the one arithmetic both the dry run and the outcome answer with. */
export interface ExportCounts {
  segments: number;
  clips_planned: number;
  clips_written: number;
  metadata_written: number;
  held: number;
  skipped: number;
  clip_seconds: number;
  unplaced_intervals: number;
  unplaced_seconds: number;
}

/** `ExportPlanView`: what an export would write, and what it would leave out. */
export interface ExportPlanView {
  project_id: string;
  revision: number;
  metadata_only: boolean;
  output: ExportOutput;
  counts: ExportCounts;
  planned: ExportPlannedClip[];
  held: ExportHeldClip[];
  skipped: ExportSkippedClip[];
  unplaced_play: ExportUnplacedInterval[];
  held_report: string;
}

/** `ExportBasedOn`: which project, at which revision, this export was submitted against. */
export interface ExportBasedOn {
  project_id: string;
  project_revision: number | null;
}

/** `ExportManifestView`: the summary of `_youtube_uploads/manifest.json`, without its paths. */
export interface ExportManifest {
  written: boolean;
  name: string;
  entries: number;
  held: number;
  unplaced_intervals: number;
}

/** `ExportIncompleteView`: the notice that an export stopped before it was through. */
export interface ExportIncomplete {
  incomplete: boolean;
  reason: IncompleteReason | null;
  detail: string | null;
  clips_not_started: number;
}

/** `ExportResultView`: one export job's outcome, answered the same way whatever it did. */
export interface ExportResultView {
  job_id: string;
  state: JobState;
  status: ExportStatus;
  metadata_only: boolean;
  based_on: ExportBasedOn;
  output: ExportOutput;
  counts: ExportCounts;
  clips: ExportWrittenClip[];
  held: ExportHeldClip[];
  skipped: ExportSkippedClip[];
  manifest: ExportManifest;
  incomplete: ExportIncomplete;
  error: JobError | null;
}

/** Everything the export screen asks the server to do. */
export interface ExportApi {
  plan(expectedRevision: number, metadataOnly: boolean): Promise<ExportPlanView>;
  submit(expectedRevision: number, metadataOnly: boolean): Promise<JobView>;
  result(jobId: string): Promise<ExportResultView>;
  job(jobId: string): Promise<JobView>;
  log(jobId: string, cursor: number, limit?: number): Promise<JobLogPage>;
  cancel(jobId: string): Promise<JobView>;
}

/**
 * `ExportApi` over the real HTTP client.
 *
 * Both POSTs carry the revision the operator was looking at and the flag that says which of the two
 * buttons they pressed: the dry run and the submission ask the same question of the same view, which
 * is what makes the confirmation and the export two reads of one plan rather than two plans. Neither
 * sends `output_dir_grant_id`, for the module-docstring reason.
 */
export class HttpExportApi implements ExportApi {
  private readonly client: RequestClient;

  constructor(client: RequestClient) {
    this.client = client;
  }

  plan(expectedRevision: number, metadataOnly: boolean): Promise<ExportPlanView> {
    return this.client.request<ExportPlanView>("POST", "/export/plan", {
      expected_revision: expectedRevision,
      metadata_only: metadataOnly,
    });
  }

  submit(expectedRevision: number, metadataOnly: boolean): Promise<JobView> {
    return this.client.request<JobView>("POST", "/export", {
      expected_revision: expectedRevision,
      metadata_only: metadataOnly,
    });
  }

  result(jobId: string): Promise<ExportResultView> {
    return this.client.request<ExportResultView>(
      "GET",
      `/export/${encodeURIComponent(jobId)}/result`,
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
}
