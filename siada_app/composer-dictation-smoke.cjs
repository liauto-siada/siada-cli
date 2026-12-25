// Run with Electron. Exercise the overlay, both preloads and the focused composer using synthetic audio.
const assert = require("node:assert/strict");
const { once } = require("node:events");
const { mkdtempSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { pathToFileURL } = require("node:url");
const { app, BrowserWindow, ipcMain, screen, globalShortcut } = require("electron");
const { createDictationController } = require("./dictation.cjs");

const userData = mkdtempSync(path.join(tmpdir(), "siada-composer-test-"));
app.setPath("userData", userData);
process.on("exit", () => rmSync(userData, { recursive: true, force: true }));
app.commandLine.appendSwitch("use-fake-device-for-media-stream");
app.commandLine.appendSwitch("use-fake-ui-for-media-stream");
process.env.SIADA_ASR_DEMO = "1";
process.env.SIADA_DICTATION_POLISH = "0";

async function run() {
  const main = new BrowserWindow({ webPreferences: { preload: path.join(__dirname, "journal-preload.cjs") } });
  await main.loadURL("data:text/html;charset=utf-8," + encodeURIComponent('<textarea id="talk-input">前后</textarea>'));
  const controller = createDictationController({
    BrowserWindow, ipcMain, screen, globalShortcut,
    origin: pathToFileURL(path.join(__dirname, "renderer")).href,
    fixtureRun: true, getMainWindow: () => main,
    systemPreferences: { getMediaAccessStatus: () => "granted" },
  });
  try {
    const overlay = controller.prepareOverlay();
    await once(overlay.webContents, "did-finish-load");
    app.focus({ steal: true });
    main.focus();
    const read = (script) => main.webContents.executeJavaScript(script);
    await read("var field = document.querySelector('textarea'); field.focus(); field.setSelectionRange(1,1)");
    overlay.webContents.send("dictation:shortcut", "down");
    overlay.webContents.send("dictation:shortcut", "up");
    const waitFor = async (fn) => {
      for (let i = 0; i < 150; i++) {
        if (await fn()) return;
        await delay(50);
      }
      throw new Error("Timed out waiting for dictation: " + await overlay.webContents.executeJavaScript(
        "document.documentElement.dataset.state + ' ' + document.querySelector('#status').textContent"));
    };
    await waitFor(() => read("field.value.startsWith('前这是本地演示') && field.value.endsWith('后')"));
    assert.equal(await overlay.webContents.executeJavaScript("document.documentElement.dataset.state"), "recording");
    await delay(320);
    overlay.webContents.send("dictation:shortcut", "down");
    overlay.webContents.send("dictation:shortcut", "up");
    await waitFor(() => overlay.webContents.executeJavaScript("document.documentElement.dataset.state === 'idle'"));
    assert.equal(await read("field.value"), "前这是本地演示的实时语音转录结果。后");
    console.log("Fn partial and final text verified in the focused Electron composer");
  } finally {
    controller.dispose();
  }
}
app.whenReady().then(run).then(() => app.exit(0), (error) => { console.error(error); app.exit(1); });