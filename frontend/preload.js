const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("electronAPI", {
  selectDirectory: () => ipcRenderer.invoke("select-directory"),
  openPath: (dirPath) => ipcRenderer.invoke("open-path", dirPath),
  onMaximizeChange: (callback) => ipcRenderer.on("maximize-change", (_, isMaximized) => callback(isMaximized)),
  backendUrl: "http://127.0.0.1:8765",
  wsUrl: "ws://127.0.0.1:8765/ws",
});
