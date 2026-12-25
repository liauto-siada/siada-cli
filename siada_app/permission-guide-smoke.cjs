const assert = require("node:assert/strict");
const { mkdtempSync, readFileSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { app, BrowserWindow, ipcMain, nativeTheme, protocol, session } = require("electron");
const { createPermissionGuide } = require("./permission-guide.cjs");

const directory = mkdtempSync(path.join(tmpdir(), "siada-permission-smoke-"));
app.setPath("userData", directory);
process.on("exit", () => rmSync(directory, { recursive: true, force: true }));
protocol.registerSchemesAsPrivileged([{ scheme: "siada-permission-test", privileges: {
  standard: true, secure: true, supportFetchAPI: true,
} }]);

async function waitFor(check) {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (await check()) return;
    await delay(25);
  }
  throw new Error("Permission window did not become ready");
}

async function run() {
  const isolated = session.fromPartition("siada-permission-smoke");
  isolated.setPermissionRequestHandler((_contents, _permission, reply) => reply(false));
  isolated.setPermissionCheckHandler(() => false);
  isolated.webRequest.onBeforeRequest(({ url }, reply) => {
    reply({ cancel: !url.startsWith("siada-permission-test://demo/") });
  });
  isolated.protocol.handle("siada-permission-test", (request) => {
    const filename = new URL(request.url).pathname.slice(1);
    const shared = ["assets/dsh-icons.js", "assets/scrollbars.css", "assets/siada-theme.css"].includes(filename);
    if (!shared && !["permission-guide.html", "permission-guide.js", "permission-guide.css",
      "settings.html", "settings.js", "settings.css", "voice-settings.js"].includes(filename)) {
      return new Response(null, { status: 404 });
    }
    const root = shared ? path.join(__dirname, "../siada_ui/public") : path.join(__dirname, "renderer");
    return new Response(readFileSync(path.join(root, filename)), { headers: {
      "Content-Type": filename.endsWith(".js") ? "text/javascript" : filename.endsWith(".css") ? "text/css" : "text/html",
      "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'none'",
    } });
  });
  let status = { accessibility: false, microphone: "not-determined" };
  let nativeRequests = 0;
  const guide = createPermissionGuide({
    BrowserWindow, ipcMain, isolatedSession: isolated, origin: "siada-permission-test://demo",
    readStatus: async () => status, getShortcut: () => "Fn",
    requestAccessibility: async () => { nativeRequests += 1; status = { ...status, accessibility: true }; },
    requestMicrophone: async () => { nativeRequests += 1; status = { ...status, microphone: "granted" }; },
  });
  try {
    const setup = guide.show();
    const window = BrowserWindow.getAllWindows()[0];
    const read = (script) => window.webContents.executeJavaScript(script);
    await waitFor(async () => window.isVisible() && await read("!document.querySelector('#allow-accessibility').disabled"));
    assert.equal(nativeRequests, 0);
    assert.equal(await read("typeof window.siadaPermissionGuide.status"), "function");
    await read("document.querySelector('#skip-accessibility').click()");
    assert.equal(await read("document.querySelector('#accessibility-skipped').hidden"), false);
    await read("document.querySelector('#allow-microphone').click()");
    await waitFor(() => read("!document.querySelector('#continue').hidden && !document.querySelector('#continue').disabled"));
    assert.equal(await read("document.querySelector('#shortcut-preview').hidden"), true);
    await read("document.querySelector('#continue').click()");
    assert.equal(await setup, "ready");
    assert.equal(nativeRequests, 1);
    status = { accessibility: false, microphone: "denied" };
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const retry = guide.show("microphone");
      const retryWindow = BrowserWindow.getAllWindows()[0];
      const retryRead = (script) => retryWindow.webContents.executeJavaScript(script);
      await waitFor(async () => retryWindow.isVisible()
        && await retryRead("document.querySelector('#allow-microphone').textContent === '打开系统设置'"));
      assert.equal(await retryRead("document.querySelector('#accessibility-card').hidden"), true);
      await retryRead("document.querySelector('#skip-microphone').click()");
      assert.equal(await retry, "dismissed");
    }
    assert.equal(nativeRequests, 1);
    const settingsURL = "siada-permission-test://demo/settings.html";
    const settings = new BrowserWindow({ show: false, webPreferences: {
      session: isolated, sandbox: true, contextIsolation: true,
      preload: path.join(__dirname, "settings-preload.cjs"),
    } });
    ipcMain.handle("siada-desktop:settings", () => ({
      models: [], values: {}, groups: [
        { label: "语音转录", fields: [{ key: "dictation.shortcut", label: "唤醒快捷键", kind: "shortcut", help: "Fn" }] },
        { label: "主模型", fields: ["provider", "base_url", "api_key", "model"].map((name) => ({
          key: `llm_config.${name}`, label: name, help: "", kind: "text",
        })) },
      ],
    }));
    ipcMain.handle("siada-desktop:request-voice-permissions", (event) => {
      assert.equal(event.sender, settings.webContents);
      assert.equal(event.senderFrame, event.sender.mainFrame);
      assert.equal(event.senderFrame.url, settingsURL);
      return guide.show();
    });
    const voiceSnapshot = {
      values: { llmSource: "custom", llmModel: "fixture-vision", llmToken: true, asrMode: "local",
        deviceTarget: "auto", driveMode: true },
      runtimeReady: true, connection: "connected", devices: [], speakerStatus: "已关闭",
      permissions: { screen: false, accessibility: true, microphone: false },
    };
    let voiceSaveAttempts = 0;
    ipcMain.handle("siada-desktop:voice-settings", (event, action, changes) => {
      assert.equal(event.sender, settings.webContents);
      assert.equal(event.senderFrame.url, settingsURL);
      if (action === "read") return voiceSnapshot;
      assert.equal(action, "save");
      assert.deepEqual(changes, { llmModel: "updated-vision", llmToken: { clear: true } });
      voiceSaveAttempts += 1;
      if (voiceSaveAttempts === 1) return { error: "测试保存失败" };
      Object.assign(voiceSnapshot.values, { llmModel: changes.llmModel, llmToken: false });
      return voiceSnapshot;
    });
    await settings.loadURL(settingsURL);
    const settingsRead = (script) => settings.webContents.executeJavaScript(script);
    await waitFor(() => settingsRead("Boolean(document.querySelector('#settings-voice-permissions'))"));
    await settingsRead("document.querySelector('#settings-voice-permissions').click()");
    await waitFor(() => BrowserWindow.getAllWindows().some((candidate) => candidate.isVisible()
      && candidate.webContents.getURL() === guide.guideUrl));
    const reopened = BrowserWindow.getAllWindows().find((candidate) => candidate.webContents.getURL() === guide.guideUrl);
    assert.equal(nativeRequests, 1);
    await reopened.webContents.executeJavaScript("window.siadaPermissionGuide.close(); undefined");
    await waitFor(() => settingsRead("!document.querySelector('#settings-voice-permissions').disabled"));
    settings.webContents.send("siada-desktop:open-voice-settings");
    await waitFor(() => settingsRead("document.querySelector('#llmModel')?.value === 'fixture-vision'"));
    assert.equal(await settingsRead("document.querySelector('nav [aria-current]').textContent"), "语音助手");
    assert.equal(await settingsRead("document.querySelector('#llmToken').value"), "");
    await settingsRead(`{
      const model = document.querySelector('#llmModel');
      model.value = 'updated-vision';
      model.dispatchEvent(new Event('input', { bubbles: true }));
      document.querySelector('.voice-settings .clear-secret').click();
    }`);
    await settingsRead("document.querySelector('#settings-save').click()");
    await waitFor(() => settingsRead("document.querySelector('#settings-status').textContent === '测试保存失败'"));
    assert.equal(await settingsRead("document.querySelector('#llmModel').value"), "updated-vision");
    await settingsRead("document.querySelector('#settings-save').click()");
    await waitFor(() => settingsRead("document.querySelector('#settings-status').textContent === '语音助手设置已保存。'"));
    assert.equal(voiceSaveAttempts, 2);
    assert.equal(await settingsRead("document.querySelector('.voice-settings .clear-secret')"), null);
    settings.setSize(580, 450);
    for (const theme of ["light", "dark"]) {
      nativeTheme.themeSource = theme;
      await waitFor(() => settingsRead(`matchMedia('(prefers-color-scheme: ${theme})').matches`));
      assert.equal(await settingsRead(`(() => {
        const main = document.querySelector('main');
        return main.scrollWidth === main.clientWidth
          && getComputedStyle(document.body).backgroundColor !== getComputedStyle(document.body).color;
      })()`), true);
    }
    settings.destroy();
    console.log("Permission guide Electron preload, CSP, skip, consent, and repeated microphone retry verified");
    console.log("Settings permission entry reopens the guide without requesting permissions or starting recording");
    console.log("Unified Voice settings navigation, retained draft, secret clear, and narrow light/dark layout verified");
  } finally { guide.dispose(); }
}

const deadline = setTimeout(() => { console.error("Permission smoke test timed out"); app.exit(1); }, 15_000);
app.whenReady().then(run).then(() => { clearTimeout(deadline); app.exit(0); }, (error) => {
  clearTimeout(deadline);
  console.error(error);
  app.exit(1);
});
