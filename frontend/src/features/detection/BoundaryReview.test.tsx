/** The Boundary review tab, driven against a model of packet 22a's four routes.

  Nothing here reaches a network. `TestDetection` stands in for the detection and job routes: it
  advances a job one state per status read, pages its log by the cursor it last handed back, and
  answers an Apply with packet 09's whole envelope, which is what lets the assertions name the
  method, path and body `HttpDetectionApi` actually sent rather than a shape this file invented.

  The rule the packet exists for gets its own check: a proposal that arrives is never a project
  that changed. Every test that reads a proposal also asserts no Apply left the screen unless the
  operator clicked it — and the screen holds no project API at all to do it with.

  `pollMs` is dropped to 25 so the timer is a detail rather than a fixture: the fake answers each
  read immediately and the assertions wait for what the next poll produced.
*/

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { API_PREFIX, ApiError } from "../../api/client";
import type { Grant, ProjectEnvelope, ProjectMatch } from "../editor/api";
import {
  HttpDetectionApi,
  type DetectionApi,
  type DetectionProposal,
  type JobProgress,
  type JobState,
  type JobView,
  type ProposalMatch,
} from "./api";
import { BoundaryReview, type BoundaryReviewProps } from "./BoundaryReview";

const JOB_ID = "0f1e2d3c4b5a69788796a5b4c3d2e1f0";

interface SentRequest {
  method: string;
  path: string;
  body: unknown;
}

function proposed(overrides: Partial<ProposalMatch>): ProposalMatch {
  return {
    start: 0,
    end: null,
    player1: "",
    player2: "",
    character1: "",
    character2: "",
    round_name: "",
    notes: "",
    has_recovery: false,
    has_review: false,
    review_flags: [],
    ...overrides,
  };
}

function proposal(overrides: Partial<DetectionProposal>): DetectionProposal {
  return {
    job_id: JOB_ID,
    state: "succeeded",
    status: "complete",
    based_on: { project_id: "p-1", project_revision: 1 },
    matches: [proposed({ start: 610, end: 720 })],
    review_items: [],
    provenance: {
      policy_hash: null,
      model: "a model",
      proposal_algorithm: null,
      counts: { sets: 1 },
      model_calls: 2,
      refinement_status: null,
      source_name: "fightnight.mkv",
      created_at: 1,
      finished_at: 2,
    },
    artifacts: { run: true, review: true, predictions: true, project: false },
    decision: null,
    error: null,
    ...overrides,
  };
}

function row(overrides: Partial<ProjectMatch>): ProjectMatch {
  return {
    match_id: "m_0001",
    start: 610,
    end: 720,
    player1: "Ag",
    player2: "CrispyBacon",
    character1: "Claudio",
    character2: "Alisa",
    round_name: "Winners R1",
    notes: "",
    has_recovery: false,
    has_review: false,
    ...overrides,
  };
}

function envelope(overrides: Partial<ProjectEnvelope>): ProjectEnvelope {
  return {
    project_id: "p-1",
    revision: 4,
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

const VIDEO: Grant = { grant_id: "g-video", name: "fightnight.mkv", kind: "file", size: 1024 };

/**
 * A model of the detection and job routes, not a stub of the client.
 *
 * A status read returns the next entry of `states` — the last one forever after — paired with the
 * matching entry of `phases`, and the log route pages `logs` from the cursor it handed back last.
 * That is how packet 10 answers a poll, which is why one log line is only ever asked for once.
 */
class TestDetection {
  readonly requests: SentRequest[] = [];
  states: JobState[] = ["running"];
  phases: JobProgress[] = [];
  logs: string[] = [];
  document: DetectionProposal;
  applied: ProjectEnvelope;
  cancelState: JobState = "cancelled";
  /** What an accepted cancel left the job on; every later status read answers with it. */
  stopped: JobState | null = null;
  submitError: ApiError | null = null;
  applyError: ApiError | null = null;
  cancelError: ApiError | null = null;
  proposalError: ApiError | null = null;
  /** The next status read fails with this and then clears it, standing in for a lost read. */
  jobError: ApiError | null = null;
  /** How long a proposal read takes to answer. Zero keeps every other test immediate. */
  proposalDelayMs = 0;
  /** How long a status read takes to answer, which is how an old answer arrives late. */
  jobDelayMs = 0;
  private reads = 0;

  constructor(options: { document?: DetectionProposal; applied?: ProjectEnvelope } = {}) {
    this.document = options.document ?? proposal({});
    this.applied = options.applied ?? envelope({ revision: 5, matches: [row({})] });
  }

  get api(): DetectionApi {
    return new HttpDetectionApi(this);
  }

  /** Every request this model received for a route ending in this suffix.

    A query string is not part of the route: `?cursor=` rides on the log path, and a suffix test
    that read it as part of the path would find no log request at all.
  */
  sent(suffix: string): SentRequest[] {
    return this.requests.filter((entry) => entry.path.split("?")[0].endsWith(suffix));
  }

  async request<T>(method: string, path: string, body?: Record<string, unknown>): Promise<T> {
    this.requests.push({ method, path: `${API_PREFIX}${path}`, body });
    const [route, query] = path.split("?");
    if (method === "POST" && route === "/detection") {
      if (this.submitError !== null) {
        throw this.submitError;
      }
      // A submission answers the queued job, with nothing measured about it yet.
      return this.view("queued", { phase: null, fraction: null }) as T;
    }
    if (method === "GET" && route === `/jobs/${JOB_ID}`) {
      if (this.jobError !== null) {
        const error = this.jobError;
        this.jobError = null;
        throw error;
      }
      const answer = this.status();
      if (this.jobDelayMs <= 0) {
        return answer as T;
      }
      // A status read asked for before a Cancel can still be on its way when the Cancel answers,
      // and this route has no idea which of the two the screen will see first.
      return new Promise<T>((resolve) => {
        setTimeout(() => resolve(answer as T), this.jobDelayMs);
      });
    }
    if (method === "GET" && route === `/jobs/${JOB_ID}/log`) {
      const cursor = Number(new URLSearchParams(query ?? "").get("cursor") ?? "0");
      return {
        lines: this.logs.slice(cursor),
        next_cursor: this.logs.length,
        truncated: false,
      } as T;
    }
    if (method === "POST" && route === `/jobs/${JOB_ID}/cancel`) {
      if (this.cancelError !== null) {
        throw this.cancelError;
      }
      this.stopped = this.cancelState;
      return this.view(this.cancelState, { phase: null, fraction: null }, true) as T;
    }
    if (method === "GET" && route === `/detection/${JOB_ID}/proposal`) {
      if (this.proposalError !== null) {
        throw this.proposalError;
      }
      const document = this.document;
      if (this.proposalDelayMs <= 0) {
        return document as T;
      }
      // A real read answers some time after the request that asked for it, which is the only
      // difference that matters to the screen: the render it belonged to is long gone.
      return new Promise<T>((resolve) => {
        setTimeout(() => resolve(document as T), this.proposalDelayMs);
      });
    }
    if (method === "POST" && route === `/detection/${JOB_ID}/apply`) {
      if (this.applyError !== null) {
        throw this.applyError;
      }
      this.document = proposal({ ...this.document, decision: { decision: "applied", at: 3 } });
      return this.applied as T;
    }
    if (method === "POST" && route === `/detection/${JOB_ID}/reject`) {
      this.document = proposal({ ...this.document, decision: { decision: "rejected", at: 3 } });
      return this.document as T;
    }
    throw new Error(`unrouted ${method} ${path}`);
  }

  /** The next status answer. A cancelled job stays cancelled: the lane does not undo a Cancel. */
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
      kind: "detection",
      state,
      snapshot_digest: "d".repeat(64),
      snapshot_revision: 1,
      progress,
      created_at: 1,
      started_at: 2,
      finished_at: live ? null : 3,
      cancel_requested: cancelRequested,
      error: null,
      artifacts: ["detection:run.json"],
      log_count: this.logs.length,
      log_truncated: false,
    };
  }
}

function mount(server: TestDetection, props: Partial<BoundaryReviewProps> = {}) {
  return render(
    <BoundaryReview
      api={server.api}
      project={envelope({})}
      source={VIDEO}
      pollMs={25}
      {...props}
    />,
  );
}

/** Mounts and clicks Start, which is how every other test reaches a job. */
async function startRun(server: TestDetection, props: Partial<BoundaryReviewProps> = {}) {
  const user = userEvent.setup();
  const view = mount(server, props);
  await user.click(screen.getByRole("button", { name: "Start detection" }));
  return { user, view };
}

/**
 * Mounts, runs a detection to its terminal read, and waits for the proposal card.
 *
 * The card's heading is the wait, not its contents: a run that ended incomplete or failed has a
 * proposal to show and no table to show it in.
 */
async function finishedRun(server: TestDetection, props: Partial<BoundaryReviewProps> = {}) {
  const states = server.states;
  server.states = states[0] === "running" ? ["succeeded"] : states;
  const started = await startRun(server, props);
  await screen.findByRole("heading", { name: "Proposal" });
  return started;
}

async function openOptions(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByText("Budget and cache options"));
}

// ------------------------------------------------------------------ starting a run

describe("starting a detection", () => {
  it("asks for nothing until the operator starts a run", async () => {
    const server = new TestDetection();
    mount(server);

    expect(
      screen.getByRole("button", { name: "Start detection" }).hasAttribute("disabled"),
    ).toBe(false);
    expect(screen.getByText("Detecting on fightnight.mkv")).toBeTruthy();
    await waitFor(() => expect(server.requests).toHaveLength(0));
  });

  it("submits the open video with no options when the form is left alone", async () => {
    const server = new TestDetection();
    await startRun(server);

    const queued = server.sent("/detection");
    expect(queued).toHaveLength(1);
    expect(queued[0].method).toBe("POST");
    expect(queued[0].body).toEqual({ grant_id: "g-video" });
    expect(screen.getByText("Detection queued.")).toBeTruthy();
  });

  it("sends only the budget fields the operator filled in", async () => {
    const server = new TestDetection();
    const user = userEvent.setup();
    mount(server);

    await openOptions(user);
    await user.type(screen.getByRole("textbox", { name: "Interval" }), "3");
    await user.type(screen.getByRole("textbox", { name: "Max requests" }), "500");
    await user.click(screen.getByRole("checkbox", { name: "Cache fine frames" }));
    await user.click(screen.getByRole("button", { name: "Start detection" }));

    expect(server.sent("/detection")).toHaveLength(1);
    expect(server.sent("/detection")[0].body).toEqual({
      grant_id: "g-video",
      options: { interval: 3, max_requests: 500, cache_fine: true },
    });
  });

  it("will not queue a second run while one is live", async () => {
    const server = new TestDetection();
    server.states = ["running", "running", "running"];
    await startRun(server);

    expect(await screen.findByText("running")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Detect again" }).hasAttribute("disabled")).toBe(
      true,
    );
    expect(server.sent("/detection")).toHaveLength(1);
  });

  it("names the option the server refused", async () => {
    const server = new TestDetection();
    server.submitError = new ApiError({
      status: 422,
      code: "invalid_request",
      message: "The detection options are not valid.",
      details: { fields: [{ field: "max_requests", type: "positive" }] },
    });
    await startRun(server);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The detection options are not valid.");
    expect(screen.getByText("Refused option: max_requests (positive)")).toBeTruthy();
    expect(server.sent("/detection")).toHaveLength(1);
  });

  it("refuses to queue a second run while the lane is busy", async () => {
    const server = new TestDetection();
    server.submitError = new ApiError({
      status: 409,
      code: "job_conflict",
      message: "Another job already owns the worker lane.",
      details: { active_job_id: JOB_ID },
    });
    await startRun(server);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Another job already owns the worker lane.");
    // Nothing was polled, because nothing was queued.
    expect(server.sent(`/jobs/${JOB_ID}`)).toHaveLength(0);
  });

  it("has nothing to detect on while no video is open", async () => {
    const server = new TestDetection();
    mount(server, { source: null });

    expect(screen.getByText("No video is open.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Start detection" }).hasAttribute("disabled")).toBe(
      true,
    );
    expect(server.requests).toHaveLength(0);
  });
});

// -------------------------------------------------------------------- a live job

describe("watching a running job", () => {
  it("shows the job's own state, phase and fraction", async () => {
    const server = new TestDetection();
    server.states = ["running", "running"];
    server.phases = [
      { phase: "sampling", fraction: 0.4 },
      { phase: "refining", fraction: 0.8 },
    ];
    await startRun(server);

    expect(await screen.findByText("running")).toBeTruthy();
    expect(await screen.findByText("refining 80%")).toBeTruthy();
    expect(server.sent(`/jobs/${JOB_ID}`).length).toBeGreaterThanOrEqual(2);
    expect(server.sent("/apply")).toHaveLength(0);
  });

  it("pages the log by the cursor the server last handed back", async () => {
    const server = new TestDetection();
    server.states = ["running", "running", "running"];
    server.logs = ["prepared the source"];
    await startRun(server);

    expect(await screen.findByText("prepared the source")).toBeTruthy();
    server.logs.push("classified 12 frames");
    expect(await screen.findByText("classified 12 frames")).toBeTruthy();

    const cursors = server
      .sent("/log")
      .map((entry) => new URLSearchParams(entry.path.split("?")[1]).get("cursor"));
    expect(cursors[0]).toBe("0");
    expect(cursors).toEqual([...new Set(cursors)]);
  });

  it("shows the proposal even when its answer lands after the poll that asked for it", async () => {
    // The read belongs to the job, not to the cycle that noticed the job ending: the terminal
    // record ends that cycle, and a proposal still in flight has to survive it.
    const server = new TestDetection();
    server.states = ["running", "succeeded"];
    server.proposalDelayMs = 60;
    await startRun(server);

    expect(await screen.findByText("1 matches proposed.")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Proposal" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply Proposals" }).hasAttribute("disabled")).toBe(
      false,
    );
  });

  it("keeps a cancelled job cancelled when an older status answer arrives late", async () => {
    const server = new TestDetection();
    server.states = ["running", "running", "running"];
    server.jobDelayMs = 60;
    const { user } = await startRun(server);

    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(await screen.findByText("cancelled")).toBeTruthy();

    // The read that left before the Cancel must not put the run back on the screen and restart
    // the timer behind the operator.
    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(screen.getByText("cancelled")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  });

  it("cancels a running job", async () => {
    const server = new TestDetection();
    server.states = ["running", "running", "running"];
    const { user } = await startRun(server);

    await user.click(await screen.findByRole("button", { name: "Cancel" }));

    const cancelled = server.sent("/cancel");
    expect(cancelled).toHaveLength(1);
    expect(cancelled[0].method).toBe("POST");
    expect(cancelled[0].path).toBe(`${API_PREFIX}/jobs/${JOB_ID}/cancel`);
    expect(await screen.findByText("Cancellation requested.")).toBeTruthy();
    expect(await screen.findByText("cancelled")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    // A stopped job is not waiting for anything, whatever its last phase was.
    expect(screen.queryByText("Waiting for a worker.")).toBeNull();
  });

  it("says so when the job already finished before the cancel landed", async () => {
    const server = new TestDetection();
    server.states = ["running", "running", "running"];
    server.cancelError = new ApiError({
      status: 409,
      code: "job_finished",
      message: "This job already finished.",
    });
    const { user } = await startRun(server);

    await user.click(await screen.findByRole("button", { name: "Cancel" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("This job already finished.");
    expect(server.sent("/cancel")).toHaveLength(1);
  });

  it("stops polling on a lost read and starts again only when asked", async () => {
    const server = new TestDetection();
    server.states = ["running", "running", "running", "running"];
    server.jobError = new ApiError({
      status: 404,
      code: "job_not_found",
      message: "No job has this id.",
    });
    const { user } = await startRun(server);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("No job has this id.");
    const stopped = server.sent(`/jobs/${JOB_ID}`).length;

    // The timer is dead: it does not retry behind the operator's back.
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(server.sent(`/jobs/${JOB_ID}`).length).toBe(stopped);

    await user.click(screen.getByRole("button", { name: "Check status" }));

    await waitFor(() =>
      expect(server.sent(`/jobs/${JOB_ID}`).length).toBeGreaterThan(stopped),
    );
    // The read that came back answers the report the lost read raised.
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });
});

// ----------------------------------------------------------------- the proposal

describe("reviewing a proposal", () => {
  it("lists each proposed boundary with the run's review flags", async () => {
    const server = new TestDetection();
    server.document = proposal({
      matches: [
        proposed({
          start: 610,
          end: 720,
          player1: "Ag",
          player2: "CrispyBacon",
          character1: "Claudio",
          character2: "Alisa",
        }),
        proposed({
          start: 905.5,
          player1: "SPL",
          player2: "Ag",
          review_flags: ["start not confirmed stage_select"],
        }),
      ],
    });
    await finishedRun(server);

    const rows = screen.getAllByRole("row");
    expect(rows).toHaveLength(3);
    expect(rows[1].textContent).toContain("Ag vs CrispyBacon");
    expect(rows[1].textContent).toContain("10:10");
    expect(rows[1].textContent).toContain("12:00");
    expect(rows[2].textContent).toContain("Open");
    expect(rows[2].textContent).toContain("start not confirmed stage_select");
    expect(screen.getByText("2 matches proposed.")).toBeTruthy();
  });

  it("seeks the editor's video to a proposed boundary", async () => {
    const onSeek = vi.fn();
    const server = new TestDetection();
    server.document = proposal({ matches: [proposed({ start: 610 }), proposed({ start: 905.5 })] });
    const { user } = await finishedRun(server, { onSeek });

    await user.click(screen.getByRole("button", { name: "Seek to 10:10 for proposal 1" }));
    await user.click(screen.getByRole("button", { name: "Seek to 15:05 for proposal 2" }));

    expect(onSeek.mock.calls).toEqual([[610], [905.5]]);
  });

  it("leaves a boundary as text when there is no playhead to move", async () => {
    const server = new TestDetection();
    await finishedRun(server);

    expect(screen.getByText("10:10")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /^Seek to/ })).toBeNull();
  });

  it("holds nothing back about a run that finished incomplete", async () => {
    const server = new TestDetection();
    server.document = proposal({
      status: "incomplete",
      matches: [],
      review_items: [
        {
          type: "refinement_stopped",
          stage: "budget",
          window_start: 300,
          window_end: 420,
          reason: "model budget exhausted",
        },
        { type: "too_short", start: 60, end: 62, reason: "duration 2s < 45s" },
      ],
    });
    server.states = ["succeeded"];
    await startRun(server);
    await screen.findByRole("heading", { name: "Proposal" });

    expect(
      await screen.findByText("The run stopped part-way and proposes nothing to apply."),
    ).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Held for review" })).toBeTruthy();
    expect(
      screen.getByText("refinement_stopped · 5:00 · 7:00 · budget · model budget exhausted"),
    ).toBeTruthy();
    expect(screen.getByText("too_short · 1:00 · 1:02 · duration 2s < 45s")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply Proposals" }).hasAttribute("disabled")).toBe(
      true,
    );
    expect(screen.queryByRole("table")).toBeNull();
    // A run that proposed nothing is still an offer the operator can turn down, and turning it
    // down is the only write this screen has apart from Apply.
    expect(screen.getByRole("button", { name: "Reject" }).hasAttribute("disabled")).toBe(false);
    expect(server.sent("/apply")).toHaveLength(0);
  });

  it("shows the run's own answer when it failed", async () => {
    const server = new TestDetection();
    server.states = ["failed"];
    server.document = proposal({
      state: "failed",
      status: "failed",
      matches: [],
      error: { code: "detection_failed", message: "The detection run failed." },
    });
    await finishedRun(server);

    expect(await screen.findByText("The run failed.")).toBeTruthy();
    expect(screen.getByText("detection_failed: The detection run failed.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply Proposals" }).hasAttribute("disabled")).toBe(
      true,
    );
  });

  it("never applies a proposal the operator did not accept", async () => {
    const onProjectChange = vi.fn();
    const server = new TestDetection();
    await finishedRun(server, { onProjectChange });

    expect(
      screen.getByRole("button", { name: "Apply Proposals" }).hasAttribute("disabled"),
    ).toBe(false);
    expect(server.sent("/apply")).toHaveLength(0);
    expect(onProjectChange).not.toHaveBeenCalled();
    expect(server.document.decision).toBeNull();
  });

  it("applies at the revision the editor holds and adopts the envelope it answers", async () => {
    const onProjectChange = vi.fn();
    const server = new TestDetection();
    server.applied = envelope({ revision: 9, matches: [row({}), row({ match_id: "m_0002" })] });
    const { user } = await finishedRun(server, { onProjectChange });

    await user.click(screen.getByRole("button", { name: "Apply Proposals" }));

    const applied = server.sent("/apply");
    expect(applied).toHaveLength(1);
    expect(applied[0].path).toBe(`${API_PREFIX}/detection/${JOB_ID}/apply`);
    expect(applied[0].body).toEqual({ expected_revision: 4 });
    expect(onProjectChange).toHaveBeenCalledWith(
      expect.objectContaining({ project_id: "p-1", revision: 9 }),
    );
    expect(await screen.findByText("Applied 2 matches at revision 9.")).toBeTruthy();
    expect(screen.getByText("Already applied to this project.")).toBeTruthy();
    // The proposal is re-read after an accepted Apply, so the decision on screen is the
    // server's answer rather than this component's guess.
    expect(server.sent("/proposal")).toHaveLength(2);
  });

  it("refuses to apply the same proposal twice", async () => {
    const server = new TestDetection();
    const { user } = await finishedRun(server);

    await user.click(screen.getByRole("button", { name: "Apply Proposals" }));
    await screen.findByText("Already applied to this project.");

    expect(screen.getByRole("button", { name: "Apply Proposals" }).hasAttribute("disabled")).toBe(
      true,
    );
    expect(screen.getByRole("button", { name: "Reject" }).hasAttribute("disabled")).toBe(true);
    expect(server.sent("/apply")).toHaveLength(1);
  });

  it("rejects a proposal without touching the project", async () => {
    const onProjectChange = vi.fn();
    const server = new TestDetection();
    const { user } = await finishedRun(server, { onProjectChange });

    await user.click(screen.getByRole("button", { name: "Reject" }));

    const rejected = server.sent("/reject");
    expect(rejected).toHaveLength(1);
    expect(rejected[0].path).toBe(`${API_PREFIX}/detection/${JOB_ID}/reject`);
    expect(await screen.findByText("Rejected. Your project was not changed.")).toBeTruthy();
    expect(screen.getByText("Already rejected. Your project was not changed.")).toBeTruthy();
    expect(server.sent("/apply")).toHaveLength(0);
    expect(onProjectChange).not.toHaveBeenCalled();
  });

  it("reports a stale revision as the refusal it is", async () => {
    const onProjectReload = vi.fn();
    const onProjectChange = vi.fn();
    const server = new TestDetection();
    server.applyError = new ApiError({
      status: 409,
      code: "revision_conflict",
      message: "The project changed since that revision.",
      details: { current_revision: 9 },
    });
    const { user } = await finishedRun(server, { onProjectReload, onProjectChange });

    await user.click(screen.getByRole("button", { name: "Apply Proposals" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The project changed since that revision.");
    expect(screen.getByText("The project is at revision 9. Nothing was applied.")).toBeTruthy();
    expect(onProjectChange).not.toHaveBeenCalled();
    expect(server.document.decision).toBeNull();

    await user.click(screen.getByRole("button", { name: "Re-read project" }));
    expect(onProjectReload).toHaveBeenCalledTimes(1);
  });

  it("says so when a proposal was already rejected", async () => {
    const server = new TestDetection();
    server.document = proposal({ decision: { decision: "rejected", at: 3 } });
    await finishedRun(server);

    expect(screen.getByText("Already rejected. Your project was not changed.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Apply Proposals" }).hasAttribute("disabled")).toBe(
      true,
    );
    expect(screen.getByRole("button", { name: "Reject" }).hasAttribute("disabled")).toBe(true);
    expect(server.sent("/apply")).toHaveLength(0);
  });
});
