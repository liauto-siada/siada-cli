import assert from "node:assert/strict";
import { EventEmitter, once } from "node:events";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { createRequire, registerHooks } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

if (typeof registerHooks === "function") {
  const sharedDshIconsUrl = pathToFileURL(
    path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../siada_ui/public/assets/dsh-icons.js"),
  ).href;
  registerHooks({
    resolve(specifier, context, nextResolve) {
      if (specifier === "./assets/dsh-icons.js" && context.parentURL?.endsWith("/siada_app/renderer/dictation.js")) {
        return { url: sharedDshIconsUrl, shortCircuit: true };
      }
      return nextResolve(specifier, context);
    },
  });
}

import {
  buildAsrStreamUrl,
  computeFinishTimeoutMs,
  createAsrStream,
  createDemoAsrStream,
  joinTranscriptSegments,
} from "./renderer/asr-stream.js";
import { createWaveform } from "./renderer/dictation-waveform.js";

const require = createRequire(import.meta.url);
const {
  DEFAULT_CLUSTER,
  DEFAULT_DOCK_EDGE,
  DEFAULT_STREAM_URL,
  MAX_POLISH_TEXT_CHARS,
  computePolishTimeoutMs,
  computeLiveTypeDiff,
  createDictationController,
  getOverlayBounds,
  normalizeDockEdge,
  resolveDisplayDockInsets,
  resolveDictationConfig,
  validateStreamUrl,
} = require("./dictation.cjs");

async function waitForCondition(condition) {
  for (let attempt = 0; attempt < 150; attempt += 1) {
    if (condition()) return;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  assert.fail("Timed out waiting for the permission guide");
}

function guideEvent(window) {
  return { sender: window.webContents, senderFrame: window.webContents.mainFrame };
}

test("dictation shortcut switches only after save and releases old bindings", {
  skip: process.platform !== "darwin",
}, () => {
  const bindings = new Map();
  const controller = createDictationController({
    ipcMain: { handle() {}, on() {} },
    globalShortcut: {
      register(key, callback) {
        if (key === "Alt+Space" || bindings.has(key)) return false;
        bindings.set(key, callback);
        return true;
      },
      unregister(key) { bindings.delete(key); },
    },
  });
  assert.equal(controller.prepareShortcut("Fn"), null);
  controller.prepareShortcut("Control+Shift+D").commit();
  assert.throws(() => controller.prepareShortcut("Alt+Space"), /占用/);
  controller.prepareShortcut("Command+Shift+V").cancel();
  assert.deepEqual([...bindings.keys()], ["Control+Shift+D"]);
  controller.prepareShortcut("Command+Shift+V").commit();
  assert.deepEqual([...bindings.keys()], ["Command+Shift+V"]);
  controller.prepareShortcut(null).commit();
  assert.equal(bindings.size, 0);
  controller.dispose();
});

test("only the dictation overlay can open the quick note panel", (t) => {
  const handlers = new Map();
  const bounds = { x: -1000, y: 100, width: 1000, height: 800 };
  const openQuickNote = t.mock.fn();
  const ignoreMouse = t.mock.fn();
  const controller = createDictationController({
    BrowserWindow: class extends EventEmitter {
      webContents = Object.assign(new EventEmitter(), { setWindowOpenHandler() {} });
      setAlwaysOnTop() {}
      setVisibleOnAllWorkspaces() {}
      setHiddenInMissionControl() {}
      setIgnoreMouseEvents(...args) { ignoreMouse(...args); }
      isDestroyed() { return false; }
      async loadURL(url) { this.webContents.mainFrame = { url }; }
    },
    ipcMain: { handle(channel, fn) { handlers.set(channel, fn); }, on() {} },
    screen: {
      getCursorScreenPoint: () => ({ x: -12, y: 518 }),
      getDisplayNearestPoint: () => ({ id: 57, bounds, workArea: bounds }),
    },
    origin: "siada-test://demo",
    openQuickNote,
  });
  t.after(() => controller.dispose());

  const { webContents: sender } = controller.prepareOverlay();
  assert.deepEqual(ignoreMouse.mock.calls[0].arguments, [true]);
  const open = handlers.get("dictation:open-note");
  open({ sender: {}, senderFrame: sender.mainFrame });
  open({ sender, senderFrame: { url: sender.mainFrame.url } });
  assert.equal(openQuickNote.mock.callCount(), 0);

  open({ sender, senderFrame: sender.mainFrame });
  assert.equal(openQuickNote.mock.callCount(), 1);
  const anchor = { edge: controller.getDockEdge(), displayID: 57, x: 988, y: 418 };
  assert.deepEqual(openQuickNote.mock.calls[0].arguments, [{ ...anchor, flash: true }]);
  assert.deepEqual(controller.quickNoteOrigin(), { ...anchor, flash: false });
});

test("Accessibility setup stays silent on startup and rechecks permissions on each mic click", {
  skip: process.platform !== "darwin",
}, async (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "siada-fn-permission-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const helperPath = path.join(dir, "helper");
  const readyMarker = path.join(dir, "watch-started");
  const grantedMarker = path.join(dir, "granted");
  const guideArgsLog = path.join(dir, "guide-args.log");
  const fakeAppBundle = path.join(dir, "Siada Dev.app");
  writeFileSync(fakeAppBundle, "");
  writeFileSync(helperPath, `#!/bin/sh
if [ "$1" = "watch-fn" ]; then
  printf 'fn-tap-unavailable\\n'
  printf '1' > "${readyMarker}"
  exit 0
fi
if [ "$1" = "permission-guide" ]; then
  printf '%s\\n' "$*" >> "${guideArgsLog}"
  printf 'relaunch\\n'
  exit 0
fi
[ "$*" = "check-accessibility" ] || exit 1
if [ -f "${grantedMarker}" ]; then
  printf 'ready\\n'
else
  printf 'permission\\n'
fi
`, { mode: 0o700 });
  const opened = [];
  const promptCalls = [];
  const dialogCalls = [];
  const ipcHandlers = new Map();
  const windows = [];
  let overlayWin;
  let relaunched = 0;
  let trusted = false;
  const bounds = { x: 0, y: 0, width: 1000, height: 800 };
  const controller = createDictationController({
    BrowserWindow: class extends EventEmitter {
      constructor() {
        super();
        windows.push(this);
      }
      webContents = Object.assign(new EventEmitter(), { setWindowOpenHandler() {}, send() {} });
      setAlwaysOnTop() {}
      setVisibleOnAllWorkspaces() {}
      setHiddenInMissionControl() {}
      setIgnoreMouseEvents() {}
      isDestroyed() { return false; }
      show() {}
      hide() {}
      close() { this.emit("closed"); }
      destroy() { this.close(); }
      async loadURL(url) {
        this.webContents.mainFrame = { url };
        if (url.includes("dictation.html")) overlayWin = this;
      }
    },
    dialog: {
      showMessageBox: async (...args) => {
        dialogCalls.push(args);
        return { response: 1 };
      },
    },
    globalShortcut: { register: () => true, unregister() {} },
    ipcMain: { handle(channel, fn) { ipcHandlers.set(channel, fn); }, on() {} },
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ bounds, workArea: bounds }),
    },
    origin: "siada-test://demo",
    helperPath,
    appBundlePath: fakeAppBundle,
    relaunchApp: () => { relaunched += 1; },
    userDataDir: dir,
    systemPreferences: { getMediaAccessStatus: () => "granted", isTrustedAccessibilityClient: (prompt) => {
      promptCalls.push(prompt);
      return trusted;
    } },
    shell: { openExternal: async (url) => { opened.push(url.split("?")[1]); } },
  });
  t.after(() => controller.dispose());
  controller.start();
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline && !existsSync(readyMarker)) {
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  await new Promise((resolve) => setTimeout(resolve, 50));
  // Startup fn-tap-unavailable must not pop up the dialog automatically.
  assert.equal(dialogCalls.length, 0);
  assert.equal(existsSync(guideArgsLog), false);

  // Clicking the floating mic invokes dictation:request-accessibility.
  const overlayEvent = { sender: overlayWin.webContents, senderFrame: overlayWin.webContents.mainFrame };
  const requestAccessibility = () => ipcHandlers.get("dictation:request-accessibility")(overlayEvent);

  const firstRequest = requestAccessibility();
  assert.equal(await requestAccessibility(), "busy");
  await waitForCondition(() => windows.length === 2 && windows[1].webContents.mainFrame);
  assert.equal(dialogCalls.length, 0);
  assert.deepEqual(promptCalls, []);
  assert.equal(existsSync(guideArgsLog), false);
  assert.equal(relaunched, 0);
  assert.deepEqual(opened, []);
  const guideHandler = ipcHandlers.get("dictation:permission-guide");
  await guideHandler(guideEvent(windows[1]), "close");
  assert.equal(await firstRequest, "dismissed");
  trusted = true;
  const retry = requestAccessibility();
  await waitForCondition(() => windows.length === 3 && windows[2].webContents.mainFrame);
  assert.deepEqual(await guideHandler(guideEvent(windows[2]), "status"), {
    accessibility: false, microphone: "granted", mode: "setup", shortcut: "Fn",
  });
  await guideHandler(guideEvent(windows[2]), "close");
  assert.equal(await retry, "dismissed");

  const explicit = controller.enableAccessibility();
  await waitForCondition(() => windows.length === 4 && windows[3].webContents.mainFrame);
  assert.equal(existsSync(guideArgsLog), false);
  await guideHandler(guideEvent(windows[3]), "accessibility");
  assert.equal(relaunched, 1);
  assert.equal(existsSync(guideArgsLog), true);
  assert.deepEqual(opened, []);
  await guideHandler(guideEvent(windows[3]), "close");
  assert.equal(await explicit, "dismissed");

  // When helper already has Accessibility permission, requesting permission skips the dialog and guide.
  writeFileSync(grantedMarker, "1");
  assert.equal(await requestAccessibility(), "granted");
  assert.equal(dialogCalls.length, 0);
  assert.equal(relaunched, 1);

  assert.equal(windows.length, 4);
});

test("Explicit accessibility setup requires consent before opening macOS settings and never starts recording", {
  skip: process.platform !== "darwin",
}, async (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "siada-fn-first-press-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const helperPath = path.join(dir, "helper");
  const readyMarker = path.join(dir, "watch-started");
  const guideArgsLog = path.join(dir, "guide-args.log");
  const fakeAppBundle = path.join(dir, "Siada Dev.app");
  writeFileSync(fakeAppBundle, "");
  writeFileSync(helperPath, `#!/bin/sh
if [ "$1" = "watch-fn" ]; then
  printf 'fn-tap-unavailable\\n'
  printf '1' > "${readyMarker}"
  exit 0
fi
if [ "$1" = "permission-guide" ]; then
  printf '%s\\n' "$*" >> "${guideArgsLog}"
  printf 'granted\\n'
  exit 0
fi
exit 0
`, { mode: 0o700 });
  const sent = [];
  const windows = [];
  const handlers = new Map();
  const promptCalls = [];
  const bounds = { x: 0, y: 0, width: 1000, height: 800 };
  const controller = createDictationController({
    BrowserWindow: class extends EventEmitter {
      constructor() { super(); windows.push(this); }
      webContents = Object.assign(new EventEmitter(), {
        setWindowOpenHandler() {},
        send(channel, payload) { sent.push([channel, payload]); },
      });
      setAlwaysOnTop() {}
      setVisibleOnAllWorkspaces() {}
      setHiddenInMissionControl() {}
      setIgnoreMouseEvents() {}
      isDestroyed() { return false; }
      show() {}
      hide() {}
      close() { this.emit("closed"); }
      destroy() { this.close(); }
      async loadURL(url) { this.webContents.mainFrame = { url }; }
    },
    globalShortcut: { register: () => true, unregister() {} },
    ipcMain: { handle(channel, handler) { handlers.set(channel, handler); }, on() {} },
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ bounds, workArea: bounds }),
    },
    origin: "siada-test://demo",
    helperPath,
    appBundlePath: fakeAppBundle,
    userDataDir: dir,
    systemPreferences: { getMediaAccessStatus: () => "granted", isTrustedAccessibilityClient: (prompt) => {
      promptCalls.push(prompt);
      return false;
    } },
    shell: { openExternal: async () => {} },
  });
  t.after(() => controller.dispose());
  controller.start();
  const readyDeadline = Date.now() + 2000;
  while (Date.now() < readyDeadline && !existsSync(readyMarker)) {
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(existsSync(guideArgsLog), false);

  const explicit = controller.enableAccessibility();
  await waitForCondition(() => windows.length === 2 && windows[1].webContents.mainFrame);
  assert.equal(controller.toggle(), false);
  assert.equal(existsSync(guideArgsLog), false);
  await handlers.get("dictation:permission-guide")(guideEvent(windows[1]), "accessibility");
  assert.equal(existsSync(guideArgsLog), true);
  assert.ok(promptCalls.every((prompt) => prompt === false));
  await handlers.get("dictation:permission-guide")(guideEvent(windows[1]), "close");
  assert.equal(await explicit, "dismissed");
  assert.deepEqual(sent.filter(([ch]) => ch === "dictation:shortcut"), []);
});

test("inline composer dictation streams events to main window and blocks Fn/toggle while active", {
  skip: process.platform !== "darwin",
}, async (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "siada-inline-voice-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const ipcHandlers = new Map();
  const ipcListeners = new Map();
  const mainSent = [];
  const overlaySent = [];
  const micPrompts = [];
  const settingsLinks = [];
  let micStatus = "granted";
  const windows = [];
  let overlayWin;
  const bounds = { x: 0, y: 0, width: 1000, height: 800 };
  const mainWin = {
    isDestroyed: () => false,
    isVisible: () => true,
    webContents: { send(channel, payload) { mainSent.push([channel, payload]); } },
  };
  const controller = createDictationController({
    BrowserWindow: class extends EventEmitter {
      constructor() {
        super();
        windows.push(this);
      }
      webContents = Object.assign(new EventEmitter(), {
        setWindowOpenHandler() {},
        send(channel, payload) { overlaySent.push([channel, payload]); },
      });
      setAlwaysOnTop() {}
      setVisibleOnAllWorkspaces() {}
      setHiddenInMissionControl() {}
      setIgnoreMouseEvents() {}
      setBounds() {}
      getBounds() { return bounds; }
      isVisible() { return true; }
      showInactive() {}
      show() {}
      hide() {}
      close() { this.emit("closed"); }
      destroy() { this.emit("closed"); }
      isDestroyed() { return false; }
      async loadURL(url) {
        this.webContents.mainFrame = { url };
        if (url.includes("dictation.html")) overlayWin = this;
        queueMicrotask(() => this.webContents.emit("did-finish-load"));
      }
    },
    globalShortcut: { register: () => true, unregister() {} },
    ipcMain: {
      handle(channel, fn) { ipcHandlers.set(channel, fn); },
      on(channel, fn) { ipcListeners.set(channel, fn); },
    },
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ bounds, workArea: bounds }),
    },
    origin: "siada-test://demo",
    userDataDir: dir,
    getMainWindow: () => mainWin,
    systemPreferences: {
      getMediaAccessStatus: () => micStatus,
      askForMediaAccess: async (type) => { micPrompts.push(type); micStatus = "granted"; return true; },
    },
    dialog: { showMessageBox: async (win, options) => {
      assert.equal(win, mainWin);
      micPrompts.push(options.buttons);
      return { response: 1 };
    } },
    shell: { openExternal: async (url) => { settingsLinks.push(url); } },
  });
  t.after(() => controller.dispose());

  const cancelled = controller.startInline();
  controller.cancelInline();
  assert.equal(await cancelled, null);
  assert.equal(overlaySent.some(([ch]) => ch === "dictation:inline-command"), false);

  const startPromise = controller.startInline();
  controller.finishInline();
  await new Promise((resolve) => setTimeout(resolve, 20));
  const startCmd = overlaySent.find(([ch]) => ch === "dictation:inline-command");
  assert.ok(startCmd);
  const { sessionId } = startCmd[1];
  assert.equal(startCmd[1].action, "start");

  // While inline recording is active, toggle() must not trigger overlay shortcuts.
  controller.toggle();
  assert.deepEqual(overlaySent.filter(([ch]) => ch === "dictation:shortcut"), []);

  const fakeEvent = { sender: overlayWin.webContents, senderFrame: overlayWin.webContents.mainFrame };
  const requestMic = () => ipcHandlers.get("dictation:request-mic-access")(fakeEvent);
  assert.equal(await requestMic(), true);
  micStatus = "granted";
  assert.equal(await requestMic(), true);
  micStatus = "denied";
  const deniedRequest = requestMic();
  await waitForCondition(() => windows.length === 2 && windows[1].webContents.mainFrame);
  const permissionHandler = ipcHandlers.get("dictation:permission-guide");
  assert.equal((await permissionHandler(guideEvent(windows[1]), "status")).mode, "microphone");
  await permissionHandler(guideEvent(windows[1]), "close");
  assert.equal(await deniedRequest, false);
  assert.deepEqual(settingsLinks, []);
  const retryRequest = requestMic();
  await waitForCondition(() => windows.length === 3 && windows[2].webContents.mainFrame);
  await permissionHandler(guideEvent(windows[2]), "microphone");
  await permissionHandler(guideEvent(windows[2]), "close");
  assert.equal(await retryRequest, false);
  micStatus = "restricted";
  const restrictedRequest = requestMic();
  await waitForCondition(() => windows.length === 4 && windows[3].webContents.mainFrame);
  await permissionHandler(guideEvent(windows[3]), "microphone");
  await permissionHandler(guideEvent(windows[3]), "close");
  assert.equal(await restrictedRequest, false);
  assert.deepEqual(micPrompts, []);
  assert.deepEqual(settingsLinks, ["x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"]);
  const page = fakeEvent.senderFrame.url;
  fakeEvent.sender.getURL = () => page;
  const audio = { mediaType: "audio", isMainFrame: true, securityOrigin: "siada-test://demo/" };
  const check = (url, details = audio, sender = fakeEvent.sender) =>
    controller.checkMediaPermission(sender, "media", url, details);
  assert.ok(check(page));
  assert.ok(check(audio.securityOrigin));
  assert.equal(check("https://example.org/"), false);
  assert.equal(check(page, { ...audio, securityOrigin: "https://example.org" }), false);
  assert.equal(check(page, { ...audio, isMainFrame: false }), false);
  assert.equal(check(page, { ...audio, mediaType: "video" }), false);
  assert.equal(check(page, audio, { getURL: () => page }), false);
  const onInlineEvent = ipcListeners.get("dictation:inline-event");
  assert.equal(overlaySent.at(-1)[1].action, "start");
  onInlineEvent(fakeEvent, { sessionId, type: "recording" });
  assert.equal(overlaySent.at(-1)[1].action, "finish");
  onInlineEvent(fakeEvent, { sessionId, type: "levels", levels: [4, 12, 18] });
  onInlineEvent(fakeEvent, { sessionId, type: "partial", text: "你好" });
  assert.deepEqual(mainSent, [
    ["siada-dictation:inline-event", { sessionId, type: "recording" }],
    ["siada-dictation:inline-event", { sessionId, type: "levels", levels: [4, 12, 18] }],
    ["siada-dictation:inline-event", { sessionId, type: "partial", text: "你好" }],
  ]);

  onInlineEvent(fakeEvent, { sessionId, type: "done", text: "你好世界", streamed: true, polished: false });
  assert.deepEqual(await startPromise, { text: "你好世界", streamed: true, polished: false });

  const oldOverlay = overlayWin;
  controller.refreshOverlayConnection();
  assert.notEqual(overlayWin, oldOverlay);
  await new Promise((resolve) => setImmediate(resolve));

  // After inline recording finishes, toggle() works normally again.
  controller.toggle();
  assert.deepEqual(overlaySent.filter(([ch]) => ch === "dictation:shortcut"), [["dictation:shortcut", "toggle"]]);
});

test("overlay delivers raw text by default and can enable polish through settings", {
  skip: process.platform !== "darwin",
}, async (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "siada-dictation-test-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const helperPath = path.join(dir, "helper");
  writeFileSync(helperPath, `#!/bin/sh
case "$1" in
  paste) printf 'no-cursor\\n' ;;
  type-stream)
    if [ -f "${dir}/no-cursor" ]; then printf 'no-cursor\\n'; exit 0; fi
    printf 'ready\\n'
    IFS= read -r op
    case "$op" in
      *lost*) printf 'no-cursor\\n' ;;
      *) printf 'done\\n' ;;
    esac
    ;;
esac
`, { mode: 0o700 });
  const fetch = t.mock.method(globalThis, "fetch", async () =>
    new Response('data: {"type":"delta","delta":"Polished focus lost"}\n\ndata: {"type":"delta","delta":"."}\n\n'));

  const handlers = new Map();
  const ipcMain = new EventEmitter();
  ipcMain.handle = (channel, handler) => handlers.set(channel, handler);
  const writes = [];
  let mainFocused = false;
  const mainWin = {
    isDestroyed: () => false,
    isFocused: () => mainFocused,
    webContents: { send(_channel, { requestId }) {
      ipcMain.emit(`siada-dictation:insert-ack:${requestId}`, { sender: this }, true);
      mainFocused = false;
    } },
  };
  const bounds = { x: 0, y: 0, width: 1000, height: 800 };
  const controller = createDictationController({
    BrowserWindow: class extends EventEmitter {
      webContents = Object.assign(new EventEmitter(), { setWindowOpenHandler() {}, send() {} });
      setAlwaysOnTop() {}
      setVisibleOnAllWorkspaces() {}
      setHiddenInMissionControl() {}
      setIgnoreMouseEvents() {}
      isDestroyed() { return false; }
      async loadURL(url) { this.webContents.mainFrame = { url }; }
    },
    clipboard: { writeText: (text) => writes.push(text) },
    getMainWindow: () => mainWin,
    startNoteDictation: async () => { throw new Error("note panel is offline"); },
    ipcMain,
    screen: {
      getCursorScreenPoint: () => ({ x: 0, y: 0 }),
      getDisplayNearestPoint: () => ({ bounds, workArea: bounds }),
    },
    origin: "siada-test://demo",
    helperPath,
    userDataDir: dir,
    getPageOrigin: () => "http://127.0.0.1:8765",
  });
  const { webContents } = controller.prepareOverlay();
  const event = { sender: webContents, senderFrame: webContents.mainFrame };
  const invoke = (channel, ...args) => handlers.get(`dictation:${channel}`)(event, ...args);

  assert.equal(controller.getSettings().polishEnabled, false);
  assert.deepEqual(await invoke("polish-and-deliver", "Raw transcript"), {
    delivery: "copied", text: "Raw transcript", polished: false,
  });
  assert.equal(fetch.mock.callCount(), 0);
  assert.equal(controller.updateSettings({ polishEnabled: true }).polishEnabled, true);
  assert.equal(resolveDictationConfig({ userDataDir: dir, env: {} }).polishEnabled, true);

  assert.equal(await invoke("paste-result", "No cursor"), "copied");
  for (const [text, delivery] of [["Focus lost", "copied"], ["Focused", "streamed"]]) {
    assert.deepEqual(await invoke("live-type-start"), { active: true, status: "ready" });
    assert.equal(await invoke("live-type-end", { finalText: text }), delivery);
    assert.equal(controller.getLastDictation(), text);
  }
  const copied = {
    delivery: "copied",
    text: "Polished focus lost.",
    polished: true,
  };
  assert.deepEqual(await invoke("polish-and-deliver", "Raw transcript"), copied);
  writeFileSync(path.join(dir, "no-cursor"), "");
  assert.deepEqual(await invoke("live-type-start"), { active: false, status: "no-cursor" });
  assert.deepEqual(await invoke("polish-and-deliver", "No cursor at start"), copied);
  mainFocused = true;
  assert.deepEqual(await invoke("polish-and-deliver", "Main window loses focus"), copied);
  assert.deepEqual(writes, ["Raw transcript", "No cursor", "Focus lost", copied.text, copied.text, copied.text]);
  assert.equal(controller.updateSettings({ polishEnabled: false }).polishEnabled, false);
  assert.equal(resolveDictationConfig({ userDataDir: dir, env: {} }).polishEnabled, false);
});

test("Fn stops a recording started by clicking the overlay", { timeout: 2000 }, async (t) => {
  const elements = new Map();
  const root = Object.assign(new EventTarget(), { dataset: {}, classList: { add() {} } });
  let shortcut;
  let inlineCommand;
  let hasCaret = true;
  const liveUpdates = [];
  let stopped = false;
  let worklet;
  const node = { connect: () => node, disconnect() {}, gain: {}, frequencyBinCount: 32 };
  const result = new EventEmitter();
  const globals = {
    document: {
      documentElement: root,
      querySelectorAll: () => [],
      querySelector(selector) {
        if (!elements.has(selector)) {
          elements.set(selector, Object.assign(new EventTarget(), {
            dataset: {}, style: { removeProperty() {}, setProperty() {} }, value: "", setAttribute() {}, append() {}, insertAdjacentHTML() {},
          }));
        }
        return elements.get(selector);
      },
    },
    location: { search: "?overlay=1" },
    navigator: {
      mediaDevices: { getUserMedia: async () => ({
        getAudioTracks: () => [{ getSettings: () => ({ sampleRate: 16000 }) }],
        getTracks: () => [{ stop() { stopped = true; } }],
      }) },
    },
    AudioContext: class {
      sampleRate = 16000;
      audioWorklet = { addModule: async () => {} };
      createMediaStreamSource() { return node; }
      createAnalyser() { return node; }
      createGain() { return node; }
      async close() {}
    },
    AudioWorkletNode: class {
      constructor() { worklet = this; }
      connect() { return node; }
      disconnect() {}
      port = { postMessage: () => this.port.onmessage({ data: { type: "flushed" } }) };
    },
    requestAnimationFrame: () => 1,
    cancelAnimationFrame() {},
  };
  globals.window = Object.assign(new EventTarget(), {
    innerWidth: 1000,
    innerHeight: 600,
    AudioContext: globals.AudioContext,
    AudioWorkletNode: globals.AudioWorkletNode,
    siadaDictation: {
      getConfig: async () => ({ backend: "demo", polishEnabled: false }),
      onInlineCommand: (handler) => { inlineCommand = handler; },
      sendInlineEvent: (payload) => result.emit("inline", payload),
      setVisible() {},
      subscribe: (handler) => { shortcut = handler; },
      startLiveType: async () => ({ active: hasCaret, status: hasCaret ? "ready" : "no-cursor" }),
      updateLiveType: (text) => liveUpdates.push(text),
      endLiveType: async ({ finalText }) => { result.emit("finish", finalText); return "streamed"; },
      polishAndDeliver: async () => ({ delivery: "unavailable" }),
      copyText: async (text) => { result.emit("copy", text); },
    },
  });
  for (const [name, value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name]);
  }
  try {
    await import("./renderer/dictation.js");
    const bridge = globals.window.siadaDictation;
    let grant;
    bridge.requestMicAccess = () => new Promise((resolve) => { grant = resolve; });
    const cancelled = once(result, "inline");
    inlineCommand({ action: "start", sessionId: "pending" });
    await new Promise((resolve) => setImmediate(resolve));
    inlineCommand({ action: "finish", sessionId: "pending" });
    grant(true);
    assert.deepEqual(await cancelled, [{ type: "cancelled", sessionId: "pending" }]);
    assert.equal(stopped, true);
    assert.equal(root.dataset.state, "idle");

    bridge.requestMicAccess = async () => false;
    const denied = once(result, "inline");
    inlineCommand({ action: "start", sessionId: "retry" });
    assert.deepEqual(await denied, [{ sessionId: "retry", type: "cancelled" }]);
    assert.equal(root.dataset.state, "idle");
    delete bridge.requestMicAccess;
    const demoConfig = bridge.getConfig;
    bridge.getConfig = async () => ({ backend: "stream", streamUrl: "invalid-url" });
    const failed = once(result, "inline");
    inlineCommand({ action: "start", sessionId: "connection-error" });
    assert.deepEqual(await failed, [{
      sessionId: "connection-error", type: "error", message: "无法建立语音识别连接，请重新打开录音。",
    }]);
    assert.equal(root.dataset.state, "idle");
    bridge.getConfig = demoConfig;
    const visibleCalls = t.mock.method(bridge, "setVisible");
    const overlayStatus = elements.get("#status").textContent;
    const recorded = once(result, "inline");
    inlineCommand({ action: "start", sessionId: "composer-only" });
    assert.equal((await recorded)[0].type, "recording");
    elements.get("#record").dispatchEvent(new Event("click"));
    elements.get("#cancel").dispatchEvent(new Event("click"));
    const completed = once(result, "inline");
    inlineCommand({ action: "finish", sessionId: "composer-only" });
    assert.equal(root.dataset.state, "idle");
    assert.equal(elements.get("#status").textContent, overlayStatus);
    assert.equal((await completed)[0].type, "done");
    assert.equal(visibleCalls.mock.callCount(), 0);
    // Pressing and releasing Fn toggles recording on without requiring the key to stay held.
    shortcut("down");
    assert.equal(root.dataset.state, "requesting");
    assert.equal(root.dataset.ui, "active");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.state, "recording");
    assert.equal(root.dataset.ui, "active");
    shortcut("up");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.state, "recording");

    // Repeated Fn down within the 300ms cooldown is ignored.
    shortcut("down");
    assert.equal(root.dataset.state, "recording");
    await new Promise((resolve) => setTimeout(resolve, 320));

    worklet.port.onmessage({ data: { type: "chunk", buffer: new ArrayBuffer(640) } });
    assert.deepEqual(liveUpdates, ["这是本地演示"]);
    assert.equal(root.dataset.state, "recording");
    const finished = once(result, "finish");
    shortcut("down");
    shortcut("up");
    assert.equal(root.dataset.state, "stopping");
    assert.equal(root.dataset.ui, "active");
    assert.equal(elements.get("#status").textContent, "正在完成转录…");
    assert.deepEqual(await finished, ["这是本地演示的实时语音转录结果。"]);
    hasCaret = false;
    assert.equal(stopped, true);

    // Pressing another key while Fn is still held (wrong-key) cancels the accidental start.
    await new Promise((resolve) => setTimeout(resolve, 320));
    stopped = false;
    shortcut("down");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.state, "recording");
    shortcut("wrong-key");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.state, "idle");
    assert.equal(stopped, true);

    // Holding Fn past 600ms without releasing cancels recording with a tap-instead hint.
    await new Promise((resolve) => setTimeout(resolve, 320));
    stopped = false;
    shortcut("down");
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.state, "recording");
    await new Promise((resolve) => setTimeout(resolve, 650));
    assert.equal(root.dataset.state, "idle");
    assert.equal(stopped, true);
    assert.match(elements.get("#status").textContent, /轻按 Fn/);
    shortcut("up");

    // The third dock button starts voice-only Siada listening, and
    // starting regular dictation pauses it before opening another microphone stream.
    const skydiveCommands = [];
    bridge.setSkydiveListening = async (enabled) => {
      skydiveCommands.push(enabled);
      return { listening: enabled, phase: enabled ? "listening" : "paused", connection: "connected" };
    };
    elements.get("#skydive-trigger").dispatchEvent(new Event("click"));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(elements.get("#skydive-trigger").dataset.phase, "listening");
    assert.equal(root.dataset.ui, "menu");

    // Clicking the overlay to start recording can also be stopped by pressing Fn.
    stopped = false;
    elements.get("#dock-trigger").dispatchEvent(new Event("click"));
    assert.equal(root.dataset.state, "requesting");
    assert.equal(root.dataset.ui, "active");
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(skydiveCommands, [true, false]);
    assert.equal(elements.get("#skydive-trigger").dataset.phase, "paused");
    assert.equal(root.dataset.state, "recording");
    worklet.port.onmessage({ data: { type: "chunk", buffer: new ArrayBuffer(640) } });
    const copied = once(result, "copy");
    shortcut("down");
    shortcut("up");
    assert.equal(root.dataset.state, "stopping");
    assert.deepEqual(await copied, ["这是本地演示的实时语音转录结果。"]);
    assert.equal(stopped, true);
    assert.match(elements.get("#status").textContent, /已复制到剪贴板/);
    assert.equal(root.dataset.ui, "toast");

    // The context menu exposes model configuration without starting listening.
    bridge.voiceAssistantMenu = async () => "settings";
    const voiceActions = [];
    bridge.voiceAssistantAction = async (action) => {
      voiceActions.push(action);
      return { running: true, listening: false, phase: "paused" };
    };
    elements.get("#skydive-trigger").dispatchEvent(new Event("contextmenu"));
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(voiceActions, ["settings"]);
    assert.equal(elements.get("#skydive-trigger").dataset.phase, "paused");

    // Dragging can start from anywhere on the dock (glass surface, gaps, or any dock button)
    // and suppresses trailing button clicks without swallowing subsequent real clicks.
    const dragEnds = [];
    const openedNotes = [];
    bridge.startDrag = async () => ({ x: 920, y: 300 });
    bridge.endDrag = async (edge) => { dragEnds.push(edge); return edge; };
    bridge.openNote = async () => { openedNotes.push("note"); };
    const pointerEvent = (type, props) => Object.assign(new Event(type), props);

    // Right-click on the dock never starts a drag.
    elements.get("#dock-stack").dispatchEvent(pointerEvent("pointerdown", { button: 2, pointerId: 1, screenX: 20, screenY: 200 }));
    globals.window.dispatchEvent(pointerEvent("pointermove", { pointerId: 1, screenX: 920, screenY: 300, clientX: 920, clientY: 300 }));
    assert.notEqual(root.dataset.ui, "dragging");

    // Dragging from the middle note button moves the dock to the right edge and suppresses its trailing click.
    const noteButton = elements.get("#dock-note-trigger");
    noteButton.closest = (sel) => (sel === "button" ? noteButton : null);
    let capturedId = null;
    noteButton.setPointerCapture = (id) => { capturedId = id; };
    let releasedId = null;
    noteButton.releasePointerCapture = (id) => { releasedId = id; };
    const noteDown = pointerEvent("pointerdown", { button: 0, pointerId: 7, screenX: 20, screenY: 260 });
    Object.defineProperty(noteDown, "target", { value: noteButton });
    elements.get("#dock-stack").dispatchEvent(noteDown);
    assert.equal(capturedId, 7);
    globals.window.dispatchEvent(pointerEvent("pointermove", { pointerId: 7, screenX: 920, screenY: 300, clientX: 920, clientY: 300 }));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.ui, "dragging");
    globals.window.dispatchEvent(pointerEvent("pointerup", { pointerId: 7 }));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(releasedId, 7);
    assert.deepEqual(dragEnds, ["right"]);
    assert.equal(root.dataset.dock, "right");
    noteButton.dispatchEvent(new Event("click"));
    assert.deepEqual(openedNotes, []);

    // Dragging from the dock surface (no button target) moves to the bottom edge, and when no click is
    // synthesized afterward, the next real click still opens the note.
    bridge.startDrag = async () => ({ x: 500, y: 560 });
    const surfaceEl = elements.get(".dock-surface");
    surfaceEl.closest = () => null;
    const stackDown = pointerEvent("pointerdown", { button: 0, pointerId: 8, screenX: 980, screenY: 260 });
    Object.defineProperty(stackDown, "target", { value: surfaceEl });
    elements.get("#dock-stack").dispatchEvent(stackDown);
    globals.window.dispatchEvent(pointerEvent("pointermove", { pointerId: 8, screenX: 500, screenY: 560, clientX: 500, clientY: 560 }));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.ui, "dragging");
    globals.window.dispatchEvent(pointerEvent("pointerup", { pointerId: 8 }));
    await new Promise((resolve) => setTimeout(resolve, 10));
    assert.deepEqual(dragEnds, ["right", "bottom"]);
    assert.equal(root.dataset.dock, "bottom");

    // Subsequent real click on the note button works normally.
    elements.get("#skydive-trigger").dispatchEvent(new Event("click"));
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(root.dataset.ui, "menu");
    noteButton.dispatchEvent(new Event("click"));
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(openedNotes, ["note"]);

  } finally {
    globals.window.dispatchEvent(new Event("pagehide"));
  }
});

test("validateStreamUrl allows wss and loopback ws only", () => {
  assert.equal(validateStreamUrl("wss://asr.example.test/ws")?.origin, "wss://asr.example.test");
  assert.equal(validateStreamUrl("ws://127.0.0.1:8765/api/transcribe")?.origin, "ws://127.0.0.1:8765");
  assert.equal(validateStreamUrl("ws://asr.example.test/ws"), null);
  assert.equal(validateStreamUrl("http://127.0.0.1:8765/api/transcribe"), null);
});

test("resolveDictationConfig prioritizes demo flag, env, file, backend proxy, then local server", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "siada-dictation-test-"));
  try {
    assert.deepEqual(resolveDictationConfig({ userDataDir: dir, env: {} }), {
      backend: "stream",
      streamUrl: DEFAULT_STREAM_URL,
      origin: "ws://localhost:8000",
      cluster: DEFAULT_CLUSTER,
      dockEdge: DEFAULT_DOCK_EDGE,
      polishEnabled: false,
    });

    assert.deepEqual(resolveDictationConfig({ userDataDir: dir, env: { SIADA_ASR_DEMO: "1" } }), {
      backend: "demo",
      streamUrl: null,
      origin: null,
      cluster: DEFAULT_CLUSTER,
      dockEdge: DEFAULT_DOCK_EDGE,
      polishEnabled: false,
    });

    const proxy = resolveDictationConfig({
      userDataDir: dir,
      pageOrigin: "http://127.0.0.1:4321",
      env: {},
    });
    assert.equal(proxy.backend, "stream");
    assert.equal(proxy.streamUrl, "ws://127.0.0.1:4321/api/transcribe");
    assert.equal(proxy.origin, "ws://127.0.0.1:4321");
    assert.equal(proxy.polishEnabled, false);

    const directFallback = resolveDictationConfig({
      userDataDir: dir,
      pageOrigin: "http://127.0.0.1:4321",
      env: { SIADA_ASR_USE_BACKEND_PROXY: "0" },
    });
    assert.equal(directFallback.streamUrl, DEFAULT_STREAM_URL);

    writeFileSync(path.join(dir, "dictation.json"), JSON.stringify({
      streamUrl: "wss://file.example.test/asr",
      cluster: "file.cluster",
      polishEnabled: false,
    }));
    const fromFile = resolveDictationConfig({ userDataDir: dir, env: {} });
    assert.equal(fromFile.streamUrl, "wss://file.example.test/asr");
    assert.equal(fromFile.cluster, "file.cluster");
    assert.equal(fromFile.polishEnabled, false);

    const fromEnv = resolveDictationConfig({
      userDataDir: dir,
      env: {
        SIADA_ASR_STREAM_URL: "wss://env.example.test/asr",
        SIADA_ASR_CLUSTER: "env.cluster",
        SIADA_DICTATION_POLISH: "1",
      },
    });
    assert.equal(fromEnv.streamUrl, fromFile.streamUrl);
    assert.equal(fromEnv.cluster, "env.cluster");
    assert.equal(fromEnv.polishEnabled, true);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("buildAsrStreamUrl appends missing query parameters", () => {
  const built = buildAsrStreamUrl("wss://asr.example.test/stream", {
    cluster: "my.cluster",
    requestId: "req-1",
  });
  assert.equal(built.cluster, "my.cluster");
  assert.equal(built.requestId, "req-1");
  assert.match(built.url, /format=pcm/);
  assert.match(built.url, /BCS-APIHub-RequestId=req-1/);
});

test("createDemoAsrStream emits partial and final text", async () => {
  const partials = [];
  const stream = createDemoAsrStream({ onPartial: (p) => partials.push(p.text) });
  stream.sendAudio(new Uint8Array(6400));
  const result = await stream.finish();
  assert.ok(partials.length >= 1);
  assert.equal(result.text, "这是本地演示的实时语音转录结果。");
});

test("createWaveform produces 10 bars reacting to voice energy", () => {
  const step = createWaveform(10, () => 0.2);
  const quiet = step(0, 0);
  assert.equal(quiet.length, 10);
  assert.ok(quiet.every((h) => h === 2));

  step(50, 0.4);
  const active = step(200, 0.4);
  assert.ok(Math.max(...active) > 2);
});

test("getOverlayBounds positions overlay on left, bottom, and right edges of active display", () => {
  const workArea = { x: 1440, y: 25, width: 1920, height: 1055 };
  assert.equal(normalizeDockEdge("invalid"), "left");

  const left = getOverlayBounds(workArea, "left");
  assert.equal(left.x, 1440);
  assert.equal(left.width, 460);
  assert.equal(left.height, 300);

  const right = getOverlayBounds(workArea, "right");
  assert.equal(right.x, 1440 + 1920 - 460);
  assert.equal(right.y, left.y);

  const bottom = getOverlayBounds(workArea, "bottom");
  assert.equal(bottom.x, Math.floor(1440 + (1920 - 560) / 2));
  assert.equal(bottom.y, 25 + 1055 - 200);

  // Full-screen / hidden Dock: bottom dock window anchors to display bottom with zero inset.
  const fullDisplay = { x: 0, y: 0, width: 1470, height: 956 };
  const staticWorkArea = { x: 0, y: 33, width: 1470, height: 866 };
  const bottomDocked = getOverlayBounds(staticWorkArea, "bottom", fullDisplay);
  assert.equal(bottomDocked.y + bottomDocked.height, 956);
  assert.equal(resolveDisplayDockInsets(staticWorkArea, fullDisplay, [], "darwin").bottom, 0);

  // Visible Dock on this display: bottom inset matches Dock height (57px) so overlay smoothly translates above it.
  assert.equal(
    resolveDisplayDockInsets(staticWorkArea, fullDisplay, [{ x: 0, y: 0, width: 1470, height: 956 }], "darwin").bottom,
    57,
  );
});

test("bottom overlay tracks the actual window origin and only applies the remaining dock inset", (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "siada-overlay-bounds-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  writeFileSync(path.join(dir, "dictation.json"), JSON.stringify({ dockEdge: "bottom" }));
  const bounds = { x: -1470, y: 100, width: 1470, height: 956 };
  const workArea = { ...bounds, height: 902 };
  const listeners = new Map();
  const send = t.mock.fn();
  const ignoreMouse = t.mock.fn();
  let cursor = { x: -735, y: 994 };
  const controller = createDictationController({
    BrowserWindow: class extends EventEmitter {
      webContents = Object.assign(new EventEmitter(), { setWindowOpenHandler() {}, send });
      setAlwaysOnTop() {}
      setIgnoreMouseEvents(value) { ignoreMouse(value); }
      setBounds(target) {
        assert.equal(target.y + target.height, bounds.y + bounds.height);
        this.bounds = { ...target, y: target.y - 54 };
      }
      getBounds() { return this.bounds; }
      isDestroyed() { return false; }
      isVisible() { return true; }
      close() { this.emit("closed"); }
      async loadURL(url) { this.webContents.mainFrame = { url }; }
    },
    ipcMain: { handle() {}, on(channel, fn) { listeners.set(channel, fn); } },
    screen: {
      getCursorScreenPoint: () => cursor,
      getDisplayNearestPoint: () => ({ id: 2, bounds, workArea }),
    },
    origin: "siada-test://demo",
    userDataDir: dir,
    platform: "win32",
  });
  t.after(() => controller.dispose());

  const { webContents } = controller.prepareOverlay();
  webContents.emit("did-finish-load");
  const event = { sender: webContents, senderFrame: webContents.mainFrame };
  const regions = [{ x: 252, y: 262, width: 54, height: 18 }];
  const updateRegions = listeners.get("dictation:overlay-hit-regions");
  updateRegions(event, regions);
  assert.deepEqual(send.mock.calls.map(({ arguments: args }) => args), [
    ["dictation:dock-inset", { left: 0, right: 0, bottom: 0 }],
    ["dictation:dock-pointer", { x: 280, y: 272 }],
  ]);
  assert.deepEqual(ignoreMouse.mock.calls.map(({ arguments: args }) => args), [[true], [false]]);

  cursor = { ...cursor, y: 1048 };
  updateRegions(event, regions);
  assert.deepEqual(ignoreMouse.mock.calls.at(-1).arguments, [true]);
  assert.deepEqual(send.mock.calls.at(-1).arguments, ["dictation:dock-pointer", null]);
});

test("long-session timeout and transcript segment helpers scale properly", () => {
  assert.equal(MAX_POLISH_TEXT_CHARS, 40_000);
  assert.equal(computePolishTimeoutMs(100), 45_000);
  assert.equal(computePolishTimeoutMs(2000), 75_000);
  assert.equal(computePolishTimeoutMs(20_000), 160_000);

  assert.equal(computeFinishTimeoutMs(30_000), 11_000);
  assert.equal(computeFinishTimeoutMs(25 * 60_000), 25_000);

  assert.equal(joinTranscriptSegments("第一段。", "第二段。"), "第一段。第二段。");
  assert.equal(joinTranscriptSegments("hello", "world"), "hello world");

  assert.deepEqual(computeLiveTypeDiff("", "你好"), { deleteCount: 0, insertText: "你好" });
  assert.deepEqual(computeLiveTypeDiff("你好", "你好世界"), { deleteCount: 0, insertText: "世界" });
  assert.deepEqual(computeLiveTypeDiff("你好世", "你好，世界"), { deleteCount: 1, insertText: "，世界" });
  assert.deepEqual(computeLiveTypeDiff("你好🙂", "你好😄"), { deleteCount: 1, insertText: "😄" });
  assert.deepEqual(computeLiveTypeDiff("abc", ""), { deleteCount: 3, insertText: "" });
});

test("createAsrStream preserves committed text and resumes across mid-session disconnect", async () => {
  const sockets = [];
  class FakeWebSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSING = 2;
    static CLOSED = 3;

    constructor(url) {
      this.url = url;
      this.readyState = FakeWebSocket.CONNECTING;
      this.listeners = new Map();
      this.sent = [];
      sockets.push(this);
    }

    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }

    emit(type, event = {}) {
      for (const fn of this.listeners.get(type) || []) fn(event);
    }

    open() {
      this.readyState = FakeWebSocket.OPEN;
      this.emit("open");
    }

    send(data) {
      this.sent.push(data);
    }

    close(code = 1000, reason = "") {
      this.readyState = FakeWebSocket.CLOSED;
      this.emit("close", { code, reason });
    }
  }

  const partials = [];
  const errors = [];
  const stream = createAsrStream({
    url: "ws://127.0.0.1:8000/siada/asr/stream",
    WebSocketImpl: FakeWebSocket,
    reconnectDelayMs: 10,
    onPartial: (p) => partials.push(p.text),
    onError: (err) => errors.push(err),
  });

  assert.equal(sockets.length, 1);
  sockets[0].open();
  stream.sendAudio(new Uint8Array(640));
  sockets[0].emit("message", {
    data: JSON.stringify({ audio_info: { duration: 1200 }, result: { text: "前半段内容。" } }),
  });

  // Simulate unexpected mid-session drop (e.g. upstream connection limit)
  sockets[0].close(1006, "dropped");
  // Audio arriving during reconnect delay is buffered
  stream.sendAudio(new Uint8Array(640));
  await new Promise((r) => setTimeout(r, 30));

  assert.equal(sockets.length, 2);
  sockets[1].open();
  assert.ok(sockets[1].sent.length >= 1);
  sockets[1].emit("message", {
    data: JSON.stringify({ audio_info: { duration: 1500 }, result: { text: "后半段内容。" } }),
  });

  const finishPromise = stream.finish();
  assert.equal(sockets[1].sent.at(-1), "FILE_END");
  sockets[1].close(1000, "done");
  const result = await finishPromise;

  assert.equal(errors.length, 0);
  assert.equal(result.text, "前半段内容。后半段内容。");
  assert.equal(result.duration, 2700);
  assert.equal(partials.at(-1), "前半段内容。后半段内容。");
});

test("win32 dictation resolves taskbar insets, rejects Fn, registers Alt+Space on start, and copies on missing helper", async () => {
  const fullDisplay = { x: 0, y: 0, width: 1920, height: 1080 };
  const workArea = { x: 0, y: 0, width: 1920, height: 1040 };
  assert.deepEqual(resolveDisplayDockInsets(workArea, fullDisplay, null, "win32"), {
    left: 0, right: 0, bottom: 40,
  });

  const registered = new Map();
  const unregistered = [];
  const copied = [];
  const windows = [];
  const ipcHandlers = new Map();
  class FakeBrowserWindow extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.destroyed = false;
      this.webContents = Object.assign(new EventEmitter(), {
        mainFrame: { url: "siada-pixel://demo/dictation.html?overlay=1" },
        setWindowOpenHandler() {},
        send() {},
      });
      windows.push(this);
    }
    isDestroyed() { return this.destroyed; }
    setAlwaysOnTop() {}
    setVisibleOnAllWorkspaces() { throw new Error("macOS-only call should be skipped on win32"); }
    setHiddenInMissionControl() { throw new Error("macOS-only call should be skipped on win32"); }
    setIgnoreMouseEvents() {}
    setBounds() {}
    loadURL() { return Promise.resolve(); }
    close() { this.destroyed = true; }
  }

  const controller = createDictationController({
    BrowserWindow: FakeBrowserWindow,
    clipboard: { writeText: (t) => copied.push(t) },
    dialog: { showMessageBox: async () => ({ response: 0 }) },
    globalShortcut: {
      register: (acc, cb) => { registered.set(acc, cb); return true; },
      unregister: (acc) => { unregistered.push(acc); registered.delete(acc); },
    },
    ipcMain: {
      handle: (channel, fn) => ipcHandlers.set(channel, fn),
      on() {},
      once() {},
      removeAllListeners() {},
    },
    screen: {
      getCursorScreenPoint: () => ({ x: 100, y: 100 }),
      getDisplayNearestPoint: () => ({ id: 1, workArea, bounds: fullDisplay }),
    },
    shell: { openExternal: async () => {} },
    systemPreferences: {},
    isolatedSession: {},
    origin: "siada-pixel://demo",
    helperPath: "/nonexistent/siada-dictation-helper.exe",
    swiftSourcePath: path.join(import.meta.dirname, "dictation-helper", "main.swift"),
    userDataDir: mkdtempSync(path.join(tmpdir(), "siada-win-dictation-")),
    fixtureRun: false,
    platform: "win32",
  });

  try {
    assert.throws(() => controller.prepareShortcut("Fn"), /Windows 不支持 Fn/);
    assert.throws(() => controller.prepareShortcut("Command+Space"), /有效的组合键/);
    controller.start();
    assert.equal(registered.has("Alt+Shift+Space"), true);
    assert.equal(windows.length, 1);
    assert.equal(windows[0].options.type, undefined);

    const switched = controller.prepareShortcut("Control+Shift+D");
    assert.ok(switched);
    switched.commit();
    assert.equal(registered.has("Control+Shift+D"), true);
    assert.ok(unregistered.includes("Alt+Shift+Space"));

    const pasteHandler = ipcHandlers.get("dictation:paste-result");
    const delivered = await pasteHandler({
      sender: windows[0].webContents,
      senderFrame: windows[0].webContents.mainFrame,
    }, "hello windows");
    assert.equal(delivered, "copied");
    assert.deepEqual(copied, ["hello windows"]);
  } finally {
    controller.dispose();
  }
  assert.ok(unregistered.includes("Control+Shift+D"));
});
