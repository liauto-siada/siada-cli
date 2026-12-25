const { contextBridge, ipcRenderer } = require("electron");

if (process.isMainFrame) {
  contextBridge.exposeInMainWorld("siadaDictation", {
    platform: process.platform,
    getConfig: () => ipcRenderer.invoke("dictation:config"),
    getSkydiveState: () => ipcRenderer.invoke("dictation:skydive-state"),
    setSkydiveListening: (enabled) => ipcRenderer.invoke("dictation:skydive-listening", enabled),
    voiceAssistantMenu: () => ipcRenderer.invoke("dictation:voice-assistant-menu"),
    voiceAssistantAction: (action) => ipcRenderer.invoke("dictation:voice-assistant-action", action),
    updateSettings: (patch) => ipcRenderer.invoke("dictation:update-settings", patch),
    onSettingsChanged: (callback) => {
      ipcRenderer.on("dictation:settings-changed", (_event, settings) => callback(settings));
    },
    setDockEdge: (edge) => ipcRenderer.invoke("dictation:set-dock", edge),
    onDockPointer: (callback) => {
      ipcRenderer.on("dictation:dock-pointer", (_event, point) => callback(point));
    },
    onDockChanged: (callback) => {
      ipcRenderer.on("dictation:dock-changed", (_event, edge) => callback(edge));
    },
    onDockInsetChanged: (callback) => {
      ipcRenderer.on("dictation:dock-inset", (_event, insets) => callback(insets));
    },
    startDrag: () => ipcRenderer.invoke("dictation:start-drag"),
    endDrag: (edge) => ipcRenderer.invoke("dictation:end-drag", edge),
    requestAccessibility: () => ipcRenderer.invoke("dictation:request-accessibility"),
    requestMicAccess: () => ipcRenderer.invoke("dictation:request-mic-access"),
    copyText: (text) => ipcRenderer.invoke("dictation:copy-text", text),
    openNote: () => ipcRenderer.invoke("dictation:open-note"),
    saveNote: (text) => ipcRenderer.invoke("dictation:save-note", text),
    subscribe: (callback) => {
      ipcRenderer.on("dictation:shortcut", (_event, action) => callback(action));
    },
    setVisible: (visible) => ipcRenderer.send("dictation:overlay-visible", visible),
    setHitRegions: (regions) => ipcRenderer.send("dictation:overlay-hit-regions", regions),
    startLiveType: () => ipcRenderer.invoke("dictation:live-type-start"),
    updateLiveType: (text) => ipcRenderer.send("dictation:live-type-update", text),
    endLiveType: (options) => ipcRenderer.invoke("dictation:live-type-end", options),
    pasteResult: (text) => ipcRenderer.invoke("dictation:paste-result", text),
    polishAndDeliver: (text) => ipcRenderer.invoke("dictation:polish-and-deliver", text),
    onPolishDelta: (callback) => {
      ipcRenderer.on("dictation:polish-delta", (_event, payload) => callback(payload));
    },
    onInlineCommand: (callback) => {
      ipcRenderer.on("dictation:inline-command", (_event, payload) => callback(payload));
    },
    sendInlineEvent: (payload) => ipcRenderer.send("dictation:inline-event", payload),
    polishInlineText: (text) => ipcRenderer.invoke("dictation:polish-inline", text),
  });
}
