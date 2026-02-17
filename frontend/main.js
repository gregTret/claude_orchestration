const { app, BrowserWindow, dialog, ipcMain, shell } = require("electron");
const path = require("path");

let mainWindow;

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1400,
    height: 900,
    backgroundColor: "#09090b",
    frame: false,
    titleBarStyle: "hidden",
    titleBarOverlay: {
      color: "#09090b",
      symbolColor: "#a1a1aa",
      height: 36,
    },
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWindow.maximize();
  mainWindow.loadFile("index.html");

  // Fix frameless window clipping on Windows when maximized
  mainWindow.on("maximize", () => {
    mainWindow.webContents.send("maximize-change", true);
  });
  mainWindow.on("unmaximize", () => {
    mainWindow.webContents.send("maximize-change", false);
  });
  mainWindow.webContents.on("did-finish-load", () => {
    mainWindow.webContents.send("maximize-change", mainWindow.isMaximized());
  });
}

ipcMain.handle("select-directory", async () => {
  const result = await dialog.showOpenDialog(mainWindow, {
    properties: ["openDirectory"],
  });
  if (result.canceled) return null;
  return result.filePaths[0];
});

ipcMain.handle("open-path", async (event, dirPath) => {
  return shell.openPath(dirPath);
});

app.whenReady().then(() => {
  createWindow();
});

app.on("window-all-closed", () => {
  app.quit();
});
