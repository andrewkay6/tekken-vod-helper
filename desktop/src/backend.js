"use strict";

/** Finds, starts, watches and stops the Python backend this shell owns.

  Everything here is one argument deep: `spawn` is how a process is made, `kill` is how a
  process group is signalled and `delay` is how time passes, so the whole file runs under
  `node --test` with fake processes and no Electron. The rules it implements are the
  launcher's contract: `tvh --no-browser --port 0` prints exactly one `open: ...` line once
  the socket is listening, and that line is the only way the shell learns the port and the
  single-use sign-in URL.
*/

const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { spawn, spawnSync } = require("node:child_process");

/** The flags that make `tvh` usable as a shell's child: no browser, and an OS-chosen port. */
// `--exit-with-parent`: the backend watches the stdin pipe below and stops when it closes, which
// happens however this app goes (quit, Ctrl+C, kill, crash), so the overlay port is never left
// held by an orphaned backend.
const BACKEND_ARGS = ["--no-browser", "--port", "0", "--exit-with-parent"];

const READY_TIMEOUT_MS = 60_000;
const STOP_GRACE_MS = 5_000;
const STOP_WAIT_MS = 5_000;
const STOP_POLL_MS = 50;
const HEALTH_TIMEOUT_MS = 2_000;

/** What the launcher answers once, after the socket is listening. The token is single-use. */
const BOOTSTRAP_LINE =
  /^\s*open:\s+(http:\/\/127\.0\.0\.1:([0-9]{1,5}))(\/api\/v1\/session\/bootstrap\?token=(\S+))\s*$/;

/** What an operator reads when nothing on this machine can serve the app. */
const NOT_FOUND =
  "Could not find the `tvh` backend. Install it (`uv tool install <wheel>`), point " +
  "TVH_BACKEND at it, or build the bundled backend that ships inside the app.";

function isWindows(platform) {
  return (platform ?? process.platform) === "win32";
}

/** A `tvh` line with its single-use credential replaced, for anything that gets printed. */
function hideToken(line) {
  return String(line ?? "").replace(/token=\S+/g, "token=<hidden>");
}

/**
 * The `open:` line, read.
 *
 * Answered as soon as the socket listens and on stdout only — the token never reaches the
 * access log — so a line that does not match is backend chatter, not a failure to parse.
 * Returns `null` for anything else.
 */
function parseBootstrapLine(line) {
  const match = BOOTSTRAP_LINE.exec(typeof line === "string" ? line : "");
  if (match === null) {
    return null;
  }
  const [, base, port, bootstrapPath, token] = match;
  return { base, port: Number(port), bootstrapUrl: base + bootstrapPath, token };
}

/**
 * The bundle manifest's `launch` record, when it carries a usable one.
 *
 * Packet 23d: a self-contained bundle stages its own interpreter under `python/` and
 * records in `bundle-manifest.json` what the shell must spawn — `launch.command`
 * (relative to the backend directory, forward slashes on every target) plus
 * `launch.args`. Anything else — a missing or unreadable manifest, broken JSON, a
 * command that is absolute or escapes the backend directory — means "no launch
 * record", and the caller falls back to the old `tvh`/`tvh.exe` name. This function
 * never throws: discovery is a list of places to try, and a bundle that cannot
 * answer is just not there.
 */
function readBundleLaunch(manifestPath) {
  let manifest;
  try {
    manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  } catch {
    return null;
  }
  const launch = manifest && typeof manifest === "object" ? manifest.launch : null;
  if (!launch || typeof launch !== "object") {
    return null;
  }
  const { command } = launch;
  if (typeof command !== "string" || command === "" || path.isAbsolute(command)) {
    return null;
  }
  if (command.split(/[\\/]/).includes("..")) {
    return null;
  }
  const args = Array.isArray(launch.args) && launch.args.every((arg) => typeof arg === "string")
    ? launch.args
    : [];
  return { command, args };
}

/**
 * Every place `tvh` could be, in the order the shell has to try them.
 *
 * An explicit `TVH_BACKEND` wins because it is an operator's sentence about this machine;
 * the bundle inside the installed app is next because a shipped app must not depend on a
 * developer's `PATH`; `~/.local/bin` is where `uv tool install` puts `tvh` and is famously
 * missing from a desktop session's `PATH`; `PATH` itself is last.
 *
 * Each candidate is `{source, command, args}`: `args` defaults to `[]`, and a
 * packet-23d bundle whose `bundle-manifest.json` carries a valid `launch` becomes the
 * bundled interpreter itself (`<backend dir>/<launch.command>`) with `launch.args`
 * ahead of the shell's own flags. A bundle without one keeps the `tvh`/`tvh.exe` name.
 */
function backendCandidates(options = {}) {
  const {
    env = process.env,
    platform = process.platform,
    resourcesDir = null,
    projectRoot = null,
    homedir = os.homedir(),
    delimiter = path.delimiter,
  } = options;
  const names = isWindows(platform) ? ["tvh.exe", "tvh.cmd"] : ["tvh"];
  const candidates = [];
  const push = (source, command, args = []) => {
    if (command) {
      candidates.push({ source, command, args });
    }
  };
  push("TVH_BACKEND", env.TVH_BACKEND);
  const bundleDirs = [];
  if (resourcesDir) {
    bundleDirs.push(["bundle", path.join(resourcesDir, "backend")]);
  }
  if (projectRoot) {
    bundleDirs.push(["bundle-dev", path.join(projectRoot, "resources", "backend")]);
  }
  for (const [source, backendDir] of bundleDirs) {
    const launch = readBundleLaunch(path.join(backendDir, "bundle-manifest.json"));
    if (launch) {
      push(source, path.join(backendDir, launch.command), launch.args);
    } else {
      for (const name of names) {
        push(source, path.join(backendDir, name));
      }
    }
  }
  for (const name of names) {
    push("uv-tool", path.join(homedir, ".local", "bin", name));
    for (const dir of String(env.PATH ?? "").split(delimiter)) {
      if (dir) {
        push("PATH", path.join(dir, name));
      }
    }
  }
  return candidates;
}

/** The first candidate that is actually there, or `null` when this machine has no backend. */
function findBackend(options = {}) {
  const { exists = (target) => fs.existsSync(target) } = options;
  const candidates = backendCandidates(options);
  if (candidates.length > 0 && candidates[0].source === "TVH_BACKEND") {
    // Named by the operator, so trusted even when this check cannot see it: it may be a
    // wrapper, or an entry point resolvable only to the loader that starts a GUI.
    return candidates[0];
  }
  return candidates.find((candidate) => exists(candidate.command)) ?? null;
}

function groupLeader(pid, platform) {
  return isWindows(platform) ? pid : -pid;
}

function defaultKill(pid, signal) {
  try {
    process.kill(pid, signal);
    return true;
  } catch (error) {
    // ESRCH is a process that is already gone, which is the outcome being asked for.
    return error?.code === "ESRCH";
  }
}

const defaultDelay = (ms) => new Promise((resolve) => setTimeout(resolve, ms).unref?.());

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function hasExited(child) {
  return Boolean(child) && (child.exitCode !== null || child.signalCode !== null);
}

/**
 * Asks one owned backend to stop, and waits for the whole tree to be gone.
 *
 * On POSIX the child is a process-group leader (`detached` in `startBackend`), so the
 * signal goes to `-pid`: the `uv` shim, the interpreter it started and any FFmpeg still
 * cutting are one group and one death. On Windows there is no group to signal, so
 * `taskkill /T /F` takes the tree instead. SIGKILL only follows a group that ignored the
 * first signal, and `stopped: false` is an honest answer rather than a retry loop.
 */
async function stopBackend(child, options = {}) {
  const {
    platform = process.platform,
    kill = defaultKill,
    run = (command, args) => spawnSync(command, args, { windowsHide: true }),
    delay = defaultDelay,
    graceMs = STOP_GRACE_MS,
    waitMs = STOP_WAIT_MS,
    pollMs = STOP_POLL_MS,
  } = options;

  if (!child) {
    return { stopped: true, forced: false, pid: null };
  }
  const pid = child.pid ?? null;
  const win = isWindows(platform);
  const waitToExit = async (timeoutMs) => {
    let waited = 0;
    while (!hasExited(child)) {
      if (waited >= timeoutMs) {
        return false;
      }
      await delay(pollMs);
      waited += pollMs;
    }
    return true;
  };

  // A child that already stopped is stopped: signalling its old process-group id could hit a
  // pid the operating system handed to someone else.
  if (hasExited(child)) {
    return { stopped: true, forced: false, pid };
  }
  if (win) {
    run("taskkill", ["/PID", String(pid), "/T", "/F"]);
  } else {
    kill(groupLeader(pid, platform), "SIGTERM");
  }
  let stopped = await waitToExit(graceMs);
  let forced = false;
  if (!stopped && !win) {
    forced = true;
    kill(groupLeader(pid, platform), "SIGKILL");
    stopped = await waitToExit(waitMs);
  }
  return { stopped, forced, pid };
}

/** Buffers one stream and hands over whole lines; a backend log line is never split in two. */
function watchLines(stream, onLine) {
  if (!stream || typeof stream.on !== "function") {
    return;
  }
  let buffer = "";
  stream.on("data", (chunk) => {
    buffer += chunk.toString();
    let index = buffer.indexOf("\n");
    while (index >= 0) {
      const line = buffer.slice(0, index);
      buffer = buffer.slice(index + 1);
      onLine(line);
      index = buffer.indexOf("\n");
    }
  });
}

/**
 * Starts the backend and resolves once it says where it is.
 *
 * Three ways this can fail, each with its own message: nothing to start, a process that
 * stopped before it was ready, and a process that never said anything. The last two kill
 * what they can, because a shell that gives up must not leave a server behind.
 */
function startBackend(options = {}) {
  const {
    find = findBackend,
    spawnBackend = spawn,
    log = () => {},
    env = process.env,
    platform = process.platform,
    timeoutMs = READY_TIMEOUT_MS,
    backendArgs = BACKEND_ARGS,
    spawnEnv = null,
    ...stop
  } = options;

  const found = find({ ...options });
  if (!found) {
    // The same handle shape as a real start, so a caller that awaits `started` first never
    // has to wonder whether it is holding a process it must stop.
    const reason = Object.assign(new Error(NOT_FOUND), { code: "backend_not_found" });
    return {
      started: Promise.reject(reason),
      exited: new Promise(() => {}),
      child: null,
      command: null,
      source: null,
      pid: null,
      stop: async () => ({ stopped: true, forced: false, pid: null }),
      readiness: () => Promise.reject(reason),
    };
  }

  // The candidate's own args (a manifest `launch` record's, e.g. ["-m",
  // "tekken_vod_helper"]) go first; the shell's flags ride after them. `windowsHide`
  // keeps the bundled python.exe from opening a console window on Windows.
  const child = spawnBackend(found.command, [...(found.args ?? []), ...backendArgs], {
    stdio: ["pipe", "pipe", "pipe"], // stdin stays open for the app's whole life: see BACKEND_ARGS
    windowsHide: true,
    // Own process group, so stopping takes the tree with it. Windows has no groups.
    detached: !isWindows(platform),
    // Only when the caller has one: the native-grant packet's per-launch key rides the
    // spawn environment this way, and the default spawn inherits the shell's own
    // environment exactly as it always did.
    ...(spawnEnv === null ? {} : { env: spawnEnv }),
  });

  const stopHandle = () => stopBackend(child, { ...stop, platform });

  let settleStart = null;
  const started = new Promise((resolve, reject) => {
    settleStart = { resolve, reject };
  });

  const exited = new Promise((resolve) => {
    child.once?.("exit", (code, signal) => resolve({ code, signal }));
  });

  let settled = false;
  let timer = null;
  const fail = (message, code) => {
    if (settled) {
      return;
    }
    settled = true;
    if (timer !== null) {
      clearTimeout(timer);
    }
    settleStart.reject(Object.assign(new Error(message), { code }));
    // A child that is still running behind a failed start is this shell's problem: it is
    // already on its way out, and stopping it must not become an unhandled rejection.
    void stopBackend(child, { ...stop, platform }).catch(() => {});
  };
  const succeed = (info) => {
    if (settled) {
      return;
    }
    settled = true;
    if (timer !== null) {
      clearTimeout(timer);
    }
    log(`backend ready on port ${info.port}`);
    settleStart.resolve({
      ...info,
      command: found.command,
      source: found.source,
      stop: stopHandle,
    });
  };

  timer = setTimeout(() => {
    fail(`The backend did not report its address within ${Math.round(timeoutMs / 1000)} s.`, "backend_timeout");
  }, timeoutMs);
  timer.unref?.();

  const handleLine = (line) => {
    const info = parseBootstrapLine(line);
    if (info) {
      succeed(info);
      return;
    }
    const text = typeof line === "string" ? line.trim() : "";
    if (text) {
      log(hideToken(text));
    }
  };
  watchLines(child.stdout, handleLine);
  watchLines(child.stderr, handleLine);

  child.once?.("error", (error) => {
    fail(`Could not start the backend at ${found.command}: ${error?.message ?? error}`, "backend_spawn_failed");
  });
  child.once?.("exit", (code, signal) => {
    fail(
      `The backend stopped before it was ready (code ${String(code)}, signal ${String(signal)}).`,
      "backend_exited",
    );
  });

  return {
    started,
    exited,
    child,
    command: found.command,
    source: found.source,
    pid: child.pid ?? null,
    stop: stopHandle,
    /** The first `/health` answer this backend gives, or `null`. For an operator reading stdout. */
    readiness: (timeoutMs2 = HEALTH_TIMEOUT_MS) =>
      started.then((info) => readJson(`${info.base}/health`, timeoutMs2)),
  };
}

function readJson(url, timeoutMs) {
  return new Promise((resolve) => {
    let settled = false;
    let timer = null;
    const finish = (value) => {
      if (settled) {
        return;
      }
      settled = true;
      if (timer !== null) {
        clearTimeout(timer);
      }
      resolve(value);
    };
    const request = http.get(url, (response) => {
      let body = "";
      response.setEncoding("utf8");
      response.on("data", (chunk) => {
        body += chunk;
      });
      response.on("end", () => {
        if (response.statusCode !== 200) {
          finish(null);
          return;
        }
        try {
          finish(JSON.parse(body));
        } catch {
          finish(null);
        }
      });
      response.on("error", () => finish(null));
    });
    request.on("error", () => finish(null));
    timer = setTimeout(() => {
      request.destroy();
      finish(null);
    }, timeoutMs);
    timer.unref?.();
  });
}

module.exports = {
  BACKEND_ARGS,
  NOT_FOUND,
  backendCandidates,
  findBackend,
  groupLeader,
  hideToken,
  isWindows,
  parseBootstrapLine,
  startBackend,
  stopBackend,
};
