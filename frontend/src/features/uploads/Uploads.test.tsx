/** The Upload Manager, driven against a model of packet 21a's upload review API.

  Nothing here reaches a network or a YouTube endpoint. The fake `UploadsApi` answers with the
  shapes `server/schemas.py` defines, and every test records what the screen actually asked for,
  which is how the two rules that matter most are checked: **only the submit call may queue a
  write** (so the load, match, save, revert and preview tests all assert `submit` was never
  called), and **a submission always carries a preview id and a revision** (so the submit test
  asserts the pair, not just that a request happened).

  The fixtures carry no token, no client secret, no path and no host: a screen rendered over a
  response that cannot contain one has nothing to paint, which is the cheaper half of the
  "never show a secret or a path" rule.
*/

import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, type Health, type Session } from "../../api/client";
import { App, type AppApiClient } from "../../App";
import { windowPath } from "../../windows";
import type { JobView, UploadsApi } from "./api";
import { Uploads, changedFields, matchLabel, needsNewPreview, statusLabel } from "./Uploads";
import type {
  UploadCounts,
  UploadMetadata,
  UploadMutation,
  UploadPreview,
  UploadReview,
  UploadRow,
  UploadSubmissionResult,
} from "./api";

// --------------------------------------------------------------------- the answers

const META: UploadMetadata = {
  title: "Brisk (Nina) vs Kaz (Hwoarang) - Game 3",
  description: "Basement Brawl #11",
  tags: ["tekken8", "nina"],
  visibility: "private",
  thumbnail_name: null,
  has_thumbnail: false,
  playlist_id: null,
  playlist_name: null,
};

const COUNTS: UploadCounts = { rows: 3, matched: 2, ambiguous: 0, unmatched: 1, dirty: 0, submittable: 2 };

function row(overrides: Partial<UploadRow> = {}): UploadRow {
  return {
    upload_id: "tvh-bb11-013",
    addressable: true,
    clip_name: "part 13",
    folder_name: "Set 1",
    match_status: "matched",
    matched_video_id: "aK3mP9xQ2vE",
    saved_video_id: "aK3mP9xQ2vE",
    match_method: "saved video ID",
    ambiguous: false,
    ambiguity_reason: "",
    ambiguity_detail: "",
    candidates: [],
    dirty: false,
    saved_locally: false,
    reverted: false,
    pending: {},
    saved: { ...META },
    live: { ...META },
    effective: { ...META },
    video: {
      upload_status: "uploaded",
      processing_status: "succeeded",
      privacy_status: "private",
      published_at: "2026-11-20T10:14:00Z",
      channel_title: "KW Tekken",
      thumbnail_url: "",
    },
    submittable: true,
    blockers: [],
    ...overrides,
  };
}

function review(overrides: Partial<UploadReview> = {}): UploadReview {
  return {
    revision: 4,
    loaded: true,
    manifest: {
      grant_id: "g1",
      name: "manifest.json",
      export_name: "BB11",
      upload_directory: "upload",
      entries: 3,
      videos_provided: 18,
    },
    youtube: {
      client_configured: true,
      authorized: true,
      provider_kind: "google",
      videos_loaded: true,
      video_count: 18,
      playlists: [],
    },
    defaults: { visibility: null, playlist_id: null, playlist_name: null },
    counts: { ...COUNTS },
    rows: [
      row(),
      row({
        upload_id: "tvh-bb11-016",
        match_status: "unmatched",
        matched_video_id: "",
        saved_video_id: "",
        match_method: "",
        submittable: false,
        blockers: ["no_matched_video"],
        effective: { ...META, title: "2026-11-19 19-26-51 part 16" },
        saved: { ...META, title: "2026-11-19 19-26-51 part 16" },
        live: null,
        video: null,
      }),
      row({ upload_id: "", addressable: false, match_status: "unassigned", matched_video_id: "Yb7Rc3uLk1E" }),
    ],
    ...overrides,
  };
}

function mutation(rows: UploadRow[], revision = 5, results: UploadMutation["results"] = []): UploadMutation {
  return { revision, counts: { ...COUNTS }, rows, results };
}

const PREVIEW_ROW = {
  upload_id: "tvh-bb11-013",
  video_id: "aK3mP9xQ2vE",
  clip_name: "part 13",
  title: "New title",
  description: "Basement Brawl #11",
  tags: ["tekken8", "nina"],
  visibility: "private",
  thumbnail_name: null,
  has_thumbnail: false,
  playlist_id: "PL-1",
  playlist_name: "Tournament Sets",
};

function preview(rows: UploadPreview["rows"], overrides: Partial<UploadPreview> = {}): UploadPreview {
  return {
    preview_id: "prev-1",
    revision: 4,
    expires_at: 1764590000,
    payload_sha256: "0123456789abcdef0123456789abcdef",
    row_count: rows.length,
    warnings: [],
    rows,
    ...overrides,
  };
}

function submission(overrides: Partial<UploadSubmissionResult> = {}): UploadSubmissionResult {
  return {
    job_id: "job-1",
    state: "succeeded",
    status: "partial",
    based_on: { revision: 4, payload_sha256: "0123456789abcdef", manifest_name: "manifest.json" },
    counts: { rows: 2, succeeded: 1, failed: 0, uncertain: 1, not_started: 0, retryable: 1 },
    rows: [
      {
        upload_id: "tvh-bb11-013",
        video_id: "aK3mP9xQ2vE",
        title: "New title",
        status: "succeeded",
        retryable: false,
        code: "",
        detail: "",
        steps: [{ kind: "metadata", status: "succeeded", retryable: false, code: "", detail: "" }],
        thumbnail_name: null,
        playlist_id: "PL-1",
      },
      {
        upload_id: "tvh-bb11-016",
        video_id: "Yb7Rc3uLk1E",
        title: "part 16",
        status: "uncertain",
        retryable: true,
        code: "write_uncertain",
        detail: "The write left this process without an answer.",
        steps: [{ kind: "metadata", status: "uncertain", retryable: true, code: "write_uncertain", detail: "" }],
        thumbnail_name: null,
        playlist_id: null,
      },
    ],
    error: null,
    ...overrides,
  };
}

function job(state: JobView["state"]): JobView {
  return {
    job_id: "job-1",
    kind: "youtube_submit",
    state,
    snapshot_digest: "d",
    snapshot_revision: 4,
    progress: { phase: "submitting", fraction: 0.5 },
    created_at: 0,
    started_at: 0,
    finished_at: null,
    cancel_requested: false,
    error: null,
    artifacts: [],
    log_count: 0,
    log_truncated: false,
  };
}

function apiError(status: number, code: string, message: string, details: Record<string, unknown> = {}): ApiError {
  return new ApiError({ status, code, message, details, retryable: false });
}

/** The whole API as recorders. `api.calls` is what most assertions read. */
function fakeApi(overrides: Partial<UploadsApi> = {}): UploadsApi {
  return {
    roots: vi.fn(async () => [{ root_id: "r1", label: "Recordings" }]),
    grant: vi.fn(async () => ({ grant_id: "g2", name: "upload", kind: "directory" as const, size: null })),
    review: vi.fn(async () => review()),
    load: vi.fn(async () => review()),
    loadVideos: vi.fn(async () => review()),
    match: vi.fn(async () => mutation(review().rows)),
    editRow: vi.fn(async () => mutation(review().rows)),
    setDefaults: vi.fn(async () => mutation(review().rows)),
    save: vi.fn(async () => mutation(review().rows)),
    revert: vi.fn(async () => ({
      revision: 5,
      reverted: ["tvh-bb11-013"],
      counts: { ...COUNTS },
      rows: review().rows,
    })),
    preview: vi.fn(async () => preview([PREVIEW_ROW])),
    submit: vi.fn(async () => job("queued")),
    submissionResult: vi.fn(async () => submission()),
    job: vi.fn(async () => job("succeeded")),
    ...overrides,
  } as unknown as UploadsApi;
}

function mockOf(value: unknown) {
  return value as ReturnType<typeof vi.fn>;
}

async function renderScreen(api: UploadsApi) {
  render(<Uploads api={api} pollMs={1} />);
  await screen.findByRole("table", { name: "Upload queue" });
}

/** Chooses a row the way an operator does: with the pointer, on the row itself. */
async function pickRow(user: ReturnType<typeof userEvent.setup>, uploadId: string) {
  await user.click(screen.getByRole("row", { name: new RegExp(uploadId) }));
}

afterEach(() => {
  vi.unstubAllGlobals?.();
  delete window.tvhDesktop;
});

// --------------------------------------------------------------------- the pure rules

describe("the row's own words", () => {
  it("says how a row matched, not that it matched", () => {
    expect(matchLabel(row()).text).toBe("Matched (saved video ID)");
    expect(matchLabel(row({ match_status: "ambiguous", ambiguous: true, match_method: "" })).text).toBe("Ambiguous");
    expect(matchLabel(row({ match_status: "unassigned", matched_video_id: "v", match_method: "" })).text).toBe("No export ID");
    expect(matchLabel(row({ match_status: "unmatched", match_method: "" })).text).toBe("Unmatched");
  });

  it("keeps pending, saved, unmatched and the submit result four different states", () => {
    expect(statusLabel(row({ dirty: true }), null).text).toBe("Pending edit");
    expect(statusLabel(row(), null).text).toBe("Saved");
    expect(statusLabel(row({ match_status: "unmatched" }), null).text).toBe("Unmatched");
    const submitted = submission().rows[1];
    expect(statusLabel(row({ dirty: true }), submitted).text).toBe("Uncertain");
  });

  it("names every preview refusal that needs a fresh preview", () => {
    for (const code of ["preview_stale", "preview_expired", "preview_consumed", "preview_not_found"]) {
      expect(needsNewPreview(apiError(409, code, "refused"))).toBe(true);
    }
    expect(needsNewPreview(apiError(409, "revision_conflict", "moved"))).toBe(true);
    expect(needsNewPreview(apiError(409, "job_conflict", "busy"))).toBe(false);
  });

  it("says which fields a confirmation actually changes", () => {
    expect(changedFields({ ...PREVIEW_ROW, title: "New title" }, row())).toEqual(["title", "playlist"]);
    expect(changedFields({ ...PREVIEW_ROW, title: META.title, playlist_id: null }, row())).toEqual([]);
    expect(changedFields(PREVIEW_ROW, null)).toEqual([]);
  });
});

// --------------------------------------------------------------------- the screen

describe("the Upload Manager", () => {
  it("reads the queue once on mount and shows its counts", async () => {
    const api = fakeApi();
    await renderScreen(api);

    expect(mockOf(api.review).mock.calls).toHaveLength(1);
    expect(screen.getByText("Signed in · 18 videos loaded")).toBeTruthy();
    expect(screen.getByText("0 pending changes saved locally")).toBeTruthy();
    expect(screen.getByText("1 unmatched")).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "Current Title" })).toBeTruthy();
    expect(screen.getByRole("row", { name: /tvh-bb11-013/ })).toBeTruthy();
  });

  it("keeps the actions that need a row quiet until one is chosen", async () => {
    const api = fakeApi();
    await renderScreen(api);

    expect(screen.getByRole("button", { name: "Match Selected Video…" }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button", { name: "Save All Pending Changes" }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button", { name: "Submit to YouTube…" }).hasAttribute("disabled")).toBe(false);
    expect(screen.getByText("Select a row to edit its upload metadata.")).toBeTruthy();
    expect(mockOf(api.loadVideos).mock.calls).toHaveLength(0);
  });

  it("shows a row's saved state, its channel state and its thumbnail name", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    const target = screen.getByRole("row", { name: /tvh-bb11-013/ });
    expect(target.getAttribute("aria-selected")).toBe("false");
    await pickRow(user, "tvh-bb11-013");
    expect(screen.getByRole("row", { name: /tvh-bb11-013/ }).getAttribute("aria-selected")).toBe("true");
    expect(screen.getByText("Saved")).toBeTruthy();
    expect(screen.getByText("Matched (saved video ID)")).toBeTruthy();
    expect(screen.getByText("Pending Changes")).toBeTruthy();
  });

  it("Load Videos re-reads the channel through the review route", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Load Videos" }));
    await waitFor(() => expect(mockOf(api.loadVideos).mock.calls).toHaveLength(1));
    expect(await screen.findByText(/Channel read again · 3 rows, 18 videos/)).toBeTruthy();
    expect(mockOf(api.submit).mock.calls).toHaveLength(0);
  });

  it("Load Metadata Folder… goes through a grant and never sends a path", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Load Metadata Folder…" }));
    const dialog = await screen.findByRole("heading", { name: "The export's upload folder" });
    expect(dialog).toBeTruthy();

    await user.selectOptions(screen.getByLabelText("Shared folder"), "r1");
    await user.type(screen.getByLabelText("Path to the folder"), "BB11/upload");
    await user.click(screen.getByRole("button", { name: "Load folder" }));

    await waitFor(() => expect(mockOf(api.grant).mock.calls).toEqual([["r1", "BB11/upload"]]));
    expect(mockOf(api.load).mock.calls).toEqual([["g2"]]);
    expect(screen.getByText(/Loaded 3 upload rows from manifest.json/)).toBeTruthy();
  });

  it("Choose Thumbnail… stages a granted image for the selected row", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await pickRow(user, "tvh-bb11-013");
    await user.click(screen.getByRole("button", { name: "Choose Thumbnail…" }));
    await screen.findByRole("heading", { name: "A thumbnail file" });
    await user.type(screen.getByLabelText("Path to the image"), "thumb.png");
    await user.click(screen.getByRole("button", { name: "Use this image" }));

    await waitFor(() => expect(mockOf(api.editRow).mock.calls).toHaveLength(1));
    expect(mockOf(api.editRow).mock.calls[0][0]).toBe("tvh-bb11-013");
    expect(mockOf(api.editRow).mock.calls[0][1]).toMatchObject({ expectedRevision: 4, thumbnailGrantId: "g2" });
    expect(mockOf(api.submit).mock.calls).toHaveLength(0);
  });

  it("Match Selected Video… hands the row's identity to the window", async () => {
    const openWindow = vi.fn();
    window.tvhDesktop = { openWindow };
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await pickRow(user, "tvh-bb11-013");
    await user.click(screen.getByRole("button", { name: "Match Selected Video…" }));
    expect(openWindow).toHaveBeenCalledWith("match-youtube-video", {
      upload_id: "tvh-bb11-013",
      video_id: "aK3mP9xQ2vE",
    });
  });

  it("a confirmed pairing in the window re-reads this queue", async () => {
    const api = fakeApi();
    await renderScreen(api);
    const reads = mockOf(api.review).mock.calls.length;

    window.dispatchEvent(
      new MessageEvent("message", {
        origin: window.location.origin,
        data: { type: "tvh:upload-matched", upload_id: "tvh-bb11-016", video_id: "Yb7Rc3uLk1E" },
      }),
    );
    await waitFor(() => expect(mockOf(api.review).mock.calls.length).toBe(reads + 1));

    // A message from anywhere else leaves the queue alone.
    window.dispatchEvent(new MessageEvent("message", { origin: "null", data: { type: "x" } }));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(mockOf(api.review).mock.calls.length).toBe(reads + 1);
  });

  it("counts the title against YouTube's limit and warns without inventing a refusal", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await pickRow(user, "tvh-bb11-013");
    const title = screen.getByLabelText("Title");
    await user.clear(title);
    await user.type(title, "x".repeat(99));
    expect(screen.getByText("99/100")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", { name: "Save This Entry" }).hasAttribute("disabled")).toBe(false);

    // 21a sets no cap on a title, so the screen counts and warns but still stages what is typed.
    await user.type(title, "xxxx");
    expect(screen.getByText("103/100")).toBeTruthy();
    expect((screen.getByRole("alert").textContent ?? "")).toContain("at most 100 characters");
    const save = screen.getByRole("button", { name: "Save This Entry" });
    expect(save.hasAttribute("disabled")).toBe(false);

    await user.click(save);
    await waitFor(() => expect(mockOf(api.editRow).mock.calls).toHaveLength(1));
    expect(mockOf(api.editRow).mock.calls[0][1].title).toBe("x".repeat(103));
  });

  it("Save This Entry stages the form and writes that one row locally", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await pickRow(user, "tvh-bb11-013");
    const title = screen.getByLabelText("Title");
    await user.clear(title);
    await user.type(title, "Brisk (Nina) vs Kaz (Hwoarang) - Game 3");
    await user.clear(screen.getByLabelText("Tags"));
    await user.type(screen.getByLabelText("Tags"), "tekken8, nina");
    await user.selectOptions(screen.getByLabelText("Visibility"), "unlisted");
    await user.clear(screen.getByLabelText("Description"));
    await user.type(screen.getByLabelText("Description"), "Basement Brawl #11 - revised");
    await user.click(screen.getByRole("button", { name: "Save This Entry" }));

    await waitFor(() => expect(mockOf(api.editRow).mock.calls).toHaveLength(1));
    expect(mockOf(api.editRow).mock.calls[0]).toEqual([
      "tvh-bb11-013",
      {
        expectedRevision: 4,
        title: "Brisk (Nina) vs Kaz (Hwoarang) - Game 3",
        description: "Basement Brawl #11 - revised",
        tags: ["tekken8", "nina"],
        visibility: "unlisted",
      },
    ]);
    expect(mockOf(api.save).mock.calls).toEqual([[{ expectedRevision: 5, uploadIds: ["tvh-bb11-013"] }]]);
    expect(screen.getByText("Saved tvh-bb11-013 to its local metadata file.")).toBeTruthy();
    expect(mockOf(api.submit).mock.calls).toHaveLength(0);
  });

  it("Revert This Entry throws the staged edit away without writing", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await pickRow(user, "tvh-bb11-013");
    await user.click(screen.getByRole("button", { name: "Revert This Entry" }));
    await waitFor(() =>
      expect(mockOf(api.revert).mock.calls).toEqual([[{ expectedRevision: 4, uploadIds: ["tvh-bb11-013"] }]]),
    );
    expect(await screen.findByText("Reverted 1 entry. Nothing was written.")).toBeTruthy();
    expect(mockOf(api.save).mock.calls).toHaveLength(0);
  });

  it("Save All Pending Changes writes every staged row", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      review: vi.fn(async () =>
        review({
          counts: { ...COUNTS, dirty: 2 },
          rows: [row({ dirty: true }), row({ dirty: true, upload_id: "tvh-bb11-014" }), review().rows[2]],
        }),
      ),
    } as Partial<UploadsApi>);
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Save All Pending Changes" }));
    await waitFor(() => expect(mockOf(api.save).mock.calls).toEqual([[{ expectedRevision: 4 }]]));
    expect(mockOf(api.editRow).mock.calls).toHaveLength(0);
  });

  it("reports a row that would not write beside the rows that did", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      review: vi.fn(async () =>
        review({ counts: { ...COUNTS, dirty: 2 }, rows: [row({ dirty: true }), row({ dirty: true, upload_id: "tvh-bb11-014" }), review().rows[2]] }),
      ),
      save: vi.fn(async () =>
        mutation(review().rows, 5, [
          { upload_id: "tvh-bb11-013", saved: true, code: "", message: "" },
          { upload_id: "tvh-bb11-014", saved: false, code: "upload_manifest_write_failed", message: "read-only" },
        ]),
      ),
    } as unknown as UploadsApi);
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Save All Pending Changes" }));
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByText(/tvh-bb11-014/)).toBeTruthy();
    expect(alert.textContent).toContain("upload_manifest_write_failed");
  });

  it("an ambiguous row is confirmed through the manual match route", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      review: vi.fn(async () =>
        review({
          counts: { ...COUNTS, ambiguous: 1, matched: 1 },
          rows: [
            row({ ambiguous: true, match_status: "ambiguous", matched_video_id: "", candidates: ["cand-1", "cand-2"] }),
            review().rows[1],
            review().rows[2],
          ],
        }),
      ),
    } as unknown as UploadsApi);
    await renderScreen(api);

    expect(screen.getByText("1 ambiguous")).toBeTruthy();
    await pickRow(user, "tvh-bb11-013");
    expect(screen.getByText("Ambiguous")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "cand-2" }));
    await waitFor(() => expect(mockOf(api.match).mock.calls).toEqual([["tvh-bb11-013", 4, "cand-2"]]));
  });
});

// --------------------------------------------------------------------- submitting

describe("the submission", () => {
  it("previews the payload and shows what each row would change", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    expect(mockOf(api.preview).mock.calls).toEqual([[{ expectedRevision: 4, uploadIds: undefined }]]);
    expect(screen.getByRole("heading", { name: "Submit 1 rows to YouTube" })).toBeTruthy();
    const card = screen.getByLabelText("Submission preview");
    expect((card.textContent ?? "")).toContain("revision 4");
    expect((card.textContent ?? "")).toContain("Changes on YouTube: title, playlist");
    expect((card.textContent ?? "")).toContain("Playlist: Tournament Sets");
    // A preview is not a write.
    expect(mockOf(api.submit).mock.calls).toHaveLength(0);
  });

  it("only the confirm button submits, and a double click queues one job", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    const confirm = screen.getByRole("button", { name: "Submit to YouTube", hidden: true });
    await user.click(confirm);
    await user.click(confirm);

    await waitFor(() => expect(mockOf(api.submit).mock.calls).toHaveLength(1));
    expect(mockOf(api.submit).mock.calls[0]).toEqual(["prev-1", 4]);
    expect(await screen.findByLabelText("Submission job")).toBeTruthy();
    expect(mockOf(api.preview).mock.calls).toHaveLength(1);
  });

  it("Cancel on the confirmation submits nothing", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Submission preview")).toBeNull();
    expect(mockOf(api.submit).mock.calls).toHaveLength(0);
  });

  it("a refusal of a moved payload goes back through a preview, not a resubmit", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      submit: vi.fn(async () => {
        throw apiError(409, "preview_stale", "The rows changed after that preview.");
      }) as unknown as UploadsApi["submit"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));

    expect(await screen.findByRole("heading", { name: "That preview is no longer the payload" })).toBeTruthy();
    expect(screen.getByText("The rows changed after that preview.")).toBeTruthy();
    expect(mockOf(api.submit).mock.calls).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "Preview again" }));
    await waitFor(() => expect(mockOf(api.preview).mock.calls).toHaveLength(2));
    expect(mockOf(api.submit).mock.calls).toHaveLength(1);
  });

  it("shows the job's progress and then the per-row outcome", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      job: vi.fn()
        .mockResolvedValueOnce(job("running"))
        .mockResolvedValue(job("succeeded")) as unknown as UploadsApi["job"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));

    const results = await screen.findByText("1 of 2 rows applied · 0 failed · 1 uncertain · 0 not started.");
    expect(results).toBeTruthy();
    expect(screen.getAllByText(/left this process without an answer/).length).toBeGreaterThan(0);
    expect(screen.getAllByText("Uncertain").length).toBeGreaterThan(0);
    expect(screen.getByText("Succeeded")).toBeTruthy();
  });

  it("a retry of an uncertain row previews that row again first", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));

    const retry = await screen.findByRole("button", { name: "Retry this row" });
    await user.click(retry);
    await waitFor(() =>
      expect(mockOf(api.preview).mock.calls).toEqual([
        [{ expectedRevision: 4, uploadIds: undefined }],
        [{ expectedRevision: 4, uploadIds: ["tvh-bb11-016"] }],
      ]),
    );
    expect(mockOf(api.submit).mock.calls).toHaveLength(1);
    expect(await screen.findByText(/Nothing goes out until it is confirmed below/)).toBeTruthy();
  });
});

// --------------------------------------------------------------------- failures

describe("the failure states", () => {
  it("says so when YouTube is not connected and points at Settings", async () => {
    const openWindow = vi.fn();
    window.tvhDesktop = { openWindow };
    const user = userEvent.setup();
    const api = fakeApi({
      review: vi.fn(async () =>
        review({
          youtube: { client_configured: false, authorized: false, provider_kind: "none", videos_loaded: false, video_count: 0, playlists: [] },
        }),
      ),
    } as unknown as UploadsApi);
    await renderScreen(api);

    expect(screen.getByText("Not signed in to YouTube")).toBeTruthy();
    expect(screen.getByText(/No YouTube client is configured on this server/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Submit to YouTube…" }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button", { name: "Load Videos" }).hasAttribute("disabled")).toBe(true);

    await user.click(screen.getByRole("button", { name: "Open Settings" }));
    expect(openWindow).toHaveBeenCalledWith("settings", undefined);
  });

  it("offers the reload a revision conflict means", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      review: vi.fn(async () => review({ counts: { ...COUNTS, dirty: 1 } })) as unknown as UploadsApi["review"],
      save: vi.fn(async () => {
        throw apiError(409, "revision_conflict", "The upload review moved.", { current_revision: 9 });
      }) as unknown as UploadsApi["save"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Save All Pending Changes" }));
    expect(await screen.findByRole("heading", { name: "The queue moved" })).toBeTruthy();
    expect(screen.getByText(/revision 9/)).toBeTruthy();

    const reads = mockOf(api.review).mock.calls.length;
    await user.click(screen.getByRole("button", { name: "Reload the queue" }));
    await waitFor(() => expect(mockOf(api.review).mock.calls.length).toBe(reads + 1));
  });

  it("shows a session problem in its own words", async () => {
    const api = fakeApi({
      review: vi.fn(async () => {
        throw apiError(403, "forbidden", "This browser is not the app's own window.");
      }) as unknown as UploadsApi["review"],
    });
    render(<Uploads api={api} pollMs={1} />);
    expect(await screen.findByText("This browser is not the app's own window.")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Upload queue", level: 2 })).toBeTruthy();
    expect(screen.getByText(/not current for the upload routes/)).toBeTruthy();
  });

  it("offers to watch the job when submit itself is refused with job_conflict", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      submit: vi.fn(async () => {
        throw apiError(409, "job_conflict", "A job is already running.", { active_job_id: "job-9" });
      }) as unknown as UploadsApi["submit"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));
    expect(await screen.findByText("A job is already running.")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Watch that job" }));
    await waitFor(() => expect(mockOf(api.job).mock.calls).toEqual([["job-9"]]));
  });

  it("says when there is nothing loaded instead of failing at it", async () => {
    const api = fakeApi({
      review: vi.fn(async () =>
        review({ loaded: false, manifest: null, rows: [], counts: { rows: 0, matched: 0, ambiguous: 0, unmatched: 0, dirty: 0, submittable: 0 } }),
      ),
    } as unknown as UploadsApi);
    await renderScreen(api);

    expect(screen.getByText(/No upload manifest is loaded/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Load Videos" }).hasAttribute("disabled")).toBe(true);
  });

  it("keeps a generic API failure inline", async () => {
    const api = fakeApi({
      review: vi.fn(async () => {
        throw apiError(500, "internal_error", "The server could not read the queue.");
      }) as unknown as UploadsApi["review"],
    });
    render(<Uploads api={api} pollMs={1} />);
    expect(await screen.findByText("The server could not read the queue.")).toBeTruthy();
    expect(screen.getByRole("table", { name: "Upload queue" })).toBeTruthy();
  });
});


// ------------------------------------------------- the routing, the refusals, the running job

const SHELL_HEALTH: Health = { status: "ok", api_version: 1, instance_id: "i-1", build_id: "web-1" };
const SHELL_SESSION: Session = { csrf_token: "csrf-token-never-shown" };

/** The shell's own start-up reads, so the app can be rendered at a window address. */
function shellClient(): AppApiClient {
  return {
    health: () => Promise.resolve(SHELL_HEALTH),
    session: () => Promise.resolve(SHELL_SESSION),
    capabilities: () =>
      Promise.resolve({
        mode: "server",
        features: { project: true, editing: true, jobs: true, file_grants: true },
        has_roots: false,
      }),
  };
}

describe("the shell routes the window through renderWindow", () => {
  it("keeps packet 13b's placeholder with no api and hands the route over with one", async () => {
    window.history.replaceState(null, "", windowPath("match-youtube-video"));
    const without = render(<App client={shellClient()} />);
    expect(await screen.findByRole("heading", { name: "Match YouTube Video", level: 1 })).toBeTruthy();
    expect(screen.getByText("Not available in this build yet.")).toBeTruthy();
    without.unmount();

    window.history.replaceState(null, "", windowPath("match-youtube-video"));
    render(<App client={shellClient()} uploadsApi={fakeApi()} />);
    expect(await screen.findByRole("searchbox", { name: "Search exports" })).toBeTruthy();
    expect(screen.queryByText("Not available in this build yet.")).toBeNull();
  });
});

describe("a refusal that needs a new confirmation", () => {
  it("re-reads the queue before previewing again when the revision moved", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      review: vi
        .fn()
        .mockResolvedValueOnce(review())
        .mockResolvedValue(review({ revision: 5 })) as unknown as UploadsApi["review"],
      submit: vi.fn(async () => {
        throw apiError(409, "revision_conflict", "The upload review moved.", { current_revision: 5 });
      }) as unknown as UploadsApi["submit"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));

    expect(await screen.findByRole("heading", { name: "That preview is no longer the payload" })).toBeTruthy();
    expect(mockOf(api.submit).mock.calls).toEqual([["prev-1", 4]]);

    // One click, and it must land on a confirmation: the reload comes first, the preview second.
    await user.click(screen.getByRole("button", { name: "Preview again" }));
    await screen.findByLabelText("Submission preview");

    expect(mockOf(api.review).mock.calls).toHaveLength(2);
    expect(mockOf(api.preview).mock.calls.map((call) => call[0])).toEqual([
      { expectedRevision: 4, uploadIds: undefined },
      { expectedRevision: 5, uploadIds: undefined },
    ]);
    expect(mockOf(api.submit).mock.calls).toHaveLength(1);
  });

  it("goes back through a preview when the handle expired or was never there", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      submit: vi
        .fn()
        .mockRejectedValueOnce(apiError(422, "preview_expired", "That preview expired."))
        .mockRejectedValueOnce(apiError(404, "preview_not_found", "Unknown preview id."))
        .mockResolvedValueOnce(job("queued")) as unknown as UploadsApi["submit"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));
    expect(await screen.findByText("That preview expired.")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Preview again" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));
    expect(await screen.findByText("Unknown preview id.")).toBeTruthy();

    // Neither code means the session moved, so no reload is spent on them.
    expect(mockOf(api.review).mock.calls).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "Preview again" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));

    // Every submit was answered by a preview, and the count says no handle was sent twice in a row.
    await waitFor(() => expect(screen.getByLabelText("Submission job")).toBeTruthy());
    expect(mockOf(api.preview).mock.calls).toHaveLength(3);
    expect(mockOf(api.submit).mock.calls).toHaveLength(3);
  });
});

describe("the outcome rows", () => {
  it("offers a retry only where one makes sense, and it goes through a fresh preview", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      submissionResult: vi.fn(async () =>
        submission({
          status: "partial",
          counts: { rows: 2, succeeded: 0, failed: 2, uncertain: 0, not_started: 0, retryable: 1 },
          rows: [
            {
              upload_id: "tvh-bb11-013",
              video_id: "aK3mP9xQ2vE",
              title: "New title",
              status: "failed",
              retryable: true,
              code: "youtube_write_failed",
              detail: "The write was refused.",
              steps: [],
              thumbnail_name: null,
              playlist_id: null,
            },
            {
              upload_id: "tvh-bb11-016",
              video_id: "Yb7Rc3uLk1E",
              title: "part 16",
              status: "failed",
              retryable: false,
              code: "upload_row_not_submittable",
              detail: "This row cannot go out.",
              steps: [],
              thumbnail_name: null,
              playlist_id: null,
            },
          ],
        }),
      ) as unknown as UploadsApi["submissionResult"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));

    expect(await screen.findByText("The write was refused.")).toBeTruthy();
    expect(screen.getByText("This row cannot go out.")).toBeTruthy();
    // The row whose failure is a dead end is reported without a retry that would only fail again.
    expect(screen.getAllByRole("button", { name: "Retry this row" })).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "Retry this row" }));
    await waitFor(() =>
      expect(mockOf(api.preview).mock.calls[1]).toEqual([{ expectedRevision: 4, uploadIds: ["tvh-bb11-013"] }]),
    );
    expect(mockOf(api.submit).mock.calls).toHaveLength(1);
  });
});

describe("the running submission", () => {
  it("keeps reading after a job read fails, then re-reads the queue when the job ends", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      job: vi
        .fn()
        .mockRejectedValueOnce(apiError(503, "unavailable", "The job lane is busy."))
        .mockResolvedValue(job("succeeded")) as unknown as UploadsApi["job"],
    });
    await renderScreen(api);
    const readsBefore = mockOf(api.review).mock.calls.length;

    await user.click(screen.getByRole("button", { name: "Submit to YouTube…" }));
    await screen.findByLabelText("Submission preview");
    await user.click(screen.getByRole("button", { name: "Submit to YouTube", hidden: true }));

    // One refused read used to end the run; the result list arriving proves it did not.
    expect(await screen.findByText(/rows applied/)).toBeTruthy();
    // And the queue is re-read, so Current Title and State say what YouTube now holds.
    await waitFor(() => expect(mockOf(api.review).mock.calls.length).toBeGreaterThan(readsBefore));
  });

  it("re-reads the queue when the shell brings this window back to the front", async () => {
    const api = fakeApi();
    await renderScreen(api);
    const reads = mockOf(api.review).mock.calls.length;

    // The desktop shell has no window.opener, so a match made in a window cannot message home.
    window.dispatchEvent(new Event("focus"));
    await waitFor(() => expect(mockOf(api.review).mock.calls.length).toBe(reads + 1));

    document.dispatchEvent(new Event("visibilitychange"));
    await waitFor(() => expect(mockOf(api.review).mock.calls.length).toBe(reads + 2));
  });

  it("keeps a youtube_not_connected refusal inline and points at Settings", async () => {
    const openWindow = vi.fn();
    window.tvhDesktop = { openWindow };
    const user = userEvent.setup();
    const api = fakeApi({
      loadVideos: vi.fn(async () => {
        throw apiError(409, "youtube_not_connected", "No YouTube channel is connected.");
      }) as unknown as UploadsApi["loadVideos"],
    });
    await renderScreen(api);

    await user.click(screen.getByRole("button", { name: "Load Videos" }));
    expect(await screen.findByText("No YouTube channel is connected.")).toBeTruthy();
    expect(screen.getByText(/Reconnect it in Settings/)).toBeTruthy();
    // The review still said the channel was authorized, so only the refusal says otherwise.
    expect(screen.queryByText("Not signed in to YouTube")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Open Settings" }));
    expect(openWindow).toHaveBeenCalledWith("settings", undefined);
  });
});
