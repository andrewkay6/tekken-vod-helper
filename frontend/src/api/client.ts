/** The typed HTTP client the browser uses for the local API.

  Everything the frontend asks the server goes through this module, so the frozen
  access rules live in exactly one place: every request is same-origin, every
  mutation repeats the session's CSRF token in :data:`CSRF_HEADER`, and every
  failure ends up as an `ApiError` that carries the server's own message, code,
  details and retryable flag. The token is held privately and never rendered or
  logged, because a page that can read this can already submit forms.
*/

export interface Health {
  status: "ok";
  api_version: number;
  instance_id: string;
  build_id: string | null;
}

export interface Session {
  csrf_token: string;
}

export interface ProjectFeatures {
  project: boolean;
  editing: boolean;
  jobs: boolean;
  file_grants: boolean;
}

export interface Capabilities {
  mode: "server";
  features: ProjectFeatures;
  has_roots: boolean;
}

export interface ErrorBody {
  code: string;
  message: string;
  details: Record<string, unknown>;
  retryable: boolean;
}

export type HttpMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

/** Every API path lives under this prefix; the SPA fallback owns the rest. */
export const API_PREFIX = "/api/v1";

/** The header a mutation has to repeat the session's CSRF token in. */
export const CSRF_HEADER = "X-TVH-CSRF";

/** The code for an answer that was not the JSON error envelope the contract allows. */
export const BAD_RESPONSE_CODE = "bad_response";

/** The code and status for a fetch that never reached the server at all. */
export const NETWORK_UNAVAILABLE_CODE = "network_unavailable";

const MUTATING_METHODS: ReadonlySet<HttpMethod> = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** An error the API answered with, or a failure to reach it, in one shape. */
export class ApiError extends Error {
  /** HTTP status, or 0 when the request never got an answer. */
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;
  readonly retryable: boolean;

  constructor(init: {
    status: number;
    code: string;
    message: string;
    details?: Record<string, unknown>;
    retryable?: boolean;
  }) {
    super(init.message);
    this.name = "ApiError";
    this.status = init.status;
    this.code = init.code;
    this.details = init.details ?? {};
    this.retryable = init.retryable ?? false;
  }
}

export interface ApiClientOptions {
  fetch?: typeof fetch;
  baseUrl?: string;
}

export class ApiClient {
  private readonly fetchImpl: typeof fetch;
  private readonly baseUrl: string;
  private token: string | null = null;

  constructor(options: ApiClientOptions = {}) {
    // Bound to nothing on purpose: `fetch` has to be called without a `this`.
    this.fetchImpl = options.fetch ?? ((...args) => globalThis.fetch(...args));
    this.baseUrl = options.baseUrl ?? "";
  }

  health(): Promise<Health> {
    return this.request<Health>("GET", "/health");
  }

  /** Reads the session and remembers its CSRF token for the mutations to come. */
  async session(): Promise<Session> {
    const session = await this.request<Session>("GET", "/session");
    this.token = session.csrf_token;
    return session;
  }

  capabilities(): Promise<Capabilities> {
    return this.request<Capabilities>("GET", "/capabilities");
  }

  /**
   * Sends one API request and returns its parsed body.
   *
   * `path` is relative to the API prefix, so `request("POST", "/project/save", ...)`
   * reaches `/api/v1/project/save`. A mutation is never sent without a token: the
   * session read happens here rather than at startup so that a page which only
   * displays information never pays for a write it will not make.
   */
  async request<T>(method: HttpMethod, path: string, body?: unknown): Promise<T> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (MUTATING_METHODS.has(method)) {
      headers[CSRF_HEADER] = await this.csrfToken();
    }

    const init: RequestInit = { method, credentials: "same-origin", headers };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }

    let response: Response;
    try {
      response = await this.fetchImpl(this.url(path), init);
    } catch {
      throw new ApiError({
        status: 0,
        code: NETWORK_UNAVAILABLE_CODE,
        message: "The server did not answer. Check that it is still running.",
        retryable: true,
      });
    }

    const text = await response.text();
    if (response.ok) {
      return parseSuccess(response, text) as T;
    }
    throw errorFromResponse(response, text);
  }

  private async csrfToken(): Promise<string> {
    if (this.token === null) {
      await this.session();
    }
    // `session()` assigns the token, and it rejects rather than resolving to nothing,
    // so this only runs after a read that filled the field.
    return this.token as string;
  }

  private url(path: string): string {
    return `${this.baseUrl}${API_PREFIX}${path}`;
  }
}

function parseSuccess(response: Response, text: string): unknown {
  if (text === "") {
    return undefined;
  }
  try {
    return JSON.parse(text);
  } catch {
    throw new ApiError({
      status: response.status,
      code: BAD_RESPONSE_CODE,
      message: "The server answered with something that was not JSON.",
    });
  }
}

/** Turns a non-2xx answer into the error the contract describes. */
function errorFromResponse(response: Response, text: string): ApiError {
  const envelope = readEnvelope(text);
  if (envelope) {
    return new ApiError({
      status: response.status,
      code: envelope.code,
      message: envelope.message,
      details: envelope.details,
      retryable: envelope.retryable,
    });
  }
  return new ApiError({
    status: response.status,
    code: BAD_RESPONSE_CODE,
    message: `The server answered ${response.status} without an error message.`,
    // A 5xx is the server failing on its side, which is worth another try; a 4xx is
    // an answer about this request, and repeating it would only ask again to be refused.
    retryable: response.status >= 500,
  });
}

function readEnvelope(text: string): ErrorBody | null {
  let payload: unknown;
  try {
    payload = JSON.parse(text);
  } catch {
    return null;
  }
  if (!isRecord(payload)) {
    return null;
  }
  const { code, message } = payload;
  if (typeof code !== "string" || typeof message !== "string") {
    return null;
  }
  return {
    code,
    message,
    details: isRecord(payload.details) ? payload.details : {},
    retryable: payload.retryable === true,
  };
}
