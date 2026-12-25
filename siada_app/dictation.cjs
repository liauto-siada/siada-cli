const { spawn, execFile } = require("node:child_process");
const { homedir } = require("node:os");
const { promisify } = require("node:util");
const { setTimeout: delay } = require("node:timers/promises");
const { randomUUID } = require("node:crypto");
const { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } = require("node:fs");
const path = require("node:path");
const { createInterface } = require("node:readline");
const { createPermissionGuide } = require("./permission-guide.cjs");
const { requestVoiceSettings } = require("./voice-settings.cjs");
const { defaultDictationShortcut } = require("./platform.cjs");

const DEFAULT_CLUSTER = "volc.bigasr.sauc.duration";
const DEFAULT_STREAM_URL = "ws://localhost:8000/siada/asr/stream";
const DEFAULT_DOCK_EDGE = "left";
const VALID_DOCK_EDGES = new Set(["left", "bottom", "right"]);
const MAX_POLISH_TEXT_CHARS = 40_000;
const BASE_POLISH_TIMEOUT_MS = 35_000;
const MAX_POLISH_TIMEOUT_MS = 160_000;

const SIADA_VOICE_STATE = path.join(homedir(), "Library", "Application Support", "Skydive-Agent", "siada-dock.json");
const STANDALONE_VOICE_DIR = path.join(homedir(), "Library", "Application Support", "Siada");
const STANDALONE_VOICE_APP = path.join(STANDALONE_VOICE_DIR, "Siada Voice.app");
const STANDALONE_VOICE_STAMP = path.join(STANDALONE_VOICE_DIR, ".siada-voice-cdhash");
const execFileAsync = promisify(execFile);
let materializeVoicePromise = null;

async function readCodesignMeta(appPath) {
  try {
    // macOS `codesign` only prints `CDHash=...` at verbosity >= 3 (`-dvvv`);
    // `-dv` and `-dvv` omit it, which would otherwise make stamp comparison fail every time.
    const { stderr } = await execFileAsync("/usr/bin/codesign", ["-dvvv", appPath], { timeout: 5000 });
    const cdhash = (/^CDHash=([0-9a-f]+)/im.exec(stderr) || [])[1] || "";
    const adhoc = /^Signature=adhoc$/im.test(stderr);
    return { cdhash, adhoc };
  } catch {
    return { cdhash: "", adhoc: false };
  }
}

// Nested applications inside Siada.app/Contents/Helpers/ inherit the enclosing Siada.app's
// Screen Recording identity in macOS TCC, making Siada Voice.app impossible to authorize
// independently. Mirror the embedded helper outside any .app ancestor (matching DSH CUA's
// StandaloneApplication pattern) and preserve it across Siada.app upgrades when unchanged.
async function materializeStandaloneVoiceApp(embeddedApp) {
  if (materializeVoicePromise) return materializeVoicePromise;
  materializeVoicePromise = (async () => {
    const { cdhash, adhoc } = await readCodesignMeta(embeddedApp);
    const hadExisting = existsSync(STANDALONE_VOICE_APP);
    const currentStamp = existsSync(STANDALONE_VOICE_STAMP)
      ? readFileSync(STANDALONE_VOICE_STAMP, "utf8").trim()
      : "";
    if (hadExisting && cdhash && currentStamp === cdhash) {
      return STANDALONE_VOICE_APP;
    }
    const existingCdhash = hadExisting ? (await readCodesignMeta(STANDALONE_VOICE_APP)).cdhash : "";
    if (hadExisting && (!cdhash || existingCdhash === cdhash)) {
      if (cdhash) {
        mkdirSync(STANDALONE_VOICE_DIR, { recursive: true });
        writeFileSync(STANDALONE_VOICE_STAMP, `${cdhash}\n`, "utf8");
      }
      return STANDALONE_VOICE_APP;
    }
    const prevCdhash = currentStamp || existingCdhash;
    mkdirSync(STANDALONE_VOICE_DIR, { recursive: true });
    await execFileAsync("/usr/bin/osascript", ["-e", 'tell application id "ai.miniskydive.app" to quit'], { timeout: 5000 }).catch(() => {});
    const staging = path.join(STANDALONE_VOICE_DIR, `.siada-voice-stage-${randomUUID().slice(0, 8)}`);
    const stagedApp = path.join(staging, "Siada Voice.app");
    try {
      mkdirSync(staging, { recursive: true });
      await execFileAsync("/usr/bin/ditto", [embeddedApp, stagedApp], { timeout: 60_000 });
      rmSync(STANDALONE_VOICE_APP, { recursive: true, force: true });
      renameSync(stagedApp, STANDALONE_VOICE_APP);
      if (cdhash) writeFileSync(STANDALONE_VOICE_STAMP, `${cdhash}\n`, "utf8");
      // Only clear stale ScreenCapture TCC when replacing an existing ad-hoc build with a
      // different CDHash; never wipe a user's authorization on unchanged launches.
      if (adhoc && hadExisting && cdhash && prevCdhash && prevCdhash !== cdhash) {
        await execFileAsync("/usr/bin/tccutil", ["reset", "ScreenCapture", "ai.miniskydive.app"], { timeout: 5000 }).catch(() => {});
      }
      return STANDALONE_VOICE_APP;
    } finally {
      rmSync(staging, { recursive: true, force: true });
    }
  })().finally(() => {
    materializeVoicePromise = null;
  });
  return materializeVoicePromise;
}

async function resolveVoiceAppPath() {
  if (process.env.SIADA_VOICE_APP && existsSync(process.env.SIADA_VOICE_APP)) {
    return process.env.SIADA_VOICE_APP;
  }
  const embedded = process.resourcesPath
    ? path.join(process.resourcesPath, "../Helpers/Siada Voice.app")
    : "";
  if (embedded && existsSync(embedded)) {
    try {
      return await materializeStandaloneVoiceApp(embedded);
    } catch {
      return embedded;
    }
  }
  for (const candidate of [
    STANDALONE_VOICE_APP,
    path.join(homedir(), "Applications", "Siada Voice.app"),
    "/Applications/Siada Voice.app",
  ]) {
    if (candidate && existsSync(candidate)) return candidate;
  }
  return "";
}

function readSkydiveState() {
  try {
    const state = JSON.parse(readFileSync(SIADA_VOICE_STATE, "utf8"));
    if (state.version !== 1 || !Number.isSafeInteger(state.pid) || state.pid <= 0) return { running: false, listening: false };
    process.kill(state.pid, 0);
    return {
      running: true,
      listening: state.integrated === true && state.listening === true,
      configurationRequired: state.configurationRequired === true,
      integrated: state.integrated === true,
      commandId: typeof state.commandId === "string" ? state.commandId : "",
      micPermission: state.micPermission === true,
      phase: typeof state.phase === "string" ? state.phase : "paused",
      connection: typeof state.connection === "string" ? state.connection : "offline",
      detail: typeof state.detail === "string" ? state.detail.slice(0, 500) : "",
    };
  } catch { return { running: false, listening: false }; }
}

async function sendVoiceCommand(action, commandId) {
  const voiceApp = process.platform === "darwin" && await resolveVoiceAppPath();
  if (!voiceApp) throw new Error("请先安装 Siada 语音组件。");
  const args = ["-g"];
  if (!readSkydiveState().running) {
    const cli = process.env.SIADA_APP_ACP_COMMAND || path.join(homedir(), ".local/bin/siada-cli");
    args.push("--env", `SIADA_VOICE_CLI=${cli}`, "--env",
      `SIADA_VOICE_DESKTOP_APP=${path.resolve(process.execPath, "../../..")}`);
  }
  args.push("-a", voiceApp, `siada-voice://dock/${action}?id=${commandId}`);
  try { await execFileAsync("/usr/bin/open", args, { timeout: 5000 }); }
  catch { throw new Error("无法启动 Siada 语音组件。"); }
}

async function controlVoiceAssistant(action) {
  if (action === "state") return readSkydiveState();
  if (!["listen", "pause", "quit"].includes(action)) throw new Error("无效的语音助手操作");
  if ((action === "pause" || action === "quit") && !readSkydiveState().running) return readSkydiveState();
  try {
    const commandId = randomUUID();
    await sendVoiceCommand(action, commandId);
    for (let attempt = 0; attempt < 50; attempt += 1) {
      const state = readSkydiveState();
      if (action === "quit" && !state.running) return state;
      if (state.integrated && state.commandId === commandId) {
        if (action === "listen" && state.configurationRequired) return state;
        if (action !== "quit" && state.listening === (action === "listen")) return state;
      }
      await delay(200);
    }
    return { ...readSkydiveState(), error: "Siada 语音组件未响应停靠栏控制，请检查兼容版本。" };
  } catch (error) { return { ...readSkydiveState(), error: error.message }; }
}

function computePolishTimeoutMs(textLength) {
  const chars = Math.max(0, Number.isFinite(textLength) ? Math.floor(textLength) : 0);
  return Math.min(MAX_POLISH_TIMEOUT_MS, BASE_POLISH_TIMEOUT_MS + Math.ceil(chars / 500) * 10_000);
}

function computeLiveTypeDiff(previousText, nextText) {
  const prev = Array.from((typeof previousText === "string" ? previousText : "").replace(/\r\n?/g, "\n"));
  const next = Array.from((typeof nextText === "string" ? nextText : "").replace(/\r\n?/g, "\n"));
  const limit = Math.min(prev.length, next.length);
  let prefix = 0;
  while (prefix < limit && prev[prefix] === next[prefix]) prefix += 1;
  return {
    deleteCount: prev.length - prefix,
    insertText: next.slice(prefix).join(""),
  };
}

function normalizeDockEdge(edge) {
  return VALID_DOCK_EDGES.has(edge) ? edge : DEFAULT_DOCK_EDGE;
}

function writeConfigPatch(userDataDir, patch) {
  if (!userDataDir) return false;
  const configPath = path.join(userDataDir, "dictation.json");
  const current = readConfigFile(userDataDir) || {};
  const next = { ...current, ...patch };
  try {
    mkdirSync(userDataDir, { recursive: true });
    writeFileSync(configPath, `${JSON.stringify(next, null, 2)}\n`, "utf8");
    return true;
  } catch (error) {
    console.warn("Unable to write dictation.json:", error.message);
    return false;
  }
}

function resolveDisplayDockInsets(workArea, displayBounds, visibleDockRects, platform = process.platform) {
  if (!displayBounds) {
    return { left: 0, right: 0, bottom: 0 };
  }
  const dispLeft = displayBounds.x;
  const dispRight = displayBounds.x + displayBounds.width;
  const dispTop = displayBounds.y;
  const dispBottom = displayBounds.y + displayBounds.height;

  if (platform === "win32") {
    return {
      left: Math.max(0, Math.round(workArea.x - dispLeft)),
      right: Math.max(0, Math.round(dispRight - (workArea.x + workArea.width))),
      bottom: Math.max(0, Math.round(dispBottom - (workArea.y + workArea.height))),
    };
  }
  if (!Array.isArray(visibleDockRects)) {
    return { left: 0, right: 0, bottom: 0 };
  }

  // On macOS, an on-screen Dock window (layer 20) covers the display bounds where the Dock is currently visible.
  const hasVisibleDockOnDisplay = visibleDockRects.some((dock) => {
    if (!dock || ![dock.x, dock.y, dock.width, dock.height].every(Number.isFinite)) return false;
    const overlapX = Math.min(dispRight, dock.x + dock.width) - Math.max(dispLeft, dock.x);
    const overlapY = Math.min(dispBottom, dock.y + dock.height) - Math.max(dispTop, dock.y);
    return overlapX > 20 && overlapY > 20;
  });

  if (!hasVisibleDockOnDisplay) {
    return { left: 0, right: 0, bottom: 0 };
  }
  return {
    left: Math.max(0, Math.round(workArea.x - dispLeft)),
    right: Math.max(0, Math.round(dispRight - (workArea.x + workArea.width))),
    bottom: Math.max(0, Math.round(dispBottom - (workArea.y + workArea.height))),
  };
}

function getOverlayBounds(workArea, dockEdge, displayBounds = null) {
  const edge = normalizeDockEdge(dockEdge);
  if (edge === "bottom") {
    const baseLeft = displayBounds ? displayBounds.x : workArea.x;
    const baseWidth = displayBounds ? displayBounds.width : workArea.width;
    const baseTop = displayBounds ? Math.max(displayBounds.y, workArea.y) : workArea.y;
    const baseBottom = displayBounds ? (displayBounds.y + displayBounds.height) : (workArea.y + workArea.height);
    const availHeight = Math.max(1, baseBottom - baseTop);
    const width = Math.min(560, baseWidth);
    const height = Math.min(displayBounds ? 280 : 200, availHeight);
    return {
      x: Math.floor(baseLeft + (baseWidth - width) / 2),
      y: Math.floor(baseBottom - height),
      width,
      height,
    };
  }
  const width = Math.min(460, workArea.width);
  const height = Math.min(300, workArea.height);
  return {
    x: edge === "left" ? Math.floor(workArea.x) : Math.floor(workArea.x + workArea.width - width),
    y: Math.floor(workArea.y + (workArea.height - height) / 2),
    width,
    height,
  };
}

function isLoopbackHost(hostname) {
  return hostname === "127.0.0.1" || hostname === "localhost" || hostname === "::1" || hostname === "[::1]";
}

function validateStreamUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) return null;
  let parsed;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    return null;
  }
  const secure = parsed.protocol === "wss:";
  const loopback = parsed.protocol === "ws:" && isLoopbackHost(parsed.hostname);
  if (!secure && !loopback) return null;
  return {
    streamUrl: parsed.toString(),
    origin: parsed.origin,
  };
}

function readConfigFile(userDataDir) {
  if (!userDataDir) return null;
  const configPath = path.join(userDataDir, "dictation.json");
  if (!existsSync(configPath)) return null;
  try {
    const parsed = JSON.parse(readFileSync(configPath, "utf8"));
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch (error) {
    console.warn("Unable to parse dictation.json:", error.message);
    return null;
  }
}

function resolveDictationConfig({ userDataDir, pageOrigin, env = process.env } = {}) {
  const fileConfig = readConfigFile(userDataDir);
  const envCluster = env.SIADA_ASR_CLUSTER || env.TYPELESS_ASR_CLUSTER || "";
  const disableBackendProxy = env.SIADA_ASR_USE_BACKEND_PROXY === "0" || fileConfig?.useBackendProxy === false;
  const useDemo = env.SIADA_ASR_DEMO === "1" || fileConfig?.backend === "demo";
  const cluster = (envCluster || fileConfig?.cluster || DEFAULT_CLUSTER).trim() || DEFAULT_CLUSTER;
  const dockEdge = normalizeDockEdge(env.SIADA_DICTATION_DOCK || fileConfig?.dockEdge);
  const envPolish = (env.SIADA_DICTATION_POLISH || "").trim().toLowerCase();
  const polishEnabled = envPolish === "0" || envPolish === "false" || envPolish === "off"
    ? false
    : envPolish === "1" || envPolish === "true" || envPolish === "on"
      ? true
      : fileConfig?.polishEnabled === true;

  if (useDemo) {
    return {
      backend: "demo",
      streamUrl: null,
      origin: null,
      cluster,
      dockEdge,
      polishEnabled,
    };
  }

  const direct = validateStreamUrl(fileConfig?.streamUrl);
  if (direct) {
    return {
      backend: "stream",
      streamUrl: direct.streamUrl,
      origin: direct.origin,
      cluster,
      dockEdge,
      polishEnabled,
    };
  }

  if (!disableBackendProxy && pageOrigin) {
    try {
      const httpUrl = new URL(pageOrigin);
      if (isLoopbackHost(httpUrl.hostname)) {
        const wsUrl = `ws://${httpUrl.host}/api/transcribe`;
        return {
          backend: "stream",
          streamUrl: wsUrl,
          origin: `ws://${httpUrl.host}`,
          cluster,
          dockEdge,
          polishEnabled,
        };
      }
    } catch {}
  }

  const fallback = validateStreamUrl(DEFAULT_STREAM_URL);
  return {
    backend: "stream",
    streamUrl: fallback.streamUrl,
    origin: fallback.origin,
    cluster,
    dockEdge,
    polishEnabled,
  };
}

function resolveHelperInvocation(helperPath, swiftSourcePath, args, platform = process.platform) {
  if (helperPath && existsSync(helperPath)) {
    return { command: helperPath, args };
  }
  if (platform === "darwin" && swiftSourcePath && existsSync(swiftSourcePath)) {
    return { command: "/usr/bin/swift", args: [swiftSourcePath, ...args] };
  }
  return null;
}

function resolveAppBundlePath(execPath = process.execPath) {
  if (process.platform !== "darwin" || typeof execPath !== "string" || !execPath) return null;
  let current = path.resolve(execPath);
  for (let i = 0; i < 6; i += 1) {
    if (current.endsWith(".app") && existsSync(current)) return current;
    const parent = path.dirname(current);
    if (parent === current) break;
    current = parent;
  }
  return null;
}

function createDictationController({
  BrowserWindow,
  Menu,
  clipboard,
  dialog,
  globalShortcut,
  ipcMain,
  screen,
  shell,
  systemPreferences,
  isolatedSession,
  origin,
  helperPath,
  swiftSourcePath,
  appBundlePath,
  relaunchApp,
  userDataDir,
  getPageOrigin,
  getMainWindow,
  startNoteDictation,
  openQuickNote,
  saveQuickNote,
  openVoiceSettings,
  fixtureRun,
  isQuitting,
  platform = process.platform,
}) {
  const isDarwin = platform === "darwin";
  const isWin32 = platform === "win32";
  const supportsDesktopDictation = isDarwin || isWin32;
  const dictationPreload = path.join(__dirname, "dictation-preload.cjs");
  const dictationBaseUrl = `${origin}/dictation.html`;
  const overlayUrl = `${dictationBaseUrl}?overlay=1`;

  let overlayWindow = null;
  let fnMonitor = null;
  let permissionGuide = null;
  let fnHeld = false;
  let dictationReady = false;
  let pendingFnTap = false;
  let pendingToggle = false;
  let displayTracker;
  let overlayHitRegions = [];
  let overlayIgnoresMouse = true;
  let dragging = false;
  let lastDictation = "";
  let pasting = false;
  let shortcut = defaultDictationShortcut(platform);
  let registeredShortcut = null;
  let started = false;
  let requestingFnPermission = false;
  let requestingPermissionSetup = false;
  let disposed = false;
  let inlineSession = null;
  let overlayReadyWaiters = [];
  let dockEdge = resolveDictationConfig({ userDataDir }).dockEdge;

  const currentConfig = () => resolveDictationConfig({
    userDataDir,
    pageOrigin: getPageOrigin?.(),
  });

  function isDictationSender(event) {
    const sender = event.sender;
    return Boolean(
      sender === overlayWindow?.webContents
      && event.senderFrame === sender.mainFrame
      && event.senderFrame?.url?.split("?")[0] === dictationBaseUrl,
    );
  }

  function overlaySender(event) {
    return overlayWindow
      && !overlayWindow.isDestroyed()
      && event.sender === overlayWindow.webContents
      && event.senderFrame === overlayWindow.webContents.mainFrame
      && event.senderFrame.url.startsWith(`${dictationBaseUrl}?`)
      ? overlayWindow
      : null;
  }

  function isDictationContents(contents, requestingUrl) {
    return Boolean(contents === overlayWindow?.webContents && requestingUrl?.split("?")[0] === dictationBaseUrl);
  }

  function checkMediaPermission(contents, permission, requestingOrigin, details) {
    const page = contents?.getURL();
    // Electron can pass the committed document URL for a device access check.
    return permission === "media" && details?.mediaType === "audio" && details.isMainFrame === true
      && isDictationContents(contents, page)
      && (requestingOrigin === page || requestingOrigin === origin || requestingOrigin === `${origin}/`)
      && (!Object.hasOwn(details, "securityOrigin") || details.securityOrigin === origin || details.securityOrigin === `${origin}/`);
  }

  function isAllowedStreamOrigin(targetOrigin) {
    const config = currentConfig();
    return Boolean(config.origin && targetOrigin === config.origin);
  }

  function getConnectSrcDirective() {
    const config = currentConfig();
    return config.origin ? `'self' ${config.origin}` : "'self'";
  }

  function stopDisplayTracking() {
    clearInterval(displayTracker);
    displayTracker = undefined;
  }

  let visibleDockRects = null;
  let lastDockInsetBottom = -1;
  let lastDockPointer = null;
  let lastTargetBounds = null;
  const activeHelpers = new Set();

  function trackHelperProcess(child) {
    activeHelpers.add(child);
    const cleanup = () => activeHelpers.delete(child);
    child.once("close", cleanup);
    child.once("error", cleanup);
    return child;
  }

  function followMouse(win) {
    if (!win || win.isDestroyed()) return;
    const cursor = screen.getCursorScreenPoint();
    const display = screen.getDisplayNearestPoint(cursor);
    const { workArea, bounds } = display;
    const target = dragging
      ? {
        x: Math.floor(bounds.x),
        y: Math.floor(bounds.y),
        width: Math.floor(bounds.width),
        height: Math.floor(bounds.height),
      }
      : getOverlayBounds(workArea, dockEdge, bounds);
    const displayKey = `${display.id ?? ""}:${display.scaleFactor ?? 1}`;
    if (
      !lastTargetBounds
      || lastTargetBounds.displayKey !== displayKey
      || target.x !== lastTargetBounds.x
      || target.y !== lastTargetBounds.y
      || target.width !== lastTargetBounds.width
      || target.height !== lastTargetBounds.height
    ) {
      lastTargetBounds = { ...target, displayKey };
      win.setBounds(target);
    }
    // The window manager can constrain the requested bounds, including when the Dock is visible.
    const actualBounds = win.getBounds();
    const insets = resolveDisplayDockInsets(workArea, bounds, visibleDockRects, platform);
    if (dockEdge === "bottom" && !dragging) {
      const nativeInset = Math.max(0, target.y + target.height - actualBounds.y - actualBounds.height);
      insets.bottom = Math.max(0, insets.bottom - nativeInset);
    }
    if (insets.bottom !== lastDockInsetBottom && dictationReady) {
      lastDockInsetBottom = insets.bottom;
      win.webContents.send("dictation:dock-inset", insets);
    }
    const x = cursor.x - actualBounds.x;
    const y = cursor.y - actualBounds.y;
    const inside = x >= 0 && x < actualBounds.width && y >= 0 && y < actualBounds.height;
    const ignoreMouse = !dragging && (!inside || !overlayHitRegions.some((region) =>
      x >= region.x && x < region.x + region.width
      && y >= region.y && y < region.y + region.height));
    if (ignoreMouse !== overlayIgnoresMouse) {
      overlayIgnoresMouse = ignoreMouse;
      win.setIgnoreMouseEvents(ignoreMouse);
    }
    // Forwarding native mouse moves lets the transparent window compete for the cursor.
    // Reuse the display tracker for proximity, including one leave signal on exit.
    if (dictationReady && !dragging) {
      if (inside && (lastDockPointer?.x !== x || lastDockPointer?.y !== y)) {
        lastDockPointer = { x, y };
        win.webContents.send("dictation:dock-pointer", lastDockPointer);
      } else if (!inside && lastDockPointer) {
        lastDockPointer = null;
        win.webContents.send("dictation:dock-pointer", null);
      }
    }
  }

  function startDisplayTracking(win) {
    if (!win || win.isDestroyed()) return;
    followMouse(win);
    if (!win.isVisible()) win.showInactive();
    displayTracker ??= setInterval(() => followMouse(win), 30);
  }

  function setDockEdge(nextEdge) {
    const normalized = normalizeDockEdge(nextEdge);
    if (dockEdge === normalized) return normalized;
    dockEdge = normalized;
    writeConfigPatch(userDataDir, { dockEdge: normalized });
    if (overlayWindow && !overlayWindow.isDestroyed()) {
      followMouse(overlayWindow);
      overlayWindow.webContents.send("dictation:dock-changed", normalized);
    }
    return normalized;
  }

  function runHelperCommand(args, stdinText) {
    return new Promise((resolve) => {
      const invocation = resolveHelperInvocation(helperPath, swiftSourcePath, args, platform);
      if (!invocation) {
        resolve("unavailable");
        return;
      }
      const helper = trackHelperProcess(spawn(invocation.command, invocation.args, {
        stdio: ["pipe", "pipe", "ignore"],
        windowsHide: true,
      }));
      let output = "";
      let resolved = false;
      const rl = createInterface({ input: helper.stdout });
      const finish = (value) => {
        if (resolved) return;
        resolved = true;
        clearTimeout(timer);
        rl.close();
        resolve(value);
      };
      let timer = setTimeout(() => {
        try { helper.kill(); } catch {}
        finish("unavailable");
      }, 5000);
      helper.stdin.on("error", () => {});
      if (stdinText !== undefined) helper.stdin.end(stdinText);
      else helper.stdin.end();
      rl.on("line", (line) => {
        if (resolved) return;
        if (line === "committing") {
          clearTimeout(timer);
          timer = setTimeout(() => {
            try { helper.kill(); } catch {}
            finish("unavailable");
          }, 5000);
        } else {
          output = line;
        }
      });
      helper.on("error", () => finish("unavailable"));
      helper.on("close", (code) => finish(code === 0 ? (output || "unavailable") : "unavailable"));
    });
  }

  function requestMainWindowInsert(mainWin, payload) {
    if (!mainWin || mainWin.isDestroyed() || !mainWin.isFocused()) {
      return Promise.resolve(false);
    }
    return new Promise((resolve) => {
      const requestId = randomUUID();
      const channel = `siada-dictation:insert-ack:${requestId}`;
      const timer = setTimeout(() => {
        ipcMain.removeAllListeners(channel);
        resolve(false);
      }, 500);
      ipcMain.once(channel, (event, inserted) => {
        if (event.sender !== mainWin.webContents) return;
        clearTimeout(timer);
        resolve(Boolean(inserted));
      });
      mainWin.webContents.send("siada-dictation:insert", { ...payload, requestId });
    });
  }

  function tryInsertIntoMainWindow(text) {
    return requestMainWindowInsert(getMainWindow?.(), { text });
  }

  async function startComposerLiveType() {
    const win = getMainWindow?.();
    const sessionId = randomUUID();
    const request = (phase, text) => requestMainWindowInsert(win, { sessionId, phase, text });
    if (!await request("begin")) return null;
    let pending = Promise.resolve(true);
    return {
      status: "ready",
      replaceText(text) {
        pending = pending.then((ok) => ok && request("update", text));
      },
      async close(cancel) {
        const ok = await pending;
        return await request(cancel ? "cancel" : "finish") && ok;
      },
    };
  }

  function startTypeStreamSession() {
    return new Promise((resolve) => {
      if (!supportsDesktopDictation) {
        resolve({ status: "unavailable", write: () => {}, close: async () => {} });
        return;
      }
      const typeArgs = isWin32 ? ["type-stream", "--owner-pid", String(process.pid)] : ["type-stream"];
      const invocation = resolveHelperInvocation(helperPath, swiftSourcePath, typeArgs, platform);
      if (!invocation) {
        resolve({ status: "unavailable", write: () => {}, close: async () => {} });
        return;
      }
      const helper = trackHelperProcess(spawn(invocation.command, invocation.args, {
        stdio: ["pipe", "pipe", "ignore"],
        windowsHide: true,
      }));
      let settled = false;
      let closed = false;
      let resolveClose;
      const closePromise = new Promise((res) => { resolveClose = res; });
      let completed = false;
      const initTimer = setTimeout(() => {
        if (!settled) {
          settled = true;
          try { helper.kill(); } catch {}
          resolve({ status: "unavailable", write: () => {}, close: async () => {} });
        }
      }, 3000);

      helper.stdin.on("error", () => {});
      const rl = createInterface({ input: helper.stdout });
      rl.on("line", (line) => {
        if (line === "done") completed = true;
        if (!settled) {
          settled = true;
          clearTimeout(initTimer);
          if (line === "ready") {
            resolve({
              status: "ready",
              write: (chunk) => {
                if (!closed && chunk) {
                  try { helper.stdin.write(`${JSON.stringify(chunk)}\n`); } catch {}
                }
              },
              writeOp: (op) => {
                if (!closed && op && typeof op === "object") {
                  try { helper.stdin.write(`${JSON.stringify(op)}\n`); } catch {}
                }
              },
              close: async () => {
                if (!closed) {
                  closed = true;
                  try { helper.stdin.end(); } catch {}
                }
                let timer;
                try {
                  return await Promise.race([closePromise, new Promise((resolve) => {
                    timer = setTimeout(() => {
                      helper.kill();
                      resolve(false);
                    }, 4000);
                  })]);
                } finally {
                  clearTimeout(timer);
                }
              },
            });
          } else {
            resolve({ status: line || "unavailable", write: () => {}, writeOp: () => {}, close: async () => {} });
          }
        }
      });
      helper.on("error", () => {
        if (!settled) {
          settled = true;
          clearTimeout(initTimer);
          resolve({ status: "unavailable", write: () => {}, close: async () => {} });
        }
        closed = true;
        resolveClose(false);
      });
      helper.on("close", (code) => {
        if (!settled) {
          settled = true;
          clearTimeout(initTimer);
          resolve({ status: "unavailable", write: () => {}, close: async () => {} });
        }
        closed = true;
        resolveClose(code === 0 && completed);
      });
    });
  }

  async function deliverPlainText(text) {
    lastDictation = text;
    if (supportsDesktopDictation) {
      const pasteArgs = isWin32 ? ["paste", "--owner-pid", String(process.pid)] : ["paste"];
      const result = await runHelperCommand(pasteArgs, text);
      if (result === "sent") return "sent";
      if (await tryInsertIntoMainWindow(text)) return "inserted";
      clipboard.writeText(text);
      if (result === "permission") {
        return "permission";
      }
      return "copied";
    }
    if (await tryInsertIntoMainWindow(text)) return "inserted";
    clipboard.writeText(text);
    return "copied";
  }

  async function streamPolishFromBackend(rawText, onDelta) {
    const baseOrigin = getPageOrigin?.();
    if (!baseOrigin) return null;
    const config = readConfigFile(userDataDir);
    const model = process.env.SIADA_DICTATION_POLISH_MODEL || config?.polishModel || undefined;
    const controller = new AbortController();
    const timeoutMs = computePolishTimeoutMs(rawText.length);
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(`${baseOrigin}/api/transcribe/polish`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Origin: baseOrigin,
        },
        body: JSON.stringify(model ? { text: rawText, model } : { text: rawText }),
        signal: controller.signal,
      });
      if (!response.ok || !response.body) return null;
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let accumulated = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let sep = buffer.indexOf("\n\n");
        while (sep !== -1) {
          const block = buffer.slice(0, sep);
          buffer = buffer.slice(sep + 2);
          for (const line of block.split("\n")) {
            if (!line.startsWith("data: ")) continue;
            let payload;
            try { payload = JSON.parse(line.slice(6)); } catch { continue; }
            if (payload?.type === "delta" && typeof payload.delta === "string" && payload.delta) {
              accumulated += payload.delta;
              await onDelta(payload.delta, accumulated);
            } else if (payload?.type === "error") {
              console.warn("Polish stream returned error:", payload.message);
            }
          }
          sep = buffer.indexOf("\n\n");
        }
      }
      return accumulated.trim() ? accumulated : null;
    } catch (error) {
      console.warn("Polish stream request failed:", error.message);
      return null;
    } finally {
      clearTimeout(timeout);
    }
  }

  function attachCommonGuards(win, label) {
    win.on("page-title-updated", (event) => event.preventDefault());
    win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
    win.webContents.on("will-navigate", (event, url) => {
      if (!url.startsWith(`${origin}/`)) event.preventDefault();
    });
    win.webContents.on("console-message", (event) => {
      if (event.level === "error" || event.message.includes("[asr-timing]")) {
        console.log(`[${label}] ${event.message}`);
      }
    });
  }

  function sendShortcut(win, action) {
    if (win && !win.isDestroyed()) win.webContents.send("dictation:shortcut", action);
  }

  function prepareOverlay() {
    if (overlayWindow && !overlayWindow.isDestroyed()) return overlayWindow;
    const initialDisplay = screen.getDisplayNearestPoint(screen.getCursorScreenPoint());
    const initialBounds = getOverlayBounds(initialDisplay.workArea, dockEdge, initialDisplay.bounds);
    const win = new BrowserWindow({
      title: "Siada · 语音转录浮窗",
      ...initialBounds,
      show: false,
      frame: false,
      transparent: true,
      alwaysOnTop: true,
      resizable: false,
      hasShadow: false,
      ...(isDarwin ? { type: "panel" } : {}),
      backgroundColor: "#00000000",
      focusable: false,
      skipTaskbar: true,
      maximizable: false,
      minimizable: false,
      fullscreenable: false,
      movable: false,
      webPreferences: {
        session: isolatedSession,
        sandbox: true,
        contextIsolation: true,
        preload: dictationPreload,
        backgroundThrottling: false,
        autoplayPolicy: "no-user-gesture-required",
      },
    });
    overlayWindow = win;
    lastTargetBounds = null;
    attachCommonGuards(win, "dictation-overlay");
    win.setAlwaysOnTop(true, "screen-saver", 1);
    if (isDarwin) {
      win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true, skipTransformProcessType: true });
      win.setHiddenInMissionControl(true);
      win.setIgnoreMouseEvents(true);
    } else {
      win.setIgnoreMouseEvents(true, { forward: true });
    }
    win.webContents.on("did-start-loading", () => { dictationReady = false; });
    win.webContents.on("did-finish-load", () => {
      dictationReady = true;
      lastDockInsetBottom = -1;
      lastDockPointer = null;
      startDisplayTracking(win);
      const waiters = overlayReadyWaiters.splice(0);
      for (const resolve of waiters) resolve(true);
      if (!inlineSession) {
        if (fnHeld || pendingFnTap) sendShortcut(win, "down");
        if (!fnHeld && pendingFnTap) sendShortcut(win, "up");
        pendingFnTap = false;
        if (pendingToggle) sendShortcut(win, "toggle");
        pendingToggle = false;
      }
    });
    win.once("closed", () => {
      if (overlayWindow === win) overlayWindow = null;
      dictationReady = false;
      dragging = false;
      lastTargetBounds = null;
      pendingFnTap = false;
      pendingToggle = false;
      overlayHitRegions = [];
      overlayIgnoresMouse = true;
      const waiters = overlayReadyWaiters.splice(0);
      for (const resolve of waiters) resolve(false);
      if (inlineSession) {
        const active = inlineSession;
        inlineSession = null;
        active.resolve?.(null);
      }
      stopDisplayTracking();
    });
    win.webContents.on("render-process-gone", () => {
      if (!win.isDestroyed()) win.close();
    });
    win.loadURL(overlayUrl).catch((error) => {
      console.error("Unable to load dictation overlay:", error.message);
      if (!win.isDestroyed()) win.close();
    });
    return win;
  }

  function refreshOverlayConnection() {
    if (!overlayWindow || overlayWindow.isDestroyed()) return;
    cancelInline();
    overlayWindow.destroy();
    prepareOverlay();
  }

  function toggle() {
    if (fixtureRun || isQuitting?.() || inlineSession || setupGuide.isOpen()) return false;
    const win = prepareOverlay();
    if (dictationReady) sendShortcut(win, "toggle");
    else pendingToggle = !pendingToggle;
    return true;
  }

  async function canTypeIntoFocusedInput() {
    const result = await runHelperCommand(["check-accessibility"]);
    if (result === "ready") return true;
    if (result === "permission") return false;
    return Boolean(systemPreferences.isTrustedAccessibilityClient?.(false));
  }

  async function readPermissionStatus() {
    if (!isDarwin) return { accessibility: true, microphone: "granted" };
    return {
      accessibility: await canTypeIntoFocusedInput(),
      microphone: systemPreferences.getMediaAccessStatus("microphone"),
    };
  }

  async function requestMicrophonePermission() {
    if (!isDarwin) return true;
    const status = systemPreferences.getMediaAccessStatus("microphone");
    if (status === "granted") return true;
    if (status === "denied") {
      await shell.openExternal("x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone");
      return false;
    }
    if (status === "restricted") return false;
    return systemPreferences.askForMediaAccess("microphone");
  }

  async function requestFnPermission() {
    if (!isDarwin) return "granted";
    if (requestingFnPermission || permissionGuide || isQuitting?.()) return "busy";
    requestingFnPermission = true;
    try {
      if (await canTypeIntoFocusedInput()) return "granted";
      if (disposed || isQuitting?.()) return "dismissed";
      const bundlePath = appBundlePath || resolveAppBundlePath();
      const invocation = bundlePath
        ? resolveHelperInvocation(helperPath, swiftSourcePath, [
          "permission-guide",
          "--app-path",
          bundlePath,
          "--owner-pid",
          String(process.pid),
        ])
        : null;
      if (invocation) {
        const child = spawn(invocation.command, invocation.args, { stdio: ["ignore", "pipe", "inherit"] });
        permissionGuide = child;
        await new Promise((resolve) => {
          let outcome = "";
          createInterface({ input: child.stdout }).on("line", (line) => {
            outcome = line.trim();
          });
          child.on("error", () => resolve());
          child.on("close", () => {
            if (permissionGuide === child) permissionGuide = null;
            if (outcome === "granted" && !isQuitting?.()) {
              restartFnMonitor();
            } else if (outcome === "relaunch" && !isQuitting?.()) {
              relaunchApp?.();
            }
            resolve();
          });
        });
        return "prompted";
      }
      await shell.openExternal("x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility");
      return "prompted";
    } finally {
      requestingFnPermission = false;
    }
  }

  const setupGuide = createPermissionGuide({
    BrowserWindow, ipcMain, isolatedSession, origin, readStatus: readPermissionStatus,
    requestAccessibility: requestFnPermission, requestMicrophone: requestMicrophonePermission,
    getShortcut: () => shortcut,
  });

  async function requestPermissionSetup({ force = false } = {}) {
    if (disposed || isQuitting?.()) return "dismissed";
    if (!isDarwin) return "granted";
    if (requestingPermissionSetup || setupGuide.isOpen()) return "busy";
    requestingPermissionSetup = true;
    try {
      const status = await readPermissionStatus();
      if (disposed || isQuitting?.()) return "dismissed";
      if (!force && status.accessibility && status.microphone === "granted") return "granted";
      return await setupGuide.show("setup");
    } finally {
      requestingPermissionSetup = false;
    }
  }

  function restartFnMonitor() {
    if (disposed || !isDarwin || fixtureRun || isQuitting?.()) return;
    if (fnMonitor) {
      const old = fnMonitor;
      fnMonitor = null;
      try { old.kill(); } catch {}
    }
    startFnMonitor();
  }

  function startFnMonitor() {
    if (!isDarwin || fixtureRun || fnMonitor) return;
    const invocation = resolveHelperInvocation(helperPath, swiftSourcePath, [
      shortcut === "Fn" ? "watch-fn" : "watch-dock", "--owner-pid", String(process.pid),
    ]);
    if (!invocation) {
      console.warn("Dictation Fn monitor helper is unavailable.");
      return;
    }
    const child = spawn(invocation.command, invocation.args, { stdio: ["ignore", "pipe", "inherit"] });
    fnMonitor = child;
    const handleFn = (action) => {
      // Do not let Fn start or stop dictation while an inline composer recording is active.
      if (inlineSession || setupGuide.isOpen()) return;
      if (action === "wrong-key") {
        fnHeld = false;
        pendingFnTap = false;
        if (overlayWindow && !overlayWindow.isDestroyed() && dictationReady) {
          sendShortcut(overlayWindow, "wrong-key");
        }
        return;
      }
      fnHeld = action === "down";
      const win = fnHeld ? prepareOverlay() : overlayWindow;
      if (win && !win.isDestroyed() && dictationReady) sendShortcut(win, action);
      else if (win && !fnHeld) pendingFnTap = !pendingFnTap;
    };
    createInterface({ input: child.stdout }).on("line", (line) => {
      if (fnMonitor !== child) return;
      if ((line === "down" || line === "up" || line === "wrong-key") && !isQuitting?.()) {
        handleFn(line);
      } else if (line.startsWith("dock-rects ")) {
        try {
          const parsed = JSON.parse(line.slice("dock-rects ".length));
          if (Array.isArray(parsed)) {
            visibleDockRects = parsed;
            if (overlayWindow && !overlayWindow.isDestroyed()) followMouse(overlayWindow);
          }
        } catch {}
      }
    });
    child.on("error", (error) => console.warn("Fn shortcut is unavailable:", error.message));
    child.on("exit", () => {
      if (fnMonitor !== child) return;
      fnMonitor = null;
      if (fnHeld && !isQuitting?.()) handleFn("up");
    });
  }

  ipcMain.handle("dictation:config", (event) => {
    if (!isDictationSender(event)) throw new Error("语音转录窗口不可用");
    const { backend, streamUrl, cluster, polishEnabled } = currentConfig();
    return { backend, streamUrl, cluster, dockEdge, polishEnabled };
  });

  ipcMain.handle("dictation:skydive-state", (event) => {
    if (!isDictationSender(event)) throw new Error("语音停靠栏不可用");
    return readSkydiveState();
  });

  async function voiceAssistant(action) {
    if (action === "settings") {
      await openVoiceSettings();
      return readSkydiveState();
    }
    const state = await controlVoiceAssistant(action);
    if (action === "listen" && state.configurationRequired) await openVoiceSettings();
    return state;
  }

  ipcMain.handle("dictation:skydive-listening", (event, enabled) => {
    if (!isDictationSender(event) || typeof enabled !== "boolean") throw new Error("语音停靠栏不可用");
    return voiceAssistant(enabled ? "listen" : "pause");
  });

  ipcMain.handle("dictation:voice-assistant-action", (event, action) => {
    if (!isDictationSender(event) || !["settings", "quit"].includes(action)) throw new Error("语音停靠栏不可用");
    return voiceAssistant(action);
  });

  ipcMain.handle("dictation:voice-assistant-menu", (event) => {
    const win = overlaySender(event);
    if (!win || !Menu) return null;
    const state = readSkydiveState();
    return new Promise((resolve) => {
      let selected = null;
      const menu = Menu.buildFromTemplate([
        { label: state.listening ? "暂停监听" : "开始监听", click: () => { selected = state.listening ? "pause" : "listen"; } },
        { label: "语音助手设置…", click: () => { selected = "settings"; } },
        { type: "separator" },
        { label: "退出语音助手", enabled: state.running, click: () => { selected = "quit"; } },
      ]);
      menu.popup({ window: win, callback: () => resolve(selected) });
    });
  });

  ipcMain.handle("dictation:set-dock", (event, nextEdge) => {
    if (!isDictationSender(event)) throw new Error("语音转录窗口不可用");
    return setDockEdge(nextEdge);
  });

  ipcMain.handle("dictation:update-settings", (event, patch) => {
    if (!isDictationSender(event) || !patch || typeof patch !== "object") {
      return getSettings();
    }
    return updateSettings(patch);
  });

  ipcMain.handle("dictation:start-drag", (event) => {
    const win = overlaySender(event);
    if (!win) return null;
    dragging = true;
    followMouse(win);
    const cursor = screen.getCursorScreenPoint();
    const bounds = win.getBounds();
    return {
      x: cursor.x - bounds.x,
      y: cursor.y - bounds.y,
      width: bounds.width,
      height: bounds.height,
    };
  });

  ipcMain.handle("dictation:end-drag", (event, nextEdge) => {
    const win = overlaySender(event);
    if (!win) return dockEdge;
    dragging = false;
    const applied = nextEdge ? setDockEdge(nextEdge) : dockEdge;
    followMouse(win);
    return applied;
  });

  ipcMain.handle("dictation:request-accessibility", async (event) => {
    if (!overlaySender(event)) throw new Error("语音转录窗口不可用");
    return requestPermissionSetup();
  });

  ipcMain.handle("dictation:request-mic-access", async (event) => {
    if (!isDictationSender(event)) return false;
    if (!isDarwin) return true;
    if (systemPreferences.getMediaAccessStatus("microphone") === "granted") return true;
    const recording = inlineSession;
    const outcome = await setupGuide.show("microphone");
    return outcome === "ready" && !disposed && isDictationSender(event) && (!recording || inlineSession === recording);
  });

  ipcMain.handle("dictation:copy-text", (event, text) => {
    if (!isDictationSender(event) || typeof text !== "string" || text.length > 100_000) {
      throw new Error("无法复制转录结果");
    }
    lastDictation = text;
    clipboard.writeText(text);
  });

  ipcMain.handle("dictation:save-note", async (event, text) => {
    if (!isDictationSender(event) || typeof text !== "string" || !text.trim() || text.length > 100_000) {
      throw new Error("无法保存随手记");
    }
    lastDictation = text;
    await saveQuickNote(randomUUID(), text.trim());
  });

  ipcMain.handle("dictation:open-note", (event) => {
    if (overlaySender(event)) return openQuickNote?.(quickNoteOrigin(true));
  });

  ipcMain.on("dictation:overlay-hit-regions", (event, regions) => {
    const win = overlaySender(event);
    if (!win || !Array.isArray(regions) || regions.length > 8) return;
    const bounds = win.getBounds();
    overlayHitRegions = regions.filter((region) => region
      && [region.x, region.y, region.width, region.height].every(Number.isFinite)
      && region.x >= 0 && region.y >= 0
      && region.width > 0 && region.width <= bounds.width
      && region.height > 0 && region.height <= bounds.height);
    if (win.isVisible()) followMouse(win);
  });

  ipcMain.on("dictation:overlay-visible", (event, visible) => {
    const win = overlaySender(event);
    if (!win || typeof visible !== "boolean") return;
    if (visible) {
      startDisplayTracking(win);
    }
  });

  let liveTypeSession = null;

  async function closeLiveTypeSession({ cancel = false, finalText = null } = {}) {
    const active = liveTypeSession;
    liveTypeSession = null;
    if (!active) return "unavailable";
    const trimmed = !cancel && typeof finalText === "string" ? finalText.trim() : "";
    let completed;
    try {
      if (active.session.replaceText) {
        if (!cancel && typeof finalText === "string" && trimmed !== active.typedText) {
          active.session.replaceText(trimmed);
        }
      } else if (cancel) {
        const count = Array.from(active.typedText).length;
        if (count > 0) active.session.writeOp({ delete: count, insert: "" });
      } else if (typeof finalText === "string") {
        const { deleteCount, insertText } = computeLiveTypeDiff(active.typedText, trimmed);
        if (deleteCount > 0 || insertText) {
          active.session.writeOp({ delete: deleteCount, insert: insertText });
        }
      }
    } finally {
      completed = await active.session.close(cancel);
    }
    if (!trimmed) return "unavailable";
    lastDictation = trimmed;
    if (completed) return "streamed";
    clipboard.writeText(trimmed);
    return "copied";
  }

  ipcMain.handle("dictation:live-type-start", async (event) => {
    if (!overlaySender(event)) return { active: false, status: "unavailable" };
    if (liveTypeSession) await closeLiveTypeSession({ cancel: false });
    let noteSession;
    try {
      noteSession = await startNoteDictation?.();
    } catch (error) {
      console.warn("Quick note dictation is unavailable:", error.message);
    }
    const session = noteSession || await startComposerLiveType() || await startTypeStreamSession();
    if (session.status === "ready") {
      liveTypeSession = { session, typedText: "" };
      return { active: true, status: "ready" };
    }
    return { active: false, status: session.status };
  });

  ipcMain.on("dictation:live-type-update", (event, nextText) => {
    if (!overlaySender(event) || !liveTypeSession || typeof nextText !== "string") return;
    const bounded = nextText.slice(0, MAX_POLISH_TEXT_CHARS);
    if (liveTypeSession.session.replaceText) {
      if (bounded !== liveTypeSession.typedText) liveTypeSession.session.replaceText(bounded);
      liveTypeSession.typedText = bounded;
      return;
    }
    const { deleteCount, insertText } = computeLiveTypeDiff(liveTypeSession.typedText, bounded);
    if (deleteCount > 0 || insertText) {
      liveTypeSession.session.writeOp({ delete: deleteCount, insert: insertText });
      liveTypeSession.typedText = bounded;
    }
  });

  ipcMain.handle("dictation:live-type-end", async (event, options) => {
    if (!overlaySender(event)) return "unavailable";
    return closeLiveTypeSession(options && typeof options === "object" ? options : {});
  });

  ipcMain.handle("dictation:paste-result", async (event, text) => {
    if (!overlaySender(event) || typeof text !== "string" || !text.trim() || text.length > MAX_POLISH_TEXT_CHARS || pasting) {
      return "unavailable";
    }
    pasting = true;
    try {
      return await deliverPlainText(text);
    } finally {
      pasting = false;
    }
  });

  ipcMain.handle("dictation:polish-and-deliver", async (event, text) => {
    const win = overlaySender(event);
    if (!win || typeof text !== "string" || !text.trim() || text.length > MAX_POLISH_TEXT_CHARS || pasting) {
      return { delivery: "unavailable", text: "", polished: false };
    }
    const rawText = text.trim();
    const { polishEnabled } = resolveDictationConfig({ userDataDir, pageOrigin: getPageOrigin?.() });
    pasting = true;
    if (!polishEnabled) {
      try {
        lastDictation = rawText;
        const delivery = await deliverPlainText(rawText);
        return { delivery, text: rawText, polished: false };
      } finally {
        pasting = false;
      }
    }
    const typeStream = await startTypeStreamSession();
    let streamedToExternal = false;
    let canInsertIntoMain = true;
    try {
      const polished = await streamPolishFromBackend(rawText, async (delta, accumulated) => {
        if (!win.isDestroyed()) {
          win.webContents.send("dictation:polish-delta", { delta, text: accumulated });
        }
        if (typeStream.status === "ready") {
          typeStream.write(delta);
          streamedToExternal = true;
        } else if (canInsertIntoMain) {
          canInsertIntoMain = await tryInsertIntoMainWindow(delta);
        }
      });
      const completed = await typeStream.close();

      const finalText = (polished || rawText).trim();
      lastDictation = finalText;

      if (streamedToExternal && completed) {
        return { delivery: "streamed", text: finalText, polished: Boolean(polished) };
      }
      if (typeStream.status !== "ready" && polished && canInsertIntoMain) {
        return { delivery: "inserted", text: finalText, polished: Boolean(polished) };
      }
      // If streaming had no deltas (fallback to rawText) or no live typing target was available:
      if (typeStream.status === "ready" && completed) {
        const delivery = await deliverPlainText(finalText);
        return { delivery, text: finalText, polished: Boolean(polished) };
      }
      clipboard.writeText(finalText);
      if (typeStream.status === "permission") {
        return { delivery: "permission", text: finalText, polished: Boolean(polished) };
      }
      return { delivery: "copied", text: finalText, polished: Boolean(polished) };
    } finally {
      await typeStream.close().catch(() => {});
      pasting = false;
    }
  });

  function waitForOverlayReady(timeoutMs = 5000) {
    if (dictationReady && overlayWindow && !overlayWindow.isDestroyed()) {
      return Promise.resolve(true);
    }
    return new Promise((resolve) => {
      let settled = false;
      const done = (ready) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        overlayReadyWaiters = overlayReadyWaiters.filter((fn) => fn !== done);
        resolve(ready);
      };
      const timer = setTimeout(() => done(false), timeoutMs);
      overlayReadyWaiters.push(done);
    });
  }

  async function startInline() {
    if (fixtureRun || isQuitting?.()) {
      throw new Error("当前环境无法启动语音录音。");
    }
    if (inlineSession) {
      throw new Error("上一段录音正在结束，请稍后重试。");
    }
    const active = { id: randomUUID(), recording: false, finishRequested: false };
    inlineSession = active;
    try {
      const win = prepareOverlay();
      const ready = await waitForOverlayReady();
      if (inlineSession !== active) return null;
      if (!ready || !win || win.isDestroyed()) {
        throw new Error("语音转录模块尚未就绪，请稍后重试。");
      }
      return await new Promise((resolve, reject) => {
        Object.assign(active, { resolve, reject });
        win.webContents.send("dictation:inline-command", { action: "start", sessionId: active.id });
      });
    } finally {
      if (inlineSession === active) inlineSession = null;
    }
  }

  function finishInline() {
    if (!inlineSession || !overlayWindow || overlayWindow.isDestroyed()) return;
    if (!inlineSession.recording) {
      inlineSession.finishRequested = true;
      return;
    }
    overlayWindow.webContents.send("dictation:inline-command", {
      action: "finish",
      sessionId: inlineSession.id,
    });
  }

  function cancelInline() {
    if (!inlineSession) return;
    setupGuide.cancelMicrophone();
    const active = inlineSession;
    inlineSession = null;
    if (active.resolve && overlayWindow && !overlayWindow.isDestroyed()) {
      overlayWindow.webContents.send("dictation:inline-command", {
        action: "cancel",
        sessionId: active.id,
      });
    }
    active.resolve?.(null);
  }

  ipcMain.on("dictation:inline-event", (event, payload) => {
    if (!overlaySender(event) || !inlineSession || !payload || payload.sessionId !== inlineSession.id) {
      return;
    }
    const mainWin = getMainWindow?.();
    if (payload.type === "recording") {
      inlineSession.recording = true;
      if (inlineSession.finishRequested) finishInline();
    }
    if (payload.type === "levels" || payload.type === "partial" || payload.type === "polishing" || payload.type === "recording") {
      if (mainWin && !mainWin.isDestroyed()) {
        mainWin.webContents.send("siada-dictation:inline-event", payload);
      }
      return;
    }
    const active = inlineSession;
    inlineSession = null;
    if (payload.type === "done") {
      const text = typeof payload.text === "string" ? payload.text : "";
      if (text) lastDictation = text;
      active.resolve({
        text,
        streamed: Boolean(payload.streamed),
        polished: Boolean(payload.polished),
      });
    } else if (payload.type === "cancelled") {
      active.resolve(null);
    } else if (payload.type === "error") {
      active.reject(new Error(typeof payload.message === "string" && payload.message ? payload.message : "实时转录失败，请重试。"));
    }
  });

  ipcMain.handle("dictation:polish-inline", async (event, text) => {
    if (!overlaySender(event) || typeof text !== "string" || !text.trim() || text.length > MAX_POLISH_TEXT_CHARS) {
      return { text: typeof text === "string" ? text.trim() : "", polished: false };
    }
    const rawText = text.trim();
    const polished = await streamPolishFromBackend(rawText, () => {});
    const finalText = (polished || rawText).trim();
    return { text: finalText, polished: Boolean(polished) };
  });

  function prepareShortcut(value) {
    const fallback = defaultDictationShortcut(platform);
    const next = value ?? fallback;
    if (isWin32 && next === "Fn") {
      throw new Error("Windows 不支持 Fn 键，请设置组合键（例如 Alt+Shift+Space 或 Control+Shift+D）。");
    }
    if (next === shortcut && (next === "Fn" || registeredShortcut === next || fixtureRun || !supportsDesktopDictation)) {
      return null;
    }
    const pattern = isWin32
      ? /^(?:(?:Control|Alt|Shift)\+){1,3}(?:[A-Z0-9]|Space|F(?:[1-9]|1[0-9]|2[0-4]))$/
      : /^(?:(?:Command|Control|Alt|Shift)\+){1,4}(?:[A-Z0-9]|Space|F(?:[1-9]|1[0-9]|2[0-4]))$/;
    if (next !== "Fn" && (typeof next !== "string" || !pattern.test(next))) {
      throw new Error(isWin32
        ? "请输入有效的组合键，例如 Alt+Shift+Space 或 Control+Shift+D。"
        : "请输入 Fn 或有效的组合键，例如 Control+Shift+D。");
    }
    const register = !fixtureRun && supportsDesktopDictation;
    const needsRegister = register && next !== "Fn" && registeredShortcut !== next;
    if (needsRegister && !globalShortcut.register(next, () => { if (shortcut === next) toggle(); })) {
      throw new Error("此快捷键无法注册，可能已被占用。请选择其他组合键。");
    }
    return {
      commit() {
        if (register && registeredShortcut && registeredShortcut !== next) {
          globalShortcut.unregister(registeredShortcut);
        }
        registeredShortcut = register && next !== "Fn" ? next : null;
        shortcut = next;
        fnHeld = pendingFnTap = false;
        if (started && isDarwin) restartFnMonitor();
      },
      cancel() { if (needsRegister) globalShortcut.unregister(next); },
    };
  }

  function start() {
    if (fixtureRun || !supportsDesktopDictation || disposed || started) return;
    started = true;
    if (isDarwin) {
      startFnMonitor();
    } else if (isWin32 && shortcut !== "Fn" && registeredShortcut !== shortcut) {
      try {
        prepareShortcut(shortcut)?.commit();
      } catch (error) {
        console.warn("Unable to register default dictation shortcut:", error.message);
      }
    }
    prepareOverlay();
  }

  function dispose() {
    disposed = true;
    setupGuide.dispose();
    cancelInline();
    void closeLiveTypeSession({ cancel: false });
    stopDisplayTracking();
    for (const helper of activeHelpers) {
      try { helper.kill(); } catch {}
    }
    activeHelpers.clear();
    if (fnMonitor) {
      try { fnMonitor.kill(); } catch {}
      fnMonitor = null;
    }
    if (permissionGuide) {
      try { permissionGuide.kill(); } catch {}
      permissionGuide = null;
    }
    if (!fixtureRun && registeredShortcut) {
      globalShortcut.unregister(registeredShortcut);
      registeredShortcut = null;
    }
    shortcut = defaultDictationShortcut(platform);
  }

  function getSettings() {
    const cfg = resolveDictationConfig({ userDataDir, pageOrigin: getPageOrigin?.() });
    return {
      polishEnabled: cfg.polishEnabled,
      dockEdge: cfg.dockEdge,
    };
  }

  function quickNoteOrigin(flash = false) {
    const cursor = screen.getCursorScreenPoint();
    const display = screen.getDisplayNearestPoint(cursor);
    return {
      edge: dockEdge,
      displayID: display.id,
      x: cursor.x - display.bounds.x,
      y: cursor.y - display.bounds.y,
      flash,
    };
  }

  function updateSettings(patch = {}) {
    const safePatch = {};
    if (typeof patch?.polishEnabled === "boolean") {
      safePatch.polishEnabled = patch.polishEnabled;
    }
    if (typeof patch?.dockEdge === "string") {
      safePatch.dockEdge = setDockEdge(patch.dockEdge);
    }
    if (Object.keys(safePatch).length > 0 && !writeConfigPatch(userDataDir, safePatch)) {
      throw new Error("无法保存实时转录设置");
    }
    const next = getSettings();
    if (overlayWindow && !overlayWindow.isDestroyed()) {
      overlayWindow.webContents.send("dictation:settings-changed", next);
    }
    return next;
  }

  return {
    dictationBaseUrl,
    permissionGuideUrl: setupGuide.guideUrl,
    isDictationContents,
    checkMediaPermission,
    isAllowedStreamOrigin,
    getConnectSrcDirective,
    start,
    prepareShortcut,
    toggle,
    startInline,
    finishInline,
    cancelInline,
    prepareOverlay,
    refreshOverlayConnection,
    setDockEdge,
    getDockEdge: () => dockEdge,
    quickNoteOrigin,
    getSettings,
    updateSettings,
    controlVoiceAssistant: voiceAssistant,
    voiceSettings: (request) => requestVoiceSettings(sendVoiceCommand, request),
    copyLast: () => { if (lastDictation) clipboard.writeText(lastDictation); },
    getLastDictation: () => lastDictation,
    enableAccessibility: () => requestPermissionSetup({ force: true }),
    dispose,
  };
}

module.exports = {
  DEFAULT_CLUSTER,
  DEFAULT_STREAM_URL,
  DEFAULT_DOCK_EDGE,
  MAX_POLISH_TEXT_CHARS,
  computePolishTimeoutMs,
  computeLiveTypeDiff,
  normalizeDockEdge,
  resolveDisplayDockInsets,
  getOverlayBounds,
  validateStreamUrl,
  resolveDictationConfig,
  createDictationController,
};
