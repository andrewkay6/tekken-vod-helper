import { describe, expect, it } from "vitest";

import {
  ApiClient,
  ApiError,
  BAD_RESPONSE_CODE,
  CSRF_HEADER,
  NETWORK_UNAVAILABLE_CODE,
  type Capabilities,
  type Health,
} from "./client";

interface Call {
  url: string;
  method: string;
  headers: Record<string, string>;
  body: string | undefined;
  credentials: string | undefined;
}

const HEALTH: Health = {
  status: "ok",
  api_version: 1,
  instance_id: "instance-1",
  build_id: "web-0123456789ab",
};

const FEATURES: Capabilities = {
  mode: "server",
  features: { project: true, editing: true, jobs: true, file_grants: true },
  has_roots: false,
};

/** The client only reads `ok`, `status` and `text()`, which jsdom does not have to provide. */
function stubResponse(status: number, body: string): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => body,
  } as unknown as Response;
}

function jsonResponse(status: number, body: unknown): Response {
  return stubResponse(status, typeof body === "string" ? body : JSON.stringify(body));
}

function textResponse(status: number, body: string): Response {
  return stubResponse(status, body);
}

type Handler = (call: Call) => Response | Promise<Response>;

/** A fetch that records exactly what the client asked the network to do. */
function recordingFetch(handler: Handler): { fetch: typeof fetch; calls: Call[] } {
  const calls: Call[] = [];
  const impl = async (input: RequestInfo | URL, init?: RequestInit) => {
    const record: Call = {
      url: String(input),
      method: init?.method ?? "GET",
      headers: Object.fromEntries(
        Object.entries((init?.headers ?? {}) as Record<string, string>),
      ),
      body: init?.body === undefined || init.body === null ? undefined : String(init.body),
      credentials: init?.credentials === undefined ? undefined : String(init.credentials),
    };
    calls.push(record);
    return handler(record);
  };
  return { fetch: impl as unknown as typeof fetch, calls };
}

function sessionHandler(status = 200): Handler {
  return (call) => {
    if (call.url.endsWith("/session")) {
      return jsonResponse(status, { csrf_token: "csrf-abc" });
    }
    if (call.url.endsWith("/health")) {
      return jsonResponse(200, HEALTH);
    }
    if (call.url.endsWith("/capabilities")) {
      return jsonResponse(200, FEATURES);
    }
    return jsonResponse(status, { ok: true });
  };
}

describe("ApiClient reads", () => {
  it("parses a health body", async () => {
    const { fetch, calls } = recordingFetch(sessionHandler());
    await expect(new ApiClient({ fetch }).health()).resolves.toEqual(HEALTH);
    expect(calls[0]?.url).toBe("/api/v1/health");
    expect(calls[0]?.method).toBe("GET");
  });

  it("parses the session and capabilities bodies", async () => {
    const { fetch } = recordingFetch(sessionHandler());
    const client = new ApiClient({ fetch });
    await expect(client.session()).resolves.toEqual({ csrf_token: "csrf-abc" });
    await expect(client.capabilities()).resolves.toEqual(FEATURES);
  });

  it("sends credentials same-origin on every request, including a mutation", async () => {
    const { fetch, calls } = recordingFetch(sessionHandler());
    const client = new ApiClient({ fetch });
    await client.health();
    await client.session();
    await client.capabilities();
    await client.request("POST", "/project/save", { expected_revision: 1 });
    await client.request("DELETE", "/jobs/1");

    // Five requests in all: the three reads plus the two writes. The explicit session
    // read warmed the token, so neither mutation had to ask for one.
    expect(calls).toHaveLength(5);
    for (const call of calls) {
      expect(call.credentials).toBe("same-origin");
    }
  });

  it("honours a baseUrl", async () => {
    const { fetch, calls } = recordingFetch(sessionHandler());
    await new ApiClient({ fetch, baseUrl: "/tvh" }).health();
    expect(calls[0]?.url).toBe("/tvh/api/v1/health");
  });

  it("reads an empty 2xx body as no answer, not as unparsable JSON", async () => {
    // No route answers empty today, so this is pinned for the one that eventually will: a
    // success must not be reported as a failure merely because it carried nothing.
    const { fetch } = recordingFetch((call) =>
      call.url.endsWith("/jobs/1") ? stubResponse(204, "") : sessionHandler()(call),
    );
    const client = new ApiClient({ fetch });
    await expect(client.request("DELETE", "/jobs/1")).resolves.toBeUndefined();
  });
});

describe("ApiClient writes", () => {
  it("sends a JSON body and the CSRF header on a mutation", async () => {
    const { fetch, calls } = recordingFetch(sessionHandler());
    const client = new ApiClient({ fetch });
    await client.session();
    await client.request("PATCH", "/project/commands", { command: "set_start" });

    const [session, patch] = calls;
    expect(session?.method).toBe("GET");
    expect(session?.headers[CSRF_HEADER]).toBeUndefined();
    expect(patch?.method).toBe("PATCH");
    expect(patch?.headers[CSRF_HEADER]).toBe("csrf-abc");
    expect(patch?.headers["Content-Type"]).toBe("application/json");
    expect(patch?.body).toBe(JSON.stringify({ command: "set_start" }));
  });

  it("never puts the CSRF header on a GET", async () => {
    const { fetch, calls } = recordingFetch(sessionHandler());
    const client = new ApiClient({ fetch });
    await client.session();
    await client.health();
    await client.capabilities();
    await client.request("GET", "/project");
    for (const call of calls) {
      expect(call.method).toBe("GET");
      expect(call.headers[CSRF_HEADER]).toBeUndefined();
    }
  });

  it("reads the session itself before the first mutation", async () => {
    const { fetch, calls } = recordingFetch(sessionHandler());
    const client = new ApiClient({ fetch });
    await client.request("POST", "/files/grants", { root_id: "r", path: "a.mp4" });

    expect(calls.map((call) => call.url)).toEqual([
      "/api/v1/session",
      "/api/v1/files/grants",
    ]);
    expect(calls[0]?.headers[CSRF_HEADER]).toBeUndefined();
    expect(calls[1]?.headers[CSRF_HEADER]).toBe("csrf-abc");
  });

  it("reuses the cached token for later mutations", async () => {
    const { fetch, calls } = recordingFetch(sessionHandler());
    const client = new ApiClient({ fetch });
    await client.request("POST", "/a");
    await client.request("PUT", "/b");
    await client.request("DELETE", "/c");

    const sessions = calls.filter((call) => call.url.endsWith("/session"));
    expect(sessions).toHaveLength(1);
    expect(calls.map((call) => call.url)).toEqual([
      "/api/v1/session",
      "/api/v1/a",
      "/api/v1/b",
      "/api/v1/c",
    ]);
  });

  it("reports a refused session as the reason a mutation never went out", async () => {
    const { fetch, calls } = recordingFetch((call) =>
      call.url.endsWith("/session")
        ? jsonResponse(401, {
            code: "unauthenticated",
            message: "This request needs the local session cookie.",
            details: {},
            retryable: false,
          })
        : jsonResponse(200, {}),
    );
    const client = new ApiClient({ fetch });
    const error = await client.request("POST", "/project/save").catch((reason: unknown) => reason);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 401, code: "unauthenticated", retryable: false });
    expect(calls).toHaveLength(1);
  });
});

describe("ApiClient maps failures", () => {
  it("turns the error envelope into an ApiError with its own fields", async () => {
    const { fetch } = recordingFetch(() =>
      jsonResponse(409, {
        code: "conflict",
        message: "Someone saved this project first.",
        details: { expected: 3, actual: 4 },
        retryable: false,
      }),
    );
    const error = (await new ApiClient({ fetch })
      .request<Health>("GET", "/health")
      .catch((reason: unknown) => reason)) as ApiError;

    expect(error).toBeInstanceOf(ApiError);
    expect(error.status).toBe(409);
    expect(error.code).toBe("conflict");
    // The message shown to the user is the server's own sentence.
    expect(error.message).toBe("Someone saved this project first.");
    expect(error.details).toEqual({ expected: 3, actual: 4 });
    expect(error.retryable).toBe(false);
  });

  it("keeps a retryable envelope retryable", async () => {
    const { fetch } = recordingFetch(() =>
      jsonResponse(503, {
        code: "frontend_not_built",
        message: "The frontend build is not available.",
        details: {},
        retryable: true,
      }),
    );
    const error = (await new ApiClient({ fetch })
      .health()
      .catch((reason: unknown) => reason)) as ApiError;
    expect(error.retryable).toBe(true);
    expect(error.details).toEqual({});
  });

  it("maps an HTML error page to bad_response and keeps the status", async () => {
    const { fetch } = recordingFetch(() => textResponse(404, "<!doctype html><h1>nope</h1>"));
    const error = (await new ApiClient({ fetch }).health().catch((reason: unknown) => reason)) as ApiError;

    expect(error).toBeInstanceOf(ApiError);
    expect(error.status).toBe(404);
    expect(error.code).toBe(BAD_RESPONSE_CODE);
    expect(error.retryable).toBe(false);
    expect(error.details).toEqual({});
  });

  it("maps a malformed JSON error body to bad_response", async () => {
    const { fetch } = recordingFetch(() => jsonResponse(400, { message: 7 }));
    const error = (await new ApiClient({ fetch }).health().catch((reason: unknown) => reason)) as ApiError;
    expect(error.status).toBe(400);
    expect(error.code).toBe(BAD_RESPONSE_CODE);
    expect(error.retryable).toBe(false);
  });

  it("makes a 5xx that is not an envelope retryable", async () => {
    const { fetch } = recordingFetch(() => textResponse(502, "Bad Gateway"));
    const error = (await new ApiClient({ fetch }).health().catch((reason: unknown) => reason)) as ApiError;
    expect(error.status).toBe(502);
    expect(error.code).toBe(BAD_RESPONSE_CODE);
    expect(error.retryable).toBe(true);
  });

  it("maps a rejected fetch to status 0 and network_unavailable", async () => {
    const { fetch, calls } = recordingFetch(() => {
      throw new TypeError("Failed to fetch");
    });
    const error = (await new ApiClient({ fetch }).health().catch((reason: unknown) => reason)) as ApiError;

    expect(error).toBeInstanceOf(ApiError);
    expect(error.status).toBe(0);
    expect(error.code).toBe(NETWORK_UNAVAILABLE_CODE);
    expect(error.retryable).toBe(true);
    expect(error.message).toBeTruthy();
    expect(calls).toHaveLength(1);
  });

  it("never puts the CSRF token in an error it hands back", async () => {
    const { fetch } = recordingFetch((call) =>
      call.url.endsWith("/session")
        ? jsonResponse(200, { csrf_token: "secret-token-value" })
        : jsonResponse(500, "<html>secret-token-value</html>"),
    );
    const client = new ApiClient({ fetch });
    await client.session();
    const error = (await client.request("POST", "/jobs").catch((reason: unknown) => reason)) as ApiError;

    expect(error.code).toBe(BAD_RESPONSE_CODE);
    expect(error.retryable).toBe(true);
    expect(error.message).not.toContain("secret-token-value");
    expect(String(error)).not.toContain("secret-token-value");
  });
});
