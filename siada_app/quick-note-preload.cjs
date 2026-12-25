const { contextBridge, ipcRenderer } = require("electron");

if (process.isMainFrame) {
  contextBridge.exposeInMainWorld("siadaQuickNote", {
    readDrafts: () => ipcRenderer.invoke("siada-quick-note:drafts-read"),
    writeDrafts: (drafts) => ipcRenderer.invoke("siada-quick-note:drafts-write", drafts),
    save: (requestId, content) => ipcRenderer.invoke("siada-quick-note:save", requestId, content),
    toggleDictation: () => ipcRenderer.invoke("siada-quick-note:dictation"),
    openMainWindow: () => ipcRenderer.invoke("siada-quick-note:open-main"),
    close: () => ipcRenderer.invoke("siada-quick-note:close"),
    onFocusChanged: (callback) => {
      const handler = (_event, focused) => callback(Boolean(focused));
      ipcRenderer.on("siada-quick-note:focus-changed", handler);
      return () => ipcRenderer.removeListener("siada-quick-note:focus-changed", handler);
    },
    onDictationUpdate: (callback) => {
      const handler = (_event, payload) => {
        const accepted = Boolean(callback(payload));
        if (payload?.requestId) {
          ipcRenderer.send(`siada-quick-note:dictation-ack:${payload.requestId}`, accepted);
        }
      };
      ipcRenderer.on("siada-quick-note:dictation-update", handler);
      return () => ipcRenderer.removeListener("siada-quick-note:dictation-update", handler);
    },
  });
}
