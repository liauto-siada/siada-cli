const { contextBridge, ipcRenderer } = require("electron");

if (process.isMainFrame) contextBridge.exposeInMainWorld("siadaPermissionGuide", {
  status: () => ipcRenderer.invoke("dictation:permission-guide", "status"),
  allowAccessibility: () => ipcRenderer.invoke("dictation:permission-guide", "accessibility"),
  allowMicrophone: () => ipcRenderer.invoke("dictation:permission-guide", "microphone"),
  finish: () => ipcRenderer.invoke("dictation:permission-guide", "finish"),
  close: () => ipcRenderer.invoke("dictation:permission-guide", "close"),
});
