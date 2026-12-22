"use strict";

/** The menu bar's shape, and that every item reaches the thing it names. */

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { MODES, TOOLS, buildMenuTemplate, modeForPath } = require("../src/menu");
const { SECONDARY_WINDOWS, windowEntry } = require("../src/windows");

const APP_ROUTES = ["/live"];

function actions(log = []) {
  return {
    log,
    openWindow: (name) => log.push(["openWindow", name]),
    quit: () => log.push(["quit"]),
    toggleDevTools: () => log.push(["toggleDevTools"]),
    showAbout: () => log.push(["showAbout"]),
  };
}

function menu(template, label) {
  return template.find((entry) => entry.label === label);
}

function item(template, menuLabel, itemLabel) {
  return menu(template, menuLabel).submenu.find((entry) => entry.label === itemLabel);
}

test("the menu bar is File, View, Tools and Help, in that order", () => {
  assert.deepEqual(buildMenuTemplate(actions()).map((entry) => entry.label), [
    "File",
    "View",
    "Tools",
    "Help",
  ]);
});

test("File holds Quit", () => {
  const template = buildMenuTemplate(actions());
  const labels = menu(template, "File").submenu.map((entry) => entry.type === "separator" ? "-" : entry.label);
  assert.deepEqual(labels, ["Quit"]);
});

test("Quit is the shell's own quit", () => {
  const { log } = actions();
  const template = buildMenuTemplate(actions(log));
  item(template, "File", "Quit").click();
  assert.deepEqual(log, [["quit"]]);
});

test("View holds the Show Advanced Data checkbox, as the legacy Tk app's View menu does", () => {
  const template = buildMenuTemplate(actions());
  const view = menu(template, "View");
  assert.ok(view, "the View menu is missing");
  assert.equal(view.submenu.length, 1);
  const checkbox = view.submenu[0];
  assert.equal(checkbox.label, "Show Advanced Data");
  assert.equal(checkbox.type, "checkbox");
});

test("the checkbox is ticked only when advanced data is showing", () => {
  assert.equal(item(buildMenuTemplate(actions()), "View", "Show Advanced Data").checked, false);
  assert.equal(
    item(buildMenuTemplate({ ...actions(), advancedData: true }), "View", "Show Advanced Data").checked,
    true,
  );
});

test("toggling the checkbox asks the shell for the other state", () => {
  const { log } = actions();
  const checkbox = item(
    buildMenuTemplate({ ...actions(log), toggleAdvancedData: () => log.push(["toggleAdvancedData"]) }),
    "View",
    "Show Advanced Data",
  );
  assert.equal(checkbox.enabled, true);
  checkbox.click();
  assert.deepEqual(log, [["toggleAdvancedData"]]);
});

test("Show Advanced Data is grey when no shell can carry the state", () => {
  const checkbox = item(buildMenuTemplate(actions()), "View", "Show Advanced Data");
  assert.equal(checkbox.enabled, false);
  assert.doesNotThrow(() => checkbox.click());
});

test("a route is a mode, and nothing else is", () => {
  assert.deepEqual(MODES.map((mode) => mode.route), APP_ROUTES);
  assert.deepEqual(MODES.map((mode) => modeForPath(mode.route)), ["live"]);
  for (const path of ["/", "/editor", "/upload", "/window/settings", "/export", "/detection", "", null, undefined]) {
    assert.equal(modeForPath(path), null, String(path));
  }
});

test("Tools opens the two dialogs the shell owns", () => {
  const template = buildMenuTemplate(actions());
  const submenu = menu(template, "Tools").submenu;
  assert.deepEqual(
    submenu.map((entry) => entry.label),
    ["start.gg Bracket Picker", "Settings"]
  );
  assert.deepEqual(submenu.map((entry) => entry.label), TOOLS.map((tool) => tool.label));
  for (const tool of TOOLS) {
    assert.notEqual(windowEntry(tool.window), undefined, `${tool.window} is not in the window table`);
  }
});

test("every Tools item opens its window by name", () => {
  for (const [index, tool] of TOOLS.entries()) {
    const { log } = actions();
    menu(buildMenuTemplate(actions(log)), "Tools").submenu[index].click();
    assert.deepEqual(log, [["openWindow", tool.window]]);
  }
  assert.equal(SECONDARY_WINDOWS.length, TOOLS.length);
});

test("Help holds DevTools and About", () => {
  const log = [];
  const template = buildMenuTemplate(actions(log));
  const submenu = menu(template, "Help").submenu;
  assert.deepEqual(submenu.map((entry) => entry.label), ["Toggle DevTools", "About"]);
  for (const [index, expected] of ["toggleDevTools", "showAbout"].entries()) {
    log.length = 0;
    submenu[index].click();
    assert.deepEqual(log, [[expected]]);
  }
});

test("a menu built with nothing wired still builds, and its clicks do no harm", () => {
  const template = buildMenuTemplate();
  assert.equal(template.length, 4);
  for (const top of template) {
    for (const entry of top.submenu) {
      if (typeof entry.click === "function") {
        assert.doesNotThrow(() => entry.click());
      }
    }
  }
});
