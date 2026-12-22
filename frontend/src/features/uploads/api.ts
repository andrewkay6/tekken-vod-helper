/** The upload review API, as packet 21b's two screens see it (packets 21a, 19, 20 and 10).

  Every path here is one the server already answers and every type mirrors a schema in
  `tekken_vod_helper/server/schemas.py` field for field, for the reason packet 13a states for the
  editor's own module: this is a client of that contract and not a second opinion on it. Two
  consequences worth having in mind while reading the shapes below.

  **No field of any response is a secret or a location.** `UploadManifestView` names the manifest
  and the directory it lives in as base names; a thumbnail arrives as `thumbnail_name` beside
  `has_thumbnail`; `UploadYouTubeView` is two booleans, a provider kind and a video count. So no
  screen built over this module has a value to paint that it should not, and none has to redact
  one either. `UploadVideoStatusView.thumbnail_url` is the only address in here and it is the
  provider's own public one, which is why no component of this packet draws it: a build that may
  not reach the network may not ask a browser to either.

  **Only `submit` can put anything on YouTube.** Loading, refreshing the channel, matching,
  staging an edit, saving, reverting and previewing are all reads of local files or writes of
  local files; `submit` is the one call that queues the job whose worker holds the write client.
  That is why `submit` takes a `previewId` and no payload — 21a refuses a submission whose rows or
  revision moved after the confirmation was minted, so a screen cannot ask for a write it has not
  shown the operator.

  The row address `_defaults` is part of the contract rather than a convenience: a `PUT` to it
  changes the submission-wide visibility and playlist and no row, and row fields sent there are
  refused with `upload_defaults_address`. `setDefaults` is that address spelled once.

  The job half is imported, not restated: `GET /jobs/{id}` belongs to packet 10 and answers a
  `youtube_submit` job in the shape it answers every job in, so the record type and the path
  builder both come from packet 22b's module.
*/

import { HttpEditorApi, type EditorApi, type Grant, type RequestClient, type Root } from "../editor/api";
import { jobPath, type JobError, type JobState, type JobView } from "../detection/api";

export type { JobError, JobState, JobView };

/** The workspace address that owns no row: the submission-wide choices. */
export const DEFAULTS_ADDRESS = "_defaults";

/** The three visibilities the schema accepts, in the order a select should show them. */
export const VISIBILITIES = ["private", "unlisted", "public"] as const;

export type UploadVisibility = (typeof VISIBILITIES)[number];

/** Why a row cannot go out, in the vocabulary `blockers` and the refusals share. */
export type UploadBlocker =
  | "no_upload_id"
  | "no_matched_video"
  | "ambiguous_match"
  | "no_title";

/** `UploadVideoSnapshot`: what automatic matching knows about one channel video. */
export interface UploadVideoSnapshot {
  video_id: string;
  title: string;
  description: string;
  tags: string[] | string;
  privacy_status: string;
  upload_status: string;
  processing_status: string;
  published_at: string;
  channel_title: string;
  thumbnail_url: string;
  video_file: string;
}

/** `UploadManifestView`: the loaded manifest, named and never located. */
export interface UploadManifest {
  grant_id: string;
  name: string;
  export_name: string | null;
  upload_directory: string;
  entries: number;
  videos_provided: number;
}

/** `UploadPlaylistView`: one playlist, as a dropdown needs it. */
export interface UploadPlaylist {
  playlist_id: string;
  title: string;
}

/** `UploadYouTubeStatusView`: what the provider says about the matched video. */
export interface UploadVideoStatus {
  upload_status: string;
  processing_status: string;
  privacy_status: string;
  published_at: string;
  channel_title: string;
  thumbnail_url: string;
}

/** `UploadYouTubeView`: what this application may currently ask of YouTube. */
export interface UploadYouTube {
  client_configured: boolean;
  authorized: boolean;
  provider_kind: string;
  videos_loaded: boolean;
  video_count: number;
  playlists: UploadPlaylist[];
}

/** `UploadDefaultsView`: the submission-wide choices. */
export interface UploadDefaults {
  visibility: string | null;
  playlist_id: string | null;
  playlist_name: string | null;
}

/** `UploadMetadataView`: one view of one row's metadata, in the shape a send takes. */
export interface UploadMetadata {
  title: string;
  description: string;
  tags: string[];
  visibility: string;
  thumbnail_name: string | null;
  has_thumbnail: boolean;
  playlist_id: string | null;
  playlist_name: string | null;
}

/**
 * `UploadRowView`: how a row matched, what is staged, and what would be sent.
 *
 * `pending`, `saved`, `live` and `effective` are the four views the screen puts beside each
 * other; `pending` is the staged map, so its keys are whatever was staged (`title`,
 * `description`, `tags`, `privacy_status`, and `thumbnail_name` for a staged image) and it is
 * empty for a row nobody has edited. `addressable` says whether `upload_id` may be used in a
 * path at all, which a row the manifest never gave an export ID cannot.
 */
export interface UploadRow {
  upload_id: string;
  addressable: boolean;
  clip_name: string | null;
  folder_name: string | null;
  match_status: "matched" | "ambiguous" | "unmatched" | "unassigned";
  matched_video_id: string;
  saved_video_id: string;
  match_method: string;
  ambiguous: boolean;
  ambiguity_reason: string;
  ambiguity_detail: string;
  candidates: string[];
  dirty: boolean;
  saved_locally: boolean;
  reverted: boolean;
  pending: Record<string, unknown>;
  saved: UploadMetadata;
  live: UploadMetadata | null;
  effective: UploadMetadata;
  video: UploadVideoStatus | null;
  submittable: boolean;
  blockers: UploadBlocker[];
}

/** `UploadCountsView`: the arithmetic the header chips show. */
export interface UploadCounts {
  rows: number;
  matched: number;
  ambiguous: number;
  unmatched: number;
  dirty: number;
  submittable: number;
}

/** `UploadReviewView`: the whole review session, which both screens read from one call. */
export interface UploadReview {
  revision: number;
  loaded: boolean;
  manifest: UploadManifest | null;
  youtube: UploadYouTube;
  defaults: UploadDefaults;
  counts: UploadCounts;
  rows: UploadRow[];
}

/** `UploadSaveRowResult`: one row's local save, written or refused with the service's code. */
export interface UploadSaveRowResult {
  upload_id: string;
  saved: boolean;
  code: string;
  message: string;
}

/** `UploadMutationView`: the state a mutation produced, and the per-row save results. */
export interface UploadMutation {
  revision: number;
  counts: UploadCounts;
  rows: UploadRow[];
  results: UploadSaveRowResult[];
}

/** `UploadRevertView`: which rows were reverted and what is left staged. */
export interface UploadRevert {
  revision: number;
  reverted: string[];
  counts: UploadCounts;
  rows: UploadRow[];
}

/** `UploadPreviewRow`: one row exactly as a submission would send it. */
export interface UploadPreviewRow {
  upload_id: string;
  video_id: string;
  clip_name: string | null;
  title: string;
  description: string;
  tags: string[];
  visibility: string;
  thumbnail_name: string | null;
  has_thumbnail: boolean;
  playlist_id: string | null;
  playlist_name: string | null;
}

/** `UploadPreviewView`: the confirmation, the payload it binds, and its deadline. */
export interface UploadPreview {
  preview_id: string;
  revision: number;
  expires_at: number;
  payload_sha256: string;
  row_count: number;
  warnings: string[];
  rows: UploadPreviewRow[];
}

/** `UploadSubmissionStepView`: one outside call one row made. */
export interface UploadSubmissionStep {
  kind: "metadata" | "thumbnail" | "playlist";
  status: "succeeded" | "failed" | "uncertain" | "skipped" | "deduplicated";
  retryable: boolean;
  code: string;
  detail: string;
}

/** `UploadSubmissionRowView`: one row's outcome, and whether asking again is sensible. */
export interface UploadSubmissionRow {
  upload_id: string;
  video_id: string;
  title: string;
  status: "succeeded" | "failed" | "uncertain" | "not_started";
  retryable: boolean;
  code: string;
  detail: string;
  steps: UploadSubmissionStep[];
  thumbnail_name: string | null;
  playlist_id: string | null;
}

/** `UploadSubmissionCountsView`. */
export interface UploadSubmissionCounts {
  rows: number;
  succeeded: number;
  failed: number;
  uncertain: number;
  not_started: number;
  retryable: number;
}

/** `UploadSubmissionBasedOn`: what a submission was confirmed against. */
export interface UploadSubmissionBasedOn {
  revision: number;
  payload_sha256: string;
  manifest_name: string | null;
}

/** `UploadSubmissionResultView`: one job's per-row outcome, answered the same way always. */
export interface UploadSubmissionResult {
  job_id: string;
  state: JobState;
  status: "running" | "complete" | "partial" | "failed" | "cancelled" | "interrupted";
  based_on: UploadSubmissionBasedOn;
  counts: UploadSubmissionCounts;
  rows: UploadSubmissionRow[];
  error: JobError | null;
}

/** The submission-wide choices, as a write offers them. `null` clears, `undefined` abstains. */
export interface UploadDefaultsDraft {
  visibility?: UploadVisibility | null;
  playlistId?: string | null;
}

/** One row's staged edit. An omitted field is left alone by the server. */
export interface UploadRowDraft {
  expectedRevision: number;
  title?: string;
  description?: string;
  tags?: string[];
  visibility?: UploadVisibility;
  playlistId?: string;
  thumbnailChoice?: "keep" | "clear" | "export";
  thumbnailGrantId?: string;
  defaults?: UploadDefaultsDraft;
}

/** A save, a revert or a preview: a revision and the rows it is about, or all of them. */
export interface UploadSelectionDraft {
  expectedRevision: number;
  uploadIds?: string[];
}

/** `POST /uploads/load` options: a video list the caller holds, or a channel read. Not both. */
export interface UploadLoadOptions {
  videos?: UploadVideoSnapshot[];
  fetchVideos?: boolean;
}

/** `POST /uploads/videos` options. */
export interface UploadVideosOptions {
  maxResults?: number;
  includePlaylists?: boolean;
}

/** Everything the two screens ask the server to do. */
export interface UploadsApi extends Pick<EditorApi, "roots" | "grant"> {
  review(): Promise<UploadReview>;
  load(grantId: string, options?: UploadLoadOptions): Promise<UploadReview>;
  loadVideos(options?: UploadVideosOptions): Promise<UploadReview>;
  match(uploadId: string, expectedRevision: number, videoId?: string | null): Promise<UploadMutation>;
  editRow(uploadId: string, draft: UploadRowDraft): Promise<UploadMutation>;
  setDefaults(expectedRevision: number, draft: UploadDefaultsDraft): Promise<UploadMutation>;
  save(draft: UploadSelectionDraft): Promise<UploadMutation>;
  revert(draft: UploadSelectionDraft): Promise<UploadRevert>;
  preview(draft: UploadSelectionDraft): Promise<UploadPreview>;
  submit(previewId: string, expectedRevision: number): Promise<JobView>;
  submissionResult(jobId: string): Promise<UploadSubmissionResult>;
  job(jobId: string): Promise<JobView>;
}

/**
 * `UploadsApi` over the real HTTP client.
 *
 * Every mutation names the revision it was built on, which is how 21a refuses a stale one before
 * it interprets the body, and every optional key is dropped rather than sent as `undefined`:
 * an omitted field means "leave it alone" here, and `null` where a string belongs is a 422. The
 * two exceptions are deliberate — `playlist_id: ""` clears a row's playlist and `video_id: ""`
 * clears a pairing, so an empty string is sent as the empty string.
 */
export class HttpUploadsApi implements UploadsApi {
  private readonly client: RequestClient;
  private readonly editor: EditorApi;

  constructor(client: RequestClient) {
    this.client = client;
    this.editor = new HttpEditorApi(client);
  }

  roots(): Promise<Root[]> {
    return this.editor.roots();
  }

  grant(rootId: string, path: string): Promise<Grant> {
    return this.editor.grant(rootId, path);
  }

  review(): Promise<UploadReview> {
    return this.client.request<UploadReview>("GET", "/uploads");
  }

  load(grantId: string, options: UploadLoadOptions = {}): Promise<UploadReview> {
    return this.client.request<UploadReview>("POST", "/uploads/load", {
      grant_id: grantId,
      ...defined({ videos: options.videos, fetch_videos: options.fetchVideos }),
    });
  }

  loadVideos(options: UploadVideosOptions = {}): Promise<UploadReview> {
    return this.client.request<UploadReview>(
      "POST",
      "/uploads/videos",
      defined({ max_results: options.maxResults, include_playlists: options.includePlaylists }),
    );
  }

  match(uploadId: string, expectedRevision: number, videoId?: string | null): Promise<UploadMutation> {
    return this.client.request<UploadMutation>(
      "POST",
      `/uploads/rows/${encodeURIComponent(uploadId)}/match`,
      { expected_revision: expectedRevision, video_id: videoId ?? "" },
    );
  }

  editRow(uploadId: string, draft: UploadRowDraft): Promise<UploadMutation> {
    return this.client.request<UploadMutation>(
      "PUT",
      `/uploads/rows/${encodeURIComponent(uploadId)}`,
      {
        expected_revision: draft.expectedRevision,
        ...defined({
          title: draft.title,
          description: draft.description,
          tags: draft.tags,
          visibility: draft.visibility,
          playlist_id: draft.playlistId,
          thumbnail_choice: draft.thumbnailChoice,
          thumbnail_grant_id: draft.thumbnailGrantId,
        }),
        ...(draft.defaults === undefined
          ? {}
          : {
              defaults: defined({
                visibility: draft.defaults.visibility,
                playlist_id: draft.defaults.playlistId,
              }),
            }),
      },
    );
  }

  setDefaults(expectedRevision: number, draft: UploadDefaultsDraft): Promise<UploadMutation> {
    return this.editRow(DEFAULTS_ADDRESS, { expectedRevision, defaults: draft });
  }

  save(draft: UploadSelectionDraft): Promise<UploadMutation> {
    return this.client.request<UploadMutation>("POST", "/uploads/save", body(draft));
  }

  revert(draft: UploadSelectionDraft): Promise<UploadRevert> {
    return this.client.request<UploadRevert>("POST", "/uploads/revert", body(draft));
  }

  preview(draft: UploadSelectionDraft): Promise<UploadPreview> {
    return this.client.request<UploadPreview>("POST", "/uploads/preview", body(draft));
  }

  submit(previewId: string, expectedRevision: number): Promise<JobView> {
    return this.client.request<JobView>("POST", "/uploads/submit", {
      preview_id: previewId,
      expected_revision: expectedRevision,
    });
  }

  submissionResult(jobId: string): Promise<UploadSubmissionResult> {
    return this.client.request<UploadSubmissionResult>(
      "GET",
      `/uploads/jobs/${encodeURIComponent(jobId)}/result`,
    );
  }

  job(jobId: string): Promise<JobView> {
    return this.client.request<JobView>("GET", jobPath(jobId));
  }
}

function body(draft: UploadSelectionDraft): Record<string, unknown> {
  return {
    expected_revision: draft.expectedRevision,
    ...defined({ upload_ids: draft.uploadIds }),
  };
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

/** Every code of these routes that a screen has an answer for, in one place. */
export const UPLOAD_CODES = {
  notLoaded: "upload_not_loaded",
  notConnected: "youtube_not_connected",
  revisionConflict: "revision_conflict",
  previewNotFound: "preview_not_found",
  previewExpired: "preview_expired",
  previewConsumed: "preview_consumed",
  previewStale: "preview_stale",
  previewEmpty: "upload_preview_empty",
  rowNotSubmittable: "upload_row_not_submittable",
  rowNotFound: "row_not_found",
  ambiguousMatch: "ambiguous_match",
  jobConflict: "job_conflict",
  snapshotTooLarge: "upload_snapshot_too_large",
  grantNotDirectory: "upload_grant_not_directory",
  thumbnailConflict: "upload_thumbnail_conflict",
  videoSourceConflict: "upload_video_source_conflict",
  defaultsAddress: "upload_defaults_address",
  editEmpty: "upload_edit_empty",
} as const;

/** The preview refusals that mean "this confirmation is not the payload any more".
  Each of them is answered by re-previewing, never by submitting the same handle again. */
export function previewIsStale(code: string): boolean {
  return (
    code === UPLOAD_CODES.previewStale ||
    code === UPLOAD_CODES.previewExpired ||
    code === UPLOAD_CODES.previewConsumed ||
    code === UPLOAD_CODES.previewNotFound ||
    code === UPLOAD_CODES.revisionConflict
  );
}
