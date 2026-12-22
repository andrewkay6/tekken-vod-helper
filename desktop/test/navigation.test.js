"use strict";

/** Where a window may go, and where a page may be sent instead. */

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { createNavigationGuard, isExternalLink, isSameOrigin, originOf, parseUrl } = require("../src/navigation");
const { windowForPath } = require("../src/windows");

const BASE = "http://127.0.0.1:4317";

function harness(options = {}) {
  const external = [];
  const opened = [];
  const guard = createNavigationGuard({
    base: () => BASE,
    openExternal: (url) => external.push(url),
    openWindow: (name, query) => {
      opened.push([name, query]);
      return { ok: true };
    },
    resolveWindow: (pathname) => windowForPath(pathname),
    ...options,
  });
  return { guard, external, opened };
}

test("only the backend's own origin is this app", () => {
  assert.equal(isSameOrigin(`${BASE}/editor`, BASE), true);
  assert.equal(isSameOrigin(`${BASE}/api/v1/media/1`, `${BASE}/editor`), true);
  assert.equal(isSameOrigin("http://127.0.0.1:9000/editor", BASE), false);
  assert.equal(isSameOrigin("https://127.0.0.1:4317/editor", BASE), false);
  assert.equal(isSameOrigin("http://localhost:4317/editor", BASE), false);
  assert.equal(isSameOrigin("http://example.invalid/a", BASE), false);
  // A relative or unreadable address is refused rather than resolved: a window goes where an
  // absolute same-origin address says, and `will-navigate` only ever asks about those.
  assert.equal(isSameOrigin("not a url", BASE), false);
  assert.equal(isSameOrigin("/editor", BASE), false);
  assert.equal(isSameOrigin("", BASE), false);
  assert.equal(isSameOrigin(`${BASE}/editor`, ""), false);
  assert.equal(isSameOrigin(`${BASE}/editor`, null), false);
  assert.equal(originOf(`${BASE}/a`, BASE), BASE);
  assert.equal(parseUrl("", BASE), null);
  assert.equal(parseUrl("editor", BASE)?.pathname, "/editor");
});

test("an external http(s) link is a link, and anything else is not", () => {
  assert.equal(isExternalLink("https://www.start.gg/event", BASE), true);
  assert.equal(isExternalLink(`${BASE}/live`, BASE), false);
  assert.equal(isExternalLink("file:///home/op/a.mp4", BASE), false);
  assert.equal(isExternalLink("javascript:alert(1)", BASE), false);
  assert.equal(isExternalLink("data:text/html,hi", BASE), false);
  assert.equal(isExternalLink("", BASE), false);
});

test("a navigation inside the app is allowed", () => {
  const { guard, external } = harness();
  assert.equal(guard.onWillNavigate({ url: `${BASE}/editor` }), true);
  assert.equal(guard.onWillNavigate(`${BASE}/window/settings`), true);
  assert.deepEqual(external, []);
});

test("a link out leaves the app for the browser, and the window is not taken there", () => {
  const { guard, external } = harness();
  assert.equal(guard.onWillNavigate({ url: "https://www.start.gg/event" }), false);
  assert.equal(guard.onWillNavigate({ url: "https://kwtekken.gg/" }), false);
  assert.deepEqual(external, ["https://www.start.gg/event", "https://kwtekken.gg/"]);
});

test("a file or script address is cancelled without opening anything", () => {
  const { guard, external } = harness();
  assert.equal(guard.onWillNavigate({ url: "file:///etc/passwd" }), false);
  assert.equal(guard.onWillNavigate({ url: "javascript:alert(1)" }), false);
  assert.equal(guard.onWillNavigate({ url: "" }), false);
  assert.equal(guard.onWillNavigate({}), false);
  assert.deepEqual(external, []);
});

test("window.open at a table route opens that table window, never a free one", () => {
  const { guard, opened } = harness();
  const result = guard.onWindowOpen({ url: `${BASE}/window/bracket-picker?match=m_0004` });
  assert.deepEqual(result, { action: "deny" });
  assert.deepEqual(opened, [["bracket-picker", { match: "m_0004" }]]);
});

test("window.open at an unknown route is denied without opening", () => {
  const { guard, opened, external } = harness();
  assert.deepEqual(guard.onWindowOpen({ url: `${BASE}/window/nowhere` }), { action: "deny" });
  assert.deepEqual(guard.onWindowOpen({ url: `${BASE}/editor` }), { action: "deny" });
  assert.deepEqual(opened, []);
  assert.deepEqual(external, []);
});

test("a pop-up to the wider web goes to the browser and still makes no window", () => {
  const { guard, external, opened } = harness();
  assert.deepEqual(guard.onWindowOpen({ url: "https://www.youtube.com/watch?v=abc" }), { action: "deny" });
  assert.deepEqual(external, ["https://www.youtube.com/watch?v=abc"]);
  assert.deepEqual(opened, []);
});

test("a pop-up to an unreadable or dangerous address is denied, and nothing is opened", () => {
  const { guard, external, opened } = harness();
  for (const url of ["file:///home/op/.ssh/id_rsa", "javascript:alert(1)", "", "data:text/html,hi", {}]) {
    assert.deepEqual(guard.onWindowOpen({ url }), { action: "deny" }, String(url));
  }
  assert.deepEqual(external, []);
  assert.deepEqual(opened, []);
});

test("another machine's /window/ address is a link, not a window of this app", () => {
  const { guard, external, opened } = harness();
  assert.deepEqual(guard.onWindowOpen({ url: "http://127.0.0.1:1/window/settings" }), { action: "deny" });
  assert.deepEqual(external, ["http://127.0.0.1:1/window/settings"]);
  assert.deepEqual(opened, []);
});

test("the dialog a same-origin address names is read with its query", () => {
  const { guard } = harness();
  assert.deepEqual(guard.tableTarget(`${BASE}/window/settings?section=youtube`), {
    name: "settings",
    query: { section: "youtube" },
  });
  assert.equal(guard.tableTarget("https://example.invalid/window/settings"), null);
  assert.equal(guard.tableTarget(`${BASE}/editor`), null);
});

test("the backend's address is read when a window moves, not when this module loaded", () => {
  let base = "";
  const { guard, external } = harness({ base: () => base });
  assert.equal(guard.onWillNavigate({ url: "http://127.0.0.1:1/live" }), false);
  base = "http://127.0.0.1:5555";
  assert.equal(guard.onWillNavigate({ url: "http://127.0.0.1:5555/live" }), true);
  assert.deepEqual(external, []);
});
