const { randomUUID } = require("node:crypto");
const { copyFileSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } = require("node:fs");
const path = require("node:path");

const MAX_NOTE_LENGTH = 10_000;
const MAX_DRAFTS = 50;

function readDraftsFile(filePath) {
  if (!filePath || !existsSync(filePath)) return [];
  try {
    const parsed = JSON.parse(readFileSync(filePath, "utf8"));
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((item) => item && typeof item === "object" && typeof item.id === "string" && typeof item.content === "string")
      .slice(0, MAX_DRAFTS)
      .map((item) => ({
        id: item.id,
        content: item.content.slice(0, MAX_NOTE_LENGTH),
        updatedAt: typeof item.updatedAt === "string" ? item.updatedAt : new Date().toISOString(),
      }));
  } catch {
    try { copyFileSync(filePath, `${filePath}.corrupt`); } catch {}
    return [];
  }
}

function writeDraftsFile(filePath, drafts) {
  if (!filePath) return;
  const sanitized = (Array.isArray(drafts) ? drafts : [])
    .filter((item) => item && typeof item === "object" && typeof item.id === "string" && typeof item.content === "string")
    .slice(0, MAX_DRAFTS)
    .map((item) => ({
      id: item.id.slice(0, 64),
      content: item.content.slice(0, MAX_NOTE_LENGTH),
      updatedAt: typeof item.updatedAt === "string" ? item.updatedAt : new Date().toISOString(),
    }));
  const dir = path.dirname(filePath);
  mkdirSync(dir, { recursive: true });
  const payload = `${JSON.stringify(sanitized, null, 2)}\n`;
  const tempPath = path.join(dir, `${path.basename(filePath)}.${process.pid}.${randomUUID()}.tmp`);
  try {
    writeFileSync(tempPath, payload, "utf8");
    try {
      renameSync(tempPath, filePath);
    } catch (renameErr) {
      if (renameErr && ["EPERM", "EBUSY", "EACCES"].includes(renameErr.code)) {
        writeFileSync(filePath, payload, "utf8");
        try { rmSync(tempPath, { force: true }); } catch {}
      } else {
        throw renameErr;
      }
    }
  } catch (error) {
    try { rmSync(tempPath, { force: true }); } catch {}
    throw error;
  }
}

function computePanelBounds(screen, origin, width = 420, height = 360) {
  const displays = typeof screen.getAllDisplays === "function" ? screen.getAllDisplays() : [];
  let display = origin?.displayID != null ? displays.find((d) => d.id === origin.displayID) : null;
  if (!display) {
    const cursor = screen.getCursorScreenPoint();
    display = screen.getDisplayNearestPoint(cursor);
  }
  const { x, y, width: w, height: h } = display.workArea;
  const panelW = Math.min(width, Math.max(320, w - 24));
  const panelH = Math.min(height, Math.max(240, h - 24));
  const margin = 14;
  if (origin && typeof origin.edge === "string") {
    if (origin.edge === "left") {
      return { x: Math.round(x + margin), y: Math.round(y + (h - panelH) / 2), width: panelW, height: panelH };
    }
    if (origin.edge === "bottom") {
      return { x: Math.round(x + (w - panelW) / 2), y: Math.round(y + h - panelH - margin), width: panelW, height: panelH };
    }
    if (origin.edge === "right") {
      return { x: Math.round(x + w - panelW - margin), y: Math.round(y + (h - panelH) / 2), width: panelW, height: panelH };
    }
  }
  return { x: Math.round(x + w - panelW - margin), y: Math.round(y + margin), width: panelW, height: panelH };
}

function createQuickNoteWindow({
  BrowserWindow,
  ipcMain,
  screen,
  isolatedSession,
  origin,
  userDataDir,
  saveNote,
  toggleDictation,
  openSiada,
  protectWindow,
  isQuitting,
}) {
  const quickNoteURL = `${origin}/quick-note.html`;
  const draftsPath = userDataDir ? path.join(userDataDir, "quick-notes.json") : null;
  const preloadPath = path.join(__dirname, "quick-note-preload.cjs");

  let noteWindow = null;
  let preparing = null;
  let disposed = false;
  let generation = 0;
  let activeDictationId = null;
  const activeAckAborts = new Set();

  function clearPendingAcks() {
    for (const abort of [...activeAckAborts]) abort();
    activeAckAborts.clear();
  }

  function isWebContentsAlive(win) {
    return Boolean(win && !win.isDestroyed() && win.webContents && !win.webContents.isDestroyed?.());
  }

  const isNoteSender = (event) => (
    isWebContentsAlive(noteWindow)
    && event.sender === noteWindow.webContents
    && event.senderFrame === event.sender.mainFrame
    && event.senderFrame?.url === quickNoteURL
  );

  const channels = [
    "siada-quick-note:save",
    "siada-quick-note:dictation",
    "siada-quick-note:open-main",
    "siada-quick-note:drafts-read",
    "siada-quick-note:drafts-write",
    "siada-quick-note:close",
  ];

  function registerHandlers() {
    for (const ch of channels) ipcMain.removeHandler?.(ch);

    ipcMain.handle("siada-quick-note:drafts-read", (event) => {
      if (!isNoteSender(event)) throw new Error("悬浮便签窗口不可用");
      return readDraftsFile(draftsPath);
    });

    ipcMain.handle("siada-quick-note:drafts-write", (event, drafts) => {
      if (!isNoteSender(event)) throw new Error("悬浮便签窗口不可用");
      writeDraftsFile(draftsPath, drafts);
      return true;
    });

    ipcMain.handle("siada-quick-note:save", async (event, requestId, content) => {
      if (!isNoteSender(event)) throw new Error("悬浮便签窗口不可用");
      if (typeof requestId !== "string" || !/^[\da-f-]{36}$/i.test(requestId)
          || typeof content !== "string" || !content.trim() || [...content].length > MAX_NOTE_LENGTH) {
        throw new Error("随手记内容无效。");
      }
      await saveNote(requestId, content);
      return { saved: true };
    });

    ipcMain.handle("siada-quick-note:dictation", (event) => {
      if (!isNoteSender(event)) throw new Error("悬浮便签窗口不可用");
      return Boolean(toggleDictation?.());
    });

    ipcMain.handle("siada-quick-note:open-main", (event) => {
      if (!isNoteSender(event)) throw new Error("悬浮便签窗口不可用");
      return Boolean(openSiada?.());
    });

    ipcMain.handle("siada-quick-note:close", (event) => {
      if (!isNoteSender(event)) throw new Error("悬浮便签窗口不可用");
      if (noteWindow && !noteWindow.isDestroyed()) noteWindow.hide();
      return true;
    });
  }

  registerHandlers();

  function ensureWindow() {
    if (noteWindow && !noteWindow.isDestroyed()) return Promise.resolve(noteWindow);
    if (preparing) return preparing;
    const gen = generation;
    const task = (async () => {
      const bounds = computePanelBounds(screen, null);
      const win = new BrowserWindow({
        title: "Siada · 悬浮便签",
        ...bounds,
        minWidth: 320,
        minHeight: 240,
        frame: false,
        alwaysOnTop: true,
        skipTaskbar: true,
        resizable: true,
        show: false,
        backgroundColor: "#f7f9f8",
        webPreferences: {
          session: isolatedSession,
          sandbox: true,
          contextIsolation: true,
          spellcheck: false,
          preload: preloadPath,
        },
      });
      noteWindow = win;
      protectWindow?.(win);
      win.setAlwaysOnTop?.(true, "floating");
      win.on("focus", () => {
        if (isWebContentsAlive(win)) win.webContents.send("siada-quick-note:focus-changed", true);
      });
      win.on("blur", () => {
        if (isWebContentsAlive(win)) win.webContents.send("siada-quick-note:focus-changed", false);
      });
      win.on("close", (event) => {
        if (!disposed && gen === generation && !isQuitting?.()) {
          event.preventDefault();
          win.hide();
        }
      });
      win.once("closed", () => {
        clearPendingAcks();
        activeDictationId = null;
        if (noteWindow === win) noteWindow = null;
      });
      try {
        await win.loadURL(quickNoteURL);
      } catch (error) {
        if (!win.isDestroyed()) win.destroy();
        if (noteWindow === win) noteWindow = null;
        throw error;
      }
      if (disposed || gen !== generation || isQuitting?.()) {
        if (!win.isDestroyed()) win.destroy();
        if (noteWindow === win) noteWindow = null;
        return null;
      }
      return win;
    })().finally(() => {
      if (preparing === task) preparing = null;
    });
    preparing = task;
    return task;
  }

  function sendDictation(sessionId, phase, text, { allowHidden = false } = {}) {
    if (!isWebContentsAlive(noteWindow) || (!allowHidden && !noteWindow.isVisible?.())) {
      return Promise.resolve(false);
    }
    return new Promise((resolve) => {
      const requestId = randomUUID();
      const ackChannel = `siada-quick-note:dictation-ack:${requestId}`;
      let settled = false;
      const onAck = (event, accepted) => {
        if (!isNoteSender(event)) return;
        finish(Boolean(accepted));
      };
      const abort = () => finish(false);
      const cleanup = () => {
        clearTimeout(timer);
        ipcMain.removeListener?.(ackChannel, onAck);
        ipcMain.removeAllListeners?.(ackChannel);
        activeAckAborts.delete(abort);
      };
      const finish = (value) => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve(value);
      };
      const timer = setTimeout(abort, 800);
      activeAckAborts.add(abort);
      if (typeof ipcMain.on === "function") ipcMain.on(ackChannel, onAck);
      else ipcMain.once?.(ackChannel, onAck);
      noteWindow.webContents.send("siada-quick-note:dictation-update", {
        requestId, sessionId, phase, text,
      });
    });
  }

  function destroyWindowOnly() {
    generation += 1;
    preparing = null;
    clearPendingAcks();
    activeDictationId = null;
    if (noteWindow && !noteWindow.isDestroyed()) {
      noteWindow.destroy();
    }
    noteWindow = null;
  }

  return {
    quickNoteURL,
    async prepare() {
      if (disposed || isQuitting?.()) return;
      await ensureWindow();
    },
    async open(openOrigin) {
      if (disposed || isQuitting?.()) return;
      const hadWindow = Boolean(noteWindow && !noteWindow.isDestroyed());
      const win = await ensureWindow();
      if (!win || win.isDestroyed()) return;
      if (!hadWindow || openOrigin) {
        const current = typeof win.getBounds === "function" ? win.getBounds() : null;
        const bounds = computePanelBounds(
          screen,
          openOrigin,
          hadWindow && current?.width ? current.width : 420,
          hadWindow && current?.height ? current.height : 360,
        );
        win.setBounds?.(bounds);
      }
      win.show();
      win.focus();
    },
    stop() {
      destroyWindowOnly();
    },
    dispose() {
      disposed = true;
      for (const ch of channels) ipcMain.removeHandler?.(ch);
      destroyWindowOnly();
    },
    async startDictation() {
      if (disposed || !isWebContentsAlive(noteWindow) || !noteWindow.isVisible?.() || !noteWindow.isFocused?.()) {
        return null;
      }
      const id = randomUUID();
      if (!(await sendDictation(id, "begin"))) return null;
      if (disposed || !isWebContentsAlive(noteWindow) || !noteWindow.isVisible?.() || !noteWindow.isFocused?.()) {
        void sendDictation(id, "cancel", undefined, { allowHidden: true });
        return null;
      }
      activeDictationId = id;
      let pending = Promise.resolve(true);
      return {
        status: "ready",
        replaceText(text) {
          pending = pending.then((ok) => ok && sendDictation(id, "update", text));
        },
        async close(cancel) {
          const ok = await pending;
          if (activeDictationId === id) activeDictationId = null;
          const visible = Boolean(isWebContentsAlive(noteWindow) && noteWindow.isVisible?.());
          const closedOk = await sendDictation(id, cancel ? "cancel" : "finish", undefined, { allowHidden: true });
          return visible && closedOk && ok;
        },
      };
    },
  };
}

module.exports = {
  createQuickNoteWindow,
  readDraftsFile,
  writeDraftsFile,
  computePanelBounds,
};
