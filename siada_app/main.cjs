const { app, BrowserWindow, clipboard, dialog, globalShortcut, ipcMain, Menu, nativeImage, protocol, screen, session, shell, systemPreferences, Tray } = require("electron");
const { execFile, spawn } = require("node:child_process");
const { createHash, randomUUID } = require("node:crypto");
const { existsSync, readdirSync, readFileSync, rmSync } = require("node:fs");
const { readFile, mkdir, mkdtemp, rm, writeFile } = require("node:fs/promises");
const { homedir, tmpdir } = require("node:os");
const path = require("node:path");
const { promisify } = require("node:util");
const { createDictationController } = require("./dictation.cjs");
const { createJournal, readMarkdownImages } = require("./siada-journal.cjs");
const { createNotchPanel, startNotchNote } = require("./notch-chat.cjs");
const { createDispatcher } = require("./task-dispatch.cjs");
const { listFileApplications } = require("./file-applications.cjs");
const platform = require("./platform.cjs");
const run = promisify(execFile);

const captureTo = process.argv.find((arg) => arg.startsWith("--capture-to="))?.slice(13);
const fixtureRun = Boolean(captureTo && path.isAbsolute(captureTo));
const dev = app.name === "Siada Dev";
if (!dev) {
  const appData = app.getPath("appData");
  let profile = path.join(appData, "Siada");
  if (!fixtureRun && !existsSync(profile) && existsSync(appData)) {
    // Reuse a legacy profile only if it contains the Siada desktop workspace.
    const legacyProfiles = readdirSync(appData, { withFileTypes: true })
      .filter((entry) => entry.isDirectory() && entry.name.endsWith(" Pixel Demo"))
      .map((entry) => path.join(appData, entry.name))
      .filter((directory) => existsSync(path.join(directory, "sidebar-model", "acp-workspace")));
    if (legacyProfiles.length === 1) profile = legacyProfiles[0];
  }
  app.setPath("userData", profile);
  app.setName("Siada");
}
if (fixtureRun) app.setPath("userData", path.join(captureTo, "profile"));
if (platform.isWindows() && !dev && !fixtureRun) {
  if (!app.requestSingleInstanceLock()) {
    app.exit(0);
  }
  app.on("second-instance", () => {
    if (!quitting && window && !window.isDestroyed()) {
      if (window.isMinimized()) window.restore();
      window.show();
      window.focus();
    }
  });
}
const buildInfo = (() => {
  try { return require("./build-info.json"); } catch { return null; }
})();
if (buildInfo) {
  const stamp = buildInfo.commit ? buildInfo.version + " (" + buildInfo.commit + ")" : buildInfo.version;
  app.setAboutPanelOptions({
    applicationVersion: stamp,
    version: buildInfo.branch || "",
    copyright: buildInfo.builtAt ? "构建于 " + buildInfo.builtAt : "",
  });
}

app.commandLine.appendSwitch("disable-background-networking");
const rendererScheme = "siada-pixel";
protocol.registerSchemesAsPrivileged([
  { scheme: rendererScheme, privileges: { standard: true, secure: true, supportFetchAPI: true } },
]);
const origin = `${rendererScheme}://demo`;
const renderer = path.join(__dirname, "renderer");
const mime = {
  ".html": "text/html", ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
  ".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp",
  ".svg": "image/svg+xml", ".woff2": "font/woff2", ".ttf": "font/ttf",
  ".wasm": "application/wasm", ".json": "application/json",
};
let window;
let quitting = false;
let openVoiceSettings;
let voiceSettingsRequested = false;
app.on("open-url", (event, url) => {
  if (!["siada-desktop-settings://voice", "siada-desktop-settings://voice/"].includes(url)) return;
  event.preventDefault();
  if (openVoiceSettings) void openVoiceSettings().catch(console.error);
  else voiceSettingsRequested = true;
});

function protectWindow(target) {
  target.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  target.webContents.on("will-navigate", (event) => event.preventDefault());
  target.webContents.on("console-message", (event) => {
    if (event.level === "error" || event.message.startsWith("[pixel]")) console.error(event.message);
  });
}

async function launch() {
  const liveTest = fixtureRun && process.argv.includes("--verify-live-siada");
  const modelDirectory = fixtureRun
    ? await mkdtemp(path.join(tmpdir(), "siada-desktop-test-"))
    // Existing workspaces and desktop tool settings use this directory.
    : path.join(app.getPath("userData"), "sidebar-model");
  if (fixtureRun) app.once("will-quit", () => { void rm(modelDirectory, { recursive: true, force: true }); });
  let taskWindow;
  let settingsWindow;
  const taskURL = `${origin}/task-progress.html`;
  const settingsURL = `${origin}/settings.html`;
  const quickNoteURL = `${origin}/quick-note.html`;
  let taskWindowExpanded = false;
  function taskWindowBounds(display, current, count) {
    const { x, y, width, height } = display.workArea;
    const nextWidth = Math.min(taskWindowExpanded ? 984 : 288, width - 16);
    const nextHeight = Math.min(taskWindowExpanded ? 725 : 60 + Math.max(1, count) * 187, height - 16);
    const right = current ? current.x + current.width : x + width - 8;
    const bottom = current ? current.y + current.height : y + height - 8;
    return {
      x: Math.min(x + width - nextWidth - 8, Math.max(x + 8, right - nextWidth)),
      y: Math.min(y + height - nextHeight - 8, Math.max(y + 8, bottom - nextHeight)),
      width: nextWidth,
      height: nextHeight,
    };
  }
  function resizeTasks(count) {
    if (!taskWindow || taskWindow.isDestroyed()) return;
    const current = taskWindow.getBounds();
    const next = taskWindowBounds(screen.getDisplayMatching(current), current, count);
    if (next.width !== current.width || next.height !== current.height) taskWindow.setBounds(next);
  }
  function showTasks() {
    if (taskWindow && !taskWindow.isDestroyed()) {
      taskWindow.showInactive();
      return;
    }
    taskWindowExpanded = false;
    const progress = new BrowserWindow({
      ...taskWindowBounds(screen.getDisplayMatching(window.getBounds()), null, dispatcher.snapshot().length),
      frame: false, transparent: true, hasShadow: false, resizable: false, fullscreenable: false,
      acceptFirstMouse: true, skipTaskbar: true, show: false,
      webPreferences: {
        session: isolated, sandbox: true, contextIsolation: true,
        preload: path.join(__dirname, "task-window-preload.cjs"),
      },
    });
    taskWindow = progress;
    protectWindow(progress);
    progress.setAlwaysOnTop(true, "floating");
    progress.once("closed", () => { if (taskWindow === progress) taskWindow = null; });
    progress.loadURL(taskURL).then(() => {
      if (!progress.isDestroyed()) progress.showInactive();
    }).catch(() => { if (!progress.isDestroyed()) progress.destroy(); });
  }
  const taskDirectory = path.join(liveTest ? captureTo : fixtureRun ? modelDirectory : app.getPath("userData"), "siada-tasks");
  const dispatcher = createDispatcher(taskDirectory, (jobs, starting) => {
    if (starting) showTasks();
    resizeTasks(jobs.length);
    if (taskWindow?.webContents.getURL() === taskURL) taskWindow.webContents.send("pixel-tasks:update", jobs);
  }, { fixture: fixtureRun && !liveTest, liveTest });
  ipcMain.handle("pixel-tasks:list", (event) => {
    if (event.sender !== taskWindow?.webContents || event.senderFrame !== event.sender.mainFrame ||
        event.senderFrame?.url !== taskURL) throw new Error("任务窗口不可用");
    return dispatcher.snapshot();
  });
  ipcMain.on("pixel-tasks:window", (event, action) => {
    if (event.sender !== taskWindow?.webContents || event.senderFrame !== event.sender.mainFrame ||
        event.senderFrame?.url !== taskURL) return;
    if (action === "close") taskWindow.close();
    if (action === "expand" || action === "collapse") {
      taskWindowExpanded = action === "expand";
      resizeTasks(dispatcher.snapshot().length);
    }
  });

  let pageOrigin;
  function isMainFrame(event) {
    if (!pageOrigin || event.sender !== window?.webContents || event.senderFrame !== event.sender.mainFrame) return false;
    const url = new URL(event.senderFrame.url);
    return url.origin === pageOrigin && url.pathname === "/";
  }
  const acpDirectory = path.join(modelDirectory, "acp-workspace");
  await mkdir(acpDirectory, { recursive: true, mode: 0o700 });
  const acpCommand = process.env.SIADA_APP_ACP_COMMAND;
  if (acpCommand && !path.isAbsolute(acpCommand)) throw new Error("SIADA_APP_ACP_COMMAND 必须是可执行文件的绝对路径");
  const fixtureOrigin = fixtureRun ? process.env.SIADA_APP_JOURNAL_FIXTURE_ORIGIN : undefined;
  const journal = createJournal({ command: acpCommand, fixtureOrigin });
  const clientId = createHash("sha256").update(fixtureRun ? modelDirectory : app.getPath("userData"))
    .update("\0window:main").digest("hex");
  ipcMain.handle("siada-desktop:markdown-images", (event, documentPath, refs) => {
    if (!isMainFrame(event)) throw new Error("导入页面不可用");
    return readMarkdownImages(documentPath, refs);
  });
  ipcMain.handle("siada-desktop:conversation", (event) => {
    if (!isMainFrame(event)) throw new Error("Siada 对话页面不可用");
    const agentDesktopCommand = platform.resolveAgentDesktopCommand(process.resourcesPath);
    const hasAgentDesktop = !platform.isWindows() || existsSync(agentDesktopCommand);
    const mcpServers = (!fixtureRun && hasAgentDesktop) ? [{
      name: "siada-desktop",
      command: agentDesktopCommand,
      args: ["mcp"],
      env: [{ name: "AGENT_DESKTOP_HOME", value: path.join(modelDirectory, "agent-desktop") }],
    }] : [];
    return {
      workspace: acpDirectory, clientName: "siada-desktop",
      promptTimeouts: { idle: 3 * 60_000, tool: 11 * 60_000, cancel: 1500 },
      clientId,
      mcpServers,
    };
  });
  const tour = require("./onboarding.cjs")(app.getPath("userData"),
    dev && process.env.SIADA_FORCE_ONBOARDING === "1");
  ipcMain.handle("siada-desktop:onboarding", (event, state) => {
    if (!isMainFrame(event) || (fixtureRun && !process.argv.includes("--verify-local"))) return null;
    return tour("local", state);
  });
  let settingsSave;
  const settingsAbort = new AbortController();
  app.once("before-quit", () => settingsAbort.abort());
  async function readDictationShortcut() {
    const command = platform.resolveCliCommand({ acpCommand });
    const spec = platform.buildCliExecSpec(command, ["--desktop-account", "dictation-shortcut"]);
    const { stdout } = await run(spec.file, spec.args, {
      ...spec.options, signal: settingsAbort.signal, timeout: 15_000, maxBuffer: 16 * 1024,
    });
    return JSON.parse(stdout);
  }

  let appIcon;
  if (platform.isWindows()) {
    try {
      appIcon = nativeImage.createFromBuffer(readFileSync(path.join(__dirname, "siada-dock.png")));
    } catch {
      appIcon = undefined;
    }
  }
  let settingsLoading;
  async function showSettings(voice = false) {
    const existing = settingsWindow;
    if (existing && !existing.isDestroyed()) {
      await settingsLoading;
      if (!existing.isDestroyed()) {
        if (voice) existing.webContents.send("siada-desktop:open-voice-settings");
        existing.show();
        existing.focus();
        return;
      }
    }
    const target = new BrowserWindow({
      title: "Siada 设置", width: 880, height: 680, minWidth: 580, minHeight: 450, show: false,
      ...(platform.isWindows() ? {
        autoHideMenuBar: true,
        ...(appIcon && !appIcon.isEmpty() ? { icon: appIcon } : {}),
      } : {}),
      webPreferences: {
        session: isolated, sandbox: true, contextIsolation: true, spellcheck: false,
        preload: path.join(__dirname, "settings-preload.cjs"),
      },
    });
    settingsWindow = target;
    protectWindow(target);
    target.once("closed", () => { settingsWindow = undefined; });
    try {
      settingsLoading = target.loadURL(settingsURL);
      await settingsLoading;
      if (!target.isDestroyed()) {
        if (voice) target.webContents.send("siada-desktop:open-voice-settings");
        target.show();
        target.focus();
      }
    } catch (error) {
      if (!target.isDestroyed()) target.destroy();
      throw error;
    } finally {
      settingsLoading = undefined;
    }
  }

  function isSettingsFrame(event) {
    return event.sender === settingsWindow?.webContents && event.senderFrame === event.sender.mainFrame &&
      event.senderFrame?.url === settingsURL;
  }

  ipcMain.handle("siada-desktop:settings", async (event, action, changes) => {
    if (!isSettingsFrame(event) || !["read", "save"].includes(action)) {
      throw new Error("Siada 设置窗口不可用。");
    }
    const writes = action === "save";
    if (writes && settingsSave) return { error: "请等待当前操作完成后重试。" };
    const request = (async () => {
      const input = writes ? JSON.stringify(changes) : "";
      if (Buffer.byteLength(input ?? "") > 262_144) return { error: "提交的设置内容过长。" };
      let binding;
      if (action === "save" && changes && Object.hasOwn(changes, "dictation.shortcut")) {
        try { binding = dictationController.prepareShortcut(changes["dictation.shortcut"]); }
        catch (error) { return { error: error.message }; }
      }
      const command = platform.resolveCliCommand({ acpCommand });
      const spec = platform.buildCliExecSpec(command, ["--desktop-account", `settings-${action}`]);
      const childRequest = run(spec.file, spec.args, {
        ...spec.options, signal: settingsAbort.signal, timeout: 15_000,
        maxBuffer: 512 * 1024,
        ...(fixtureRun ? { env: platform.buildFixtureHomeEnv(process.env, path.join(captureTo, "settings-home")) } : {}),
      });
      // Sensitive values travel over stdin and never appear in the command line.
      childRequest.child.stdin?.on("error", () => {});
      childRequest.child.stdin?.end(input);
      try {
        const { stdout } = await childRequest;
        const result = JSON.parse(stdout);
        if (result.saved === true) binding?.commit();
        else binding?.cancel();
        if (action === "read" && !result.error) {
          result.dictationPolishEnabled = dictationController.getSettings().polishEnabled;
        }
        return result;
      } catch (error) {
        binding?.cancel();
        throw error;
      }
    })();
    if (writes) settingsSave = request;
    try {
      return await request;
    } catch (error) {
      const operation = `settings-${action}`;
      if (error.code === 2 && error.stderr?.includes(`invalid choice: '${operation}'`)) {
        return { error: "当前 Siada CLI 版本不支持设置表单。请更新 Siada CLI 后重试。" };
      }
      return { error: action === "save" ? "无法保存 Siada 设置，请重试。" : "无法读取 Siada 设置，请重试。" };
    } finally {
      if (settingsSave === request) settingsSave = undefined;
    }
  });

  ipcMain.handle("siada-desktop:open-settings", (event) => {
    if (!isMainFrame(event)) throw new Error("Siada 设置窗口不可用。");
    return showSettings();
  });
  ipcMain.handle("siada-desktop:copy-code", (event, text) => {
    if (!isMainFrame(event) || typeof text !== "string" || text.length > 1_000_000) {
      throw new Error("无法复制代码");
    }
    clipboard.writeText(text);
  });
  ipcMain.handle("siada-desktop:choose-workspace", async (event) => {
    if (!isMainFrame(event)) throw new Error("Siada 对话页面不可用");
    const result = await dialog.showOpenDialog(window, {
      title: "选择工作区",
      buttonLabel: "选择",
      properties: ["openDirectory"],
    });
    return result.canceled ? null : result.filePaths[0];
  });

  let attachmentPreviewRoot;
  let attachmentPreviewFile;
  let preparingAttachmentPreview = false;
  if (platform.isWindows() && !fixtureRun) {
    try {
      const stalePrefix = "siada-attachment-preview-";
      const tempRoot = tmpdir();
      for (const entry of readdirSync(tempRoot, { withFileTypes: true })) {
        if (entry.isDirectory() && entry.name.startsWith(stalePrefix)) {
          try { rmSync(path.join(tempRoot, entry.name), { recursive: true, force: true }); } catch {}
        }
      }
    } catch {}
  }
  app.once("will-quit", () => {
    if (attachmentPreviewRoot) {
      if (platform.isWindows()) {
        try {
          for (const entry of readdirSync(attachmentPreviewRoot)) {
            try { rmSync(path.join(attachmentPreviewRoot, entry), { recursive: true, force: true }); } catch {}
          }
          rmSync(attachmentPreviewRoot, { recursive: true, force: true });
        } catch {}
      } else {
        try { rmSync(attachmentPreviewRoot, { recursive: true, force: true }); }
        catch (error) { console.error("Unable to remove the attachment preview:", error.message); }
      }
    }
  });
  ipcMain.handle("siada-desktop:preview-attachment", async (event, name, bytes, thumbnail = false) => {
    if ((!platform.isMac() && !platform.isWindows()) || !isMainFrame(event)
        || typeof name !== "string" || name.length > 255 || /[\\/\x00-\x1f\x7f]/.test(name)
        || !/\.(pdf|docx|xlsx|pptx)$/i.test(name)
        || !(bytes instanceof ArrayBuffer) || !bytes.byteLength || bytes.byteLength > 12 * 1024 * 1024) {
      throw new Error("无法打开附件预览。");
    }
    if (thumbnail === true) {
      const directory = await mkdtemp(path.join(tmpdir(), "siada-attachment-thumb-"));
      try {
        const file = path.join(directory, `attachment${path.extname(name).toLowerCase()}`);
        await writeFile(file, Buffer.from(bytes), { mode: 0o600 });
        const picture = await nativeImage.createThumbnailFromPath(file, { width: 560, height: 480 });
        return picture.isEmpty() ? null : picture.toDataURL();
      } finally {
        await rm(directory, { recursive: true, force: true, maxRetries: 3, retryDelay: 50 }).catch(() => {});
      }
    }
    if (preparingAttachmentPreview) return;
    preparingAttachmentPreview = true;
    try {
      attachmentPreviewRoot ??= await mkdtemp(path.join(tmpdir(), "siada-attachment-preview-"));
      const ext = path.extname(name).toLowerCase();
      if (platform.isMac()) {
        window.closeFilePreview();
        if (attachmentPreviewFile) await rm(attachmentPreviewFile, { force: true });
        attachmentPreviewFile = path.join(attachmentPreviewRoot, `attachment${ext}`);
        await writeFile(attachmentPreviewFile, Buffer.from(bytes), { mode: 0o600 });
        if (isMainFrame(event)) window.previewFile(attachmentPreviewFile, name);
      } else {
        try {
          for (const entry of readdirSync(attachmentPreviewRoot)) {
            await rm(path.join(attachmentPreviewRoot, entry), { recursive: true, force: true }).catch(() => {});
          }
        } catch {}
        const previewDir = path.join(attachmentPreviewRoot, randomUUID());
        await mkdir(previewDir, { recursive: true });
        const rawStem = path.basename(name, path.extname(name))
          .replace(/[<>:"|?*]/g, "_")
          .replace(/[. ]+$/g, "");
        const safeStem = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?=[ .]|$)/i.test(rawStem)
          ? `_${rawStem}`
          : (rawStem || "attachment");
        const maxStemLen = Math.max(8, 220 - previewDir.length - ext.length);
        const safeName = `${safeStem.slice(0, maxStemLen)}${ext}`;
        const previewPath = path.join(previewDir, safeName);
        await writeFile(previewPath, Buffer.from(bytes), { mode: 0o600 });
        if (isMainFrame(event)) {
          const error = await shell.openPath(previewPath);
          if (error) throw new Error("系统无法打开该附件。");
        }
      }
    } finally {
      preparingAttachmentPreview = false;
    }
  });
  ipcMain.handle("siada-desktop:file-action", async (event, reference, action, anchor) => {
    if (!isMainFrame(event) || !["open", "menu"].includes(action)
        || typeof reference !== "string" || reference.length > 16384) {
      throw new Error("无法打开文件。");
    }
    const target = new URL(reference, pageOrigin);
    if (target.origin !== pageOrigin || target.pathname !== "/api/acp/file-preview"
        || target.searchParams.get("clientId") !== clientId) throw new Error("无效的文件链接。");
    target.pathname = "/api/acp/file-location";
    const response = await pageSession.fetch(target.href, { credentials: "include", redirect: "error",
      signal: AbortSignal.timeout(5000) });
    const result = await response.json();
    if (!response.ok) throw new Error(result.message || "无法读取文件位置。");
    const file = result.path;
    if (typeof file !== "string" || !path.isAbsolute(file)) throw new Error("无效的文件位置。");
    async function openDefault() {
      const error = await shell.openPath(file);
      if (error) throw new Error("系统无法打开该文件。");
    }
    if (action === "open") return openDefault();

    const apps = platform.isMac() ? await listFileApplications(file) : [];
    const items = apps.map((application) => {
      const icon = application.icon && nativeImage.createFromBuffer(
        Buffer.from(application.icon.data, "base64"), { scaleFactor: application.icon.scaleFactor });
      return {
        label: `${application.name}${application.primary ? "（默认）" : ""}`,
        ...(icon && !icon.isEmpty() ? { icon } : {}),
        click: () => run("/usr/bin/open", ["-a", application.path, file]).catch(showOpenError),
      };
    });
    function showOpenError() {
      if (!window.isDestroyed()) void dialog.showMessageBox(window, {
        type: "error", message: "无法打开文件", detail: path.basename(file),
      });
    }
    const menu = Menu.buildFromTemplate([
      ...(items.length ? items : [{ label: "使用默认应用打开", click: () => openDefault().catch(showOpenError) }]),
      { type: "separator" },
      { label: "显示文件位置", click: () => shell.showItemInFolder(file) },
    ]);
    if (window.isDestroyed()) return;
    const [width, height] = window.getContentSize();
    const position = Number.isInteger(anchor?.x) && Number.isInteger(anchor?.y)
      ? { x: Math.max(0, Math.min(anchor.x, width)), y: Math.max(0, Math.min(anchor.y, height)) } : {};
    menu.popup({ window, ...position });
  });

  function cancelDictation() {
    dictationController?.cancelInline();
  }
  ipcMain.handle("siada-desktop:dictation", (event, action) => {
    if (!isMainFrame(event)) throw new Error("Siada 语音输入不可用");
    if (action === "cancel") return dictationController.cancelInline();
    if (action === "finish") return dictationController.finishInline();
    const { hash } = new URL(event.senderFrame.url);
    if (action !== "start" || !(/^#talk(?:\/|$)/.test(hash) || hash === "#journal") || !window.isVisible()) {
      throw new Error("请在对话或随手记输入框中开始录音。");
    }
    return dictationController.startInline();
  });

  const isolated = session.fromPartition(rendererScheme);
  const dictationController = createDictationController({
    BrowserWindow,
    Menu,
    clipboard,
    dialog,
    globalShortcut,
    ipcMain,
    screen,
    shell,
    systemPreferences,
    isolatedSession: isolated,
    origin,
    helperPath: platform.resolveDictationHelperPath(process.resourcesPath),
    swiftSourcePath: path.join(__dirname, "dictation-helper", "main.swift"),
    relaunchApp: () => {
      app.relaunch();
      app.exit(0);
    },
    userDataDir: app.getPath("userData"),
    getPageOrigin: () => pageOrigin,
    getMainWindow: () => window,
    startNoteDictation: async () => (await embeddedNotch)?.startDictation(),
    openQuickNote,
    saveQuickNote: (requestId, text) => saveNotchNote(requestId, text),
    openVoiceSettings: () => showSettings(true),
    fixtureRun,
    isQuitting: () => quitting,
  });
  ipcMain.handle("siada-desktop:request-voice-permissions", (event) => {
    if (event.sender !== settingsWindow?.webContents || event.senderFrame !== event.sender.mainFrame
      || event.senderFrame?.url !== settingsURL) throw new Error("Siada 设置窗口不可用。");
    return dictationController.enableAccessibility();
  });
  let voiceSettingsRequest;
  ipcMain.handle("siada-desktop:voice-settings", async (event, action, changes) => {
    if (event.sender !== settingsWindow?.webContents || event.senderFrame !== event.sender.mainFrame
      || event.senderFrame?.url !== settingsURL) throw new Error("Siada 设置窗口不可用。");
    if (voiceSettingsRequest) return { error: "请等待当前语音助手设置操作完成。" };
    const request = dictationController.voiceSettings({ action, changes });
    voiceSettingsRequest = request;
    try { return await request; }
    catch (error) { return { error: error.message }; }
    finally { voiceSettingsRequest = undefined; }
  });
  app.once("will-quit", () => dictationController.dispose());
  ipcMain.handle("siada-desktop:voice-assistant", (event, action) => {
    if (!isMainFrame(event) || !["state", "settings", "listen", "pause", "quit"].includes(action)) {
      throw new Error("Siada 语音助手设置不可用");
    }
    return dictationController.controlVoiceAssistant(action);
  });
  ipcMain.handle("siada-desktop:dictation-settings", (event) => {
    if (!isMainFrame(event)) throw new Error("实时转录设置不可用");
    return dictationController.getSettings();
  });
  ipcMain.handle("siada-desktop:update-dictation-settings", (event, patch) => {
    if (!(isMainFrame(event) || isSettingsFrame(event)) || !patch || typeof patch !== "object") {
      throw new Error("无法保存实时转录设置");
    }
    return dictationController.updateSettings(patch);
  });
  isolated.setPermissionRequestHandler((senderContents, permission, reply, details) => {
    const audioOnly = permission === "media"
      && dictationController.isDictationContents(senderContents, details?.requestingUrl)
      && details?.mediaTypes?.length === 1 && details.mediaTypes[0] === "audio";
    const copyAllowed = permission === "clipboard-sanitized-write"
      && dictationController.isDictationContents(senderContents, details?.requestingUrl);
    reply(audioOnly || copyAllowed);
  });
  isolated.setPermissionCheckHandler(dictationController.checkMediaPermission);
  isolated.webRequest.onBeforeRequest((request, reply) => {
    let target;
    try { target = new URL(request.url); } catch {
      reply({ cancel: true });
      return;
    }
    if (target.protocol === `${rendererScheme}:` && target.host === "demo") {
      const allowedMainFrame = [taskURL, settingsURL, quickNoteURL, dictationController.permissionGuideUrl].includes(request.url)
        || request.url.split("?")[0] === dictationController.dictationBaseUrl;
      reply({ cancel: request.resourceType === "mainFrame" && !allowedMainFrame });
      return;
    }
    const allowedExternal = dictationController.isAllowedStreamOrigin(target.origin)
      || target.protocol === "data:"
      || target.protocol === "blob:";
    reply({ cancel: !allowedExternal });
  });
  isolated.protocol.handle(rendererScheme, async (request) => {
    const url = new URL(request.url);
    const relative = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
    const file = path.resolve(renderer, decodeURIComponent(relative));
    if (url.host !== "demo" || !file.startsWith(`${renderer}${path.sep}`)) {
      return new Response(null, { status: 404 });
    }
    const body = await readFile(file).catch(() => (
      ["assets/dsh-icons.js", "assets/scrollbars.css", "assets/siada-theme.css"].includes(relative)
        ? readFile(path.join(__dirname, "../siada_ui/public", relative)).catch(() => null)
        : null
    ));
    return body ? new Response(body, { headers: {
      "Content-Type": mime[path.extname(file)] ?? "application/octet-stream",
      ...(dev ? { "Cache-Control": "no-store" } : {}),
      "Content-Security-Policy": `default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; worker-src 'self' blob:; media-src 'self' blob:; connect-src ${dictationController.getConnectSrcDirective()}; frame-src 'self'`,
    } }) : new Response(null, { status: 404 });
  });
  const pageSession = session.fromPartition(fixtureRun ? "siada-page-test" : "persist:siada-journal");
  pageSession.setPermissionRequestHandler((_contents, _name, reply) => reply(false));
  pageSession.setPermissionCheckHandler(() => false);
  pageSession.webRequest.onBeforeRequest(({ url }, reply) => {
    const target = new URL(url);
    const acpSocket = target.protocol === "ws:" && target.pathname === "/api/acp" &&
      `http://${target.host}` === pageOrigin;
    reply({ cancel: target.origin !== pageOrigin && !acpSocket && target.protocol !== "data:" });
  });
  window = new BrowserWindow({
    title: app.name, width: 1248, height: 840, minWidth: 822, minHeight: 560,
    ...platform.mainWindowChromeOptions(),
    ...(appIcon && !appIcon.isEmpty() ? { icon: appIcon } : {}),
    webPreferences: {
      session: pageSession, contextIsolation: true, sandbox: true, spellcheck: false,
      preload: path.join(__dirname, "journal-preload.bundle.cjs"),
    },
  });
  const contents = window.webContents;
  window.on("hide", cancelDictation);
  contents.on("destroyed", cancelDictation);
  contents.on("render-process-gone", cancelDictation);
  contents.on("did-start-navigation", (_event, _url, inPlace, mainFrame) => {
    if (mainFrame && !inPlace) cancelDictation();
  });
  function isPage(url) {
    const target = new URL(url);
    return target.origin === pageOrigin && target.pathname === "/";
  }
  for (const eventName of ["will-navigate", "will-redirect"]) {
    contents.on(eventName, (event, url) => { if (!isPage(url)) event.preventDefault(); });
  }
  contents.setWindowOpenHandler(({ url }) => {
    const target = new URL(url);
    if (isPage(url)) void contents.loadURL(url).catch(console.error);
    else if (target.origin === pageOrigin && target.pathname.startsWith("/api/")) contents.downloadURL(url);
    return { action: "deny" };
  });
  function connectingPageURL() {
    return "data:text/html;charset=utf-8," + encodeURIComponent(
      "<meta charset=utf-8><title>Siada</title><style>" +
      "html,body{margin:0;height:100%;color-scheme:light dark;background:#f7f9f8;color:#1f2924;" +
      "font:15px/1.6 system-ui,-apple-system,'Segoe UI',sans-serif}" +
      "@media(prefers-color-scheme:dark){html,body{background:#171b19;color:#edf2ef}.sub{color:#9aa8a0}.ring{border-color:rgba(255,255,255,.14);border-top-color:#6bc49c}}" +
      "main{height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;padding:32px;box-sizing:border-box;text-align:center}" +
      ".ring{width:28px;height:28px;border-radius:50%;border:2.5px solid rgba(31,41,36,.14);border-top-color:#2a7d5c;animation:spin .8s linear infinite}" +
      "@keyframes spin{to{transform:rotate(360deg)}}" +
      "h1{margin:0;font-size:18px;font-weight:600;letter-spacing:-.01em}" +
      ".sub{margin:0;font-size:13px;color:#5d6b64}" +
      "</style><main role='status' aria-live='polite'>" +
      "<div class='ring' aria-hidden='true'></div>" +
      "<h1>正在连接 Siada 本地服务…</h1>" +
      "<p class='sub'>首次启动会自动初始化后台服务，请稍候。</p>" +
      "</main>",
    );
  }
  async function loadMainPage() {
    const currentURL = contents.getURL() || "about:blank";
    const onAppPage = isPage(currentURL);
    const hash = onAppPage ? new URL(currentURL).hash : "#journal";
    if (!fixtureRun && !onAppPage) {
      void contents.loadURL(connectingPageURL()).catch(() => {});
    }
    try {
      const previousOrigin = pageOrigin;
      pageOrigin = await journal.serviceOrigin();
      if (previousOrigin && previousOrigin !== pageOrigin) dictationController.refreshOverlayConnection();
      if (!fixtureRun) {
        const url = `${pageOrigin}/api/acp`;
        const name = "siada_acp_owner";
        if (!(await pageSession.cookies.get({ url, name })).length) {
          const [old] = await session.fromPartition("persist:siada-acp").cookies.get({ url, name });
          if (old) await pageSession.cookies.set({
            url, name, value: old.value, path: "/api/acp", httpOnly: true,
            sameSite: "strict", expirationDate: old.expirationDate,
          });
        }
      }
      const pageURL = `${pageOrigin}/${hash}`;
      // Loading the same URL with a fragment can keep the old document.
      if (contents.getURL() === pageURL) contents.reloadIgnoringCache();
      else await contents.loadURL(pageURL);
    } catch (error) {
      if (fixtureRun) throw error;
      console.error("Unable to open Siada:", error.message);
      await contents.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(
        "<meta charset=utf-8><title>Siada</title><style>html{color-scheme:light dark;background:Canvas;color:CanvasText}</style>" +
        "<main style='padding:60px;font:16px system-ui'>" +
        `<h1>暂时无法连接 Siada</h1><p>确认本地 Siada 服务已启动后，按 ${platform.reloadShortcutLabel()} 重试。</p></main>`,
      ));
    }
  }
  if (!fixtureRun) {
    app.on("activate", () => {
      if (!quitting && !window.isDestroyed()) window.show();
    });
    window.on("close", (event) => {
      if (quitting) return;
      event.preventDefault();
      if (!window.isFullScreen()) {
        window.hide();
        return;
      }
      window.once("leave-full-screen", () => setImmediate(() => {
        if (!quitting && !window.isDestroyed() && !window.isFullScreen()) window.hide();
      }));
      window.setFullScreen(false);
    });
  }

  async function saveNotchNote(requestId, text) {
    if (quitting || (fixtureRun && !fixtureOrigin)) throw new Error("Journal is unavailable");
    await journal.saveQuickNote(requestId, text);
    if (!window.isDestroyed()) window.webContents.send("siada-note:captured");
  }

  const notchBundle = path.join(process.resourcesPath, "../Helpers/NotchNotes.app");
  let embeddedNotch;
  function showSiadaFromNote() {
    if (quitting || window.isDestroyed()) return false;
    if (window.isMinimized()) window.restore();
    window.show();
    app.focus({ steal: true });
    window.focus();
    return true;
  }

  function prepareEmbeddedNotch() {
    if (platform.isWindows()) {
      embeddedNotch ??= Promise.resolve().then(() => {
        if (quitting) throw new Error("Siada is quitting");
        const { createQuickNoteWindow } = require("./quick-note-window.cjs");
        const panel = createQuickNoteWindow({
          BrowserWindow,
          ipcMain,
          screen,
          isolatedSession: isolated,
          origin,
          userDataDir: app.getPath("userData"),
          saveNote: saveNotchNote,
          toggleDictation: () => dictationController.toggle(),
          openSiada: showSiadaFromNote,
          protectWindow,
          isQuitting: () => quitting,
        });
        app.once("before-quit", () => (panel.dispose ? panel.dispose() : panel.stop()));
        return panel;
      }).catch((error) => {
        embeddedNotch = undefined;
        throw error;
      });
      return embeddedNotch;
    }
    embeddedNotch ??= startNotchNote(
      saveNotchNote, () => dictationController.toggle(), showSiadaFromNote,
    ).then(async (bridge) => {
      if (quitting) {
        await bridge.close();
        throw new Error("Siada is quitting");
      }
      const panel = createNotchPanel(notchBundle, bridge.socketPath);
      app.once("will-quit", () => {
        panel.stop();
        void bridge.close().catch(console.error);
      });
      return panel;
    }).catch((error) => {
      embeddedNotch = undefined;
      throw error;
    });
    return embeddedNotch;
  }
  async function openQuickNote(origin = dictationController.quickNoteOrigin()) {
    if (fixtureRun || quitting) return;
    try {
      const panel = await prepareEmbeddedNotch();
      await panel.open(origin);
    } catch (error) {
      console.error("Unable to open the embedded note panel:", error.message);
      if (!quitting) dialog.showErrorBox("无法打开悬浮便签", "请重新启动 Siada 后重试。");
    }
  }
  const dictationShortcutReady = (!fixtureRun && (platform.isMac() || platform.isWindows()))
    ? readDictationShortcut()
      .then(({ shortcut }) => { dictationController.prepareShortcut(shortcut)?.commit(); })
      .catch(() => {
        console.warn(`Unable to load the configured dictation shortcut. Using ${platform.defaultDictationShortcut()}.`);
      })
    : Promise.resolve();
  async function voiceAction(action) {
    try {
      const result = await dictationController.controlVoiceAssistant(action);
      if (result?.error) dialog.showErrorBox("Siada 语音助手", result.error);
    } catch (error) {
      dialog.showErrorBox("Siada 语音助手", error.message);
    }
  }

  function buildApplicationMenu() {
    const viewSubmenu = [
      { id: "reload-main", label: "重新加载", accelerator: "CommandOrControl+R", click: () => void loadMainPage().catch(console.error) },
      { id: "notch-note", label: "打开悬浮便签", accelerator: "CommandOrControl+S",
        click: () => void openQuickNote() },
      ...(platform.supportsGhosttyTaskDispatch() ? [{ label: "Siada 任务进度", click: showTasks }] : []),
      { type: "separator" },
      { label: "开始/停止语音转录", click: () => dictationController.toggle() },
      ...(platform.isMac() ? [{ label: "Siada 语音助手", submenu: [
        { label: "语音助手设置…", click: () => void voiceAction("settings") },
        { label: "开始监听", click: () => void voiceAction("listen") },
        { label: "暂停监听", click: () => void voiceAction("pause") },
        { label: "退出语音助手", click: () => void voiceAction("quit") },
      ] }] : []),
      { label: "悬浮条位置", submenu: [
        { label: "左侧", type: "radio", checked: dictationController.getDockEdge() === "left", click: () => dictationController.setDockEdge("left") },
        { label: "下侧", type: "radio", checked: dictationController.getDockEdge() === "bottom", click: () => dictationController.setDockEdge("bottom") },
        { label: "右侧", type: "radio", checked: dictationController.getDockEdge() === "right", click: () => dictationController.setDockEdge("right") },
      ] },
      { label: "复制上次转录结果", click: () => dictationController.copyLast() },
    ];
    const openSettingsItem = {
      label: "设置…", accelerator: "CommandOrControl+,", click: () => void showSettings().catch(() => {
        dialog.showErrorBox("无法打开 Siada 设置", "请重新启动 Siada 后重试。");
      }),
    };
    if (platform.isWindows()) {
      const aboutDetail = buildInfo
        ? [
          `版本：${buildInfo.version}${buildInfo.commit ? ` (${buildInfo.commit})` : ""}`,
          buildInfo.branch ? `分支：${buildInfo.branch}` : "",
          buildInfo.builtAt ? `构建于：${buildInfo.builtAt}` : "",
        ].filter(Boolean).join("\n")
        : `版本：${app.getVersion()}`;
      return Menu.buildFromTemplate([
        { label: "文件", submenu: [
          openSettingsItem,
          { type: "separator" },
          { label: "退出 Siada", accelerator: "CommandOrControl+Q", click: () => { quitting = true; app.quit(); } },
        ] },
        { label: "编辑", role: "editMenu" },
        { label: "视图", submenu: viewSubmenu },
        { label: "帮助", submenu: [
          { label: "关于 Siada", click: () => {
            if (!window.isDestroyed()) void dialog.showMessageBox(window, {
              type: "info", title: "关于 Siada", message: app.name, detail: aboutDetail,
            });
          } },
        ] },
      ]);
    }
    return Menu.buildFromTemplate([
      { label: app.name, submenu: [
        { role: "about" },
        openSettingsItem,
        { type: "separator" },
        { role: "services" },
        { type: "separator" },
        { role: "hide" },
        { role: "hideOthers" },
        { role: "unhide" },
        { type: "separator" },
        { role: "quit" },
      ] },
      { role: "editMenu" },
      { label: "View", submenu: viewSubmenu },
      { role: "windowMenu" },
    ]);
  }
  let windowsTray = null;
  function createWindowsTray() {
    if (!platform.isWindows() || fixtureRun) return null;
    const trayIcon = appIcon && !appIcon.isEmpty() ? appIcon.resize({ width: 16, height: 16 }) : nativeImage.createEmpty();
    const tray = new Tray(trayIcon);
    tray.setToolTip(app.name);
    const showMainWindow = () => {
      if (!quitting && !window.isDestroyed()) {
        if (window.isMinimized()) window.restore();
        window.show();
        window.focus();
      }
    };
    const aboutDetail = buildInfo
      ? [
        `版本：${buildInfo.version}${buildInfo.commit ? ` (${buildInfo.commit})` : ""}`,
        buildInfo.branch ? `分支：${buildInfo.branch}` : "",
        buildInfo.builtAt ? `构建于：${buildInfo.builtAt}` : "",
      ].filter(Boolean).join("\n")
      : `版本：${app.getVersion()}`;
    const buildTrayMenu = () => Menu.buildFromTemplate([
      { label: "打开 Siada", click: showMainWindow },
      { label: "重新加载（Ctrl+R）", click: () => void loadMainPage().catch(console.error) },
      { label: "打开悬浮便签（Ctrl+S）", click: () => void openQuickNote() },
      { type: "separator" },
      { label: "开始/停止语音转录", click: () => dictationController.toggle() },
      { label: "悬浮条位置", submenu: [
        { label: "左侧", type: "radio", checked: dictationController.getDockEdge() === "left", click: () => { dictationController.setDockEdge("left"); tray.setContextMenu(buildTrayMenu()); } },
        { label: "下侧", type: "radio", checked: dictationController.getDockEdge() === "bottom", click: () => { dictationController.setDockEdge("bottom"); tray.setContextMenu(buildTrayMenu()); } },
        { label: "右侧", type: "radio", checked: dictationController.getDockEdge() === "right", click: () => { dictationController.setDockEdge("right"); tray.setContextMenu(buildTrayMenu()); } },
      ] },
      { label: "复制上次转录结果", click: () => dictationController.copyLast() },
      { type: "separator" },
      { label: "设置…（Ctrl+,）", click: () => void showSettings().catch(() => {
        dialog.showErrorBox("无法打开 Siada 设置", "请重新启动 Siada 后重试。");
      }) },
      { label: "关于 Siada", click: () => {
        showMainWindow();
        if (!window.isDestroyed()) void dialog.showMessageBox(window, {
          type: "info", title: "关于 Siada", message: app.name, detail: aboutDetail,
        });
      } },
      { type: "separator" },
      { label: "退出 Siada（Ctrl+Q）", click: () => { quitting = true; app.quit(); } },
    ]);
    tray.on("click", showMainWindow);
    tray.on("right-click", () => tray.setContextMenu(buildTrayMenu()));
    tray.setContextMenu(buildTrayMenu());
    app.once("will-quit", () => {
      if (!tray.isDestroyed()) tray.destroy();
      windowsTray = null;
    });
    return tray;
  }
  Menu.setApplicationMenu(buildApplicationMenu());
  windowsTray = createWindowsTray();
  await loadMainPage();
  if (!fixtureRun && !quitting) {
    void prepareEmbeddedNotch().then((panel) => { if (!quitting) return panel.prepare(); })
      .catch((error) => { if (!quitting) console.error("Unable to start the embedded note panel:", error.message); });
  }
  openVoiceSettings = () => showSettings(true);
  if (voiceSettingsRequested && !fixtureRun) void openVoiceSettings().catch(console.error);
  if (fixtureRun) {
    const { verifyDesktop } = require("./desktop-smoke.cjs");
    await verifyDesktop({
      window, captureTo, fixtureOrigin, saveNotchNote, showSiadaFromNote, notchBundle, modelDirectory,
      isolatedSession: isolated, origin, protectWindow,
    });
    app.quit();
  } else {
    await dictationShortcutReady;
    dictationController.start();
  }
}

app.whenReady().then(launch).catch((error) => {
  if (dev && !fixtureRun) {
    app.emit("siada-dev:startup-error", error);
    return;
  }
  quitting = true;
  console.error(error);
  app.exit(1);
});
app.on("before-quit", () => { quitting = true; });
app.on("window-all-closed", () => app.quit());
