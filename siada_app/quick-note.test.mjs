import test from "node:test";
import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { createQuickNoteWindow, computePanelBounds } = require("./quick-note-window.cjs");

test("quick-note-window persists drafts, saves notes, enforces sender check, and streams dictation", async () => {
  const userDataDir = mkdtempSync(path.join(tmpdir(), "siada-quick-note-test-"));
  const handlers = new Map();
  const onceListeners = new Map();
  const savedNotes = [];
  let openedMain = 0;
  let toggledDictation = 0;
  const sentMessages = [];

  class FakeBrowserWindow extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.bounds = { x: options.x, y: options.y, width: options.width, height: options.height };
      this.visible = false;
      this.focused = false;
      this.destroyed = false;
      this.webContents = Object.assign(new EventEmitter(), {
        mainFrame: { url: "siada-pixel://demo/quick-note.html" },
        isDestroyed: () => this.destroyed,
        setWindowOpenHandler() {},
        send: (channel, payload) => {
          sentMessages.push({ channel, payload });
          if (channel === "siada-quick-note:dictation-update" && payload?.requestId) {
            const ack = onceListeners.get(`siada-quick-note:dictation-ack:${payload.requestId}`);
            if (ack) {
              onceListeners.delete(`siada-quick-note:dictation-ack:${payload.requestId}`);
              ack({ sender: this.webContents, senderFrame: this.webContents.mainFrame }, true);
            }
          }
        },
      });
    }
    isDestroyed() { return this.destroyed; }
    isVisible() { return this.visible; }
    isFocused() { return this.focused; }
    setAlwaysOnTop() {}
    getBounds() { return this.bounds; }
    setBounds(next) { this.bounds = next; }
    show() { this.visible = true; }
    hide() { this.visible = false; this.focused = false; this.emit("hide"); }
    focus() { this.focused = true; this.emit("focus"); }
    loadURL() { return Promise.resolve(); }
    destroy() { this.destroyed = true; this.emit("closed"); }
  }

  let createdWin;
  class TrackingWindow extends FakeBrowserWindow {
    constructor(options) {
      super(options);
      createdWin = this;
    }
  }

  const display = { id: 7, workArea: { x: 0, y: 0, width: 1920, height: 1040 } };
  const panel = createQuickNoteWindow({
    BrowserWindow: TrackingWindow,
    ipcMain: {
      handle: (ch, fn) => handlers.set(ch, fn),
      removeHandler: (ch) => handlers.delete(ch),
      on: (ch, fn) => onceListeners.set(ch, fn),
      once: (ch, fn) => onceListeners.set(ch, fn),
      removeListener: (ch) => onceListeners.delete(ch),
      removeAllListeners: (ch) => onceListeners.delete(ch),
    },
    screen: {
      getAllDisplays: () => [display],
      getCursorScreenPoint: () => ({ x: 500, y: 500 }),
      getDisplayNearestPoint: () => display,
    },
    isolatedSession: {},
    origin: "siada-pixel://demo",
    userDataDir,
    saveNote: async (id, text) => { savedNotes.push({ id, text }); },
    toggleDictation: () => { toggledDictation += 1; return true; },
    openSiada: () => { openedMain += 1; return true; },
    protectWindow() {},
  });

  try {
    await panel.open({ edge: "right", displayID: 7 });
    assert.ok(createdWin);
    assert.equal(createdWin.visible, true);
    assert.equal(createdWin.focused, true);
    assert.equal(createdWin.bounds.x, 1920 - 420 - 14);

    const validEvent = { sender: createdWin.webContents, senderFrame: createdWin.webContents.mainFrame };
    const invalidEvent = { sender: {}, senderFrame: { url: "https://evil.example/" } };

    assert.throws(() => handlers.get("siada-quick-note:drafts-read")(invalidEvent), /不可用/);

    const draft = { id: "d1", content: "第一条草稿", updatedAt: "2026-12-21T00:00:00Z" };
    handlers.get("siada-quick-note:drafts-write")(validEvent, [draft]);
    assert.deepEqual(handlers.get("siada-quick-note:drafts-read")(validEvent), [draft]);

    const reqId = "12345678-1234-4234-8234-1234567890ab";
    await handlers.get("siada-quick-note:save")(validEvent, reqId, "保存到随手记的内容");
    assert.deepEqual(savedNotes, [{ id: reqId, text: "保存到随手记的内容" }]);

    assert.equal(handlers.get("siada-quick-note:dictation")(validEvent), true);
    assert.equal(toggledDictation, 1);
    assert.equal(handlers.get("siada-quick-note:open-main")(validEvent), true);
    assert.equal(openedMain, 1);

    const session = await panel.startDictation();
    assert.equal(session?.status, "ready");
    session.replaceText("实时语音片段");
    assert.equal(await session.close(true), true);
    const phases = sentMessages
      .filter((m) => m.channel === "siada-quick-note:dictation-update")
      .map((m) => m.payload.phase);
    assert.deepEqual(phases, ["begin", "update", "cancel"]);

    handlers.get("siada-quick-note:close")(validEvent);
    assert.equal(createdWin.visible, false);
    assert.equal(await panel.startDictation(), null);

    const fallbackBounds = computePanelBounds(
      { getAllDisplays: () => [display], getCursorScreenPoint: () => ({ x: 10, y: 10 }), getDisplayNearestPoint: () => display },
      null,
    );
    assert.equal(fallbackBounds.y, 14);

    // stop() simulates logout; reopening after re-login must still work.
    panel.stop();
    await panel.open({ edge: "right", displayID: 7 });
    assert.equal(createdWin.visible, true);
    assert.equal(handlers.size, 6);
  } finally {
    panel.dispose();
    assert.equal(handlers.size, 0);
    rmSync(userDataDir, { recursive: true, force: true });
  }
});
