const path = require("node:path");

function createPermissionGuide({ BrowserWindow, ipcMain, isolatedSession, origin, readStatus,
  requestAccessibility, requestMicrophone, getShortcut }) {
  const guideUrl = `${origin}/permission-guide.html`;
  let active = null;
  let disposed = false;

  function isSender(event) {
    return Boolean(active && event.sender === active.window.webContents
      && event.senderFrame === event.sender.mainFrame && event.senderFrame.url === guideUrl);
  }

  ipcMain.handle("dictation:permission-guide", async (event, action) => {
    if (!isSender(event)) throw new Error("权限引导窗口不可用。");
    const current = active;
    if (action === "close") {
      current.window.close();
      return;
    }
    if (action === "status") {
      return { ...await readStatus(), mode: current.mode, shortcut: getShortcut() };
    }
    if (action === "finish") {
      if (current.busy) return;
      const status = await readStatus();
      if (active !== current) return;
      current.outcome = status.microphone === "granted" ? "ready" : "denied";
      current.window.close();
      return;
    }
    if (!["accessibility", "microphone"].includes(action) || current.busy
      || (action === "accessibility" && current.mode !== "setup")) return null;
    current.busy = true;
    try {
      if (action === "accessibility") {
        current.window.hide();
        try { await requestAccessibility(); }
        finally { if (active === current && !current.window.isDestroyed()) current.window.show(); }
      } else {
        await requestMicrophone();
      }
      return active === current ? await readStatus() : null;
    } finally {
      current.busy = false;
    }
  });

  function show(mode = "setup") {
    if (disposed) return Promise.resolve("dismissed");
    if (active) {
      if (!active.window.isDestroyed()) active.window.show();
      return Promise.resolve("busy");
    }
    const window = new BrowserWindow({
      title: "设置 Siada 语音输入", width: 1000, height: 680, minWidth: 760, minHeight: 560,
      show: false, ...(process.platform === "darwin" ? { titleBarStyle: "hiddenInset" } : {}),
      backgroundColor: "#ffffff", autoHideMenuBar: true,
      webPreferences: { session: isolatedSession, sandbox: true, contextIsolation: true, spellcheck: false,
        preload: path.join(__dirname, "permission-guide-preload.cjs") },
    });
    return new Promise((resolve) => {
      const current = { window, mode, busy: false, outcome: "dismissed" };
      active = current;
      window.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
      window.webContents.on("will-navigate", (event) => event.preventDefault());
      window.webContents.on("render-process-gone", () => { if (!window.isDestroyed()) window.destroy(); });
      window.once("closed", () => {
        if (active === current) active = null;
        resolve(current.outcome);
      });
      window.loadURL(guideUrl).then(() => {
        if (active === current && !window.isDestroyed()) {
          window.show();
        }
      }).catch((error) => {
        console.warn("Unable to load permission guide:", error.message);
        if (!window.isDestroyed()) window.destroy();
      });
    });
  }

  return { guideUrl, show, isOpen: () => Boolean(active), cancelMicrophone() {
    if (active?.mode === "microphone" && !active.window.isDestroyed()) active.window.destroy();
  }, dispose() {
    disposed = true;
    if (active && !active.window.isDestroyed()) active.window.destroy();
  } };
}

module.exports = { createPermissionGuide };
