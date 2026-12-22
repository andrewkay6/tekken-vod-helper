/** The Match YouTube Video window, driven against a model of packet 21a's upload API.

  Nothing here reaches a network: the window is rendered directly with a fake `UploadsApi` whose
  answers are the shapes `server/schemas.py` defines. That is what makes the "no writes, no
  secrets" checks below mean something — a screen built over a response that cannot carry a token
  or a host path has none to paint, and a fake recorder proves the only route it ever calls is
  the manual match.

  `window.close` is stubbed (jsdom has no window to close) and `window.opener` is installed per
  test, because "closes or tells the opener" is a two-part contract the brief asks for.
*/

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../api/client";
import type { JobView, UploadCounts, UploadMetadata, UploadMutation, UploadReview, UploadRow, UploadsApi } from "./api";
import { MATCHED_MESSAGE } from "./Uploads";
import { MatchYouTubeVideoWindow, readTarget, resolveVideo } from "./MatchYouTubeVideoWindow";

// --------------------------------------------------------------------- the answers

const META: UploadMetadata = {
  title: "2026-11-19 19-26-51 part 16",
  description: "Basement Brawl #11",
  tags: ["tekken8"],
  visibility: "private",
  thumbnail_name: null,
  has_thumbnail: false,
  playlist_id: null,
  playlist_name: null,
};

const COUNTS: UploadCounts = { rows: 3, matched: 1, ambiguous: 0, unmatched: 2, dirty: 1, submittable: 1 };

function row(overrides: Partial<UploadRow> = {}): UploadRow {
  return {
    upload_id: "tvh-bb11-016",
    addressable: true,
    clip_name: "part 16",
    folder_name: "Set 1",
    match_status: "unmatched",
    matched_video_id: "",
    saved_video_id: "",
    match_method: "",
    ambiguous: false,
    ambiguity_reason: "",
    ambiguity_detail: "",
    candidates: [],
    dirty: false,
    saved_locally: false,
    reverted: false,
    pending: {},
    saved: { ...META },
    live: null,
    effective: { ...META },
    video: null,
    submittable: false,
    blockers: ["no_matched_video"],
    ...overrides,
  };
}

function review(overrides: Partial<UploadReview> = {}): UploadReview {
  return {
    revision: 4,
    loaded: true,
    manifest: { grant_id: "g1", name: "manifest.json", export_name: "BB11", upload_directory: "upload", entries: 3, videos_provided: 0 },
    youtube: { client_configured: true, authorized: true, provider_kind: "google", videos_loaded: true, video_count: 18, playlists: [] },
    defaults: { visibility: null, playlist_id: null, playlist_name: null },
    counts: { ...COUNTS },
    rows: [
      row(),
      row({
        upload_id: "tvh-bb11-011",
        match_status: "matched",
        matched_video_id: "Yb7Rc3uLk1E",
        saved_video_id: "Yb7Rc3uLk1E",
        match_method: "upload ID in title",
        submittable: true,
        blockers: [],
        live: { ...META, title: "Brisk (Nina) vs Kaz (Hwoarang) - Game 3" },
        effective: { ...META, title: "Brisk (Nina) vs Kaz (Hwoarang) - Game 3" },
        video: { upload_status: "uploaded", processing_status: "succeeded", privacy_status: "private", published_at: "2026-11-20T10:14:00Z", channel_title: "KW Tekken", thumbnail_url: "" },
      }),
      row({ upload_id: "", addressable: false, match_status: "unassigned" }),
    ],
    ...overrides,
  };
}

function mutation(overrides: Partial<UploadMutation> = {}): UploadMutation {
  return { revision: 5, counts: { ...COUNTS }, rows: review().rows, results: [], ...overrides };
}

const JOB: JobView = {
  job_id: "job-1",
  kind: "youtube_submit",
  state: "queued",
  snapshot_digest: "d",
  snapshot_revision: 4,
  progress: { phase: null, fraction: null },
  created_at: 0,
  started_at: null,
  finished_at: null,
  cancel_requested: false,
  error: null,
  artifacts: [],
  log_count: 0,
  log_truncated: false,
};

/** The whole API as recorders, so every test can assert exactly what was called. */
function fakeApi(overrides: Partial<UploadsApi> = {}): UploadsApi & { review: ReturnType<typeof vi.fn>; match: ReturnType<typeof vi.fn> } {
  return {
    roots: vi.fn(async () => []),
    grant: vi.fn(async () => ({ grant_id: "g1", name: "manifest.json", kind: "directory" as const, size: null })),
    review: vi.fn(async () => review()),
    load: vi.fn(async () => review()),
    loadVideos: vi.fn(async () => review()),
    match: vi.fn(async () => mutation()),
    editRow: vi.fn(async () => mutation()),
    setDefaults: vi.fn(async () => mutation()),
    save: vi.fn(async () => mutation()),
    revert: vi.fn(async () => ({ revision: 5, reverted: ["tvh-bb11-016"], counts: { ...COUNTS }, rows: review().rows })),
    preview: vi.fn(),
    submit: vi.fn(async () => JOB),
    submissionResult: vi.fn(),
    job: vi.fn(async () => JOB),
    ...overrides,
  } as unknown as UploadsApi & { review: ReturnType<typeof vi.fn>; match: ReturnType<typeof vi.fn> };
}

function apiError(status: number, code: string, message: string, details: Record<string, unknown> = {}): ApiError {
  return new ApiError({ status, code, message, details, retryable: false });
}

async function renderWindow(api: UploadsApi, search = "?upload_id=tvh-bb11-016&video_id=Yb7Rc3uLk1E") {
  const close = vi.fn();
  vi.stubGlobal("close", close);
  render(<MatchYouTubeVideoWindow api={api} search={search} />);
  await screen.findByRole("table", { name: "Export rows" });
  return close;
}

beforeEach(() => {
  Object.defineProperty(window, "opener", { value: null, configurable: true });
});

afterEach(() => {
  vi.unstubAllGlobals();
  Object.defineProperty(window, "opener", { value: null, configurable: true });
});

describe("the window's own reading", () => {
  it("takes the row identity from the query the opener built", () => {
    expect(readTarget("?upload_id=tvh-bb11-016&video_id=Yb7Rc3uLk1E")).toEqual({
      uploadId: "tvh-bb11-016",
      videoId: "Yb7Rc3uLk1E",
    });
    expect(readTarget("")).toEqual({ uploadId: "", videoId: "" });
  });

  it("falls back to the row it was opened from, then to its one candidate", () => {
    const target = { uploadId: "tvh-bb11-016", videoId: "" };
    expect(resolveVideo(target, row({ matched_video_id: "Yb7Rc3uLk1E" }))).toBe("Yb7Rc3uLk1E");
    expect(resolveVideo(target, row({ candidates: ["cand-1"] }))).toBe("cand-1");
    expect(resolveVideo(target, null)).toBe("");
  });
});

describe("the window", () => {
  it("names the video being matched and lists the exports", async () => {
    const api = fakeApi();
    await renderWindow(api);

    expect(screen.getAllByText("Brisk (Nina) vs Kaz (Hwoarang) - Game 3").length).toBeGreaterThan(0);
    expect((screen.getByText(/· uploaded/).textContent ?? "")).toContain("uploaded");
    expect(screen.getByRole("row", { name: /tvh-bb11-016/ })).toBeTruthy();
    // A row the manifest never gave an export ID is not addressable, so it is not offered.
    expect(screen.getAllByRole("row").length).toBe(3);
    expect(screen.getByText("2 of 2 exports")).toBeTruthy();
  });

  it("filters the export list live and keeps the count honest", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderWindow(api);

    await user.type(screen.getByRole("searchbox", { name: "Search exports" }), "brisk");
    expect(await screen.findByText("1 of 2 exports")).toBeTruthy();
    expect(screen.queryByRole("row", { name: /tvh-bb11-016/ })).toBeNull();

    await user.type(screen.getByRole("searchbox", { name: "Search exports" }), "zzz");
    expect(await screen.findByText("0 of 2 exports")).toBeTruthy();
    expect(screen.getByText(/No export matches/)).toBeTruthy();
  });

  it("refuses to match before an export is chosen", async () => {
    await renderWindow(fakeApi());
    expect(screen.getByRole("button", { name: "Use This Match" }).hasAttribute("disabled")).toBe(true);
  });

  it("confirms the pairing on the manual match route and tells the opener", async () => {
    const user = userEvent.setup();
    const postMessage = vi.fn();
    Object.defineProperty(window, "opener", { value: { postMessage }, configurable: true });
    const api = fakeApi();
    const close = await renderWindow(api);

    await user.click(screen.getByRole("row", { name: /tvh-bb11-016/ }));
    await user.click(screen.getByRole("button", { name: "Use This Match" }));

    await waitFor(() => expect(api.match).toHaveBeenCalledWith("tvh-bb11-016", 4, "Yb7Rc3uLk1E"));
    expect(postMessage).toHaveBeenCalledWith(
      { type: MATCHED_MESSAGE, upload_id: "tvh-bb11-016", video_id: "Yb7Rc3uLk1E" },
      window.location.origin,
    );
    expect(close).toHaveBeenCalled();
    expect(await screen.findByText(/Nothing was sent to YouTube/)).toBeTruthy();
  });

  it("closes without a pairing when cancelled", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    const close = await renderWindow(api);

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(close).toHaveBeenCalled();
    expect(api.match).not.toHaveBeenCalled();
    expect(screen.getByText("Cancelled. No pairing was changed.")).toBeTruthy();
  });

  it("reads again when the queue moved under it", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      match: vi.fn(async () => {
        throw apiError(409, "revision_conflict", "The upload review moved.", { current_revision: 9 });
      }) as unknown as UploadsApi["match"],
    });
    await renderWindow(api);

    await user.click(screen.getByRole("row", { name: /tvh-bb11-016/ }));
    await user.click(screen.getByRole("button", { name: "Use This Match" }));

    expect((await screen.findByRole("alert")).textContent ?? "").toContain("revision 9");
    const reads = api.review.mock.calls.length;
    await user.click(screen.getByRole("button", { name: "Reload the rows" }));
    await waitFor(() => expect(api.review.mock.calls.length).toBe(reads + 1));
  });

  it("refuses a video another export already holds", async () => {
    const user = userEvent.setup();
    const api = fakeApi({
      match: vi.fn(async () => {
        throw apiError(409, "ambiguous_match", "That video is already matched to another export.");
      }) as unknown as UploadsApi["match"],
    });
    await renderWindow(api);

    await user.click(screen.getByRole("row", { name: /tvh-bb11-016/ }));
    await user.click(screen.getByRole("button", { name: "Use This Match" }));

    expect(await screen.findByText("That video is already matched to another export.")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Match YouTube Video", level: 2 })).toBeTruthy();
  });

  it("says when there is no session loaded instead of an empty table", async () => {
    const api = fakeApi({ review: vi.fn(async () => review({ loaded: false, rows: [] })) } as Partial<UploadsApi>);
    await renderWindow(api);
    expect(await screen.findByText(/No upload manifest is loaded/)).toBeTruthy();
  });

  it("says when the row has no channel video to pair", async () => {
    const api = fakeApi();
    await renderWindow(api, "?upload_id=tvh-bb11-016");
    expect(await screen.findByText(/no channel video to pair/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Use This Match" }).hasAttribute("disabled")).toBe(true);
  });

  it("shows a session problem in its own words", async () => {
    const api = fakeApi({ review: vi.fn(async () => {
      throw apiError(403, "forbidden", "This browser is not the app's own window.");
    }) } as Partial<UploadsApi>);
    render(<MatchYouTubeVideoWindow api={api} search="?upload_id=tvh-bb11-016" />);
    expect(await screen.findByText("This browser is not the app's own window.")).toBeTruthy();
  });

  it("makes no call but the manual match", async () => {
    const user = userEvent.setup();
    const api = fakeApi();
    await renderWindow(api);

    await user.click(screen.getByRole("row", { name: /tvh-bb11-016/ }));
    await user.click(screen.getByRole("button", { name: "Use This Match" }));
    await waitFor(() => expect(api.match).toHaveBeenCalled());

    expect(api.submit).not.toHaveBeenCalled();
    expect(api.preview).not.toHaveBeenCalled();
    expect(api.save).not.toHaveBeenCalled();
    expect(api.loadVideos).not.toHaveBeenCalled();
  });
});


describe("the shell, which gives this window no opener", () => {
  it("keeps its own result line when there is nobody to tell", async () => {
    // `window.opener` stays null, exactly as a separate desktop BrowserWindow leaves it: the
    // pairing is made, the window closes itself, and the operator is still told what happened
    // here because the shell's main window re-reads the queue when it comes back to the front.
    const user = userEvent.setup();
    const api = fakeApi();
    const close = await renderWindow(api);

    await user.click(screen.getByRole("row", { name: /tvh-bb11-016/ }));
    await user.click(screen.getByRole("button", { name: "Use This Match" }));

    await waitFor(() => expect(api.match).toHaveBeenCalledWith("tvh-bb11-016", 4, "Yb7Rc3uLk1E"));
    expect(close).toHaveBeenCalled();
    expect(await screen.findByText(/Nothing was sent to YouTube/)).toBeTruthy();
  });
});
