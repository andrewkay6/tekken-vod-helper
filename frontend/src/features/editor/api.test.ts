import { describe, expect, it, vi } from "vitest";

import { ApiClient, API_PREFIX, CSRF_HEADER, type HttpMethod } from "../../api/client";
import { HttpEditorApi, mediaUrl, type RequestClient } from "./api";

interface Call {
  method: string;
  path: string;
  body: unknown;
  csrf: string | undefined;
  contentType: string | undefined;
}

const ENVELOPE = {
  project_id: "abc",
  revision: 4,
  has_source_path: true,
  missing_media: [],
  recovery: { available: false, dismissed_copy: false },
  state: {},
  matches: [],
};

/**
 * A fetch that records the request the editor's client built.
 *
 * The recorder takes the same `request(method, path, body)` the editor is written against, so
 * these checks cover the path each call lands on, the body it sends, and whether the CSRF
 * header went with it: the three things that make the editor a legal client of packet 09.
 */
function harness(answer: unknown = ENVELOPE) {
  const calls: Call[] = [];
  const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/session")) {
      // Answered, but not recorded: the token read is the client's, not this API's call.
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ csrf_token: "csrf-abc" }),
      } as unknown as Response;
    }
    calls.push({
      method: init?.method ?? "GET",
      path: url.slice(API_PREFIX.length),
      body: init?.body === undefined ? undefined : JSON.parse(String(init.body)),
      csrf: (init?.headers as Record<string, string> | undefined)?.[CSRF_HEADER],
      contentType: (init?.headers as Record<string, string> | undefined)?.["Content-Type"],
    });
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify(answer),
    } as unknown as Response;
  });
  return { api: new HttpEditorApi(new ApiClient({ fetch: fetchImpl as unknown as typeof fetch })), calls };
}

const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

describe("EditorApi request shapes", () => {
  it("reads the active project from the project path", async () => {
    const { api, calls } = harness();
    await expect(api.project()).resolves.toEqual(ENVELOPE);
    expect(calls).toEqual([
      { method: "GET", path: "/project", body: undefined, csrf: undefined, contentType: undefined },
    ]);
  });

  it("lists the shared folders", async () => {
    const { api, calls } = harness([{ root_id: "root-1", label: "vault" }]);
    await expect(api.roots()).resolves.toEqual([{ root_id: "root-1", label: "vault" }]);
    expect(calls[0]).toMatchObject({ method: "GET", path: "/files/roots" });
  });

  it("asks for a grant by root id and relative path", async () => {
    const grant = { grant_id: "g-1", name: "fightnight.mkv", kind: "file", size: 12 };
    const { api, calls } = harness(grant);
    await expect(api.grant("root-1", "media/fightnight.mkv")).resolves.toEqual(grant);
    expect(calls[0]).toMatchObject({
      method: "POST",
      path: "/files/grants",
      body: { root_id: "root-1", path: "media/fightnight.mkv" },
      csrf: "csrf-abc",
    });
  });

  it("loads a project by grant and nothing else", async () => {
    const { api, calls } = harness();
    await api.load("g-1");
    expect(calls[0]).toMatchObject({
      method: "POST",
      path: "/project/load",
      body: { grant_id: "g-1" },
    });
  });

  it("sends the revision with every command and only the fields it was given", async () => {
    const { api, calls } = harness();
    await api.command(4, "set_end", { match_id: "m_0001", end: null });
    await api.command(5, "mark_start", { start: 12.5 });
    await api.command(6, "swap_players");

    expect(calls.map((call) => call.body)).toEqual([
      { expected_revision: 4, command: "set_end", match_id: "m_0001", end: null },
      { expected_revision: 5, command: "mark_start", start: 12.5 },
      { expected_revision: 6, command: "swap_players" },
    ]);
    for (const call of calls) {
      expect(call.method).toBe("POST");
      expect(call.path).toBe("/project/commands");
    }
  });

  it("sends the save revision alone when the project knows where it lives", async () => {
    const { api, calls } = harness();
    await api.save(4);
    expect(calls[0]).toMatchObject({
      method: "POST",
      path: "/project/save",
      body: { expected_revision: 4 },
    });
  });

  it("adds the grant, and only the grant it was given, to a save", async () => {
    const { api, calls } = harness();
    await api.save(4, "g-2");
    await api.save(5, "g-2", false);
    expect(calls.map((call) => call.body)).toEqual([
      { expected_revision: 4, grant_id: "g-2" },
      { expected_revision: 5, grant_id: "g-2", allow_replace: false },
    ]);
  });

  it("omits an absent recovery revision instead of sending null", async () => {
    const { api, calls } = harness();
    await api.recovery("dismiss");
    await api.recovery("write", 9);
    expect(calls.map((call) => call.body)).toEqual([
      { action: "dismiss" },
      { action: "write", expected_revision: 9 },
    ]);
    for (const call of calls) {
      expect(call.path).toBe("/project/recovery");
    }
  });
});

describe("EditorApi access rules", () => {
  it("puts the CSRF header on every write and on no read", async () => {
    const { api, calls } = harness();
    await api.project();
    await api.roots();
    await api.grant("root-1", "a.tvh.json");
    await api.load("g-1");
    await api.command(1, "mark_start", { start: 1 });
    await api.save(2);
    await api.recovery("write", 2);

    expect(calls).toHaveLength(7);
    for (const call of calls) {
      if (WRITE_METHODS.has(call.method)) {
        expect(call.csrf).toBe("csrf-abc");
        expect(call.contentType).toBe("application/json");
      } else {
        expect(call.csrf).toBeUndefined();
        expect(call.body).toBeUndefined();
      }
    }
  });

  it("reads the session itself when a write comes first", async () => {
    const calls: [HttpMethod, string][] = [];
    const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push([((init?.method ?? "GET") as HttpMethod).toUpperCase() as HttpMethod, String(input)]);
      const url = String(input);
      const body = url.endsWith("/session") ? { csrf_token: "csrf-abc" } : ENVELOPE;
      return { ok: true, status: 200, text: async () => JSON.stringify(body) } as unknown as Response;
    });
    const api = new HttpEditorApi(new ApiClient({ fetch: fetchImpl as unknown as typeof fetch }));
    await api.command(1, "mark_start", { start: 3 });

    expect(calls).toEqual([
      ["GET", "/api/v1/session"],
      ["POST", "/api/v1/project/commands"],
    ]);
  });
});

describe("EditorApi media URL", () => {
  it("names the media route for a grant", () => {
    // The URL is built, not fetched: a grant is turned into a path and nothing is asked.
    const neverAsked: RequestClient = {
      request: <T>() => Promise.reject(new Error("mediaUrl must not send a request")) as Promise<T>,
    };
    expect(mediaUrl("g-1")).toBe("/api/v1/media/g-1");
    expect(new HttpEditorApi(neverAsked).mediaUrl("g-1")).toBe("/api/v1/media/g-1");
  });

  it("escapes a grant id rather than letting it become a path", () => {
    expect(mediaUrl("a/b?c=d")).toBe("/api/v1/media/a%2Fb%3Fc%3Dd");
  });
});

describe("EditorApi playback family", () => {
  it("prepares a grant through the prepare route, with the CSRF header", async () => {
    const { api, calls } = harness(ENVELOPE);
    await api.playback.preparePlayback("g-1");
    expect(calls).toEqual([
      {
        method: "POST",
        path: "/playback/prepare",
        body: { grant_id: "g-1" },
        csrf: "csrf-abc",
        contentType: "application/json",
      },
    ]);
  });

  it("reads one grant's playback state, and sends no CSRF header on a read", async () => {
    const { api, calls } = harness(ENVELOPE);
    await api.playback.playbackState("g-1");
    expect(calls).toEqual([
      {
        method: "GET",
        path: "/playback/g-1",
        body: undefined,
        csrf: undefined,
        contentType: undefined,
      },
    ]);
  });

  it("cancels a playback job through packet 10's jobs route, with the CSRF header", async () => {
    const { api, calls } = harness(ENVELOPE);
    await api.playback.cancelJob("job 1");
    expect(calls).toEqual([
      {
        method: "POST",
        path: "/jobs/job%201/cancel",
        body: undefined,
        csrf: "csrf-abc",
        contentType: undefined,
      },
    ]);
  });
});
