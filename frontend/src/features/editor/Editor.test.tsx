/** The editor screen, driven against a model of the frozen project API.

  Nothing here reaches a network and nothing pretends to play a video. `TestServer` stands in
  for the project routes: it keeps a revision, mints runtime match ids, writes a recovery copy
  that is not an edit, and refuses a stale write the way packet 09 does. `FakeVideo` is a clock
  with a seek, which is what keeps every timeline command testable without JSDOM playback.
  Because the screen is rendered over `HttpEditorApi`, the assertions name the method, path and
  body it actually sent rather than a call shape invented by the mock.

  The last two blocks replay `__fixtures__/timeline-session.json` and the shell integration.
  That fixture is replayed again against the real application in
  `tests/server/test_editor_contract.py`, which is what stops a fake from agreeing with itself.
*/

import { existsSync, readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App, type AppApiClient } from "../../App";
import { ApiError, API_PREFIX, type Capabilities, type Health, type Session } from "../../api/client";
import type { OpenVideoMessage } from "../../windows";
import {
  type DetectionApi,
  type DetectionProposal,
  type JobView,
  type ProposalMatch,
} from "../detection/api";
import type { ExportApi, ExportPlanView, ExportResultView } from "../export/api";
import {
  HttpEditorApi,
  type CommandFields,
  type EditorApi,
  type EditorCommand,
  type Grant,
  type PlaybackApi,
  type PlaybackSourceTimeMapping,
  type PlaybackStateView,
  type ProjectEnvelope,
  type ProjectMatch,
  type RecoveryAction,
  type Root,
} from "./api";
import {
  DETAIL_FIELDS,
  Editor,
  formatElapsed,
  formatPrecise,
  type DetailField,
} from "./Editor";
import type { VideoAdapter, VideoEvent, VideoListener, VideoAdapterFactory } from "./video";

// ------------------------------------------------------------------ the fixture

interface FixtureStep {
  id: string;
  method: string;
  path: string;
  body: Record<string, unknown> | null;
  status: number;
  code?: string;
  other_window?: { command: string; match_id: string };
}

interface Fixture {
  name: string;
  project_file: string;
  video_file: string;
  playhead: { mark_start: number; set_end: number };
  steps: FixtureStep[];
}

const FIXTURE = readFixture();

/**
 * The fixture is a file on disk because `tests/server/test_editor_contract.py` replays the very
 * same bytes against the real application; a copy inlined here would prove nothing about it.
 *
 * vite-node hands a module an `import.meta.url` that is not a `file:` URL, so the candidates are
 * tried in order and the first real one wins. A missing fixture fails the check loudly: an
 * editor contract that silently reads nothing is worse than no contract at all.
 */
function readFixture(): Fixture {
  const relative = join("src", "features", "editor", "__fixtures__", "timeline-session.json");
  const served = new URL(`./__fixtures__/timeline-session.json`, import.meta.url);
  const candidates = [
    served.protocol === "file:" ? fileURLToPath(served) : decodeURIComponent(served.pathname.replace(/^\/@fs/, "")),
    resolve(process.cwd(), relative),
    resolve(process.cwd(), "frontend", relative),
  ];
  const found = candidates.find((candidate) => existsSync(candidate));
  if (found === undefined) {
    throw new Error(`the editor contract fixture is missing: ${relative}`);
  }
  return JSON.parse(readFileSync(found, "utf-8")) as Fixture;
}

/** Reads `$step.field` out of the answers recorded so far, as the Python replay also does. */
function expand(value: unknown, answers: Record<string, unknown>): unknown {
  if (typeof value === "string" && value.startsWith("$")) {
    const [stepId, ...rest] = value.slice(1).split(".");
    let node: unknown = answers[stepId];
    for (const key of rest) {
      node = (node as Record<string, unknown>)[key];
    }
    if (node === undefined) {
      throw new Error(`unresolved reference ${value}`);
    }
    return node;
  }
  if (Array.isArray(value)) {
    return value.map((entry) => expand(entry, answers));
  }
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, entry]) => [key, expand(entry, answers)]),
    );
  }
  return value;
}

function answersFor(fixture: Fixture, server: TestServer): Record<string, unknown> {
  const answers: Record<string, unknown> = {};
  fixture.steps.forEach((step, index) => {
    answers[step.id] = server.answers[index];
  });
  return answers;
}

// ----------------------------------------------------------------------- models

const EMPTY_STATE = {
  event_name: "",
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
};

function match(overrides: Partial<ProjectMatch>): ProjectMatch {
  return {
    match_id: "m_0001",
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
    ...overrides,
  };
}

/** The three rows the packet 09 fixture project holds, open at the end. */
function fixtureRows(): ProjectMatch[] {
  return [
    match({
      match_id: "m_0001",
      start: 10,
      end: 120.5,
      player1: "Ag",
      player2: "CrispyBacon",
      character1: "Claudio",
      character2: "Alisa",
      round_name: "Winners R1",
    }),
    match({
      match_id: "m_0002",
      start: 120.5,
      end: 240,
      player1: "CrispyBacon",
      player2: "Ag",
      character1: "Alisa",
      character2: "Claudio",
      round_name: "Winners F",
    }),
    match({
      match_id: "m_0003",
      start: 240,
      player1: "Ag",
      player2: "SPL",
      round_name: "Grand Final",
    }),
  ];
}

function fail(status: number, code: string, message: string): ApiError {
  return new ApiError({ status, code, message, retryable: false });
}

/** What a typed timestamp means, the way `services/editing.py` reads one.

  The marking card sends the operator's text and lets the service parse it, so the model has to
  agree about seconds, `MM:SS` and `HH:MM:SS` or a test would pass against a fiction.
*/
function stamp(value: unknown): number {
  if (typeof value !== "string") {
    return Number(value);
  }
  const text = value.trim();
  if (text === "") {
    return 0;
  }
  if (/^\d+(\.\d+)?$/.test(text)) {
    return Number(text);
  }
  const parts = text.split(":");
  if (parts.length < 2 || parts.length > 3) {
    throw fail(422, "invalid_timestamp", "Use seconds, MM:SS, or HH:MM:SS.");
  }
  const head = parts.length === 2 ? ["0", ...parts] : parts;
  const [hours, minutes, seconds] = head.map(Number);
  return hours * 3600 + minutes * 60 + seconds;
}

interface SentRequest {
  method: string;
  path: string;
  body: unknown;
}

interface ServerOptions {
  rows?: ProjectMatch[] | null;
  hasSourcePath?: boolean;
  missingMedia?: string[];
  recovery?: { available: boolean; dismissed_copy: boolean };
  copy?: ProjectMatch[] | null;
  roots?: Root[];
  files?: Record<string, "project" | "video">;
  event_name?: string;
}

/**
 * A model of the project API, not a stub of the client.
 *
 * It keeps a revision and a project id, mints runtime match ids in start order, closes the
 * open match before a new mark, treats a recovery copy as something that is not an edit, and
 * refuses a write built on a revision it is no longer at. That much is what this screen's
 * rules are written against; the real server's own rules stay packet 08's and packet 09's.
 */
class TestServer {
  readonly requests: SentRequest[] = [];
  readonly answers: unknown[] = [];
  readonly saves: SentRequest[] = [];
  projectId = "p-loaded";
  revision = 1;
  rows: ProjectMatch[];
  hasSourcePath: boolean;
  missingMedia: string[];
  recoveryState: { available: boolean; dismissed_copy: boolean };
  rootsList: Root[];
  files: Record<string, "project" | "video">;
  grants = new Map<string, { path: string; name: string }>();
  /** The playback states this model has prepared, by grant id. */
  prepared = new Map<string, PlaybackStateView>();
  copy: ProjectMatch[] | null = null;
  eventName: string;
  /** When set, the next recovery write is refused because the project moved underneath it. */
  conflictNextRecovery = false;

  private issued: number;
  private granted = 0;
  private loads = 0;
  private pending: { path: string; error: ApiError }[] = [];
  private holds: { path: string; gate: Promise<void> }[] = [];

  constructor(options: ServerOptions = {}) {
    this.rows = options.rows === null ? [] : (options.rows ?? fixtureRows());
    this.hasSourcePath = options.hasSourcePath ?? this.rows.length > 0;
    this.missingMedia = options.missingMedia ?? [];
    this.recoveryState = options.recovery ?? { available: false, dismissed_copy: false };
    this.copy = options.copy === undefined ? null : options.copy;
    this.rootsList = options.roots ?? [{ root_id: "root-vault", label: "vault" }];
    this.files = options.files ?? { "project.tvh.json": "project", "fightnight.mkv": "video" };
    this.eventName = options.event_name ?? (this.rows.length > 0 ? "Basement Brawl #9" : "");
    this.issued = this.rows.length;
    if (this.copy !== null && this.recoveryState.available) {
      // A waiting copy is what a previous session left behind: this one opened nothing yet.
      this.projectId = "p-empty";
      this.rows = [];
      this.hasSourcePath = false;
      this.eventName = "";
    }
  }

  get api(): EditorApi {
    return new HttpEditorApi(this);
  }

  /** Answers the next request for this path with this error, before the model sees it. */
  reject(path: string, error: ApiError): void {
    this.pending.push({ path, error });
  }

  /**
   * Freezes the next request to this path until the returned function releases it.
   *
   * A browser gives the operator no pause between a keystroke and a click, and the interesting
   * bugs live in the window where a write is already on its way. The request is still recorded
   * while it waits, so a test can see it left and act before the answer lands.
   */
  holdNext(path: string): () => void {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    this.holds.push({ path, gate });
    return () => release();
  }

  /** One accepted write from somewhere else, which makes this screen's revision stale. */
  externalWrite(command: EditorCommand, fields: CommandFields): ProjectEnvelope {
    return this.runCommand(this.revision, command, fields as Record<string, unknown>) as ProjectEnvelope;
  }

  envelope(): ProjectEnvelope {
    return {
      project_id: this.projectId,
      revision: this.revision,
      has_source_path: this.hasSourcePath,
      missing_media: [...this.missingMedia],
      recovery: { ...this.recoveryState },
      state: { ...EMPTY_STATE, event_name: this.eventName },
      matches: this.rows.map((entry) => ({ ...entry })),
    };
  }

  async request<T>(method: string, path: string, body?: Record<string, unknown>): Promise<T> {
    this.requests.push({ method, path: `${API_PREFIX}${path}`, body });
    const held = this.holds.findIndex((entry) => entry.path === path);
    if (held >= 0) {
      // Recorded on its way out, then parked: the operator gets a turn before the answer lands.
      const { gate } = this.holds.splice(held, 1)[0];
      await gate;
    }
    const queued = this.pending.findIndex((entry) => entry.path === path);
    if (queued >= 0) {
      const error = this.pending.splice(queued, 1)[0].error;
      this.answers.push({ code: error.code, status: error.status });
      throw error;
    }
    try {
      const answer = this.route(method, path, body ?? {});
      this.answers.push(answer);
      return answer as T;
    } catch (error) {
      this.answers.push(error instanceof ApiError ? { code: error.code, status: error.status } : null);
      throw error;
    }
  }

  private route(method: string, path: string, body: Record<string, unknown>): unknown {
    if (method === "GET" && path === "/project") {
      return this.envelope();
    }
    if (method === "GET" && path === "/files/roots") {
      return this.rootsList;
    }
    if (method === "POST" && path === "/files/grants") {
      return this.grant(String(body.root_id), String(body.path));
    }
    if (method === "POST" && path === "/project/load") {
      return this.loadProject(String(body.grant_id));
    }
    if (method === "POST" && path === "/project/save") {
      return this.saveProject(body);
    }
    if (method === "POST" && path === "/project/recovery") {
      return this.recoveryAction(body.action as RecoveryAction, body.expected_revision as number | undefined);
    }
    if (method === "POST" && path === "/project/commands") {
      return this.runCommand(body.expected_revision as number, body.command as EditorCommand, body);
    }
    if (method === "POST" && path === "/playback/prepare") {
      return this.preparePlayback(String(body.grant_id));
    }
    if (method === "GET" && path.startsWith("/playback/")) {
      return this.playbackState(decodeURIComponent(path.slice("/playback/".length)));
    }
    if (method === "POST" && path.startsWith("/jobs/") && path.endsWith("/cancel")) {
      // The project family never queues a playback job of its own, so a cancel over this
      // model has no job to stop; the lifecycle checks below drive a scripted API instead.
      throw fail(404, "job_not_found", "No job has this id.");
    }
    throw new Error(`unrouted ${method} ${path}`);
  }

  private grant(rootId: string, path: string): Grant {
    if (!this.rootsList.some((root) => root.root_id === rootId)) {
      throw fail(404, "root_not_found", "No approved root has this id.");
    }
    if (this.files[path] === undefined) {
      throw fail(404, "file_not_found", "There is no readable file at this path.");
    }
    const name = path.split("/").pop() as string;
    const grantId = `g-${++this.granted}`;
    this.grants.set(grantId, { path, name });
    return { grant_id: grantId, name, kind: "file", size: 1024 };
  }

  /**
   * The prepared-playback family TestServer answers: a granted recording that is ready to
   * play directly — the way a direct source or a cache hit would answer.
   *
   * These checks are about the project family around a video that plays, so the model
   * settles the preparation in its answer; the lifecycle itself (queued, running, failed,
   * cancelled, the `job_conflict` wait, the source-time map) has its own checks below,
   * over a scripted `PlaybackApi`.
   */
  private preparePlayback(grantId: string): PlaybackStateView {
    if (!this.grants.has(grantId)) {
      throw fail(404, "grant_not_found", "No grant has this id.");
    }
    const view: PlaybackStateView = {
      grant_id: grantId,
      status: "ready",
      strategy: "direct",
      explanation: "Direct playback: the browser plays the original recording.",
      playback_url: `${API_PREFIX}/media/${grantId}`,
      source_time_mapping: { source_start_time: 0, artifact_origin: 0, is_vfr: false },
      job_id: null,
      error: null,
    };
    this.prepared.set(grantId, view);
    return view;
  }

  private playbackState(grantId: string): PlaybackStateView {
    if (!this.grants.has(grantId)) {
      throw fail(404, "grant_not_found", "No grant has this id.");
    }
    const prepared = this.prepared.get(grantId);
    if (prepared !== undefined) {
      return prepared;
    }
    return {
      grant_id: grantId,
      status: "not_prepared",
      strategy: null,
      explanation: "No playback preparation has run for this recording yet.",
      playback_url: null,
      source_time_mapping: null,
      job_id: null,
      error: null,
    };
  }

  private loadProject(grantId: string): ProjectEnvelope {
    const granted = this.grants.get(grantId);
    if (granted === undefined) {
      throw fail(404, "grant_not_found", "No grant has this id.");
    }
    if (this.files[granted.path] !== "project") {
      throw fail(422, "project_invalid", "The project file is not a readable project.");
    }
    this.rows = fixtureRows();
    this.issued = this.rows.length;
    this.projectId = `p-load-${++this.loads}`;
    this.revision = 1;
    this.hasSourcePath = true;
    this.eventName = "Basement Brawl #9";
    return this.envelope();
  }

  private saveProject(body: Record<string, unknown>): ProjectEnvelope {
    this.checkRevision(body.expected_revision as number);
    if (body.grant_id !== undefined && body.grant_id !== null) {
      if (!this.grants.has(String(body.grant_id))) {
        throw fail(404, "grant_not_found", "No grant has this id.");
      }
      this.hasSourcePath = true;
    } else if (!this.hasSourcePath) {
      throw fail(422, "save_path_required", "There is no path to save this project to.");
    }
    this.saves.push({ method: "POST", path: `${API_PREFIX}/project/save`, body });
    this.recoveryState = { available: false, dismissed_copy: false };
    this.copy = null;
    return this.envelope();
  }

  private recoveryAction(action: RecoveryAction, expectedRevision?: number): ProjectEnvelope {
    if (action === "write" && this.conflictNextRecovery) {
      // The window that edits faster than the copy is written: the command was accepted, and by
      // the time the copy asks to be written at that revision the project is one ahead of it.
      this.conflictNextRecovery = false;
      this.revision += 1;
    }
    if (expectedRevision !== undefined) {
      this.checkRevision(expectedRevision);
    }
    if (action === "accept") {
      if (this.copy === null) {
        throw fail(404, "recovery_not_found", "There is no recovery copy to load.");
      }
      this.rows = this.copy.map((entry) => ({ ...entry }));
      this.issued = this.rows.length;
      this.projectId = `p-accept-${++this.loads}`;
      this.revision = 1;
      this.hasSourcePath = false;
      this.eventName = "";
      this.recoveryState = { available: true, dismissed_copy: false };
      return this.envelope();
    }
    if (action === "dismiss") {
      if (!this.recoveryState.available) {
        throw fail(404, "recovery_not_found", "There is no recovery copy to dismiss.");
      }
      this.recoveryState = { available: false, dismissed_copy: true };
      return this.envelope();
    }
    if (action === "delete") {
      this.copy = null;
      this.recoveryState = { available: false, dismissed_copy: false };
      return this.envelope();
    }
    this.copy = this.rows.map((entry) => ({ ...entry }));
    this.recoveryState = { available: true, dismissed_copy: this.recoveryState.dismissed_copy };
    return this.envelope();
  }

  private runCommand(
    expectedRevision: number,
    command: EditorCommand,
    fields: Record<string, unknown>,
  ): ProjectEnvelope {
    this.checkRevision(expectedRevision);
    const row = (id: unknown): ProjectMatch => {
      const found = this.rows.find((entry) => entry.match_id === id);
      if (found === undefined) {
        throw fail(404, "match_not_found", "No match in this session has that id.");
      }
      return found;
    };
    if (command === "mark_start") {
      this.markStart(stamp(fields.start));
    } else if (command === "set_start") {
      const target = row(fields.match_id);
      target.start = stamp(fields.start);
      this.rows = [...this.rows].sort((left, right) => left.start - right.start);
    } else if (command === "set_end") {
      const target = row(fields.match_id);
      target.end = fields.end === null || fields.end === undefined ? null : stamp(fields.end);
    } else if (command === "update_details") {
      const target = row(fields.match_id);
      for (const field of DETAIL_FIELDS) {
        if (field in fields) {
          target[field as DetailField] = String(fields[field] ?? "");
        }
      }
    } else if (command === "swap_players") {
      const target = row(fields.match_id);
      [target.player1, target.player2] = [target.player2, target.player1];
      [target.character1, target.character2] = [target.character2, target.character1];
    } else if (command === "delete_match") {
      const target = row(fields.match_id);
      this.rows = this.rows.filter((entry) => entry.match_id !== target.match_id);
    } else {
      throw fail(422, "invalid_command", "That command is not supported.");
    }
    this.revision += 1;
    return this.envelope();
  }

  private markStart(start: number): void {
    const sorted = [...this.rows].sort((left, right) => left.start - right.start);
    const previous = sorted.filter((entry) => entry.start < start).at(-1);
    if (previous !== undefined && previous.end === null) {
      previous.end = start;
    }
    this.rows = [...sorted, match({ match_id: `m_${String(++this.issued).padStart(4, "0")}`, start })].sort(
      (left, right) => left.start - right.start,
    );
  }

  private checkRevision(expected: number): void {
    if (expected !== this.revision) {
      throw fail(409, "revision_conflict", "The project changed since that revision.");
    }
  }
}

/** A media clock: what the editor reads, seeks and toggles, with no element behind it. */
class FakeVideo implements VideoAdapter {
  time = 0;
  length = 1000;
  stopped = true;
  seeks: number[] = [];
  toggles = 0;
  private listeners = new Set<VideoListener>();

  currentTime(): number {
    return this.time;
  }

  duration(): number {
    return this.length;
  }

  paused(): boolean {
    return this.stopped;
  }

  seek(seconds: number): void {
    this.time = seconds;
    this.seeks.push(seconds);
    this.publish({ kind: "time", currentTime: seconds });
  }

  togglePlay(): void {
    this.stopped = !this.stopped;
    this.toggles += 1;
  }

  subscribe(listener: VideoListener): () => void {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  /** Publishes inside `act`, because every event this screen hears re-renders it. */
  publish(event: VideoEvent): void {
    act(() => {
      for (const listener of [...this.listeners]) {
        listener(event);
      }
    });
  }

  /** What the browser does on its own as the recording runs. */
  tick(seconds: number): void {
    this.time = seconds;
    this.publish({ kind: "time", currentTime: seconds });
  }
}

/** Mounts the screen over one API, with the fake clock attached to its video element. */
function mount(
  api: EditorApi,
  video = new FakeVideo(),
  detectionApi?: DetectionApi,
  exportApi?: ExportApi,
  pollMs?: number,
) {
  const factory: VideoAdapterFactory = () => video;
  const view = render(
    <Editor
      api={api}
      createVideoAdapter={factory}
      detectionApi={detectionApi}
      exportApi={exportApi}
      pollMs={pollMs}
    />,
  );
  return { video, ...view };
}

function mountServer(
  server: TestServer,
  video = new FakeVideo(),
  detectionApi?: DetectionApi,
  exportApi?: ExportApi,
  pollMs?: number,
) {
  return mount(server.api, video, detectionApi, exportApi, pollMs);
}

/**
 * The screen with a project read and its metadata event both landed.
 *
 * The element the adapter wraps only exists once the first read has answered, so the duration
 * has to arrive after that: a clock published before the screen owns a video is a clock
 * nothing heard, which is what the playhead would say and what the tests must not rely on.
 */
async function ready(
  server: TestServer,
  detectionApi?: DetectionApi,
  exportApi?: ExportApi,
  pollMs?: number,
) {
  const view = mountServer(server, new FakeVideo(), detectionApi, exportApi, pollMs);
  await screen.findByRole("table");
  view.video.publish({ kind: "metadata", duration: view.video.length });
  return view;
}

function tableRows(): HTMLElement[] {
  const body = document.querySelector("tbody");
  return body === null ? [] : within(body as HTMLElement).getAllByRole("row");
}

/** The transport card's mono readout, exactly as the operator reads it. */
function readout(): string {
  const node = document.querySelector(".editor__time");
  return (node?.textContent ?? "").trim();
}

function cells(index: number): string[] {
  return within(tableRows()[index]).getAllByRole("cell").map((cell) => cell.textContent ?? "");
}

function sent(server: TestServer, suffix: string): SentRequest[] {
  return server.requests.filter((entry) => entry.path.endsWith(suffix));
}

function requestPaths(server: TestServer): string[] {
  return server.requests.map((entry) => entry.path);
}

async function expectRequests(server: TestServer, count: number): Promise<void> {
  await waitFor(() => expect(server.requests).toHaveLength(count));
}

/** An API whose answers one test needs to overrule, with the model behind the rest. */
function stubApi(handlers: Partial<Record<keyof EditorApi, unknown>>, server = new TestServer()): EditorApi {
  const real = server.api;
  const fallback: EditorApi = {
    project: () => real.project(),
    roots: () => real.roots(),
    grant: (rootId, path) => real.grant(rootId, path),
    load: (grantId) => real.load(grantId),
    save: (revision, grantId, allowReplace) => real.save(revision, grantId, allowReplace),
    recovery: (action, revision) => real.recovery(action, revision),
    command: (revision, command, fields) => real.command(revision, command, fields),
    mediaUrl: (grantId) => real.mediaUrl(grantId),
    playback: real.playback,
  };
  return { ...fallback, ...handlers } as EditorApi;
}

/**
 * The project family of one server's API, with no playback preparation wired.
 *
 * This is the arrangement the request-contract fixture replays: its steps are the project
 * requests, in order, and `tests/server/test_editor_contract.py` replays the same bytes
 * against the real application — whose playback answers are packet 12b's contract, pinned
 * by that packet's own route tests, not by this fixture. A screen handed this API prepares
 * nothing and points no video at anything, which is the whole of the difference.
 */
function projectOnly(server: TestServer): EditorApi {
  const real = server.api;
  return {
    project: () => real.project(),
    roots: () => real.roots(),
    grant: (rootId, path) => real.grant(rootId, path),
    load: (grantId) => real.load(grantId),
    save: (revision, grantId, allowReplace) => real.save(revision, grantId, allowReplace),
    recovery: (action, revision) => real.recovery(action, revision),
    command: (revision, command, fields) => real.command(revision, command, fields),
    mediaUrl: (grantId) => real.mediaUrl(grantId),
  };
}

// ------------------------------------------------------------------- time format

describe("elapsed time", () => {
  it("is media time, never a clock", () => {
    expect(formatElapsed(0)).toBe("0:00");
    expect(formatElapsed(9.7)).toBe("0:09");
    expect(formatElapsed(95.5)).toBe("1:35");
    expect(formatElapsed(600)).toBe("10:00");
    expect(formatElapsed(3599.99)).toBe("59:59");
  });

  it("switches to hours and pads the minutes it passes", () => {
    expect(formatElapsed(3600)).toBe("1:00:00");
    expect(formatElapsed(3735.1)).toBe("1:02:15");
    expect(formatElapsed(86399)).toBe("23:59:59");
  });

  it("says zero about a time it cannot read", () => {
    expect(formatElapsed(Number.NaN)).toBe("0:00");
    expect(formatElapsed(-5)).toBe("0:00");
  });
});

// ----------------------------------------------------------------------- startup

describe("startup", () => {
  it("says the project is being opened while the read is in flight", async () => {
    const pending = new Promise<ProjectEnvelope>(() => {});
    mount(stubApi({ project: () => pending }));

    const status = await screen.findByRole("status");
    expect(status.textContent).toContain("Opening your project");
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("shows the server's own answer when the read fails, and still offers to open", async () => {
    mount(
      stubApi({
        project: () => Promise.reject(fail(500, "internal_error", "The server failed to handle the request.")),
      }),
    );

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("The server failed to handle the request.");
    expect(alert.textContent).toContain("internal_error");
    expect(screen.getByRole("button", { name: "Open project…" })).toBeTruthy();
    expect(screen.getByText("No project is open.")).toBeTruthy();
  });

  it("reads the project once and shows what it holds", async () => {
    const server = new TestServer();
    await ready(server);

    expect(sent(server, "/project")).toHaveLength(1);
    expect(cells(0)).toEqual(["1", "0:10", "2:00", "Ag vs CrispyBacon", "Claudio / Alisa"]);
    expect(cells(2)).toEqual(["3", "4:00", "Open", "Ag vs SPL", " / "]);
  });
});

// ---------------------------------------------------------------- the match table

describe("the match table", () => {
  it("names itself and its columns in the order the envelope lists them", async () => {
    const server = new TestServer();
    await ready(server);

    const table = screen.getByRole("table");
    expect(table.getAttribute("aria-label")).toBe("Matches in this project");
    expect(within(table).getAllByRole("columnheader").map((head) => head.textContent)).toEqual([
      "#",
      "Start",
      "End",
      "Players",
      "Characters",
    ]);
  });

  it("keeps a start beyond an hour readable", async () => {
    const server = new TestServer({ rows: [match({ match_id: "m_0001", start: 3735.1, end: 7325 })] });
    await ready(server);

    expect(cells(0)).toEqual(["1", "1:02:15", "2:02:05", " vs ", " / "]);
  });

  it("selects a row on click and moves that selection to another", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[1]);
    expect(tableRows()[1].getAttribute("aria-selected")).toBe("true");
    expect(tableRows()[0].getAttribute("aria-selected")).toBe("false");

    await user.click(tableRows()[0]);
    expect(tableRows()[0].getAttribute("aria-selected")).toBe("true");
    expect(tableRows()[1].getAttribute("aria-selected")).toBe("false");
    expect(server.requests).toHaveLength(1);
  });

  it("selects a row from the keyboard when the row itself has focus", async () => {
    const server = new TestServer();
    await ready(server);

    // A row is a tab stop, which is what makes the keyboard route to it exist at all.
    expect(tableRows().every((row) => row.getAttribute("tabindex") === "0")).toBe(true);

    act(() => {
      fireEvent.keyDown(tableRows()[2], { key: "Enter" });
    });
    await waitFor(() => expect(tableRows()[2].getAttribute("aria-selected")).toBe("true"));

    act(() => {
      fireEvent.keyDown(tableRows()[1], { key: " " });
    });
    await waitFor(() => expect(tableRows()[1].getAttribute("aria-selected")).toBe("true"));
    expect(server.requests).toHaveLength(1);
  });

  it("seeks to a start from the row's own button and takes the row with it", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(within(tableRows()[1]).getByRole("button", { name: "2:00" }));
    expect(video.seeks).toEqual([120.5]);
    await waitFor(() => expect(tableRows()[1].getAttribute("aria-selected")).toBe("true"));
    expect(server.requests).toHaveLength(1);
  });

  it("operates a start button from the keyboard, which the row must not swallow", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    const start = within(tableRows()[2]).getByRole("button", { name: "4:00" });
    act(() => {
      start.focus();
    });
    expect(document.activeElement).toBe(start);

    await user.keyboard("{Enter}");
    await waitFor(() => expect(video.seeks).toEqual([240]));
    expect(tableRows()[2].getAttribute("aria-selected")).toBe("true");

    await user.keyboard(" ");
    await waitFor(() => expect(video.seeks).toEqual([240, 240]));
    // Space stayed the button's own key: the screen's play shortcut stood down.
    expect(video.toggles).toBe(0);
    expect(server.requests).toHaveLength(1);
  });

  it("shows the event name and lists missing media as a plain warning", async () => {
    const server = new TestServer({ missingMedia: ["video_path", "portrait_dir"] });
    await ready(server);

    expect(screen.getByText("Basement Brawl #9")).toBeTruthy();
    const warning = screen.getByText(/Missing media/);
    expect(warning.textContent).toContain("video_path");
    expect(warning.textContent).toContain("portrait_dir");
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

// ---------------------------------------------------------------- recovery prompt

function promptServer(copy?: ProjectMatch[]): TestServer {
  return new TestServer({
    rows: [],
    recovery: { available: true, dismissed_copy: false },
    copy: copy ?? [match({ match_id: "m_0001", start: 5 })],
  });
}

describe("the recovery prompt", () => {
  it("appears only when the first envelope says a copy is waiting", async () => {
    const server = promptServer();
    await ready(server);

    expect(await screen.findByRole("heading", { name: "Unsaved work was found", level: 3 })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Restore it" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Keep current project" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Discard it" })).toBeTruthy();
  });

  it("stays away when the only copy on disk was already dismissed", async () => {
    const server = new TestServer({
      rows: [],
      recovery: { available: false, dismissed_copy: true },
      copy: [match({ match_id: "m_0001", start: 5 })],
    });
    await ready(server);

    expect(screen.queryByRole("heading", { name: "Unsaved work was found" })).toBeNull();
    expect(sent(server, "/project/recovery")).toHaveLength(0);
  });

  it("restores the copy when asked", async () => {
    const user = userEvent.setup();
    const server = promptServer([match({ match_id: "m_0001", start: 400, player1: "DeJov3" })]);
    await ready(server);

    await user.click(screen.getByRole("button", { name: "Restore it" }));

    await waitFor(() =>
      expect(sent(server, "/project/recovery").map((entry) => entry.body)).toEqual([
        { action: "accept", expected_revision: 1 },
      ]),
    );
    expect(screen.queryByRole("heading", { name: "Unsaved work was found" })).toBeNull();
    expect(cells(0)[1]).toBe("6:40");
    expect(cells(0)[3]).toBe("DeJov3 vs ");
    expect(screen.getByText(/Nothing was written to your project file yet/)).toBeTruthy();
  });

  it("keeps the current project and leaves the copy where it is", async () => {
    const user = userEvent.setup();
    const server = promptServer();
    await ready(server);

    await user.click(screen.getByRole("button", { name: "Keep current project" }));

    await waitFor(() =>
      expect(sent(server, "/project/recovery").map((entry) => entry.body)).toEqual([
        { action: "dismiss", expected_revision: 1 },
      ]),
    );
    expect(screen.queryByRole("heading", { name: "Unsaved work was found" })).toBeNull();
    expect(screen.getByText(/not be offered again/)).toBeTruthy();
  });

  it("asks before it discards, and discards only once", async () => {
    const user = userEvent.setup();
    const server = promptServer();
    await ready(server);

    await user.click(screen.getByRole("button", { name: "Discard it" }));
    expect(sent(server, "/project/recovery")).toHaveLength(0);
    expect(await screen.findByText(/cannot be brought back/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Delete the copy" }));
    await waitFor(() =>
      expect(sent(server, "/project/recovery").map((entry) => entry.body)).toEqual([
        { action: "delete", expected_revision: 1 },
      ]),
    );
    expect(screen.queryByText(/cannot be brought back/)).toBeNull();
  });

  it("cancels the question without sending anything", async () => {
    const user = userEvent.setup();
    const server = promptServer();
    await ready(server);

    await user.click(screen.getByRole("button", { name: "Discard it" }));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.queryByText(/cannot be brought back/)).toBeNull();
    expect(sent(server, "/project/recovery")).toHaveLength(0);
    expect(screen.getByRole("heading", { name: "Unsaved work was found" })).toBeTruthy();
  });

  it("is never raised by a copy this screen wrote itself", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    video.time = 45;
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await waitFor(() => expect(sent(server, "/project/recovery")).toHaveLength(1));
    expect(server.recoveryState.available).toBe(true);
    expect(screen.queryByRole("heading", { name: "Unsaved work was found" })).toBeNull();
  });

  it("keeps the prompt on screen when the server refuses the action", async () => {
    const user = userEvent.setup();
    const server = promptServer();
    await ready(server);
    server.reject("/project/recovery", fail(404, "recovery_not_found", "There is no recovery copy to load."));

    await user.click(screen.getByRole("button", { name: "Restore it" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("There is no recovery copy to load.");
    expect(screen.getByRole("heading", { name: "Unsaved work was found" })).toBeTruthy();
  });
});

// ---------------------------------------------------------------------- opening

describe("opening files", () => {
  it("opens a project through the shared folder and the grant it is given", async () => {
    const user = userEvent.setup();
    const server = new TestServer({ rows: [], hasSourcePath: false });
    mountServer(server);
    await screen.findByRole("table");

    await user.click(screen.getByRole("button", { name: "Open project…" }));
    const picker = await screen.findByLabelText("Path to the project file");
    expect(
      within(screen.getByLabelText("Shared folder")).getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["vault"]);

    await user.type(picker, "project.tvh.json");
    await user.click(screen.getByRole("button", { name: "Open file" }));

    await expectRequests(server, 4);
    expect(requestPaths(server)).toEqual([
      `${API_PREFIX}/project`,
      `${API_PREFIX}/files/roots`,
      `${API_PREFIX}/files/grants`,
      `${API_PREFIX}/project/load`,
    ]);
    expect(server.requests[2].body).toEqual({ root_id: "root-vault", path: "project.tvh.json" });
    expect(Object.keys(server.requests[3].body as Record<string, unknown>)).toEqual(["grant_id"]);
    expect(cells(0)).toEqual(["1", "0:10", "2:00", "Ag vs CrispyBacon", "Claudio / Alisa"]);
    await waitFor(() => expect(screen.queryByLabelText("Path to the project file")).toBeNull());
  });

  it("says what to do when no folder is shared with the app", async () => {
    const user = userEvent.setup();
    const server = new TestServer({ roots: [], rows: [], hasSourcePath: false });
    mountServer(server);
    await screen.findByRole("table");

    await user.click(screen.getByRole("button", { name: "Open project…" }));

    const message = await screen.findByText(/No folders are shared with the app/);
    expect(message.textContent).toContain("Start the server with --allowed-root DIR.");
    expect(screen.queryByRole("button", { name: "Open file" })).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("plays the granted file from the media route", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(screen.getByRole("button", { name: "Open video…" }));
    await user.type(await screen.findByLabelText("Path to the video file"), "fightnight.mkv");
    await user.click(screen.getByRole("button", { name: "Play file" }));

    await waitFor(() =>
      expect(sent(server, "/files/grants").map((entry) => entry.body)).toEqual([
        { root_id: "root-vault", path: "fightnight.mkv" },
      ]),
    );
    const element = document.querySelector("video") as HTMLVideoElement;
    expect(element).toBeTruthy();
    await waitFor(() => expect(element.getAttribute("src")).toBe(`${API_PREFIX}/media/g-1`));
    // The fresh file has to describe itself before the screen claims to know its length.
    expect(readout()).toBe("0:00:00.000");
    video.publish({ kind: "metadata", duration: 1000 });
    expect(readout()).toBe("0:00:00.000 / 0:16:40.000");
    expect(screen.getByText("fightnight.mkv · 16:40 · 3 matches")).toBeTruthy();
  });

  it("shows a refused grant and leaves the project exactly as it was", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);
    server.reject("/files/grants", fail(404, "file_not_found", "There is no readable file at this path."));

    await user.click(screen.getByRole("button", { name: "Open project…" }));
    await user.type(await screen.findByLabelText("Path to the project file"), "gone.tvh.json");
    await user.click(screen.getByRole("button", { name: "Open file" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("There is no readable file at this path.");
    expect(sent(server, "/project/load")).toHaveLength(0);
    expect(cells(0)).toEqual(["1", "0:10", "2:00", "Ag vs CrispyBacon", "Claudio / Alisa"]);
  });

  it("shows a refused load and keeps the project that was already open", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);
    server.reject("/project/load", fail(422, "project_invalid", "The project file is not a readable project."));

    await user.click(screen.getByRole("button", { name: "Open project…" }));
    await user.type(await screen.findByLabelText("Path to the project file"), "project.tvh.json");
    await user.click(screen.getByRole("button", { name: "Open file" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("not a readable project");
    expect(screen.getByText("Basement Brawl #9")).toBeTruthy();
    expect(tableRows()).toHaveLength(3);
  });

  it("offers the folder by label and sends the path the operator typed", async () => {
    const user = userEvent.setup();
    const server = new TestServer({
      roots: [
        { root_id: "root-a", label: "Videos" },
        { root_id: "root-b", label: "Capture" },
      ],
    });
    await ready(server);

    await user.click(screen.getByRole("button", { name: "Open video…" }));
    await user.selectOptions(await screen.findByLabelText("Shared folder"), "root-b");
    await user.type(await screen.findByLabelText("Path to the video file"), "fightnight.mkv");
    await user.click(screen.getByRole("button", { name: "Play file" }));

    await waitFor(() => expect(sent(server, "/files/grants")).toHaveLength(1));
    expect(sent(server, "/files/grants")[0].body).toEqual({ root_id: "root-b", path: "fightnight.mkv" });
    expect(document.body.textContent).not.toContain("/home");
  });
});

describe("the shell's File → Open Video…", () => {
  afterEach(() => {
    delete window.tvhDesktop;
  });

  /** A bridge that holds the Editor's listener, so a check can deliver a pick's delivery. */
  function bridge() {
    let deliver: ((message: OpenVideoMessage) => void) | undefined;
    window.tvhDesktop = {
      openWindow: vi.fn(),
      onOpenVideo: vi.fn((callback: (message: OpenVideoMessage) => void) => {
        deliver = callback;
        return () => {
          deliver = undefined;
        };
      }),
    };
    return {
      deliver: (message: OpenVideoMessage) => {
        act(() => {
          deliver?.(message);
        });
      },
    };
  }

  it("prefills the video picker with the picked file's name, and the grant follows it", async () => {
    const user = userEvent.setup();
    const shell = bridge();
    const server = new TestServer({ files: { "fightnight.mkv": "video" } });
    await ready(server);

    shell.deliver("/exports/vods/fightnight.mkv");

    // The pick is an absolute path and the grant route refuses those, so the box gets the file's
    // name — the whole path when the file sits directly under a shared folder.
    const picker = await screen.findByLabelText("Path to the video file");
    expect((picker as HTMLInputElement).value).toBe("fightnight.mkv");
    expect(screen.getByText(/The desktop picker chose fightnight\.mkv/)).toBeTruthy();
    expect(screen.getByText(/path under one of its shared folders/)).toBeTruthy();

    // The existing submit is the only thing that grants: the shared folder and the path the
    // operator confirms, exactly as the control in the Project card sends it.
    await user.click(screen.getByRole("button", { name: "Play file" }));

    await waitFor(() => expect(sent(server, "/files/grants")).toHaveLength(1));
    expect(sent(server, "/files/grants")[0].body).toEqual({
      root_id: "root-vault",
      path: "fightnight.mkv",
    });
  });

  it("prefills the project picker with the picked project's name", async () => {
    const shell = bridge();
    const server = new TestServer({
      rows: [],
      hasSourcePath: false,
      files: { "project.tvh.json": "project" },
    });
    mountServer(server);
    await screen.findByRole("table");

    shell.deliver("/exports/vods/project.tvh.json");

    const picker = await screen.findByLabelText("Path to the project file");
    expect((picker as HTMLInputElement).value).toBe("project.tvh.json");
    expect(screen.getByRole("heading", { name: "Open a project", level: 4 })).toBeTruthy();
  });

  it("opens a video grant directly, without the form or a grant call", async () => {
    const shell = bridge();
    const server = new TestServer({ files: { "fightnight.mkv": "video" } });
    // The native grant id is the backend's to mint; the model only knows the grants it
    // issued itself, so the check seeds the one the shell's request earned.
    server.grants.set("g-native", { path: "fightnight.mkv", name: "fightnight.mkv" });
    const { video } = await ready(server);

    shell.deliver({ kind: "video", grant_id: "g-native", name: "fightnight.mkv" });

    // No form, no folder to confirm, no pre-fill notice: the grant is the open.
    expect(screen.queryByLabelText("Path to the video file")).toBeNull();
    expect(screen.queryByText(/The desktop picker chose/)).toBeNull();
    // The prepare flow starts from the adopted media: the model is asked to prepare it...
    await waitFor(() => expect(sent(server, "/playback/prepare")).toHaveLength(1));
    expect(sent(server, "/playback/prepare")[0].body).toEqual({ grant_id: "g-native" });
    // ...the video is pointed at the ready preparation's URL, and the browser's own grant
    // route is never called: the shell already earned this grant.
    const element = document.querySelector("video") as HTMLVideoElement;
    expect(element).toBeTruthy();
    await waitFor(() => expect(element.getAttribute("src")).toBe(`${API_PREFIX}/media/g-native`));
    expect(sent(server, "/files/grants")).toHaveLength(0);
    video.publish({ kind: "metadata", duration: 1000 });
    expect(readout()).toBe("0:00:00.000 / 0:16:40.000");
  });

  it("loads a project grant directly, through the load route the form's submit uses", async () => {
    const shell = bridge();
    const server = new TestServer({
      rows: [],
      hasSourcePath: false,
      files: { "project.tvh.json": "project" },
    });
    server.grants.set("g-native-proj", {
      path: "project.tvh.json",
      name: "project.tvh.json",
    });
    mountServer(server);
    await screen.findByRole("table");

    shell.deliver({ kind: "project", grant_id: "g-native-proj", name: "project.tvh.json" });

    await waitFor(() => expect(sent(server, "/project/load")).toHaveLength(1));
    expect(sent(server, "/project/load")[0].body).toEqual({ grant_id: "g-native-proj" });
    // The loaded project is on screen, no form was opened, and no grant was re-earned.
    expect(tableRows()).toHaveLength(3);
    expect(screen.queryByLabelText("Path to the project file")).toBeNull();
    expect(sent(server, "/files/grants")).toHaveLength(0);
  });

  it("stays exactly as it was when there is no shell to pick for it", async () => {
    const server = new TestServer();
    await ready(server);

    expect(screen.queryByLabelText("Path to the video file")).toBeNull();
    expect(screen.queryByRole("button", { name: "Play file" })).toBeNull();
  });
});

// --------------------------------------------------------------------- commands

describe("timeline commands", () => {
  it("marks a start at the playhead and adopts the envelope that comes back", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 500;

    await user.click(screen.getByRole("button", { name: "Insert New Match" }));

    await waitFor(() => expect(tableRows()).toHaveLength(4));
    expect(sent(server, "/project/commands")[0].body).toEqual({
      expected_revision: 1,
      command: "mark_start",
      start: 500,
    });
    expect(cells(3)[1]).toBe("8:20");
    expect(server.revision).toBe(2);
  });

  it("marks with the playhead the clock reached on its own", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    video.tick(302.5);
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toMatchObject({ start: 302.5 });
  });

  it("sets and clears the end of the selected match", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(tableRows()[2]);
    video.time = 512.25;
    await user.click(screen.getByRole("button", { name: "End Now" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toEqual({
      expected_revision: 1,
      command: "set_end",
      match_id: "m_0003",
      end: 512.25,
    });
    await waitFor(() => expect(cells(2)[2]).toBe("8:32"));

    await user.clear(screen.getByRole("textbox", { name: "End" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toEqual({
      expected_revision: 2,
      command: "set_end",
      match_id: "m_0003",
      end: null,
    });
    await waitFor(() => expect(cells(2)[2]).toBe("Open"));
  });

  it("swaps the players of the selected match", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.click(screen.getByRole("button", { name: "Swap" }));

    await waitFor(() => expect(cells(0)).toEqual(["1", "0:10", "2:00", "CrispyBacon vs Ag", "Alisa / Claudio"]));
    expect(sent(server, "/project/commands")[0].body).toEqual({
      expected_revision: 1,
      command: "swap_players",
      match_id: "m_0001",
    });
  });

  it("asks before it deletes, then takes the row out", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[1]);
    await user.click(screen.getByRole("button", { name: "Delete match" }));
    expect(sent(server, "/project/commands")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Delete the row" }));

    await waitFor(() => expect(tableRows()).toHaveLength(2));
    expect(sent(server, "/project/commands")[0].body).toEqual({
      expected_revision: 1,
      command: "delete_match",
      match_id: "m_0002",
    });
    expect(sent(server, "/project/recovery")).toHaveLength(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText(/comes out of the timeline/)).toBeNull();
  });

  it("writes the unsaved-work copy after every accepted command", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 45;

    await user.click(screen.getByRole("button", { name: "Insert New Match" }));

    await expectRequests(server, 3);
    expect(requestPaths(server)).toEqual([
      `${API_PREFIX}/project`,
      `${API_PREFIX}/project/commands`,
      `${API_PREFIX}/project/recovery`,
    ]);
    expect(sent(server, "/project/recovery")[0].body).toEqual({ action: "write", expected_revision: 2 });
  });

  it("says so quietly when the copy failed, without hiding the edit", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 45;
    server.reject("/project/recovery", fail(500, "project_write_failed", "The project file could not be written."));

    await user.click(screen.getByRole("button", { name: "Insert New Match" }));

    await waitFor(() => expect(tableRows()).toHaveLength(4));
    expect(
      screen.getAllByRole("status").some((node) => (node.textContent ?? "").includes("copy was not written")),
    ).toBe(true);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows a refused command and sends nothing more", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 10;
    server.reject("/project/commands", fail(409, "match_duplicate_start", "A match start is already close to this time."));

    await user.click(screen.getByRole("button", { name: "Insert New Match" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("A match start is already close to this time.");
    expect(tableRows()).toHaveLength(3);
    expect(sent(server, "/project/recovery")).toHaveLength(0);
  });

  it("clears the selection and the draft when the project changes underneath them", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const moved: ProjectEnvelope = { ...server.envelope(), project_id: "p-another-vod" };
    const { video } = mount(stubApi({ command: async () => moved }, server));
    await screen.findByRole("table");
    void video;

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "P1" }), "x");
    expect(tableRows()[0].getAttribute("aria-selected")).toBe("true");

    await user.click(screen.getByRole("button", { name: "Swap" }));

    await waitFor(() => expect(screen.queryByRole("textbox", { name: "P1" })).toBeNull());
    expect(tableRows().every((row) => row.getAttribute("aria-selected") === "false")).toBe(true);
  });
});

// ----------------------------------------------------------------------- drafts

describe("the match form", () => {
  it("edits a local draft and sends only what changed on Apply", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    const player1 = screen.getByRole("textbox", { name: "P1" }) as HTMLInputElement;
    expect(player1.value).toBe("Ag");
    expect(server.requests).toHaveLength(1);

    await user.type(player1, "eJab");
    await user.type(screen.getByRole("textbox", { name: "Notes" }), "bone spur");
    expect(sent(server, "/project/commands")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Apply Details" }));

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toEqual({
      expected_revision: 1,
      command: "update_details",
      match_id: "m_0001",
      player1: "AgeJab",
      notes: "bone spur",
    });
    await waitFor(() => expect(cells(0)[3]).toBe("AgeJab vs CrispyBacon"));
    expect((screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement).value).toBe("bone spur");
  });

  it("flushes the draft before another row is selected", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Round" }), " GF");
    await user.click(tableRows()[1]);

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toEqual({
      expected_revision: 1,
      command: "update_details",
      match_id: "m_0001",
      round_name: "Winners R1 GF",
    });
    await waitFor(() => expect(tableRows()[1].getAttribute("aria-selected")).toBe("true"));
    expect((screen.getByRole("textbox", { name: "Round" }) as HTMLInputElement).value).toBe("Winners F");
  });

  it("sends nothing when the draft says what the row already said", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    const player1 = screen.getByRole("textbox", { name: "P1" });
    await user.clear(player1);
    await user.type(player1, "Ag");
    await user.click(tableRows()[1]);

    await waitFor(() => expect(tableRows()[1].getAttribute("aria-selected")).toBe("true"));
    expect(sent(server, "/project/commands")).toHaveLength(0);
  });

  it("keeps the selection and the draft when the flush is refused", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);
    server.reject("/project/commands", fail(404, "match_not_found", "No match in this session has that id."));

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "P2" }), "?");
    await user.click(tableRows()[2]);

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("No match in this session has that id.");
    expect(tableRows()[0].getAttribute("aria-selected")).toBe("true");
    expect(tableRows()[2].getAttribute("aria-selected")).toBe("false");
    expect((screen.getByRole("textbox", { name: "P2" }) as HTMLInputElement).value).toBe("CrispyBacon?");
  });

  it("reapplies only the field the operator touched, not a row that moved elsewhere", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    // Notes is the only field touched here.
    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Notes" }), "bone spur");

    // Another window renames the player on the same match, which this screen has never edited.
    server.externalWrite("update_details", { match_id: "m_0001", player1: "Carol" });
    await user.click(screen.getByRole("button", { name: "Apply Details" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("This project changed in another window.");

    await user.click(screen.getByRole("button", { name: "Reload project" }));
    await waitFor(() => expect(sent(server, "/project")).toHaveLength(2));
    expect((screen.getByRole("textbox", { name: "P1" }) as HTMLInputElement).value).toBe("Carol");
    expect((screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement).value).toBe(
      "bone spur",
    );

    await user.click(await screen.findByRole("button", { name: "Apply my changes again" }));

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    // The resend carries the notes and nothing else: player1 is not reverted to "Ag".
    expect(sent(server, "/project/commands")[1].body).toEqual({
      expected_revision: 2,
      command: "update_details",
      match_id: "m_0001",
      notes: "bone spur",
    });
    await waitFor(() => expect(cells(0)[3]).toBe("Carol vs CrispyBacon"));
  });

  it("sends only the drafted field after another command moved the same row", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Character 1" }), "!?");
    // Swap is accepted against the same row the draft is open on, and moves the pair under it.
    await user.click(screen.getByRole("button", { name: "Swap" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(cells(0)).toEqual(["1", "0:10", "2:00", "CrispyBacon vs Ag", "Alisa / Claudio"]);
    expect((screen.getByRole("textbox", { name: "Character 1" }) as HTMLInputElement).value).toBe(
      "Claudio!?",
    );

    await user.click(screen.getByRole("button", { name: "Apply Details" }));

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    const body = sent(server, "/project/commands")[1].body as Record<string, unknown>;
    expect(Object.keys(body).sort()).toEqual(["character1", "command", "expected_revision", "match_id"]);
    expect(body).toMatchObject({
      expected_revision: 2,
      command: "update_details",
      match_id: "m_0001",
      character1: "Claudio!?",
    });
    // The swap this screen itself accepted survives its own draft flush.
    await waitFor(() => expect(cells(0)[3]).toBe("CrispyBacon vs Ag"));
  });

  it("applies a changed field once, and no field a second time", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Character 1" }), "o");
    await user.click(screen.getByRole("button", { name: "Apply Details" }));

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toMatchObject({ character1: "Claudioo" });
    expect(sent(server, "/project/recovery")).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await expectRequests(server, 3);
    expect(sent(server, "/project/commands")).toHaveLength(1);
  });

  it("keeps an edit made while a write was in flight, even back to the old value", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    const notes = screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement;
    await user.type(notes, "sent note");

    const release = server.holdNext("/project/commands");
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toMatchObject({
      command: "update_details",
      notes: "sent note",
    });

    // The operator takes the field back to what it was while the write is still on its way.
    await user.clear(notes);
    release();

    // The accepted value must not walk back onto the screen, and the newer one stays pending.
    await waitFor(() => expect(sent(server, "/project/recovery")).toHaveLength(1));
    expect(notes.value).toBe("");

    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toEqual({
      expected_revision: 2,
      command: "update_details",
      match_id: "m_0001",
      notes: "",
    });
    expect(sent(server, "/project/recovery")).toHaveLength(2);
    // read, the accepted patch, its copy, the newer edit, its copy - and no fourth write.
    expect(server.requests).toHaveLength(5);
  });
});

// --------------------------------------------------------------------- keyboard

describe("keyboard control", () => {
  it("plays and pauses with Space", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.keyboard(" ");
    expect(video.toggles).toBe(1);
    expect(screen.getByRole("button", { name: "Pause" })).toBeTruthy();

    await user.keyboard(" ");
    expect(video.toggles).toBe(2);
    expect(screen.getByRole("button", { name: "Play" })).toBeTruthy();
    expect(server.requests).toHaveLength(1);
  });

  it("seeks five seconds with the arrows and one with Shift", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 100;

    await user.keyboard("{ArrowRight}");
    await user.keyboard("{ArrowLeft}");
    await user.keyboard("{ArrowLeft}");
    await user.keyboard("{Shift>}{ArrowRight}{/Shift}");

    expect(video.seeks).toEqual([105, 100, 95, 96]);
    expect(readout()).toBe("0:01:36.000 / 0:16:40.000");
  });

  it("marks a start with M and sets an end with E", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 260;

    await user.keyboard("m");
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toMatchObject({ command: "mark_start", start: 260 });

    await user.click(tableRows()[2]);
    await user.keyboard("E");
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toEqual({
      expected_revision: 2,
      command: "set_end",
      match_id: "m_0003",
      end: 260,
    });
  });

  it("moves the selection with Up and Down, applying what was typed first", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.keyboard("{ArrowDown}");
    await waitFor(() => expect(tableRows()[0].getAttribute("aria-selected")).toBe("true"));

    const player1 = screen.getByRole("textbox", { name: "P1" });
    await user.type(player1, "x");
    // The shortcut is off while a field has the keyboard, so the row is where it resumes.
    act(() => {
      player1.blur();
    });
    await user.keyboard("{ArrowDown}");
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toMatchObject({
      command: "update_details",
      match_id: "m_0001",
      player1: "Agx",
    });
    await waitFor(() => expect(tableRows()[1].getAttribute("aria-selected")).toBe("true"));

    await user.keyboard("{ArrowUp}");
    await waitFor(() => expect(tableRows()[0].getAttribute("aria-selected")).toBe("true"));
    expect(sent(server, "/project/commands")).toHaveLength(1);

    await user.keyboard("{ArrowUp}");
    expect(tableRows()[0].getAttribute("aria-selected")).toBe("true");
  });

  it("lets a field keep every key it is given", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(tableRows()[0]);
    const notes = screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement;
    await user.click(notes);
    await user.keyboard("Memo ");

    expect(notes.value).toBe("Memo ");
    expect(sent(server, "/project/commands")).toHaveLength(0);
    expect(video.toggles).toBe(0);
    expect(video.seeks).toEqual([]);
  });

  it("keeps the folder picker's keys out of the timeline", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(screen.getByRole("button", { name: "Open video…" }));
    const folder = await screen.findByLabelText("Shared folder");
    await user.click(folder);
    await user.keyboard("m ");

    expect(sent(server, "/project/commands")).toHaveLength(0);
    expect(video.toggles).toBe(0);
    expect((folder as HTMLSelectElement).value).toBe("root-vault");
  });

  it("leaves Space to a control the browser would activate with it", async () => {
    const server = new TestServer();
    const { video } = await ready(server);

    const play = screen.getByRole("button", { name: "Play" });
    act(() => {
      play.focus();
    });
    expect(document.activeElement).toBe(play);

    // The screen must not play at the same time the control takes the key.
    act(() => {
      fireEvent.keyDown(play, { key: " " });
    });
    expect(video.toggles).toBe(0);

    act(() => {
      fireEvent.keyDown(document.body, { key: " " });
    });
    expect(video.toggles).toBe(1);
    expect(server.requests).toHaveLength(1);
  });

  it("lists the shortcuts in a disclosure", async () => {
    const server = new TestServer();
    await ready(server);

    const disclosure = screen.getByText("Keyboard shortcuts").closest("details");
    expect(disclosure).toBeTruthy();
    const list = disclosure?.textContent ?? "";
    for (const key of ["Space", "Left", "Right", "M", "E", "Up", "Down", "Shift"]) {
      expect(list).toContain(key);
    }
  });
});

// ---------------------------------------------------------- saving and dirtiness

describe("saving and dirty state", () => {
  it("shows nothing is to save until a command moves ahead of the last save", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    expect(screen.queryByText("Unsaved changes")).toBeNull();
    video.time = 45;
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await waitFor(() => expect(screen.getByText("Unsaved changes")).toBeTruthy());
    expect(window.sessionStorage.getItem(`tvh:editor:saved:${server.projectId}`)).toBe("1");

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent(server, "/project/save")).toHaveLength(1));
    expect(sent(server, "/project/save")[0].body).toEqual({ expected_revision: 2 });
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
    expect(window.sessionStorage.getItem(`tvh:editor:saved:${server.projectId}`)).toBe("2");
  });

  it("still calls a project dirty when the page is reloaded before saving", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const first = await ready(server);
    first.video.time = 45;
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await waitFor(() => expect(screen.getByText("Unsaved changes")).toBeTruthy());

    first.unmount();
    mountServer(server);
    await screen.findByRole("table");
    expect(screen.getByText("Unsaved changes")).toBeTruthy();
  });

  it("claims a project clean again when a reloaded page has nothing to save", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const first = await ready(server);
    first.video.time = 45;
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());

    first.unmount();
    mountServer(server);
    await screen.findByRole("table");
    expect(screen.queryByText("Unsaved changes")).toBeNull();
  });

  it("warns before the page goes away with unsaved work, and not after a save", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    video.time = 45;
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await waitFor(() => expect(screen.getByText("Unsaved changes")).toBeTruthy());

    const leaving = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(leaving);
    expect(leaving.defaultPrevented).toBe(true);

    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
    const safe = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(safe);
    expect(safe.defaultPrevented).toBe(false);
  });

  it("asks where to put a project that has never been saved", async () => {
    const user = userEvent.setup();
    const server = new TestServer({
      rows: [match({ match_id: "m_0001", start: 5, end: 40 })],
      hasSourcePath: false,
    });
    await ready(server);

    await user.click(screen.getByRole("button", { name: "Save" }));
    const path = await screen.findByLabelText("Path to save to");
    await user.type(path, "project.tvh.json");
    await user.click(screen.getByRole("button", { name: "Save file" }));

    await waitFor(() => expect(sent(server, "/project/save")).toHaveLength(1));
    expect(sent(server, "/files/grants").map((entry) => entry.body)).toEqual([
      { root_id: "root-vault", path: "project.tvh.json" },
    ]);
    expect(Object.keys(sent(server, "/project/save")[0].body as Record<string, unknown>).sort()).toEqual([
      "expected_revision",
      "grant_id",
    ]);
    await waitFor(() => expect(screen.queryByText("Unsaved changes")).toBeNull());
  });

  it("shows a refused save without losing what it was saving", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 45;
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await waitFor(() => expect(tableRows()).toHaveLength(4));
    server.reject("/project/save", fail(409, "project_exists", "A project file already exists there."));

    await user.click(screen.getByRole("button", { name: "Save" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("A project file already exists there.");
    expect(tableRows()).toHaveLength(4);
    expect(screen.getByText("Unsaved changes")).toBeTruthy();
  });

  it("offers no Save while the first read is still in flight", async () => {
    const pending = new Promise<ProjectEnvelope>(() => {});
    mount(stubApi({ project: () => pending }));
    const status = await screen.findByRole("status");
    expect(status.textContent).toContain("Opening your project");

    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    expect(screen.queryByText("Selected Match")).toBeNull();
  });
});

// --------------------------------------------------------------------- conflict

describe("a project that changed elsewhere", () => {
  it("says so, and sends nothing else on its own", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 45;
    server.externalWrite("swap_players", { match_id: "m_0002" });

    await user.click(screen.getByRole("button", { name: "Insert New Match" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("This project changed in another window.");
    expect(screen.getByRole("button", { name: "Reload project" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Apply my changes again" })).toBeNull();
    await expectRequests(server, 2);
  });

  it("re-reads the project and keeps what was typed", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "P1" }), "x");
    server.externalWrite("swap_players", { match_id: "m_0002" });
    await user.click(screen.getByRole("button", { name: "Apply Details" }));

    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Reload project" }));

    await waitFor(() => expect(sent(server, "/project")).toHaveLength(2));
    expect(await screen.findByRole("button", { name: "Apply my changes again" })).toBeTruthy();
    expect((screen.getByRole("textbox", { name: "P1" }) as HTMLInputElement).value).toBe("Agx");
    expect(sent(server, "/project/commands")).toHaveLength(1);
  });

  it("sends the draft again at the revision it just read", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Character 2" }), "!");
    server.externalWrite("swap_players", { match_id: "m_0002" });
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Reload project" }));

    await user.click(await screen.findByRole("button", { name: "Apply my changes again" }));

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toEqual({
      expected_revision: 2,
      command: "update_details",
      match_id: "m_0001",
      character2: "Alisa!",
    });
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(requestPaths(server)).toEqual([
      `${API_PREFIX}/project`,
      `${API_PREFIX}/project/commands`,
      `${API_PREFIX}/project`,
      `${API_PREFIX}/project/commands`,
      `${API_PREFIX}/project/recovery`,
    ]);
  });

  it("closes the warning after a reload when the row it was editing is gone", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[1]);
    await user.type(screen.getByRole("textbox", { name: "P1" }), "z");
    server.externalWrite("delete_match", { match_id: "m_0002" });
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await screen.findByRole("alert");

    await user.click(screen.getByRole("button", { name: "Reload project" }));

    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(screen.queryByRole("button", { name: "Apply my changes again" })).toBeNull();
    expect(tableRows()).toHaveLength(2);
    expect(screen.queryByRole("textbox", { name: "P1" })).toBeNull();
  });

  it("keeps the other window's mark once the project is re-read", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);
    video.time = 45;
    server.externalWrite("mark_start", { start: 550 });

    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Reload project" }));

    await waitFor(() => expect(tableRows()).toHaveLength(4));
    expect(cells(3)[1]).toBe("9:10");
    expect(sent(server, "/project/commands")).toHaveLength(1);
  });

  it("treats a copy refused for its revision as the conflict it is", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Notes" }), "bone spur");
    video.time = 45;
    server.conflictNextRecovery = true;

    await user.click(screen.getByRole("button", { name: "Insert New Match" }));

    // The mark was accepted, so its envelope is the state; the copy that followed is the conflict.
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("This project changed in another window.");
    await waitFor(() => expect(tableRows()).toHaveLength(4));
    expect(screen.getByRole("button", { name: "Reload project" })).toBeTruthy();
    // Nothing about the refused copy is repeated on its own: one command, one copy attempt.
    expect(sent(server, "/project/commands")).toHaveLength(1);
    expect(sent(server, "/project/recovery")).toHaveLength(1);
    expect(sent(server, "/project")).toHaveLength(1);
    expect((screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement).value).toBe(
      "bone spur",
    );

    await user.click(screen.getByRole("button", { name: "Reload project" }));
    await waitFor(() => expect(sent(server, "/project")).toHaveLength(2));
    expect((screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement).value).toBe(
      "bone spur",
    );

    await user.click(await screen.findByRole("button", { name: "Apply my changes again" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toEqual({
      expected_revision: 3,
      command: "update_details",
      match_id: "m_0001",
      notes: "bone spur",
    });
  });

  it("retires the patch a reapply accepted, so nothing is written twice", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Notes" }), "bone spur");
    server.externalWrite("swap_players", { match_id: "m_0002" });
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Reload project" }));
    await user.click(await screen.findByRole("button", { name: "Apply my changes again" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(server.requests).toHaveLength(5);

    // The accepted notes are now the row, not a pending edit: neither Apply nor selecting another
    // row has anything left to send, and no revision or recovery copy is bought by nothing.
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await user.click(tableRows()[1]);
    await waitFor(() => expect(tableRows()[1].getAttribute("aria-selected")).toBe("true"));
    expect(sent(server, "/project/commands")).toHaveLength(2);
    expect(sent(server, "/project/recovery")).toHaveLength(1);
    expect(server.requests).toHaveLength(5);
    expect((screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement).value).toBe("");

    // What the operator types next is its own patch, and the retired notes do not ride along.
    await user.type(screen.getByRole("textbox", { name: "Round" }), " GF");
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(3));
    expect(sent(server, "/project/commands")[2].body).toEqual({
      expected_revision: 3,
      command: "update_details",
      match_id: "m_0002",
      round_name: "Winners F GF",
    });
    expect(sent(server, "/project/recovery")).toHaveLength(2);
  });

  it("keeps a conflict raised by the reapply's own copy", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.type(screen.getByRole("textbox", { name: "Notes" }), "tip");
    server.externalWrite("swap_players", { match_id: "m_0002" });
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Reload project" }));

    // The resend is accepted, and the copy that follows it finds the project one ahead again.
    server.conflictNextRecovery = true;
    await user.click(screen.getByRole("button", { name: "Apply my changes again" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("This project changed in another window.");
    expect(screen.getByRole("button", { name: "Reload project" })).toBeTruthy();
    // read, refused write, reload, accepted resend, refused copy - and nothing repeats.
    await expectRequests(server, 5);
    expect(sent(server, "/project/commands")).toHaveLength(2);
    expect(sent(server, "/project/recovery")).toHaveLength(1);
    expect(sent(server, "/project")).toHaveLength(2);

    // The new conflict is a real one, so the same way out still works.
    await user.click(screen.getByRole("button", { name: "Reload project" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    await expectRequests(server, 6);
    expect(sent(server, "/project/commands")).toHaveLength(2);
  });

  it("keeps an edit made while the conflict reapply was in flight", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    const notes = screen.getByRole("textbox", { name: "Notes" }) as HTMLTextAreaElement;
    await user.type(notes, "tip");
    server.externalWrite("swap_players", { match_id: "m_0002" });
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Reload project" }));

    const release = server.holdNext("/project/commands");
    await user.click(screen.getByRole("button", { name: "Apply my changes again" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toMatchObject({
      expected_revision: 2,
      notes: "tip",
    });

    // Back to the original value before the resend lands: the newer keystroke is the operator's.
    await user.clear(notes);
    release();

    await waitFor(() => expect(sent(server, "/project/recovery")).toHaveLength(1));
    expect(notes.value).toBe("");

    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(3));
    expect(sent(server, "/project/commands")[2].body).toEqual({
      expected_revision: 3,
      command: "update_details",
      match_id: "m_0001",
      notes: "",
    });
    // read, refused write, reload, accepted resend, copy, the newer edit, its copy - no fourth.
    expect(sent(server, "/project/recovery")).toHaveLength(2);
    await expectRequests(server, 7);
  });
});

// --------------------------------------------------------- the request contract

describe("the request contract", () => {
  it("sends exactly the bodies the fixture lists, in order", async () => {
    const user = userEvent.setup();
    const server = new TestServer({
      rows: null,
      hasSourcePath: false,
      files: { [FIXTURE.project_file]: "project", [FIXTURE.video_file]: "video" },
    });
    // The fixture is the project contract, and the real application replays these same
    // bytes; its playback answers belong to packet 12b's own route tests, so this session
    // is mounted without a playback family — see `projectOnly` for what that means.
    const { video } = mount(projectOnly(server));
    await screen.findByRole("table");

    // The startup read, then the folder, the grant and the load.
    await user.click(screen.getByRole("button", { name: "Open project…" }));
    await expectRequests(server, 2);
    await user.type(await screen.findByLabelText("Path to the project file"), FIXTURE.project_file);
    await user.click(screen.getByRole("button", { name: "Open file" }));
    await expectRequests(server, 4);
    await screen.findByRole("table");

    // The recording: the folder again, and one more grant.
    await user.click(screen.getByRole("button", { name: "Open video…" }));
    await expectRequests(server, 5);
    await user.type(await screen.findByLabelText("Path to the video file"), FIXTURE.video_file);
    await user.click(screen.getByRole("button", { name: "Play file" }));
    await expectRequests(server, 6);

    // A mark at the playhead, then an end, each followed by the copy.
    await user.click(tableRows()[0]);
    video.time = FIXTURE.playhead.mark_start;
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await expectRequests(server, 8);
    video.time = FIXTURE.playhead.set_end;
    await user.click(screen.getByRole("button", { name: "End Now" }));
    await expectRequests(server, 10);

    // Another window writes, so the next end is refused before its command is read.
    const stale = FIXTURE.steps.find((step) => step.other_window !== undefined) as FixtureStep;
    server.externalWrite(
      stale.other_window?.command as EditorCommand,
      expand(stale.other_window, answersFor(FIXTURE, server)) as CommandFields,
    );
    video.time = 99;
    await user.click(screen.getByRole("button", { name: "End Now" }));
    await expectRequests(server, 11);
    expect((await screen.findByRole("alert")).textContent).toContain("changed in another window");

    // The reload the conflict screen offers, then the draft it kept.
    await user.click(screen.getByRole("button", { name: "Reload project" }));
    await expectRequests(server, 12);
    await user.type(screen.getByRole("textbox", { name: "P1" }), "pit");
    await user.click(screen.getByRole("button", { name: "Apply Details" }));
    await expectRequests(server, 14);

    // Swap, clear the end, delete the second row, and save where it came from.
    await user.click(screen.getByRole("button", { name: "Swap" }));
    await expectRequests(server, 16);
    await user.clear(screen.getByRole("textbox", { name: "End" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    await expectRequests(server, 18);
    await user.click(tableRows()[1]);
    await user.click(screen.getByRole("button", { name: "Delete match" }));
    await user.click(screen.getByRole("button", { name: "Delete the row" }));
    await expectRequests(server, 20);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await expectRequests(server, FIXTURE.steps.length);
    expect(screen.queryByText("Unsaved changes")).toBeNull();

    const answers = answersFor(FIXTURE, server);
    const expected = FIXTURE.steps.map((step) => ({
      method: step.method,
      path: step.path,
      // The fixture spells "no body" as null because JSON has no undefined; the client
      // sends nothing at all, which is what the recorder saw.
      body: step.body === null ? undefined : expand(step.body, answers),
    }));
    expect(server.requests).toEqual(expected);
    expect(expected.map((step) => step.method)).toEqual(FIXTURE.steps.map((step) => step.method));
    expect(JSON.stringify(answers["stale-set-end"])).toContain("revision_conflict");
  });
});

// ---------------------------------------------------------------- shell contract

const HEALTH: Health = { status: "ok", api_version: 1, instance_id: "i", build_id: null };
const SESSION: Session = { csrf_token: "csrf-never-shown" };

function shellClient(project: boolean): AppApiClient {
  return {
    health: () => Promise.resolve(HEALTH),
    session: () => Promise.resolve(SESSION),
    capabilities: () =>
      Promise.resolve<Capabilities>({
        mode: "server",
        features: { project, editing: project, jobs: true, file_grants: true },
        has_roots: true,
      }),
  };
}

describe("the editor inside the shell", () => {
  it("replaces the placeholder under the workspace heading it was given", async () => {
    const server = new TestServer();
    render(<App client={shellClient(true)} editorApi={server.api} />);

    const heading = await screen.findByRole("heading", { name: "VOD Editor", level: 2 });
    const table = await screen.findByRole("table");
    expect(heading.parentElement?.contains(table)).toBe(true);
    expect(screen.queryByText("The match editor will appear here.")).toBeNull();
    expect(screen.getByRole("heading", { name: "Project", level: 3 })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Playback" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Marking" })).toBeTruthy();
  });

  it("keeps the placeholder it was built with when no editor is handed to it", async () => {
    render(<App client={shellClient(true)} />);

    await screen.findByRole("heading", { name: "VOD Editor", level: 2 });
    expect(screen.getByText("The match editor will appear here.")).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("adds no landmark and no heading above the workspace's own", async () => {
    const server = new TestServer();
    render(<App client={shellClient(true)} editorApi={server.api} />);
    await screen.findByRole("table");

    expect(screen.getAllByRole("main")).toHaveLength(1);
    // The desktop frame draws no page banner: a window is named by its title bar, not by an
    // heading the mockup does not have.
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
    expect(screen.getAllByRole("heading", { level: 2 }).map((node) => node.textContent)).toEqual([
      "VOD Editor",
    ]);
    for (const heading of screen.getAllByRole("heading")) {
      const level = Number(heading.getAttribute("aria-level") ?? heading.tagName.slice(1));
      expect(level).toBeGreaterThanOrEqual(1);
      expect(level).toBeLessThanOrEqual(4);
    }
  });

  it("stays out of the way when the project feature is off", async () => {
    render(<App client={shellClient(false)} editorApi={new TestServer().api} />);

    await screen.findByRole("heading", { name: "VOD Editor", level: 2 });
    expect(screen.getByText("Not available in this build yet.")).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
  });

  it("renders no server path, credential or token while a video is being opened", async () => {
    const user = userEvent.setup();
    const server = new TestServer({ missingMedia: ["video_path"], event_name: "Crispy's Basement" });
    render(<App client={shellClient(true)} editorApi={server.api} />);
    await screen.findByRole("table");

    await user.click(screen.getByRole("button", { name: "Open video…" }));
    await user.type(await screen.findByLabelText("Path to the video file"), "fightnight.mkv");
    await user.click(screen.getByRole("button", { name: "Play file" }));
    await waitFor(() => expect(sent(server, "/files/grants")).toHaveLength(1));

    const html = document.body.innerHTML;
    expect(html).not.toContain(SESSION.csrf_token);
    expect(html).not.toContain("/home/");
    expect(html).not.toContain("C:\\");
    expect(html).not.toContain("SECRET");
    expect(document.body.textContent).toContain("fightnight.mkv");
    expect(sent(server, "/files/grants")[0].body).not.toHaveProperty("path_absolute");
  });
});

// ------------------------------------------------- the desktop window's controls

/** One percentage of the timeline bar, read back out of the style the screen wrote. */
function percent(node: Element | null | undefined, property: "left" | "width"): number {
  return Number.parseFloat((node as HTMLElement).style.getPropertyValue(property));
}

describe("the desktop window", () => {
  const realOpen = window.open;

  afterEach(() => {
    window.open = realOpen;
    delete window.tvhDesktop;
  });

  it("reads a stamp to the millisecond, as the marking card shows it", () => {
    expect(formatPrecise(0)).toBe("0:00:00.000");
    expect(formatPrecise(3292.24)).toBe("0:54:52.240");
    expect(formatPrecise(8047)).toBe("2:14:07.000");
    // A value that rounds up to the next second carries, rather than reading 12.1000.
    expect(formatPrecise(9.9996)).toBe("0:00:10.000");
    expect(formatPrecise(Number.NaN)).toBe("0:00:00.000");
  });

  it("shows on each marking button the key that actually does it", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    const startNow = screen.getByRole("button", { name: "Start Now" });
    const endNow = screen.getByRole("button", { name: "End Now" });
    const insert = screen.getByRole("button", { name: "Insert New Match" });
    const goStart = screen.getByRole("button", { name: "Go To Start" });
    expect(within(startNow).getByText("S")).toBeTruthy();
    expect(within(endNow).getByText("E")).toBeTruthy();
    expect(within(insert).getByText("N")).toBeTruthy();
    // A button the mockup gives no chip keeps it that way, rather than inventing a binding.
    expect(goStart.querySelector(".kbd")).toBeNull();

    // And the three chips are keys: each one does what the button it sits on does.
    video.time = 300;
    await user.keyboard("n");
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toMatchObject({ command: "mark_start", start: 300 });

    await user.click(tableRows()[0]);
    video.time = 305;
    await user.keyboard("s");
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toMatchObject({
      command: "set_start",
      match_id: "m_0001",
      start: 305,
    });

    await user.keyboard("e");
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(3));
    expect(sent(server, "/project/commands")[2].body).toMatchObject({
      command: "set_end",
      match_id: "m_0001",
      end: 305,
    });
  });

  it("marks a start from the playhead and from a typed stamp", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(tableRows()[0]);
    video.time = 42;
    await user.click(screen.getByRole("button", { name: "Start Now" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toEqual({
      expected_revision: 1,
      command: "set_start",
      match_id: "m_0001",
      start: 42,
    });

    // The field is the row, to the millisecond; the write is whatever the operator types over it.
    const start = screen.getByRole("textbox", { name: "Start" }) as HTMLInputElement;
    expect(start.value).toBe("0:00:42.000");
    await user.clear(start);
    await user.type(start, "12:30");
    await user.click(screen.getByRole("button", { name: "Apply" }));

    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(2));
    expect(sent(server, "/project/commands")[1].body).toEqual({
      expected_revision: 2,
      command: "set_start",
      match_id: "m_0001",
      start: "12:30",
    });
    // The service owns the parsing, and the row moved to the back of the timeline it sorts by.
    await waitFor(() => expect(cells(2)[1]).toBe("12:30"));

    // With nothing typed there is nothing to send: Apply buys no revision and no copy.
    await user.click(screen.getByRole("button", { name: "Apply" }));
    await expectRequests(server, 5);
    expect(sent(server, "/project/commands")).toHaveLength(2);
  });

  it("draws one timeline segment per match and marks the selected one", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    const segments = Array.from(document.querySelectorAll(".timeline__segment"));
    expect(segments).toHaveLength(3);
    // The fake recording is 1000s, so a start at 10 sits at 1% and runs to 120.5 at 11.05%.
    expect(percent(segments[0], "left")).toBeCloseTo(1, 6);
    expect(percent(segments[0], "width")).toBeCloseTo(11.05, 4);
    expect(percent(segments[2], "left")).toBeCloseTo(24, 6);
    // A row whose end is still open runs to the end of what this screen knows.
    expect(percent(segments[2], "width")).toBeCloseTo(76, 6);
    expect(document.querySelectorAll(".timeline__segment--selected")).toHaveLength(0);

    await user.click(tableRows()[2]);
    const selected = document.querySelectorAll(".timeline__segment--selected");
    expect(selected).toHaveLength(1);
    expect(selected[0]).toBe(segments[2]);

    const playhead = document.querySelector(".timeline__playhead");
    expect(percent(playhead, "left")).toBeCloseTo(0, 6);
    video.tick(500);
    expect(percent(playhead, "left")).toBeCloseTo(50, 6);
    expect(percent(document.querySelector(".timeline__progress"), "width")).toBeCloseTo(50, 6);
  });

  it("disables the controls whose screens this build does not have", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    // This is the shell seam packet 13b froze and packet 15b kept: an Editor mounted with no
    // export API is a build with no export screen, and its two controls stay exactly as that packet
    // left them. The enabled behaviour is the block below this file's "export controls" block.
    await ready(server);

    const exportClips = screen.getByRole("button", { name: "Export Clips" });
    const metadata = screen.getByRole("button", { name: "Generate Metadata Only" });
    for (const control of [exportClips, metadata]) {
      expect(control.hasAttribute("disabled")).toBe(true);
      expect(control.getAttribute("title")).toBe("Not available in this build yet.");
    }
    expect(screen.getByRole("tab", { name: "Matches" }).getAttribute("aria-selected")).toBe("true");

    // Packet 22b is the third control on that list gaining a screen: the tab now carries neither
    // the disabled attribute nor the "not available" tooltip, and it still asks for nothing.
    const review = screen.getByRole("tab", { name: "Boundary review" });
    expect(review.hasAttribute("disabled")).toBe(false);
    expect(review.getAttribute("title")).toBeNull();

    // Nothing is reached for: an unwired export sends nothing and review asks for nothing by itself.
    await user.click(exportClips);
    await user.click(metadata);
    expect(server.requests).toHaveLength(1);
    expect(screen.queryByText("Not available in this build yet.")).toBeNull();
  });

  it("opens the bracket picker as the desktop app's second window", async () => {
    const user = userEvent.setup();
    const open = vi.fn((): Window | null => null);
    window.open = open;
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.click(screen.getByRole("button", { name: "Open Bracket Picker…" }));

    // The mockup's size, and the name as the target, so a second click focuses the same window.
    expect(open).toHaveBeenCalledWith("/window/bracket-picker", "bracket-picker", "width=1180,height=700");
    expect(server.requests).toHaveLength(1);
  });

  it("hands the picker to the shell bridge when the shell provides one", async () => {
    const user = userEvent.setup();
    const open = vi.fn();
    window.open = open;
    const openWindow = vi.fn();
    window.tvhDesktop = { openWindow };
    const server = new TestServer();
    await ready(server);

    await user.click(tableRows()[0]);
    await user.click(screen.getByRole("button", { name: "Open Bracket Picker…" }));

    // A native window is the shell's to make; the page never reaches for window.open as well.
    expect(openWindow).toHaveBeenCalledWith("bracket-picker", undefined);
    expect(open).not.toHaveBeenCalled();
    expect(server.requests).toHaveLength(1);
  });
});

// --------------------------------------------------------- the boundary review tab

const REVIEW_JOB = "0f1e2d3c4b5a69788796a5b4c3d2e1f0";

function reviewJob(state: JobView["state"]): JobView {
  return {
    job_id: REVIEW_JOB,
    kind: "detection",
    state,
    snapshot_digest: "d".repeat(64),
    snapshot_revision: 1,
    progress: { phase: null, fraction: null },
    created_at: 1,
    started_at: 2,
    finished_at: state === "queued" || state === "running" ? null : 3,
    cancel_requested: false,
    error: null,
    artifacts: ["detection:run.json"],
    log_count: 0,
    log_truncated: false,
  };
}

function proposedRow(overrides: Partial<ProposalMatch>): ProposalMatch {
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

function reviewProposal(matches: ProposalMatch[]): DetectionProposal {
  return {
    job_id: REVIEW_JOB,
    state: "succeeded",
    status: "complete",
    based_on: { project_id: "p-loaded", project_revision: 1 },
    matches,
    review_items: [],
    provenance: {
      policy_hash: null,
      model: "a model",
      proposal_algorithm: null,
      counts: { sets: 1 },
      model_calls: 1,
      refinement_status: null,
      source_name: "fightnight.mkv",
      created_at: 1,
      finished_at: 2,
    },
    artifacts: { run: true, review: true, predictions: true, project: false },
    decision: null,
    error: null,
  };
}

describe("the boundary review tab", () => {
  it("keeps a detection this window started when the tab is switched and back", async () => {
    const submissions: unknown[] = [];
    const detection: DetectionApi = {
      submit: async (grantId, options) => {
        submissions.push({ grantId, options });
        return reviewJob("queued");
      },
      job: async () => reviewJob("queued"),
      log: async () => ({ lines: [], next_cursor: 0, truncated: false }),
      cancel: async () => reviewJob("cancelled"),
      proposal: async () => reviewProposal([]),
      apply: async () => {
        throw new Error("nothing is applied without the operator");
      },
      reject: async () => reviewProposal([]),
    };
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server, detection);

    // A detection reads a recording this window has granted, so open one first.
    await user.click(screen.getByRole("button", { name: "Open video…" }));
    await user.type(await screen.findByLabelText("Path to the video file"), "fightnight.mkv");
    await user.click(screen.getByRole("button", { name: "Play file" }));
    await waitFor(() => expect(sent(server, "/files/grants")).toHaveLength(1));

    await user.click(screen.getByRole("tab", { name: "Boundary review" }));
    await user.click(await screen.findByRole("button", { name: "Start detection" }));
    expect(await screen.findByText("queued")).toBeTruthy();
    expect(submissions).toHaveLength(1);

    await user.click(screen.getByRole("tab", { name: "Matches" }));
    await user.click(screen.getByRole("tab", { name: "Boundary review" }));

    // The very same run is still on screen: its state and its Cancel, and not a second submission
    // the single-active lane would refuse with `job_conflict`.
    expect(screen.getByText("queued")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();
    expect(submissions).toHaveLength(1);
  });

  it("keeps the video, the playhead and the selection while review is open", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { video } = await ready(server);

    await user.click(tableRows()[1]);
    video.tick(500);
    expect(readout()).toBe("0:08:20.000 / 0:16:40.000");

    await user.click(screen.getByRole("tab", { name: "Boundary review" }));
    // The tab has a screen behind it now, and that screen asks for nothing until it is used.
    expect(screen.getByRole("tabpanel").textContent).toContain("No video is open.");
    expect(document.querySelector(".editor__video")).toBeTruthy();
    expect(server.requests).toHaveLength(1);

    await user.click(screen.getByRole("tab", { name: "Matches" }));
    expect(tableRows()[1].getAttribute("aria-selected")).toBe("true");
    expect(readout()).toBe("0:08:20.000 / 0:16:40.000");
  });

  it("applies a proposal through the project state the editor holds", async () => {
    // What the apply route answers with is packet 09's whole envelope, which is the only reason
    // the editor's table moves: this screen never sends a project command.
    const applied: ProjectEnvelope = {
      ...new TestServer().envelope(),
      revision: 2,
      matches: [
        ...fixtureRows(),
        match({
          match_id: "m_0004",
          start: 610,
          end: 720,
          player1: "Ag",
          player2: "SPL",
          character1: "Claudio",
          character2: "Lee",
          round_name: "Grand Final",
        }),
      ],
    };
    const submit = vi.fn(async () => reviewJob("succeeded"));
    const apply = vi.fn(async () => applied);
    const detection: DetectionApi = {
      submit,
      job: async () => reviewJob("succeeded"),
      log: async () => ({ lines: [], next_cursor: 0, truncated: false }),
      cancel: async () => reviewJob("cancelled"),
      proposal: async () => reviewProposal([proposedRow({ start: 610, end: 720 })]),
      apply,
      reject: async () => reviewProposal([]),
    };
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server, detection);

    // Detection runs on the recording this window opened, so the video has to be granted first.
    await user.click(screen.getByRole("button", { name: "Open video…" }));
    await user.type(await screen.findByLabelText("Path to the video file"), "fightnight.mkv");
    await user.click(screen.getByRole("button", { name: "Play file" }));
    await waitFor(() => expect(sent(server, "/files/grants")).toHaveLength(1));

    await user.click(screen.getByRole("tab", { name: "Boundary review" }));
    await user.click(await screen.findByRole("button", { name: "Start detection" }));
    expect(submit).toHaveBeenCalledWith("g-1", undefined);

    expect(await screen.findByText("1 matches proposed.")).toBeTruthy();
    expect(sent(server, "/project/commands")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Apply Proposals" }));
    expect(apply).toHaveBeenCalledWith(REVIEW_JOB, 1);

    await user.click(screen.getByRole("tab", { name: "Matches" }));
    expect(tableRows()).toHaveLength(4);
    expect(cells(3)).toEqual(["4", "10:10", "12:00", "Ag vs SPL", "Claudio / Lee"]);
    expect(sent(server, "/project/commands")).toHaveLength(0);
    expect(server.revision).toBe(1);
  });
});

// --------------------------------------------------------------- the export controls

const EXPORT_JOB = "9f8e7d6c5b4a39281706f5e4d3c2b1a0";

/** The plan document packet 15a answers, shaped for this screen: three clips, one held. */
function exportPlan(revision: number, metadataOnly: boolean): ExportPlanView {
  return {
    project_id: "p-loaded",
    revision,
    metadata_only: metadataOnly,
    output: { has_output_dir: true, output_name: "exports", upload_directory: "_youtube_uploads" },
    counts: {
      segments: 3,
      clips_planned: 3,
      clips_written: 0,
      metadata_written: 0,
      held: 1,
      skipped: 0,
      clip_seconds: 305.5,
      unplaced_intervals: 1,
      unplaced_seconds: 42,
    },
    planned: [
      {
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
      },
    ],
    held: [
      {
        match_index: 3,
        start: 240,
        end: null,
        reasons: ["The end is still open."],
        severity: "blocking",
        review_kind: "boundary",
      },
    ],
    skipped: [],
    unplaced_play: [{ start: 300, end: 342, seconds: 42 }],
    held_report: "Held clips will not be exported:\n  3. The end is still open. (blocking)",
  };
}

function exportJob(state: JobView["state"]): JobView {
  const live = state === "queued" || state === "running";
  return {
    job_id: EXPORT_JOB,
    kind: "export",
    state,
    snapshot_digest: "d".repeat(64),
    snapshot_revision: 1,
    progress: { phase: live ? "cutting" : null, fraction: live ? 0.5 : null },
    created_at: 1,
    started_at: 2,
    finished_at: live ? null : 3,
    cancel_requested: false,
    error: null,
    artifacts: ["export:manifest.json", "export:result.json"],
    log_count: 0,
    log_truncated: false,
  };
}

/** An `ExportApi` that records what the screen asked and answers 15a's shapes. */
function fakeExport(state: JobView["state"] = "succeeded") {
  const plans: { revision: number; metadataOnly: boolean }[] = [];
  const submits: { revision: number; metadataOnly: boolean }[] = [];
  const api: ExportApi = {
    plan: async (revision, metadataOnly) => {
      plans.push({ revision, metadataOnly });
      return exportPlan(revision, metadataOnly);
    },
    submit: async (revision, metadataOnly) => {
      submits.push({ revision, metadataOnly });
      return exportJob("queued");
    },
    result: async (): Promise<ExportResultView> => ({
      job_id: EXPORT_JOB,
      state,
      status: "complete",
      metadata_only: false,
      based_on: { project_id: "p-loaded", project_revision: 1 },
      output: { has_output_dir: true, output_name: "exports", upload_directory: "_youtube_uploads" },
      counts: exportPlan(1, false).counts,
      clips: [],
      held: [],
      skipped: [],
      manifest: { written: true, name: "manifest.json", entries: 1, held: 1, unplaced_intervals: 1 },
      incomplete: { incomplete: false, reason: null, detail: null, clips_not_started: 0 },
      error: null,
    }),
    job: async () => exportJob(state),
    log: async () => ({ lines: [], next_cursor: 0, truncated: false }),
    cancel: async () => exportJob("cancelled"),
  };
  return { api, plans, submits };
}

describe("the export controls", () => {
  it("enables both export controls for a saved project", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { api, plans } = fakeExport();
    await ready(server, undefined, api);

    const exportClips = screen.getByRole("button", { name: "Export Clips" });
    const metadata = screen.getByRole("button", { name: "Generate Metadata Only" });
    for (const control of [exportClips, metadata]) {
      expect(control.hasAttribute("disabled")).toBe(false);
      expect(control.getAttribute("title")).toBeNull();
    }

    await user.click(exportClips);
    await screen.findByRole("heading", { name: "Planned clips" });

    // The panel is 15a's dry run over the revision this screen is holding, and the editor itself
    // still asked the project API for nothing.
    expect(plans).toEqual([{ revision: 1, metadataOnly: false }]);
    expect(server.requests).toHaveLength(1);
  });

  it("keeps the controls shut while the export panel is open", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { api, plans } = fakeExport();
    await ready(server, undefined, api);

    await user.click(screen.getByRole("button", { name: "Export Clips" }));
    await screen.findByRole("heading", { name: "Planned clips" });

    // One panel, one plan, one job: the second control cannot open a rival confirmation.
    for (const control of ["Export Clips", "Generate Metadata Only"]) {
      expect(screen.getByRole("button", { name: control }).hasAttribute("disabled")).toBe(true);
    }
    await user.click(screen.getByRole("button", { name: "Generate Metadata Only" }));
    expect(plans).toHaveLength(1);
  });

  it("keeps the export controls off a project that was never saved", async () => {
    const user = userEvent.setup();
    const server = new TestServer({ hasSourcePath: false });
    const { api, plans } = fakeExport();
    await ready(server, undefined, api);

    for (const name of ["Export Clips", "Generate Metadata Only"]) {
      const control = screen.getByRole("button", { name });
      expect(control.hasAttribute("disabled")).toBe(true);
      expect(control.getAttribute("title")).toBe("Save this project to export.");
    }
    await user.click(screen.getByRole("button", { name: "Export Clips" }));
    expect(plans).toHaveLength(0);
  });

  it("keeps the export controls off while no project is open", async () => {
    const { api, plans } = fakeExport();
    mount(
      stubApi({ project: () => Promise.reject(fail(500, "internal_error", "The server failed.")) }),
      new FakeVideo(),
      undefined,
      api,
    );

    await screen.findByRole("alert");
    for (const name of ["Export Clips", "Generate Metadata Only"]) {
      const control = screen.getByRole("button", { name });
      expect(control.hasAttribute("disabled")).toBe(true);
      expect(control.getAttribute("title")).toBe("Open a project to export.");
    }
    expect(plans).toHaveLength(0);
  });

  it("exports from the editor without sending a single project command", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const { api, submits } = fakeExport();
    await ready(server, undefined, api);

    await user.click(screen.getByRole("button", { name: "Export Clips" }));
    await user.click(await screen.findByRole("button", { name: "Export 3 clips (1 held)" }));

    // The queued answer is the editor's whole part in this: the job, its progress and its outcome
    // are the panel's business (Export.test.tsx owns them at its own poll rate), and the project
    // this screen owns is not touched by an export at all.
    expect(submits).toEqual([{ revision: 1, metadataOnly: false }]);
    expect(await screen.findByText("Export queued.")).toBeTruthy();
    expect(sent(server, "/project/commands")).toHaveLength(0);
    expect(sent(server, "/project/recovery")).toHaveLength(0);
  });
});

// ------------------------------------------------------ the playback preparation

const ARTIFACT_KEY = "a".repeat(64);
const ARTIFACT_URL = `${API_PREFIX}/playback/artifacts/${ARTIFACT_KEY}`;

/** Packet 12b's own remux mapping, the one its route checks pin: the source starts at
  2.0s and the built artifact at 12.5s, so a preview second runs ten and a half seconds
  ahead of its source. */
const REMUX_MAPPING: PlaybackSourceTimeMapping = {
  source_start_time: 2,
  artifact_origin: 12.5,
  is_vfr: false,
};

/** One state view in the shape the family answers with; the overrides are the interesting
  part, and everything else defaults to a ready direct preparation. */
function playbackView(
  overrides: Partial<PlaybackStateView> & { grant_id: string },
): PlaybackStateView {
  const { grant_id, ...rest } = overrides;
  return {
    grant_id,
    status: "ready",
    strategy: "direct",
    explanation: "Direct playback: the browser plays the original recording.",
    playback_url: `${API_PREFIX}/media/${grant_id}`,
    source_time_mapping: { source_start_time: 0, artifact_origin: 0, is_vfr: false },
    job_id: null,
    error: null,
    ...rest,
  };
}

/** A playback job as packet 10's cancel route answers it. */
function playbackJob(state: JobView["state"]): JobView {
  const live = state === "queued" || state === "running";
  return {
    job_id: "j-playback",
    kind: "playback",
    state,
    snapshot_digest: "d".repeat(64),
    snapshot_revision: 1,
    progress: { phase: null, fraction: null },
    created_at: 1,
    started_at: 2,
    finished_at: live ? null : 3,
    cancel_requested: false,
    error: null,
    artifacts: [],
    log_count: 0,
    log_truncated: false,
  };
}

interface PlaybackCall {
  method: "prepare" | "state" | "cancel";
  grantId?: string;
  jobId?: string;
}

type PlaybackAnswer = PlaybackStateView | ApiError;

/** A scripted `PlaybackApi`: the answers the lifecycle checks below feed it, and the
  record of what the screen asked. A scripted state list is consumed in order and its
  last entry repeats, so a poll that outlives the script keeps answering what it ended on. */
function fakePlayback(options: {
  prepare: PlaybackAnswer | ((attempt: number) => PlaybackAnswer);
  states?: PlaybackAnswer[];
}) {
  const calls: PlaybackCall[] = [];
  let attempts = 0;
  let reads = 0;
  const api: PlaybackApi = {
    preparePlayback: async (grantId) => {
      calls.push({ method: "prepare", grantId });
      const answer =
        typeof options.prepare === "function" ? options.prepare(attempts) : options.prepare;
      attempts += 1;
      if (answer instanceof ApiError) {
        throw answer;
      }
      return answer;
    },
    playbackState: async (grantId) => {
      calls.push({ method: "state", grantId });
      const scripted = options.states;
      const answer =
        scripted === undefined || scripted.length === 0
          ? playbackView({ grant_id: grantId })
          : scripted[Math.min(reads, scripted.length - 1)];
      reads += 1;
      if (answer instanceof ApiError) {
        throw answer;
      }
      return answer;
    },
    cancelJob: async (jobId) => {
      calls.push({ method: "cancel", jobId });
      return playbackJob("cancelled");
    },
  };
  return {
    api,
    calls,
    count: (method: PlaybackCall["method"]) => calls.filter((call) => call.method === method).length,
  };
}

/** The screen over a scripted playback API, with the poll timer dropped to a detail. */
async function mountedWithPlayback(
  prepare: PlaybackAnswer | ((attempt: number) => PlaybackAnswer),
  server = new TestServer(),
  states?: PlaybackAnswer[],
) {
  const fake = fakePlayback({ prepare, states });
  const view = mount(
    stubApi({ playback: fake.api }, server),
    new FakeVideo(),
    undefined,
    undefined,
    25,
  );
  await screen.findByRole("table");
  return { fake, ...view };
}

/** Opens a video through the picker, as the checks above do, and returns once it is sent. */
async function openVideo(
  user: Awaited<ReturnType<typeof userEvent.setup>>,
  path = "fightnight.mkv",
): Promise<void> {
  await user.click(screen.getByRole("button", { name: "Open video…" }));
  await user.type(await screen.findByLabelText("Path to the video file"), path);
  await user.click(screen.getByRole("button", { name: "Play file" }));
}

/** The video's status strip, as the screen draws it. */
function playbackStrip(): HTMLElement | null {
  return document.querySelector(".editor__playback");
}

function videoElement(): HTMLVideoElement {
  return document.querySelector("video") as HTMLVideoElement;
}

/** Wall-clock time, for letting the poll timer run a few of its cycles. */
function wait(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

describe("the playback preparation", () => {
  it("prepares the granted recording as soon as it becomes the media", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    await ready(server);

    await openVideo(user);

    await waitFor(() => expect(sent(server, "/playback/prepare")).toHaveLength(1));
    expect(sent(server, "/playback/prepare")[0].body).toEqual({ grant_id: "g-1" });
    // The element is pointed at what the preparation says is playable, and the strip says
    // what the preparation decided.
    await waitFor(() => expect(videoElement().getAttribute("src")).toBe(`${API_PREFIX}/media/g-1`));
    await waitFor(() => expect(playbackStrip()?.textContent).toContain("Direct"));
    expect(playbackStrip()?.querySelector(".editor__badge")?.getAttribute("title")).toBe(
      "Direct playback: the browser plays the original recording.",
    );
  });

  it("points the video at the prepared URL only once the preparation is ready", async () => {
    const user = userEvent.setup();
    const queued = playbackView({
      grant_id: "g-1",
      status: "queued",
      strategy: null,
      explanation: "Playback preparation is queued on the job lane.",
      playback_url: null,
      source_time_mapping: null,
      job_id: "j-1",
    });
    const readyView = playbackView({
      grant_id: "g-1",
      strategy: "remux",
      explanation: "Stream-copied into a cached MP4 for the browser.",
      playback_url: ARTIFACT_URL,
      source_time_mapping: REMUX_MAPPING,
      job_id: "j-1",
    });
    const { fake } = await mountedWithPlayback(queued, new TestServer(), [queued, readyView]);

    await openVideo(user);

    // Queued: the state is on screen with its Cancel, and the element is pointed at
    // nothing — the raw granted file is what this screen no longer serves.
    await waitFor(() => expect(playbackStrip()?.textContent).toContain("queued on the job lane"));
    expect(videoElement().getAttribute("src")).toBeNull();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();

    // Ready: the artifact URL, and the polling stops the moment it lands.
    await waitFor(() => expect(videoElement().getAttribute("src")).toBe(ARTIFACT_URL));
    const reads = fake.count("state");
    await wait(120);
    expect(fake.count("state")).toBe(reads);
  });

  it("wears the strategy the preparation decided, with its explanation", async () => {
    const user = userEvent.setup();

    const remux = playbackView({
      grant_id: "g-1",
      strategy: "remux",
      explanation: "Stream-copied into a cached MP4 for the browser.",
      playback_url: ARTIFACT_URL,
      source_time_mapping: REMUX_MAPPING,
    });
    const first = await mountedWithPlayback(remux);
    await openVideo(user);
    await waitFor(() => expect(document.querySelector(".editor__badge")?.textContent).toBe("Remux"));
    expect(document.querySelector(".editor__badge")?.getAttribute("title")).toBe(
      "Stream-copied into a cached MP4 for the browser.",
    );
    first.unmount();

    const proxy = playbackView({
      grant_id: "g-1",
      strategy: "proxy",
      explanation: "Transcoded into a cached preview proxy for the browser.",
      playback_url: ARTIFACT_URL,
      source_time_mapping: REMUX_MAPPING,
    });
    const second = await mountedWithPlayback(proxy);
    await openVideo(user);
    await waitFor(() => expect(document.querySelector(".editor__badge")?.textContent).toBe("Proxy"));
    expect(document.querySelector(".editor__badge")?.getAttribute("title")).toBe(
      "Transcoded into a cached preview proxy for the browser.",
    );
    second.unmount();

    const direct = playbackView({ grant_id: "g-1" });
    const third = await mountedWithPlayback(direct);
    await openVideo(user);
    await waitFor(() => expect(document.querySelector(".editor__badge")?.textContent).toBe("Direct"));
    third.unmount();
  });

  it("says frame-exact review uses the original recording when the source is VFR", async () => {
    const user = userEvent.setup();

    const vfr = playbackView({
      grant_id: "g-1",
      strategy: "remux",
      playback_url: ARTIFACT_URL,
      source_time_mapping: { ...REMUX_MAPPING, is_vfr: true },
    });
    const first = await mountedWithPlayback(vfr);
    await openVideo(user);
    await waitFor(() =>
      expect(playbackStrip()?.textContent).toContain(
        "Frame-exact review uses the original recording.",
      ),
    );
    first.unmount();

    // The same recording measured steady-frame says nothing of the kind.
    const steady = playbackView({
      grant_id: "g-1",
      strategy: "remux",
      playback_url: ARTIFACT_URL,
      source_time_mapping: REMUX_MAPPING,
    });
    const second = await mountedWithPlayback(steady);
    await openVideo(user);
    await waitFor(() => expect(document.querySelector(".editor__badge")?.textContent).toBe("Remux"));
    expect(playbackStrip()?.textContent).not.toContain("Frame-exact");
    second.unmount();
  });

  it("cancels a queued preparation through the jobs route", async () => {
    const user = userEvent.setup();
    const queued = playbackView({
      grant_id: "g-1",
      status: "queued",
      strategy: null,
      explanation: "Playback preparation is queued on the job lane.",
      playback_url: null,
      source_time_mapping: null,
      job_id: "j-1",
    });
    const cancelled = playbackView({
      grant_id: "g-1",
      status: "cancelled",
      strategy: null,
      explanation: "Playback preparation was cancelled.",
      playback_url: null,
      source_time_mapping: null,
      job_id: "j-1",
    });
    await mountedWithPlayback(queued, new TestServer(), [queued, queued, cancelled, cancelled]);

    await openVideo(user);

    await waitFor(() => expect(playbackStrip()?.textContent).toContain("queued on the job lane"));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    // The cancelled state settles in, the element stays pointed at nothing, and the only
    // way on is to prepare again.
    await waitFor(() =>
      expect(playbackStrip()?.textContent).toContain("Playback preparation was cancelled."),
    );
    expect(videoElement().getAttribute("src")).toBeNull();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });

  it("retries a failed preparation by preparing again", async () => {
    const user = userEvent.setup();
    const failed = playbackView({
      grant_id: "g-1",
      status: "failed",
      strategy: null,
      explanation: "Playback preparation failed.",
      playback_url: null,
      source_time_mapping: null,
      job_id: "j-1",
      error: { code: "preparation_failed", message: "Playback preparation failed." },
    });
    const readyView = playbackView({ grant_id: "g-1" });
    const { fake } = await mountedWithPlayback((attempt) => (attempt === 0 ? failed : readyView));

    await openVideo(user);

    // The sanitized failure is the app's one error notice, and Retry is the way on.
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Playback preparation failed.");
    expect(alert.textContent).toContain("preparation_failed");
    expect(videoElement().getAttribute("src")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(fake.count("prepare")).toBe(2));
    await waitFor(() => expect(videoElement().getAttribute("src")).toBe(`${API_PREFIX}/media/g-1`));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("waits behind a job_conflict by preparing again when the lane frees", async () => {
    const user = userEvent.setup();
    const conflict = new ApiError({
      status: 409,
      code: "job_conflict",
      message: "Another job already owns the worker lane.",
      details: { active_job_id: "j-other" },
      retryable: false,
    });
    const queued = playbackView({
      grant_id: "g-1",
      status: "queued",
      strategy: null,
      explanation: "Playback preparation is queued on the job lane.",
      playback_url: null,
      source_time_mapping: null,
      job_id: "j-2",
    });
    const readyView = playbackView({ grant_id: "g-1" });
    // The submission is refused while the lane is busy and answered once it is free. The
    // state route is read only after a queued job exists: while the conflict stands the
    // real server has no record to read for this grant, so nothing here may pretend the
    // state route contributes to the recovery.
    const fake = fakePlayback({
      prepare: (attempt) => (attempt < 6 ? conflict : queued),
      states: [queued, readyView],
    });
    mount(stubApi({ playback: fake.api }), new FakeVideo(), undefined, undefined, 25);
    await screen.findByRole("table");
    await openVideo(user);

    // The conflict is a wait, not a refusal: the server's own line is on screen, there is
    // no error, and the job it names is not offered a Cancel this screen did not start.
    await waitFor(() =>
      expect(playbackStrip()?.textContent).toContain("Another job already owns the worker lane."),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    // Nothing is read from the state route while the wait stands: the recovery is the
    // re-submission, not a state answer the real server could never give.
    expect(fake.count("state")).toBe(0);

    // The lane frees, a wait tick's re-submission is answered with a queued job, the
    // ordinary cycle carries it to ready, and the video ends up at the playback URL.
    await waitFor(() => expect(videoElement().getAttribute("src")).toBe(`${API_PREFIX}/media/g-1`));
    expect(fake.count("prepare")).toBeGreaterThanOrEqual(2);
    expect(fake.count("state")).toBeGreaterThanOrEqual(2);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("stops polling when the media changes or the screen unmounts", async () => {
    const user = userEvent.setup();
    const queued = playbackView({
      grant_id: "g-1",
      status: "queued",
      strategy: null,
      explanation: "Playback preparation is queued on the job lane.",
      playback_url: null,
      source_time_mapping: null,
      job_id: "j-1",
    });

    // Unmount: the timer dies with the screen, and no further state read is sent.
    const first = await mountedWithPlayback(queued, new TestServer(), [queued]);
    await openVideo(user);
    await waitFor(() => expect(first.fake.count("state")).toBeGreaterThanOrEqual(1));
    first.unmount();
    const reads = first.fake.count("state");
    await wait(120);
    expect(first.fake.count("state")).toBe(reads);

    // A new recording: the second grant is prepared, and the first one's polling is gone.
    const server = new TestServer({
      files: { "fightnight.mkv": "video", "encore.mkv": "video" },
    });
    const moving = fakePlayback({ prepare: queued, states: [queued] });
    mount(stubApi({ playback: moving.api }, server), new FakeVideo(), undefined, undefined, 25);
    await screen.findByRole("table");
    await openVideo(user, "fightnight.mkv");
    const firstGrantReads = () =>
      moving.calls.filter((call) => call.method === "state" && call.grantId === "g-1").length;
    await waitFor(() => expect(firstGrantReads()).toBeGreaterThanOrEqual(1));

    await openVideo(user, "encore.mkv");
    await waitFor(() =>
      expect(
        moving.calls.filter((call) => call.method === "state" && call.grantId === "g-2").length,
      ).toBeGreaterThanOrEqual(1),
    );
    const before = firstGrantReads();
    await wait(120);
    expect(firstGrantReads()).toBe(before);
    expect(
      moving.calls.filter((call) => call.method === "prepare").map((call) => call.grantId),
    ).toEqual(["g-1", "g-2"]);
  });

  it("reads and seeks in source seconds through a non-identity map", async () => {
    const user = userEvent.setup();
    const server = new TestServer();
    const readyView = playbackView({
      grant_id: "g-1",
      strategy: "remux",
      explanation: "Stream-copied into a cached MP4 for the browser.",
      playback_url: ARTIFACT_URL,
      source_time_mapping: REMUX_MAPPING,
    });
    const { video } = await mountedWithPlayback(readyView, server);

    await openVideo(user);
    await waitFor(() => expect(videoElement().getAttribute("src")).toBe(ARTIFACT_URL));
    await waitFor(() => expect(document.querySelector(".editor__badge")?.textContent).toBe("Remux"));

    // A row's start names source 10s; the element is aimed in preview seconds:
    // 10 - 2 + 12.5 = 20.5.
    await user.click(within(tableRows()[0]).getByRole("button", { name: "0:10" }));
    expect(video.seeks).toEqual([20.5]);

    // The clock at preview 100s names source 89.5s, and the mark carries the source.
    // The artifact's own length turns through the same map: 1000 preview seconds name
    // 989.5 source seconds.
    video.publish({ kind: "metadata", duration: 1000 });
    video.tick(100);
    expect(readout()).toBe("0:01:29.500 / 0:16:29.500");
    await user.click(screen.getByRole("button", { name: "Insert New Match" }));
    await waitFor(() => expect(sent(server, "/project/commands")).toHaveLength(1));
    expect(sent(server, "/project/commands")[0].body).toMatchObject({
      command: "mark_start",
      start: 89.5,
    });
  });
});
