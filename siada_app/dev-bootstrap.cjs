const { app } = require("electron");
const { appendFileSync, existsSync, watch } = require("node:fs");
const path = require("node:path");
const { source, acpCommand } = require("./dev-source.json");

app.setName("Siada Dev");
const profile = path.join(app.getPath("appData"), app.name);
app.setPath("userData", profile);
if (!app.requestSingleInstanceLock()) {
  app.exit();
} else {
  start();
}

function start() {
  const logFile = path.join(source, "build", "siada-dev.log");
  const log = (message) => {
    console.log(message);
    appendFileSync(logFile, `${new Date().toISOString()} [${process.pid}] ${message}\n`);
  };
  const prefix = "--siada-dev-acp-command=";
  const args = process.argv.slice(1).filter((argument) => !argument.startsWith(prefix));
  const acpArg = process.argv.find((argument) => argument.startsWith(prefix))?.slice(prefix.length);
  const command = process.env.SIADA_APP_ACP_COMMAND || acpArg || acpCommand;
  if (command) process.env.SIADA_APP_ACP_COMMAND = command;

  let timer;
  let restart = false;
  const flush = () => {
    if (restart) {
      log("Restarting Electron with the existing bundle");
      app.relaunch({ args: command ? [...args, `${prefix}${command}`] : args });
      app.quit();
    }
  };
  const observe = (directory, recursive, onChange) => {
    const watcher = watch(directory, { recursive }, (_event, filename) => {
      if (!onChange(filename)) return;
      clearTimeout(timer);
      timer = setTimeout(flush, 250);
    });
    watcher.on("error", (error) => log(`File watcher failed: ${error.message}`));
    app.once("will-quit", () => {
      clearTimeout(timer);
      watcher.close();
    });
  };
  const isWin = process.platform === "win32";
  const rebuildHint = isWin
    ? "Native bundle inputs changed. Quit Siada Dev and run powershell -NoProfile -ExecutionPolicy Bypass -File siada_app/dev-windows.ps1 -Rebuild to apply."
    : "Native bundle inputs changed. Quit Siada Dev and run npm run dev -- --rebuild to apply.";
  const nativeInputs = isWin
    ? ["build-windows.ps1", "bundle-agent-desktop.ps1", "dev-bootstrap.cjs", "siada-dock.png"]
    : ["build-macos.sh", "dev-bootstrap.cjs", "siada-dock.png", "ConversationDictation.swift"];
  observe(source, false, (file) => {
    if (nativeInputs.includes(file)) {
      log(rebuildHint);
      return false;
    }
    if (!file || /\.(cjs|py)$/.test(file) || file === "package.json") {
      restart = true;
      return true;
    }
    return false;
  });
  if (isWin) {
    const winDictationHelperDir = path.join(source, "dictation-helper-win");
    if (existsSync(winDictationHelperDir)) {
      observe(winDictationHelperDir, false, (file) => {
        if (file === "main.cpp" || file === "build-windows.ps1") {
          log(rebuildHint);
        }
        return false;
      });
    }
  }
  app.on("siada-dev:startup-error", (error) => log(error.stack ?? String(error)));
  log("Started Siada Dev");
  try {
    require(path.join(source, "main.cjs"));
  } catch (error) {
    // Keep watching so saving a fix can relaunch a broken main module.
    app.emit("siada-dev:startup-error", error);
  }
}