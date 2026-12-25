const { contextBridge, ipcRenderer } = require("electron");

if (process.isMainFrame) contextBridge.exposeInMainWorld("siadaSettings", {
  read: () => ipcRenderer.invoke("siada-desktop:settings", "read"),
  save: (changes) => ipcRenderer.invoke("siada-desktop:settings", "save", changes),
  setDictationPolish: (polishEnabled) =>
    ipcRenderer.invoke("siada-desktop:update-dictation-settings", { polishEnabled }),
  ...(process.platform === "darwin" ? {
    requestVoicePermissions: () => ipcRenderer.invoke("siada-desktop:request-voice-permissions"),
    voiceSettings: (action, changes) => ipcRenderer.invoke("siada-desktop:voice-settings", action, changes),
    onOpenVoice: (callback) => { ipcRenderer.on("siada-desktop:open-voice-settings", () => callback()); },
  } : {}),
});
