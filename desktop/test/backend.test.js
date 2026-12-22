"use strict";

/** Where the backend is, how it says it is up, and how it is made to stop. */

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { test } = require("node:test");

const {
  NOT_FOUND,
  backendCandidates,
  findBackend,
  groupLeader,
  hideToken,
  parseBootstrapLine,
  startBackend,
  stopBackend,
} = require("../src/backend");
const { FakeChild, emitLines, fakeSpawn } = require("./fakes");

const BOOTSTRAP_LINE =
  "open: http://127.0.0.1:4317/api/v1/session/bootstrap?token=0f6c1b1d2a5e4c9ba8d7e6f5a4b3c2d1";

test("the launcher's one line is read as an address, a port and a sign-in URL", () => {
  assert.deepEqual(parseBootstrapLine(BOOTSTRAP_LINE), {
    base: "http://127.0.0.1:4317",
    port: 4317,
    bootstrapUrl: BOOTSTRAP_LINE.slice("open: ".length),
    token: "0f6c1b1d2a5e4c9ba8d7e6f5a4b3c2d1",
  });
});

test("backend chatter is not a ready line", () => {
  const notReady = [
    "",
    "INFO:     Uvicorn running on http://127.0.0.1:4317 (Press CTRL+C to quit)",
    "open: http://localhost:4317/api/v1/session/bootstrap?token=abc",
    "open: http://127.0.0.1:4317/api/v1/session/bootstrap",
    "open: http://127.0.0.1:4317/api/v1/other?token=abc",
    "  open: http://127.0.0.1:4317/api/v1/session/bootstrap?token=abc extra",
    undefined,
    42,
  ];
  for (const line of notReady) {
    assert.equal(parseBootstrapLine(line), null, line);
  }
});

test("a credential is never printed", () => {
  assert.equal(
    hideToken("open: http://127.0.0.1:1/api/v1/session/bootstrap?token=secret"),
    "open: http://127.0.0.1:1/api/v1/session/bootstrap?token=<hidden>",
  );
});

test("TVH_BACKEND wins over every installed candidate", () => {
  const found = findBackend({
    env: { TVH_BACKEND: "/opt/tvh", PATH: "/usr/bin" },
    homedir: "/home/op",
    resourcesDir: "/app/resources",
    exists: () => true,
  });
  assert.deepEqual(found, { source: "TVH_BACKEND", command: "/opt/tvh", args: [] });
});

test("an operator's TVH_BACKEND is trusted even when this check cannot see it", () => {
  const found = findBackend({ env: { TVH_BACKEND: "tvh" }, exists: () => false });
  assert.deepEqual(found, { source: "TVH_BACKEND", command: "tvh", args: [] });
});

test("discovery order is bundle, then the uv tool install, then PATH", () => {
  const candidates = backendCandidates({
    env: { PATH: "/usr/local/bin:/usr/bin" },
    homedir: "/home/op",
    resourcesDir: "/app/resources",
    projectRoot: "/checkout/desktop",
    platform: "linux",
    delimiter: ":",
  }).map((candidate) => candidate.command);
  const firstUv = candidates.indexOf("/home/op/.local/bin/tvh");
  const firstPath = candidates.indexOf("/usr/local/bin/tvh");
  assert.ok(candidates[0].startsWith("/app/resources/backend/"), candidates[0]);
  assert.ok(firstUv > -1 && firstPath > -1);
  assert.ok(candidates.indexOf("/checkout/desktop/resources/backend/tvh") < firstUv);
  assert.ok(firstUv < firstPath);
  assert.ok(candidates.indexOf("/usr/bin/tvh") > firstPath);
});

test("the first candidate that exists is the one that gets started", () => {
  const found = findBackend({
    env: { PATH: "/usr/bin" },
    homedir: "/home/op",
    resourcesDir: "/app/resources",
    platform: "linux",
    exists: (target) => target === "/usr/bin/tvh",
  });
  assert.deepEqual(found, { source: "PATH", command: "/usr/bin/tvh", args: [] });
});

test("a bundle beside a development checkout is tried before the user's install", () => {
  const found = findBackend({
    env: { PATH: "" },
    homedir: "/home/op",
    projectRoot: "/checkout/desktop",
    platform: "linux",
    exists: (target) => target === "/checkout/desktop/resources/backend/tvh",
  });
  assert.deepEqual(found, {
    source: "bundle-dev",
    command: "/checkout/desktop/resources/backend/tvh",
    args: [],
  });
});

test("Windows looks for the executables it actually installs", () => {
  const names = backendCandidates({
    env: { PATH: "C:\\Windows\\System32" },
    platform: "win32",
    homedir: "C:\\Users\\op",
    delimiter: ";",
  }).map((candidate) => candidate.command);
  assert.ok(names.some((name) => name.endsWith("tvh.exe")));
  assert.ok(names.some((name) => name.endsWith("tvh.cmd")));
  assert.ok(!names.some((name) => /\\tvh$/.test(name)));
});

test("no candidate means no backend", () => {
  assert.equal(findBackend({ env: { PATH: "/usr/bin" }, exists: () => false }), null);
});

// --- packet 23d: the bundle manifest's launch record ---------------------------------

/** A resources dir with a `backend/` holding one manifest, in a real temporary tree. */
function withFakeBackend(manifest) {
  const resourcesDir = fs.mkdtempSync(path.join(os.tmpdir(), "tvh-bundle-"));
  const backendDir = path.join(resourcesDir, "backend");
  fs.mkdirSync(backendDir, { recursive: true });
  if (manifest !== null) {
    fs.writeFileSync(
      path.join(backendDir, "bundle-manifest.json"),
      typeof manifest === "string" ? manifest : JSON.stringify(manifest),
    );
  }
  return { resourcesDir, backendDir };
}

const LAUNCH_MANIFEST = {
  version: "0.1.0",
  launch: { command: "python/bin/python3", args: ["-m", "tekken_vod_helper"] },
};

test("a bundle manifest's launch record is the candidate, on POSIX and on Windows", () => {
  const { resourcesDir, backendDir } = withFakeBackend(LAUNCH_MANIFEST);
  try {
    const posix = backendCandidates({
      env: { PATH: "" },
      homedir: "/home/op",
      resourcesDir,
      platform: "linux",
    });
    assert.deepEqual(posix[0], {
      source: "bundle",
      command: path.join(backendDir, "python/bin/python3"),
      args: ["-m", "tekken_vod_helper"],
    });
    // The same manifest on Windows: the forward-slash command still joins onto the
    // backend directory, and the bundle candidate is the bundled interpreter itself.
    const win = backendCandidates({
      env: { PATH: "" },
      homedir: "C:\\Users\\op",
      resourcesDir,
      platform: "win32",
      delimiter: ";",
    });
    assert.equal(win[0].command, path.join(backendDir, "python/bin/python3"));
    const bundleNames = win
      .filter((candidate) => candidate.source === "bundle")
      .map((candidate) => candidate.command);
    assert.deepEqual(bundleNames, [path.join(backendDir, "python/bin/python3")]);
  } finally {
    fs.rmSync(resourcesDir, { recursive: true, force: true });
  }
});

test("a Windows bundle's launch command is the bundled python.exe", () => {
  const { resourcesDir, backendDir } = withFakeBackend({
    entrypoint: null,
    launch: { command: "python/python.exe", args: ["-m", "tekken_vod_helper"] },
  });
  try {
    const found = findBackend({
      env: { PATH: "" },
      homedir: "C:\\Users\\op",
      resourcesDir,
      platform: "win32",
      delimiter: ";",
      exists: () => true,
    });
    assert.deepEqual(found, {
      source: "bundle",
      command: path.join(backendDir, "python/python.exe"),
      args: ["-m", "tekken_vod_helper"],
    });
  } finally {
    fs.rmSync(resourcesDir, { recursive: true, force: true });
  }
});

test("a missing, broken or launch-less manifest falls back to the tvh name", () => {
  const cases = [null, "{ not json", JSON.stringify({ version: "0.1.0" })];
  for (const manifest of cases) {
    const { resourcesDir, backendDir } = withFakeBackend(manifest);
    try {
      const candidates = backendCandidates({
        env: { PATH: "" },
        homedir: "/home/op",
        resourcesDir,
        platform: "linux",
      });
      assert.equal(candidates[0].command, path.join(backendDir, "tvh"));
      assert.deepEqual(candidates[0].args, []);
    } finally {
      fs.rmSync(resourcesDir, { recursive: true, force: true });
    }
  }
});

test("an absolute or escaping launch command is refused, not spawned", () => {
  for (const command of ["/usr/bin/python3", "../../elsewhere/python3", "..\\escape\\python3"]) {
    const { resourcesDir, backendDir } = withFakeBackend({
      launch: { command, args: ["-m", "tekken_vod_helper"] },
    });
    try {
      const candidates = backendCandidates({
        env: { PATH: "" },
        homedir: "/home/op",
        resourcesDir,
        platform: "linux",
      });
      assert.equal(
        candidates[0].command,
        path.join(backendDir, "tvh"),
        `${command} must fall back to the tvh name`,
      );
    } finally {
      fs.rmSync(resourcesDir, { recursive: true, force: true });
    }
  }
});

test("the manifest's args reach the spawn ahead of the shell's flags, hidden on Windows", async () => {
  const child = new FakeChild();
  const spawnBackend = fakeSpawn(child);
  const handle = startBackend({
    find: () => ({
      source: "bundle",
      command: "/app/resources/backend/python/python.exe",
      args: ["-m", "tekken_vod_helper"],
    }),
    spawnBackend,
    platform: "win32",
  });
  emitLines(child.stdout, BOOTSTRAP_LINE);
  await handle.started;
  assert.deepEqual(spawnBackend.calls, [
    {
      command: "/app/resources/backend/python/python.exe",
      args: ["-m", "tekken_vod_helper", "--no-browser", "--port", "0", "--exit-with-parent"],
      options: { stdio: ["pipe", "pipe", "pipe"], windowsHide: true, detached: false },
    },
  ]);
});

test("a backend that is not there is reported as a missing install", async () => {
  const handle = startBackend({ find: () => null });
  await assert.rejects(handle.started, (error) => {
    assert.equal(error.message, NOT_FOUND);
    assert.match(error.message, /TVH_BACKEND/);
    assert.equal(error.code, "backend_not_found");
    return true;
  });
});

test("the backend is started with the shell's flags and its own process group", async () => {
  const child = new FakeChild();
  const spawnBackend = fakeSpawn(child);
  const handle = startBackend({
    find: () => ({ source: "uv-tool", command: "/home/op/.local/bin/tvh" }),
    spawnBackend,
    platform: "linux",
  });
  emitLines(child.stdout, BOOTSTRAP_LINE);

  const info = await handle.started;
  assert.deepEqual(spawnBackend.calls, [
    {
      command: "/home/op/.local/bin/tvh",
      args: ["--no-browser", "--port", "0", "--exit-with-parent"],
      options: { stdio: ["pipe", "pipe", "pipe"], windowsHide: true, detached: true },
    },
  ]);
  assert.equal(info.base, "http://127.0.0.1:4317");
  assert.equal(info.port, 4317);
  assert.equal(info.bootstrapUrl, "http://127.0.0.1:4317/api/v1/session/bootstrap?token=0f6c1b1d2a5e4c9ba8d7e6f5a4b3c2d1");
  assert.equal(info.source, "uv-tool");
  assert.equal(handle.pid, child.pid);
  // No group on Windows, so there the child is not made a leader.
  const winChild = new FakeChild();
  const winSpawn = fakeSpawn(winChild);
  const winHandle = startBackend({
    find: () => ({ source: "PATH", command: "tvh.exe" }),
    spawnBackend: winSpawn,
    platform: "win32",
  });
  emitLines(winChild.stdout, BOOTSTRAP_LINE);
  await winHandle.started;
  assert.equal(winSpawn.calls[0].options.detached, false);
});

test("the spawn environment the caller hands over reaches the spawn, and nothing else changes", async () => {
  // The native-grant packet's per-launch key rides the spawn environment this way: the
  // env the caller hands over becomes the child's environment, and the rest of the spawn
  // — the manifest's args, the shell's flags, the group rule, the pipes — is untouched.
  const child = new FakeChild();
  const spawnBackend = fakeSpawn(child);
  const spawnEnv = { PATH: "/usr/bin", TVH_SHELL_GRANT_KEY: "k9".repeat(32) };
  const handle = startBackend({
    find: () => ({ source: "uv-tool", command: "/home/op/.local/bin/tvh" }),
    spawnBackend,
    platform: "linux",
    spawnEnv,
  });
  emitLines(child.stdout, BOOTSTRAP_LINE);
  await handle.started;
  assert.deepEqual(spawnBackend.calls, [
    {
      command: "/home/op/.local/bin/tvh",
      args: ["--no-browser", "--port", "0", "--exit-with-parent"],
      options: {
        stdio: ["pipe", "pipe", "pipe"],
        windowsHide: true,
        detached: true,
        env: spawnEnv,
      },
    },
  ]);
});

test("a ready line on stderr is still a ready line", async () => {
  const child = new FakeChild();
  const handle = startBackend({ find: () => ({ source: "PATH", command: "tvh" }), spawnBackend: fakeSpawn(child) });
  emitLines(child.stderr, "INFO:     something else", BOOTSTRAP_LINE);
  assert.equal((await handle.started).port, 4317);
});

test("the log never carries the credential it watched for", async () => {
  const child = new FakeChild();
  const lines = [];
  const handle = startBackend({
    find: () => ({ source: "PATH", command: "tvh" }),
    spawnBackend: fakeSpawn(child),
    log: (line) => lines.push(line),
  });
  emitLines(child.stdout, BOOTSTRAP_LINE, `uvicorn: ${BOOTSTRAP_LINE}`);
  await handle.started;
  assert.ok(!lines.some((line) => line.includes("0f6c1b1d2a5e4c9ba8d7e6f5a4b3c2d1")), lines.join("\n"));
  assert.ok(lines.some((line) => line.includes("token=<hidden>")));
});

test("a backend that stops before it is ready is an error with its exit code", async () => {
  const child = new FakeChild();
  const kills = [];
  const handle = startBackend({
    find: () => ({ source: "PATH", command: "tvh" }),
    spawnBackend: fakeSpawn(child),
    kill: (pid, signal) => kills.push([pid, signal]),
    delay: async () => {},
  });
  emitLines(child.stdout, "tvh: the built web UI is not here");
  child.exitWith(2);

  await assert.rejects(handle.started, /stopped before it was ready \(code 2/);
  assert.deepEqual(await handle.exited, { code: 2, signal: null });
  // Nothing to kill: the process is already gone.
  assert.deepEqual(kills, []);
});

test("a backend that never says where it is gets waited out and then stopped", async () => {
  const child = new FakeChild();
  const kills = [];
  const handle = startBackend({
    find: () => ({ source: "PATH", command: "tvh" }),
    spawnBackend: fakeSpawn(child),
    kill: (pid, signal) => kills.push([pid, signal]),
    delay: async () => {},
    timeoutMs: 20,
  });
  // The readiness timer is unref'd so it never holds the app open; hold the loop here instead.
  const keepAlive = setInterval(() => {}, 1000);
  try {
    await assert.rejects(handle.started, /did not report its address within/);
  } finally {
    clearInterval(keepAlive);
  }
  assert.deepEqual(kills, [[-child.pid, "SIGTERM"]]);
});

test("a child that cannot be spawned is reported with the command that failed", async () => {
  const child = new FakeChild();
  const handle = startBackend({ find: () => ({ source: "PATH", command: "/nope/tvh" }), spawnBackend: () => child });
  child.emit("error", Object.assign(new Error("ENOENT"), { code: "ENOENT" }));
  await assert.rejects(handle.started, /Could not start the backend at \/nope\/tvh: ENOENT/);
});

test("a POSIX stop takes the whole group, and escalates only when it must", async () => {
  const child = new FakeChild();
  const kills = [];
  const result = await stopBackend(child, {
    platform: "linux",
    kill: (pid, signal) => kills.push([pid, signal]),
    delay: async () => {},
    graceMs: 2,
    waitMs: 2,
    pollMs: 1,
  });
  assert.deepEqual(kills, [
    [-child.pid, "SIGTERM"],
    [-child.pid, "SIGKILL"],
  ]);
  assert.deepEqual(result, { stopped: false, forced: true, pid: child.pid });
});

test("a group that exits on request is not sent SIGKILL", async () => {
  const child = new FakeChild();
  const kills = [];
  const result = await stopBackend(child, {
    platform: "linux",
    kill: (pid, signal) => kills.push([pid, signal]),
    delay: async () => child.exitWith(null, "SIGTERM"),
    graceMs: 100,
    pollMs: 1,
  });
  assert.deepEqual(kills, [[-child.pid, "SIGTERM"]]);
  assert.deepEqual(result, { stopped: true, forced: false, pid: child.pid });
});

test("Windows takes the tree with taskkill because it has no process groups", async () => {
  const child = new FakeChild();
  const runs = [];
  const kills = [];
  const result = await stopBackend(child, {
    platform: "win32",
    run: (command, args) => runs.push([command, args]),
    kill: (pid, signal) => kills.push([pid, signal]),
    delay: async () => child.exitWith(0),
    graceMs: 100,
    pollMs: 1,
  });
  assert.deepEqual(runs, [["taskkill", ["/PID", String(child.pid), "/T", "/F"]]]);
  assert.deepEqual(kills, []);
  assert.equal(result.stopped, true);
});

test("a process whose group is already gone counts as stopped", async () => {
  const child = new FakeChild();
  let signalled = false;
  const result = await stopBackend(child, {
    platform: "linux",
    kill: () => {
      signalled = true;
      // ESRCH: the group is not there any more.
      return false;
    },
    delay: async () => child.exitWith(null, "SIGKILL"),
    graceMs: 100,
    pollMs: 1,
  });
  assert.equal(signalled, true);
  assert.equal(result.stopped, true);
});

test("stopping nothing is already stopped", async () => {
  assert.deepEqual(await stopBackend(null), { stopped: true, forced: false, pid: null });
  const exited = new FakeChild();
  exited.exitWith(0);
  const kills = [];
  const result = await stopBackend(exited, { platform: "linux", kill: (pid, s) => kills.push([pid, s]), delay: async () => {} });
  assert.deepEqual(result, { stopped: true, forced: false, pid: exited.pid });
  assert.deepEqual(kills, []);
});

test("the handle's own stop signals the process it started", async () => {
  const child = new FakeChild();
  const kills = [];
  const handle = startBackend({
    find: () => ({ source: "PATH", command: "tvh" }),
    spawnBackend: fakeSpawn(child),
    kill: (pid, signal) => kills.push([pid, signal]),
    delay: async () => child.exitWith(null, "SIGTERM"),
    platform: "linux",
  });
  emitLines(child.stdout, BOOTSTRAP_LINE);
  const info = await handle.started;
  const result = await info.stop();
  assert.deepEqual(kills, [[-child.pid, "SIGTERM"]]);
  assert.equal(result.stopped, true);
});

test("only Windows has no groups to signal", () => {
  assert.equal(groupLeader(4242, "linux"), -4242);
  assert.equal(groupLeader(4242, "darwin"), -4242);
  assert.equal(groupLeader(4242, "win32"), 4242);
});
