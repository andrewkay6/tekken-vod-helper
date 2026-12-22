/** The export panel, driven against a model of packet 15a's three routes.

  Nothing here reaches a network, a filesystem or FFmpeg. `TestExport` stands in for the export and
  job routes the way packet 22b's model stands in for detection's: a submission answers the *queued*
  job, a status read returns the next entry of `states` paired with the next entry of `phases`, the
  log pages from the cursor it last handed back, and the outcome comes from `GET /export/{id}/result`
  rather than from anything this file invented. Because the screen is rendered over `HttpExportApi`,
  the assertions name the method, path and body it actually sent.

  The rule the packet exists for gets the most checks: a reviewer sees the plan — counts, clips,
  holds, skips and the service's own `held_report` — before one clip is cut, and one click is one
  job. `pollMs` is dropped to 25 so the timer is a detail rather than a fixture.
*/

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { API_PREFIX, ApiError } from "../../api/client";
import type { JobLogPage, JobProgress, JobState, JobView } from "../detection/api";
import type { ProjectEnvelope } from "../editor/api";
import {
  HttpExportApi,
  type ExportApi,
  type ExportCounts,
  type ExportHeldClip,
  type ExportManifest,
  type ExportPlanView,
  type ExportPlannedClip,
  type ExportResultView,
  type ExportSkippedClip,
  type ExportUnplacedInterval,
  type ExportWrittenClip,
} from "./api";
import { Export, type ExportProps } from "./Export";

const JOB_ID = "0f1e2d3c4b5a69788796a5b4c3d2e1f0";

interface SentRequest {
  method: string;
  path: string;
  body: unknown;
}

// ----------------------------------------------------------------------- documents

function counts(overrides: Partial<ExportCounts> = {}): ExportCounts {
  return {
    segments: 4,
    clips_planned: 3,
    clips_written: 0,
    metadata_written: 0,
    held: 1,
    skipped: 0,
    clip_seconds: 305.5,
    unplaced_intervals: 1,
    unplaced_seconds: 42,
    ...overrides,
  };
}

function planned(overrides: Partial<ExportPlannedClip> = {}): ExportPlannedClip {
  return {
    match_index: 1,
    upload_id: "basement-brawl-9-m1",
    folder_name: "1 - Ag vs CrispyBacon",
    clip_name: "1 - Ag vs CrispyBacon - 10.000 - 120.500 - Claudio - Alisa.mp4",
    thumbnail_name: "1 - thumbnail.jpg",
    metadata_name: "match.json",
    title_name: "title.txt",
    description_name: "description.txt",
    youtube_metadata_name: "youtube_metadata.json",
    start: 10,
    end: 120.5,
    duration: 110.5,
    ...overrides,
  };
}

function heldClip(overrides: Partial<ExportHeldClip> = {}): ExportHeldClip {
  return {
    match_index: 4,
    start: 240,
    end: null,
    reasons: ["The end is still open."],
    severity: "blocking",
    review_kind: "boundary",
    ...overrides,
  };
}

function skippedClip(overrides: Partial<ExportSkippedClip> = {}): ExportSkippedClip {
  return {
    match_index: 2,
    start: 5,
    end: 2,
    reason: "End 2.000 is not after start 5.000.",
    ...overrides,
  };
}

function gap(overrides: Partial<ExportUnplacedInterval> = {}): ExportUnplacedInterval {
  return { start: 300, end: 342, seconds: 42, ...overrides };
}

function planView(overrides: Partial<ExportPlanView> = {}): ExportPlanView {
  return {
    project_id: "p-1",
    revision: 7,
    metadata_only: false,
    output: { has_output_dir: true, output_name: "exports", upload_directory: "_youtube_uploads" },
    counts: counts(),
    planned: [
      planned(),
      planned({ match_index: 2, start: 120.5, end: 240, duration: 119.5 }),
      planned({ match_index: 3, start: 500, end: 605.5, duration: 105.5 }),
    ],
    held: [heldClip()],
    skipped: [],
    unplaced_play: [gap()],
    held_report:
      "Held clips will not be exported:\n  4. The end is still open. (blocking)",
    ...overrides,
  };
}

function writtenClip(overrides: Partial<ExportWrittenClip> = {}): ExportWrittenClip {
  return { ...planned(), cut: true, metadata_written: true, ...overrides };
}

function manifest(overrides: Partial<ExportManifest> = {}): ExportManifest {
  return {
    written: true,
    name: "manifest.json",
    entries: 3,
    held: 1,
    unplaced_intervals: 1,
    ...overrides,
  };
}

function resultView(overrides: Partial<ExportResultView> = {}): ExportResultView {
  return {
    job_id: JOB_ID,
    state: "succeeded",
    status: "complete",
    metadata_only: false,
    based_on: { project_id: "p-1", project_revision: 7 },
    output: { has_output_dir: true, output_name: "exports", upload_directory: "_youtube_uploads" },
    counts: counts({ clips_written: 3, metadata_written: 3 }),
    clips: [writtenClip(), writtenClip({ match_index: 2 }), writtenClip({ match_index: 3 })],
    held: [heldClip()],
    skipped: [],
    manifest: manifest(),
    incomplete: { incomplete: false, reason: null, detail: null, clips_not_started: 0 },
    error: null,
    ...overrides,
  };
}

function envelope(overrides: Partial<ProjectEnvelope>): ProjectEnvelope {
  return {
    project_id: "p-1",
    revision: 7,
    has_source_path: true,
    missing_media: [],
    recovery: { available: false, dismissed_copy: false },
    state: {
      event_name: "Basement Brawl #9",
      description_boilerplate: "",
      reencode: false,
      duration: 0,
      players: [],
      characters: [],
      player_characters: {},
      paths: {},
      overlay: {},
      obs: { host: "127.0.0.1", port: 4455, has_password: false },
      startgg: { tournament_slug: "" },
    },
    matches: [],
    ...overrides,
  };
}

// --------------------------------------------------------------------- the model

/**
 * A model of the export and job routes, not a stub of the client.
 *
 * A status read returns the next entry of `states` — the last one forever after — paired with the
 * matching entry of `phases`, and a cancelled job stays cancelled, because packet 10's lane does not
 * undo a Cancel. `planError`, `submitError`, `jobError`, `cancelError` and `resultError` stand in for
 * the refusals each route owns.
 */
class TestExport {
  readonly requests: SentRequest[] = [];
  document = planView();
  outcome = resultView();
  states: JobState[] = ["succeeded"];
  phases: JobProgress[] = [];
  logs: string[] = [];
  planError: ApiError | null = null;
  submitError: ApiError | null = null;
  cancelError: ApiError | null = null;
  resultError: ApiError | null = null;
  jobError: ApiError | null = null;
  /** What an accepted cancel left the job on; every later status read answers with it. */
  stopped: JobState | null = null;
  /** How long an outcome read takes, which is how a late answer is tested. */
  resultDelayMs = 0;
  private reads = 0;

  get api(): ExportApi {
    return new HttpExportApi(this);
  }

  /** Every request this model received for a route ending in this suffix, query string aside. */
  sent(suffix: string): SentRequest[] {
    return this.requests.filter((entry) => entry.path.split("?")[0].endsWith(suffix));
  }

  async request<T>(method: string, path: string, body?: Record<string, unknown>): Promise<T> {
    this.requests.push({ method, path: `${API_PREFIX}${path}`, body });
    if (method === "POST" && path === "/export/plan") {
      if (this.planError !== null) {
        throw this.planError;
      }
      return this.document as T;
    }
    if (method === "POST" && path === "/export") {
      if (this.submitError !== null) {
        throw this.submitError;
      }
      // A submission answers the queued job and nothing else: 15a never answers a result here.
      return this.view("queued", { phase: null, fraction: null }) as T;
    }
    if (method === "GET" && path === `/export/${JOB_ID}/result`) {
      if (this.resultError !== null) {
        throw this.resultError;
      }
      const document = this.outcome;
      if (this.resultDelayMs <= 0) {
        return document as T;
      }
      return new Promise<T>((resolve) => {
        setTimeout(() => resolve(document as T), this.resultDelayMs);
      });
    }
    if (method === "GET" && path === `/jobs/${JOB_ID}`) {
      if (this.jobError !== null) {
        const error = this.jobError;
        this.jobError = null;
        throw error;
      }
      return this.status() as T;
    }
    if (method === "GET" && path.startsWith(`/jobs/${JOB_ID}/log`)) {
      const cursor = Number(new URLSearchParams(path.split("?")[1] ?? "").get("cursor") ?? "0");
      const page: JobLogPage = {
        lines: this.logs.slice(cursor),
        next_cursor: this.logs.length,
        truncated: false,
      };
      return page as T;
    }
    if (method === "POST" && path === `/jobs/${JOB_ID}/cancel`) {
      if (this.cancelError !== null) {
        throw this.cancelError;
      }
      this.stopped = "cancelled";
      return this.view("cancelled", { phase: null, fraction: null }, true) as T;
    }
    throw new Error(`unrouted ${method} ${path}`);
  }

  private status(): JobView {
    if (this.stopped !== null) {
      return this.view(this.stopped, { phase: null, fraction: null }, true);
    }
    const index = Math.min(this.reads, this.states.length - 1);
    const phase = this.phases[this.reads] ?? { phase: null, fraction: null };
    this.reads += 1;
    return this.view(this.states[index], phase);
  }

  private view(state: JobState, progress: JobProgress, cancelRequested = false): JobView {
    const live = state === "queued" || state === "running";
    return {
      job_id: JOB_ID,
      kind: "export",
      state,
      snapshot_digest: "d".repeat(64),
      snapshot_revision: 7,
      progress,
      created_at: 1,
      started_at: 2,
      finished_at: live ? null : 3,
      cancel_requested: cancelRequested,
      error: null,
      artifacts: ["export:manifest.json", "export:result.json"],
      log_count: this.logs.length,
      log_truncated: false,
    };
  }
}

// ----------------------------------------------------------------------- mounting

function mount(server: TestExport, props: Partial<ExportProps> = {}) {
  const onDismiss = props.onDismiss ?? vi.fn();
  return render(
    <Export
      api={server.api}
      project={envelope({})}
      mode="clips"
      onDismiss={onDismiss}
      pollMs={25}
      {...props}
    />,
  );
}

/** Mounts and waits for the dry run, which is how every other test reaches the confirmation. */
async function showPlan(server: TestExport, props: Partial<ExportProps> = {}) {
  const view = mount(server, props);
  await screen.findByRole("heading", { name: "Planned clips" });
  return view;
}

/** Mounts, confirms and waits for the result block, which is a finished (or stopped) run. */
async function runTo(server: TestExport, props: Partial<ExportProps> = {}) {
  const user = userEvent.setup();
  await showPlan(server, props);
  await user.click(confirmButton());
  await screen.findByRole("heading", { name: "Result" });
  return user;
}

function confirmButton(): HTMLElement {
  return screen.getByRole("button", { name: /^(Export|Generate metadata) / });
}

function fail(status: number, code: string, message: string, details: Record<string, unknown> = {}) {
  return new ApiError({ status, code, message, details, retryable: false });
}

// -------------------------------------------------------------- the plan, first

describe("the plan before any export", () => {
  it("reads the dry run when it opens and queues nothing", async () => {
    const server = new TestExport();
    await showPlan(server);

    const plan = server.sent("/export/plan");
    expect(plan).toHaveLength(1);
    expect(plan[0].method).toBe("POST");
    expect(plan[0].body).toEqual({ expected_revision: 7, metadata_only: false });
    expect(server.sent("/export")).toHaveLength(0);
  });

  it("shows the counts, the clips and where they would be written", async () => {
    const server = new TestExport();
    await showPlan(server);

    expect(screen.getByText(/3 clips planned · 1 held · 0 skipped/)).toBeTruthy();
    expect(screen.getByText(/of footage · 1 unplaced gaps/)).toBeTruthy();
    expect(screen.getByText(/Writes into/).textContent).toContain("exports");
    expect(screen.getByText(/Writes into/).textContent).toContain("_youtube_uploads");
    expect(screen.getByText(/Writes into/).textContent).toContain("revision 7");

    const rows = screen.getAllByRole("row");
    expect(rows).toHaveLength(4);
    expect(rows[1].textContent).toContain("1 - Ag vs CrispyBacon - 10.000 - 120.500");
    expect(rows[1].textContent).toContain("0:10");
    expect(rows[1].textContent).toContain("2:00");
  });

  it("puts the held report in front of the reviewer before anything is cut", async () => {
    const server = new TestExport();
    await showPlan(server);

    expect(screen.getByRole("heading", { name: "Held" })).toBeTruthy();
    // The reason is told twice on purpose: once as the plan's own row and once inside the service's
    // report text a reviewer has to see in the words the export will log.
    expect(screen.getAllByText(/The end is still open/)).toHaveLength(2);
    expect(screen.getByText(/Held clips will not be exported/).textContent).toContain("(blocking)");
    expect(server.sent("/export")).toHaveLength(0);
  });

  it("says on the confirm button when something is held", async () => {
    const server = new TestExport();
    await showPlan(server);

    expect(screen.getByRole("button", { name: "Export 3 clips (1 held)" })).toBeTruthy();
  });

  it("drops the held wording when the plan holds nothing", async () => {
    const server = new TestExport();
    server.document = planView({
      held: [],
      held_report: "",
      counts: counts({ held: 0 }),
    });
    await showPlan(server);

    expect(screen.getByRole("button", { name: "Export 3 clips" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Held" })).toBeNull();
  });

  it("reports the rows that produced no clip and the play nobody placed", async () => {
    const server = new TestExport();
    server.document = planView({
      skipped: [skippedClip()],
      held: [],
      held_report: "",
      counts: counts({ held: 0, skipped: 1 }),
    });
    await showPlan(server);

    expect(screen.getByRole("heading", { name: "Skipped" })).toBeTruthy();
    expect(screen.getByText(/End 2.000 is not after start 5.000/)).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Unplaced play" })).toBeTruthy();
    expect(screen.getByText(/5:00–5:42/)).toBeTruthy();
  });

  it("asks the metadata question with its own flag and its own button", async () => {
    const server = new TestExport();
    server.document = planView({ metadata_only: true });
    await showPlan(server, { mode: "metadata" });

    expect(server.sent("/export/plan")[0].body).toEqual({
      expected_revision: 7,
      metadata_only: true,
    });
    expect(screen.getByRole("heading", { name: "Generate metadata only" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Generate metadata for 3 clips (1 held)" })).toBeTruthy();
  });

  it("offers nothing to confirm when no clip would be written", async () => {
    const server = new TestExport();
    server.document = planView({
      planned: [],
      counts: counts({ clips_planned: 0, clip_seconds: 0 }),
    });
    await showPlan(server);

    expect(screen.getByText("No clip would be written from this project.")).toBeTruthy();
    expect(confirmButton().hasAttribute("disabled")).toBe(true);
  });

  it("warns before the export that the project has nowhere to write", async () => {
    const server = new TestExport();
    server.document = planView({
      output: { has_output_dir: false, output_name: null, upload_directory: "_youtube_uploads" },
    });
    await showPlan(server);

    expect(screen.getByText("This project has no output folder to write into.")).toBeTruthy();
    expect(confirmButton().hasAttribute("disabled")).toBe(false);
  });

  it("asks for nothing when no project is open", async () => {
    const server = new TestExport();
    mount(server, { project: null });

    expect(await screen.findByText("Open a project before exporting.")).toBeTruthy();
    expect(confirmButton().hasAttribute("disabled")).toBe(true);
    await waitFor(() => expect(server.requests).toHaveLength(0));
  });

  it("asks for nothing when the project has never been saved", async () => {
    const server = new TestExport();
    mount(server, { project: envelope({ has_source_path: false }) });

    expect(await screen.findByText("Save this project before exporting.")).toBeTruthy();
    expect(confirmButton().hasAttribute("disabled")).toBe(true);
    await waitFor(() => expect(server.requests).toHaveLength(0));
  });
});

// ---------------------------------------------------------------- confirming one

describe("confirming an export", () => {
  it("submits the revision and flag the plan was read at", async () => {
    const server = new TestExport();
    const user = userEvent.setup();
    await showPlan(server);

    await user.click(screen.getByRole("button", { name: "Export 3 clips (1 held)" }));

    const queued = server.sent("/export");
    expect(queued).toHaveLength(1);
    expect(queued[0].method).toBe("POST");
    expect(queued[0].body).toEqual({ expected_revision: 7, metadata_only: false });
    expect(queued[0].path).toBe(`${API_PREFIX}/export`);
    expect(await screen.findByText("Export queued.")).toBeTruthy();
  });

  it("queues one job when the confirm is clicked twice", async () => {
    const server = new TestExport();
    const user = userEvent.setup();
    await showPlan(server);

    const control = screen.getByRole("button", { name: "Export 3 clips (1 held)" });
    await user.click(control);
    await user.click(control);

    expect(server.sent("/export")).toHaveLength(1);
  });

  it("never sends a directory grant, because the project holds its own output folder", async () => {
    const server = new TestExport();
    const user = userEvent.setup();
    await showPlan(server);

    await user.click(confirmButton());

    expect(server.sent("/export")[0].body).not.toHaveProperty("output_dir_grant_id");
  });

  it("names the plan it is standing on by its revision", async () => {
    const server = new TestExport();
    server.document = planView({ revision: 12 });
    const user = userEvent.setup();
    await showPlan(server);

    await user.click(confirmButton());

    // The confirmation said 12, so the submission is built on 12 and not on a newer number.
    expect(server.sent("/export")[0].body).toEqual({
      expected_revision: 12,
      metadata_only: false,
    });
  });
});

// -------------------------------------------------------------------- a live run

describe("watching a running export", () => {
  it("shows the state, the phase and one tick per clip", async () => {
    const server = new TestExport();
    server.states = ["running", "running", "running"];
    server.phases = [
      { phase: "planning", fraction: 0 },
      { phase: "cutting", fraction: 0.3333333333 },
    ];
    await showPlan(server);
    const user = userEvent.setup();
    await user.click(confirmButton());

    expect(await screen.findByText("running")).toBeTruthy();
    expect(await screen.findByText("cutting 33%")).toBeTruthy();
    const bar = screen.getByRole("progressbar", { name: "Export progress" });
    expect(bar.getAttribute("aria-valuenow")).toBe("33");
    expect(server.sent(`/jobs/${JOB_ID}`).length).toBeGreaterThanOrEqual(2);
  });

  it("pages the log by the cursor the server handed back", async () => {
    const server = new TestExport();
    server.states = ["running", "running", "running"];
    server.logs = ["Exporting match 1."];
    const user = userEvent.setup();
    await showPlan(server);
    await user.click(confirmButton());

    expect(await screen.findByText("Exporting match 1.")).toBeTruthy();
    server.logs.push("Metadata written: [path]");
    expect(await screen.findByText("Metadata written: [path]")).toBeTruthy();

    const cursors = server
      .sent("/log")
      .map((entry) => new URLSearchParams(entry.path.split("?")[1]).get("cursor"));
    expect(cursors[0]).toBe("0");
    expect(cursors).toEqual([...new Set(cursors)]);
  });

  it("cancels through packet 10's route and reports what the run left behind", async () => {
    const server = new TestExport();
    server.states = ["running", "running", "running"];
    server.outcome = resultView({
      state: "cancelled",
      status: "cancelled",
      counts: counts({ clips_written: 1, metadata_written: 1 }),
      clips: [
        writtenClip(),
        writtenClip({ match_index: 2, cut: false, metadata_written: false }),
        writtenClip({ match_index: 3, cut: false, metadata_written: false }),
      ],
      manifest: manifest({ written: false }),
      incomplete: { incomplete: true, reason: "cancelled", detail: null, clips_not_started: 2 },
    });
    const user = userEvent.setup();
    await showPlan(server);
    await user.click(confirmButton());

    await user.click(await screen.findByRole("button", { name: "Cancel" }));

    const cancelled = server.sent("/cancel");
    expect(cancelled).toHaveLength(1);
    expect(cancelled[0].method).toBe("POST");
    expect(cancelled[0].path).toBe(`${API_PREFIX}/jobs/${JOB_ID}/cancel`);
    expect(await screen.findByText("Cancellation requested.")).toBeTruthy();

    const result = await screen.findByRole("heading", { name: "Result" });
    expect(result).toBeTruthy();
    expect(screen.getByText(/The export was stopped/)).toBeTruthy();
    expect(screen.getByText(/2 clips were never started/)).toBeTruthy();
    expect(screen.getByText(/manifest.json was not written/)).toBeTruthy();
    expect(screen.getByText(/1 of 3 clips cut/)).toBeTruthy();
    // A stopped run is not waiting for anything, whatever its last phase was.
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  });

  it("reads the outcome once, from the route that owns it", async () => {
    const server = new TestExport();
    server.states = ["running", "succeeded"];
    await runTo(server);

    expect(server.sent("/result")).toHaveLength(1);
    expect(server.sent(`/jobs/${JOB_ID}`).length).toBeGreaterThanOrEqual(2);
  });

  it("stops polling on a lost read and starts again only when asked", async () => {
    const server = new TestExport();
    server.states = ["running", "running", "running", "running"];
    server.jobError = fail(404, "job_not_found", "No job has this id.");
    const user = userEvent.setup();
    await showPlan(server);
    await user.click(confirmButton());

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("No job has this id.");
    const stopped = server.sent(`/jobs/${JOB_ID}`).length;

    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(server.sent(`/jobs/${JOB_ID}`).length).toBe(stopped);

    await user.click(screen.getByRole("button", { name: "Check status" }));

    await waitFor(() => expect(server.sent(`/jobs/${JOB_ID}`).length).toBeGreaterThan(stopped));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });
});

// ---------------------------------------------------------------- all four endings

describe("what an export ended up writing", () => {
  it("lists the clips, the manifest and the holds a complete run left", async () => {
    const server = new TestExport();
    await runTo(server);

    expect(screen.getByText("complete")).toBeTruthy();
    expect(screen.getByText(/3 of 3 clips cut/)).toBeTruthy();
    expect(screen.getByText(/manifest.json written · 3 entries · 1 held/)).toBeTruthy();
    const rows = screen.getAllByRole("row");
    expect(rows[0].textContent).toContain("Footage");
    expect(rows.filter((row) => row.textContent?.includes(".mp4"))).toHaveLength(3);
    expect(screen.queryByRole("button", { name: "Retry export" })).toBeNull();
  });

  it("counts sidecars, not footage, for a metadata-only run", async () => {
    const server = new TestExport();
    server.document = planView({ metadata_only: true });
    server.outcome = resultView({
      metadata_only: true,
      clips: [
        writtenClip({ cut: false }),
        writtenClip({ match_index: 2, cut: false }),
        writtenClip({ match_index: 3, cut: false }),
      ],
      counts: counts({ clips_written: 0, metadata_written: 3 }),
    });
    await runTo(server, { mode: "metadata" });

    expect(screen.getByText(/3 of 3 sidecar sets written/)).toBeTruthy();
    expect(screen.getAllByText("not cut")).toHaveLength(3);
  });

  it("reports a failed export with the lane's own reason and a way back", async () => {
    const server = new TestExport();
    server.outcome = resultView({
      state: "failed",
      status: "failed",
      counts: counts({ clips_written: 1, metadata_written: 1 }),
      clips: [
        writtenClip(),
        writtenClip({ match_index: 2, cut: false, metadata_written: false }),
        writtenClip({ match_index: 3, cut: false, metadata_written: false }),
      ],
      manifest: manifest({ written: false }),
      incomplete: {
        incomplete: true,
        reason: "failed",
        detail: "FFmpeg exited 1",
        clips_not_started: 2,
      },
      error: { code: "export_failed", message: "FFmpeg exited 1" },
    });
    const user = userEvent.setup();
    await runTo(server);

    expect(screen.getByText("failed")).toBeTruthy();
    expect(screen.getByText(/The export failed/)).toBeTruthy();
    expect(screen.getByText("FFmpeg exited 1")).toBeTruthy();
    expect(screen.getByText("export_failed: FFmpeg exited 1")).toBeTruthy();
    expect(screen.getByText(/2 clips were never started/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Retry export" }));

    // Retry is a fresh dry run at the project's current revision, not a resend of the job.
    await screen.findByRole("heading", { name: "Planned clips" });
    expect(server.sent("/export/plan")).toHaveLength(2);
    expect(server.sent("/export")).toHaveLength(1);
    expect(server.sent("/export/plan")[1].body).toEqual({
      expected_revision: 7,
      metadata_only: false,
    });
  });

  it("says plainly when the app stopped with an export in progress", async () => {
    const server = new TestExport();
    server.outcome = resultView({
      state: "interrupted",
      status: "interrupted",
      clips: [
        writtenClip({ cut: false, metadata_written: false }),
        writtenClip({ match_index: 2, cut: false, metadata_written: false }),
        writtenClip({ match_index: 3, cut: false, metadata_written: false }),
      ],
      counts: counts({ clips_written: 0, metadata_written: 0 }),
      manifest: manifest({ written: false }),
      incomplete: {
        incomplete: true,
        reason: "interrupted",
        detail: "The worker stopped before this job finished.",
        clips_not_started: 3,
      },
    });
    await runTo(server);

    expect(screen.getByText("interrupted")).toBeTruthy();
    expect(screen.getByText(/The app stopped while this export was running/)).toBeTruthy();
    expect(screen.getByText(/3 clips were never started/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry export" })).toBeTruthy();
  });

  it("keeps a cancelled metadata run under its own retry", async () => {
    const server = new TestExport();
    server.document = planView({ metadata_only: true });
    server.outcome = resultView({
      state: "cancelled",
      status: "cancelled",
      metadata_only: true,
      clips: [writtenClip({ cut: false, metadata_written: false })],
      counts: counts({ clips_planned: 1, clips_written: 0, metadata_written: 0 }),
      manifest: manifest({ written: false }),
      incomplete: { incomplete: true, reason: "cancelled", detail: null, clips_not_started: 1 },
    });
    const user = userEvent.setup();
    await runTo(server, { mode: "metadata" });

    expect(screen.getByText(/The export was stopped/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Retry metadata" }));
    await screen.findByRole("heading", { name: "Planned clips" });
    expect(server.sent("/export/plan")[1].body).toEqual({
      expected_revision: 7,
      metadata_only: true,
    });
  });
});

// ----------------------------------------------------------------------- refusals

describe("the errors a reviewer has to be told about", () => {
  it("offers a reload for a revision conflict instead of a resend", async () => {
    const server = new TestExport();
    const onProjectReload = vi.fn();
    server.planError = fail(409, "revision_conflict", "The project changed since that revision.", {
      current_revision: 9,
    });
    const user = userEvent.setup();
    mount(server, { onProjectReload });

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The project changed since that revision.");
    expect(screen.getByText("The project is at revision 9. Nothing was exported.")).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Reload project" }));

    expect(onProjectReload).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(server.sent("/export/plan")).toHaveLength(2));
  });

  it("re-plans after a conflict even when no reload is wired", async () => {
    const server = new TestExport();
    server.planError = fail(409, "revision_conflict", "The project changed since that revision.", {
      current_revision: 9,
    });
    const user = userEvent.setup();
    mount(server, { onProjectReload: undefined });

    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Plan again" }));

    await waitFor(() => expect(server.sent("/export/plan")).toHaveLength(2));
  });

  it("names the job that owns the lane when a detection beat the export", async () => {
    const server = new TestExport();
    server.submitError = fail(409, "job_conflict", "Another job already owns the worker lane.", {
      active_job_id: JOB_ID,
    });
    const user = userEvent.setup();
    await showPlan(server);
    await user.click(confirmButton());

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Another job already owns the worker lane.");
    expect(screen.getByText(/The job that owns the worker lane is/).textContent).toContain(JOB_ID);
    expect(server.sent(`/jobs/${JOB_ID}`)).toHaveLength(0);
  });

  it("says what to do about a project that was never saved", async () => {
    const server = new TestExport();
    server.planError = fail(422, "save_path_required", "There is no path to save this project to.");
    await showPlanFailure(server);

    expect(screen.getByText("Save this project before exporting.")).toBeTruthy();
  });

  it("says what to do about a project with no source video", async () => {
    const server = new TestExport();
    server.submitError = fail(422, "export_source_missing", "The project has no source video to export from.");
    await submitFailure(server);

    expect(screen.getByText("Open the recording this project was made from.")).toBeTruthy();
  });

  it("says what to do when there is no output directory", async () => {
    const server = new TestExport();
    server.submitError = fail(422, "export_output_dir_missing", "There is no output directory to export into.");
    await submitFailure(server);

    expect(screen.getByText("Set an output folder on this project.")).toBeTruthy();
  });

  it("says what to do when the output grant is not a directory", async () => {
    const server = new TestExport();
    server.submitError = fail(422, "export_output_dir_invalid", "That output directory grant is not a directory.");
    await submitFailure(server);

    expect(screen.getByText("Choose a folder, not a file, to export into.")).toBeTruthy();
  });

  it("names the ceiling a too-large snapshot hit", async () => {
    const server = new TestExport();
    server.submitError = fail(413, "export_snapshot_too_large", "This project is too large to snapshot for an export.", {
      snapshot_bytes: 300000,
      limit_bytes: 262144,
    });
    await submitFailure(server);

    expect(screen.getByText(/256 KiB/)).toBeTruthy();
    expect(screen.getByText(/Nothing was queued/)).toBeTruthy();
    // Refused before the lane, so nothing was queued and nothing is being polled.
    expect(server.sent(`/jobs/${JOB_ID}`)).toHaveLength(0);
  });

  it("shows a generic failure with the server's own words and no blank screen", async () => {
    const server = new TestExport();
    server.planError = fail(500, "internal_error", "The server failed to handle the request.");
    mount(server, { project: envelope({}) });

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The server failed to handle the request.");
    expect(alert.textContent).toContain("internal_error");
    expect(screen.getByRole("heading", { name: "Export clips" })).toBeTruthy();
  });
});

async function showPlanFailure(server: TestExport) {
  const user = userEvent.setup();
  mount(server);
  await screen.findByRole("alert");
  return user;
}

async function submitFailure(server: TestExport) {
  const user = userEvent.setup();
  await showPlan(server);
  await user.click(confirmButton());
  await screen.findByRole("alert");
  return user;
}

// ------------------------------------------------------------------ design system

describe("the panel's own shape", () => {
  it("draws no eyebrow, subtitle, tagline or caption", async () => {
    const server = new TestExport();
    await showPlan(server);

    const root = screen.getByRole("region", { name: "Export clips" });
    expect(root.querySelectorAll('[class*="eyebrow"], [class*="subtitle"], [class*="tagline"], [class*="caption"]')).toHaveLength(0);
    expect(root.querySelectorAll("caption")).toHaveLength(0);
  });

  it("leaves on the operator's terms and not while a job is running", async () => {
    const server = new TestExport();
    server.states = ["running", "running", "running"];
    const onDismiss = vi.fn();
    const user = userEvent.setup();
    await showPlan(server, { onDismiss });

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onDismiss).toHaveBeenCalledTimes(1);

    await user.click(confirmButton());
    await screen.findByText("running");
    expect(screen.getByRole("button", { name: "Close" }).hasAttribute("disabled")).toBe(true);
  });
});
