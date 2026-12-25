import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { runInNewContext } from "node:vm";

const require = createRequire(import.meta.url);
const { createPermissionGuide } = require("./permission-guide.cjs");
const { createDictationController } = require("./dictation.cjs");

function fakeWindows(windows) {
  return class extends EventEmitter {
    constructor(options) { super(); this.options = options; windows.push(this); }
    destroyed = false;
    shown = false;
    webContents = Object.assign(new EventEmitter(), { setWindowOpenHandler() {}, send() {} });
    async loadURL(url) { this.webContents.mainFrame = { url }; }
    isDestroyed() { return this.destroyed; }
    show() { this.shown = true; }
    hide() { this.shown = false; }
    close() { this.destroyed = true; this.emit("closed"); }
    destroy() { this.close(); }
    setAlwaysOnTop() {}
    setVisibleOnAllWorkspaces() {}
    setHiddenInMissionControl() {}
    setIgnoreMouseEvents() {}
  };
}

const senderEvent = (window) => ({ sender: window.webContents, senderFrame: window.webContents.mainFrame });
const tick = () => new Promise((resolve) => setImmediate(resolve));

async function waitFor(condition) {
  for (let attempt = 0; attempt < 50; attempt += 1) {
    if (condition()) return;
    await tick();
  }
  assert.fail("Permission guide did not settle");
}

test("permission window validates sender, prevents duplicate actions, and cleans up after closing", async (context) => {
  const windows = [];
  const handlers = new Map();
  let grantAccessibility;
  let accessibility = false;
  const state = () => ({ accessibility, microphone: "denied" });
  const microphone = context.mock.fn(async () => {});
  const guide = createPermissionGuide({
    BrowserWindow: fakeWindows(windows), ipcMain: { handle(channel, handler) { handlers.set(channel, handler); } },
    isolatedSession: {}, origin: "siada-test://demo", readStatus: async () => state(),
    requestAccessibility: () => new Promise((resolve) => { grantAccessibility = resolve; }),
    requestMicrophone: microphone, getShortcut: () => "Fn",
  });
  context.after(() => guide.dispose());
  const result = guide.show();
  await tick();
  const window = windows[0];
  const invoke = (action, event = senderEvent(window)) => handlers.get("dictation:permission-guide")(event, action);
  assert.equal(window.shown, true);
  assert.equal(window.options.webPreferences.sandbox, true);
  assert.equal(window.options.webPreferences.contextIsolation, true);
  assert.equal(await guide.show(), "busy");
  assert.equal(windows.length, 1);
  await assert.rejects(invoke("microphone", { sender: {}, senderFrame: window.webContents.mainFrame }), /不可用/);
  await assert.rejects(invoke("microphone", { sender: window.webContents, senderFrame: { url: guide.guideUrl } }), /不可用/);
  assert.equal(await invoke("unknown"), null);
  assert.deepEqual(await invoke("status"), { ...state(), mode: "setup", shortcut: "Fn" });
  const granting = invoke("accessibility");
  assert.equal(window.shown, false);
  assert.equal(await invoke("accessibility"), null);
  assert.equal(await invoke("microphone"), null);
  assert.equal(await invoke("finish"), undefined);
  accessibility = true;
  grantAccessibility();
  assert.deepEqual(await granting, state());
  assert.equal(window.shown, true);
  await invoke("microphone");
  assert.equal(microphone.mock.callCount(), 1);
  await invoke("finish");
  assert.equal(await result, "denied");
  await assert.rejects(invoke("status"), /不可用/);
  const next = guide.show("microphone");
  await tick();
  guide.cancelMicrophone();
  assert.equal(await next, "dismissed");
});

test("permission window recovers from request failure and returns ready only with microphone consent", async (context) => {
  const windows = [];
  const handlers = new Map();
  let microphone = "not-determined";
  let fail = true;
  const guide = createPermissionGuide({
    BrowserWindow: fakeWindows(windows), ipcMain: { handle(channel, handler) { handlers.set(channel, handler); } },
    origin: "siada-test://demo", readStatus: async () => ({ accessibility: false, microphone }),
    requestAccessibility: async () => { if (fail) throw new Error("request failed"); },
    requestMicrophone: async () => { microphone = "granted"; }, getShortcut: () => "Alt+Space",
  });
  context.after(() => guide.dispose());
  const result = guide.show();
  await tick();
  const invoke = (action) => handlers.get("dictation:permission-guide")(senderEvent(windows[0]), action);
  await assert.rejects(invoke("accessibility"), /request failed/);
  assert.equal(windows[0].shown, true);
  fail = false;
  await invoke("accessibility");
  await invoke("microphone");
  await invoke("finish");
  assert.equal(await result, "ready");
  const microphoneResult = guide.show("microphone");
  await tick();
  assert.equal(await handlers.get("dictation:permission-guide")(senderEvent(windows[1]), "accessibility"), null);
  windows[1].webContents.emit("render-process-gone");
  assert.equal(await microphoneResult, "dismissed");
  guide.dispose();
  assert.equal(await guide.show(), "dismissed");
});

test("failed permission-page loading remains retryable", async (context) => {
  const windows = [];
  const BrowserWindow = fakeWindows(windows);
  let fail = true;
  const originalLoad = BrowserWindow.prototype.loadURL;
  BrowserWindow.prototype.loadURL = function (url) {
    return fail ? Promise.reject(new Error("page failed")) : originalLoad.call(this, url);
  };
  context.mock.method(console, "warn", () => {});
  const guide = createPermissionGuide({
    BrowserWindow, ipcMain: { handle() {} }, origin: "siada-test://demo",
  });
  context.after(() => guide.dispose());
  assert.equal(await guide.show(), "dismissed");
  assert.equal(windows[0].shown, false);
  fail = false;
  const retry = guide.show();
  await tick();
  assert.equal(windows[1].shown, true);
  guide.dispose();
  assert.equal(await retry, "dismissed");
});

test("a previously seen guide does not suppress a missing Accessibility permission", {
  skip: process.platform !== "darwin",
}, async (context) => {
  const directory = mkdtempSync(path.join(tmpdir(), "siada-permission-restart-"));
  context.after(() => rmSync(directory, { recursive: true, force: true }));
  writeFileSync(path.join(directory, "dictation.json"), JSON.stringify({ accessibilityGuideSeen: true, polishEnabled: false }));
  const windows = [];
  const handlers = new Map();
  const checkAccessibility = context.mock.fn(() => false);
  const controller = createDictationController({
    BrowserWindow: fakeWindows(windows), userDataDir: directory, origin: "siada-test://demo",
    ipcMain: { handle(channel, handler) { handlers.set(channel, handler); }, on() {} },
    systemPreferences: { isTrustedAccessibilityClient: checkAccessibility, getMediaAccessStatus: () => "granted" },
    screen: { getCursorScreenPoint: () => ({ x: 0, y: 0 }), getDisplayNearestPoint: () => ({
      bounds: { x: 0, y: 0, width: 1000, height: 800 }, workArea: { x: 0, y: 0, width: 1000, height: 800 },
    }) },
  });
  context.after(() => controller.dispose());
  const overlay = controller.prepareOverlay();
  const request = handlers.get("dictation:request-accessibility")(senderEvent(overlay));
  await waitFor(() => windows.length === 2);
  assert.equal(checkAccessibility.mock.callCount(), 1);
  assert.deepEqual(await handlers.get("dictation:permission-guide")(senderEvent(windows[1]), "status"), {
    accessibility: false, microphone: "granted", mode: "setup", shortcut: "Fn",
  });
  await handlers.get("dictation:permission-guide")(senderEvent(windows[1]), "close");
  assert.equal(await request, "dismissed");
  assert.equal(JSON.parse(readFileSync(path.join(directory, "dictation.json"))).polishEnabled, false);
});

function rendererFixture(initial) {
  const nodes = new Map();
  function element(id) {
    if (!nodes.has(id)) {
      const attributes = new Map();
      const classes = new Set();
      nodes.set(id, Object.assign(new EventTarget(), {
        hidden: false, disabled: false, textContent: "", style: {},
        classList: { toggle(name, enabled) { if (enabled) classes.add(name); else classes.delete(name); } },
        setAttribute(name, value) { attributes.set(name, value); }, removeAttribute(name) { attributes.delete(name); },
        hasAttribute: (name) => attributes.has(name), focus() {},
      }));
    }
    return nodes.get(id);
  }
  const buttons = ["allow-accessibility", "skip-accessibility", "allow-microphone", "skip-microphone", "continue"];
  let status = initial;
  const calls = [];
  const window = Object.assign(new EventTarget(), { siadaPermissionGuide: {
    status: async () => status,
    allowAccessibility: async () => { calls.push("accessibility"); return status; },
    allowMicrophone: async () => { calls.push("microphone"); status = { ...status, microphone: "granted" }; return status; },
    close: async () => { calls.push("close"); }, finish: async () => { calls.push("finish"); },
  } });
  runInNewContext(readFileSync(new URL("./renderer/permission-guide.js", import.meta.url), "utf8"), {
    window, document: { getElementById: element, querySelectorAll: () => buttons.map(element) },
  });
  return { element, calls, window, setStatus(value) { status = value; },
    click(id) { assert.equal(element(id).disabled, false); element(id).dispatchEvent(new Event("click")); } };
}

test("setup renderer supports skipping accessibility, then microphone consent without advertising unavailable Fn", async () => {
  const fixture = rendererFixture({ mode: "setup", accessibility: false, microphone: "not-determined", shortcut: "Fn" });
  await tick();
  assert.equal(fixture.element("accessibility-detail").hidden, false);
  assert.equal(fixture.element("microphone-detail").hidden, true);
  fixture.click("skip-accessibility");
  assert.equal(fixture.element("accessibility-skipped").hidden, false);
  assert.equal(fixture.element("microphone-detail").hidden, false);
  fixture.click("allow-microphone");
  await tick();
  assert.equal(fixture.element("continue").hidden, false);
  assert.equal(fixture.element("ready-preview").hidden, false);
  assert.equal(fixture.element("shortcut-preview").hidden, true);
  fixture.click("continue");
  await tick();
  assert.deepEqual(fixture.calls, ["microphone", "finish"]);
});

test("microphone-only renderer never resurfaces accessibility and handles denied, restricted, and close", async () => {
  const fixture = rendererFixture({ mode: "microphone", accessibility: false, microphone: "denied", shortcut: "Fn" });
  await tick();
  assert.equal(fixture.element("accessibility-card").hidden, true);
  assert.equal(fixture.element("allow-microphone").textContent, "打开系统设置");
  assert.equal(fixture.element("continue").hidden, true);
  fixture.setStatus({ mode: "microphone", accessibility: false, microphone: "restricted", shortcut: "Fn" });
  fixture.window.dispatchEvent(new Event("focus"));
  await tick();
  assert.equal(fixture.element("allow-microphone").disabled, true);
  fixture.click("skip-microphone");
  await tick();
  assert.deepEqual(fixture.calls, ["close"]);
});
