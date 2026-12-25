const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("pixelTasks", {
  list: () => ipcRenderer.invoke("pixel-tasks:list"),
  windowAction: (action) => ipcRenderer.send("pixel-tasks:window", action),
  onUpdate(callback) {
    ipcRenderer.on("pixel-tasks:update", (_event, jobs) => callback(jobs));
  },
});