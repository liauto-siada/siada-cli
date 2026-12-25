/**
 * Generic Remote Agent Bridge (Cloud / External WebSocket Channel).
 *
 * Runs alongside the existing local ACP proxy channel without modifying or
 * interfering with local CLI workflows. Allows any remote agent backend to
 * connect via outbound WebSocket (`ws://` / `wss://`) using a user-scoped
 * bearer token, while strictly scoping all browser operations to a single
 * explicitly authorized tab.
 *
 * Open-source boundary:
 * - Contains NO hardcoded backend URLs or internal company domains.
 * - Connection URL & token are supplied at runtime via extension UI or
 *   `externally_connectable` origins configured at build time.
 * - Reuses `executeBrowserTool` from `./tools/browser` for rich reading,
 *   annotation, PDF rendering, replay, and screenshots, plus lightweight
 *   single-tab CDP/DOM interaction primitives (`snapshot`, `click`, `type`,
 *   `press_key`, `scroll`, `navigate`).
 */

import type { BrowserToolParams } from "@chrome-acp/shared/acp";
import { executeBrowserTool } from "./tools/browser";

export const REMOTE_BRIDGE_STORAGE_KEY = "remote_bridge_config";
export const REMOTE_BRIDGE_ALARM = "remote-bridge-keepalive";
const DEFAULT_WS_PATH = "/ws/chrome-bridge";

export interface AuthorizedTabInfo {
  id: number;
  url: string;
  title: string;
}

export interface RemoteBridgeConfig {
  serverUrl: string;
  token: string;
  authorizedTabIds: number[];
  protectedHostOrigins?: string[];
  trustedOrigins?: string[];
}

/**
 * Only allow HTTPS origins or loopback HTTP origins (localhost / 127.0.0.1 / [::1])
 * to initiate Remote Bridge pairing from a web page.
 */
export function isSecureWebOrigin(origin: string | null | undefined): boolean {
  if (!origin) return false;
  try {
    const u = new URL(origin);
    if (u.protocol === "https:") return true;
    if (u.protocol === "http:") {
      return u.hostname === "localhost" || u.hostname === "127.0.0.1" || u.hostname === "[::1]";
    }
    return false;
  } catch {
    return false;
  }
}

export interface RemoteBridgeStatus {
  connected: boolean;
  serverUrl: string;
  authorizedTab: AuthorizedTabInfo | null;
  authorizedTabs: AuthorizedTabInfo[];
  lastError: string | null;
}

interface IncomingCommandMessage {
  type: "command";
  request_id: string;
  action: string;
  params?: Record<string, unknown>;
}

/**
 * Normalize a user/frontend-provided server URL into a WebSocket URL with
 * `?token=...`. Accepts `ws://`, `wss://`, `http://`, or `https://`.
 * If no path is given (or path is `/`), defaults to `/ws/chrome-bridge`.
 */
export function buildRemoteBridgeWsUrl(serverUrl: string, token: string): string {
  const raw = serverUrl.trim();
  if (!raw) throw new Error("Server URL is required");
  if (!token || !token.trim()) throw new Error("Bridge token is required");

  const parsed = new URL(raw);
  if (parsed.protocol === "http:") {
    parsed.protocol = "ws:";
  } else if (parsed.protocol === "https:") {
    parsed.protocol = "wss:";
  } else if (parsed.protocol !== "ws:" && parsed.protocol !== "wss:") {
    throw new Error(`Unsupported bridge protocol: ${parsed.protocol}`);
  }

  if (!parsed.pathname || parsed.pathname === "/") {
    parsed.pathname = DEFAULT_WS_PATH;
  }
  parsed.searchParams.set("token", token.trim());
  return parsed.toString();
}

/**
 * Check whether an incoming command targets one of chrome-acp's shared
 * `executeBrowserTool` actions, and build the scoped params with `tabId`
 * strictly pinned to `authorizedTabId`.
 */
export function mapToSharedBrowserTool(
  action: string,
  params: Record<string, unknown>,
  authorizedTabId: number,
): BrowserToolParams | null {
  switch (action) {
    case "read":
    case "get_text":
      return {
        action: "read",
        tabId: authorizedTabId,
        offset: typeof params.offset === "number" ? params.offset : 0,
        limit: typeof params.limit === "number" ? params.limit : undefined,
      };
    case "execute":
      return {
        action: "execute",
        tabId: authorizedTabId,
        script: String(params.script ?? ""),
      };
    case "paragraphs":
      return { action: "paragraphs", tabId: authorizedTabId };
    case "annotate":
      return {
        action: "annotate",
        tabId: authorizedTabId,
        items: (params.items as BrowserToolParams extends { items?: infer I } ? I : never) ?? [],
      } as BrowserToolParams;
    case "replay":
      return {
        action: "replay",
        tabId: authorizedTabId,
        steps: (params.steps as BrowserToolParams extends { steps?: infer S } ? S : never) ?? [],
      } as BrowserToolParams;
    case "pdf_render":
      return {
        action: "pdf_render",
        tabId: authorizedTabId,
        ...(params as Record<string, unknown>),
      } as BrowserToolParams;
    default:
      return null;
  }
}

export function registerRemoteBridge(api: typeof chrome): void {
  let ws: WebSocket | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let attachedDebuggerTabId: number | null = null;

  let config: RemoteBridgeConfig = {
    serverUrl: "",
    token: "",
    authorizedTabIds: [],
    protectedHostOrigins: [],
    trustedOrigins: [],
  };
  let authorizedTabs: AuthorizedTabInfo[] = [];
  const protectedHostTabIds = new Set<number>();
  const agentOwnedTabIds = new Set<number>();
  let connected = false;
  let lastError: string | null = null;

  function extractOrigin(url?: string): string | null {
    if (!url) return null;
    try {
      const u = new URL(url);
      if (u.protocol === "http:" || u.protocol === "https:") {
        return u.origin;
      }
    } catch {
      // ignore invalid url
    }
    return null;
  }

  function recordProtectedHost(sender: chrome.runtime.MessageSender): void {
    const tabId = sender.tab?.id;
    if (typeof tabId === "number") {
      protectedHostTabIds.add(tabId);
    }
    const origin = extractOrigin(sender.tab?.url || sender.url);
    if (origin) {
      const list = config.protectedHostOrigins ?? [];
      if (!list.includes(origin)) {
        config.protectedHostOrigins = [...list, origin];
        void saveConfig();
      }
    }
  }

  function isProtectedHostTab(tab: { id?: number; url?: string }): boolean {
    if (typeof tab.id === "number" && protectedHostTabIds.has(tab.id)) {
      return true;
    }
    const origin = extractOrigin(tab.url);
    if (origin && (config.protectedHostOrigins ?? []).includes(origin)) {
      return true;
    }
    return false;
  }

  function getStatus(): RemoteBridgeStatus {
    return {
      connected,
      serverUrl: config.serverUrl,
      authorizedTab: authorizedTabs[0] ?? null,
      authorizedTabs: [...authorizedTabs],
      lastError,
    };
  }

  async function saveConfig(): Promise<void> {
    await api.storage.local.set({ [REMOTE_BRIDGE_STORAGE_KEY]: config });
  }

  async function loadConfig(): Promise<void> {
    const stored = await api.storage.local.get(REMOTE_BRIDGE_STORAGE_KEY);
    const saved = stored?.[REMOTE_BRIDGE_STORAGE_KEY] as
      | (Partial<RemoteBridgeConfig> & { authorizedTabId?: number | null })
      | undefined;
    if (!saved) return;
    let tabIds: number[] = [];
    if (Array.isArray(saved.authorizedTabIds)) {
      tabIds = saved.authorizedTabIds.filter((id): id is number => typeof id === "number");
    } else if (typeof saved.authorizedTabId === "number") {
      tabIds = [saved.authorizedTabId];
    }
    const hostOrigins = Array.isArray(saved.protectedHostOrigins)
      ? saved.protectedHostOrigins.filter((o): o is string => typeof o === "string" && o.length > 0)
      : [];
    const trustedOrigins = Array.isArray(saved.trustedOrigins)
      ? saved.trustedOrigins.filter((o): o is string => typeof o === "string" && o.length > 0)
      : [];
    config = {
      serverUrl: typeof saved.serverUrl === "string" ? saved.serverUrl : "",
      token: typeof saved.token === "string" ? saved.token : "",
      authorizedTabIds: Array.from(new Set(tabIds)),
      protectedHostOrigins: Array.from(new Set(hostOrigins)),
      trustedOrigins: Array.from(new Set(trustedOrigins)),
    };
  }

  function sendJson(payload: Record<string, unknown>): void {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
    }
  }

  async function refreshAuthorizedTabs(): Promise<AuthorizedTabInfo[]> {
    const validIds: number[] = [];
    const resolved: AuthorizedTabInfo[] = [];
    for (const tabId of config.authorizedTabIds) {
      try {
        const tab = await api.tabs.get(tabId);
        if (tab && tab.id != null) {
          validIds.push(tab.id);
          resolved.push({
            id: tab.id,
            url: tab.url || "",
            title: tab.title || "",
          });
        }
      } catch {
        // Tab no longer exists; prune it
      }
    }
    config.authorizedTabIds = validIds;
    authorizedTabs = resolved;
    return resolved;
  }

  // ── Single-tab CDP helpers (strictly scoped to config.authorizedTabId) ───

  api.debugger.onDetach.addListener((source) => {
    if (source?.tabId === attachedDebuggerTabId) {
      attachedDebuggerTabId = null;
    }
  });

  async function detachDebugger(): Promise<void> {
    if (attachedDebuggerTabId == null) return;
    const tabId = attachedDebuggerTabId;
    attachedDebuggerTabId = null;
    try {
      await api.debugger.detach({ tabId });
    } catch {
      // Ignore detach errors when tab is already closed
    }
  }

  async function cdpSend(
    tabId: number,
    method: string,
    params: Record<string, unknown> = {},
  ): Promise<unknown> {
    if (attachedDebuggerTabId !== tabId) {
      if (attachedDebuggerTabId != null) await detachDebugger();
      await api.debugger.attach({ tabId }, "1.3");
      attachedDebuggerTabId = tabId;
    }
    return api.debugger.sendCommand({ tabId }, method, params);
  }

  const _MUTATING_ACTIONS = new Set([
    "navigate",
    "click",
    "type",
    "press_key",
    "scroll",
    "execute",
    "annotate",
    "replay",
  ]);

  async function resolveTargetTab(
    params: Record<string, unknown>,
    opts: { allowActiveFallback?: boolean; forbidHost?: boolean } = {},
  ): Promise<AuthorizedTabInfo> {
    const allowActiveFallback = opts.allowActiveFallback ?? true;
    const forbidHost = opts.forbidHost ?? false;

    const explicitId = typeof params.tab_id === "number"
      ? params.tab_id
      : typeof params.tabId === "number"
        ? params.tabId
        : null;
    if (explicitId != null) {
      const tab = await api.tabs.get(explicitId);
      if (!tab || tab.id == null) throw new Error(`Tab ${explicitId} not found`);
      const info = { id: tab.id, url: tab.url || "", title: tab.title || "" };
      if (forbidHost && isProtectedHostTab(info)) {
        throw new Error(
          "Refused: cannot modify or navigate the Siada-Pro host tab. Specify another tab_id or call browser_navigate without tab_id to open a new tab.",
        );
      }
      return info;
    }

    // Prefer Agent-owned tabs first, then non-host authorized tabs
    for (const ownedId of Array.from(agentOwnedTabIds).reverse()) {
      try {
        const tab = await api.tabs.get(ownedId);
        if (tab && tab.id != null) {
          const info = { id: tab.id, url: tab.url || "", title: tab.title || "" };
          if (!forbidHost || !isProtectedHostTab(info)) return info;
        } else {
          agentOwnedTabIds.delete(ownedId);
        }
      } catch {
        agentOwnedTabIds.delete(ownedId);
      }
    }

    const authTabs = await refreshAuthorizedTabs();
    const safeAuth = forbidHost ? authTabs.filter((t) => !isProtectedHostTab(t)) : authTabs;
    if (safeAuth.length > 0) return safeAuth[0];

    if (allowActiveFallback) {
      const [active] = await api.tabs.query({ active: true, lastFocusedWindow: true });
      if (active?.id != null) {
        const info = { id: active.id, url: active.url || "", title: active.title || "" };
        if (!forbidHost || !isProtectedHostTab(info)) {
          return info;
        }
      }
    }

    throw new Error(
      "No target tab specified. Call browser_list_tabs first to choose a tab_id, or call browser_navigate to open a new tab.",
    );
  }

  // ── Command dispatcher (supports any open tab via tab_id, or default tab) ─

  async function executeSingleTabAction(
    action: string,
    params: Record<string, unknown>,
  ): Promise<unknown> {
    if (action === "list_tabs" || action === "tabs") {
      const allTabs = await api.tabs.query({});
      const tabs = allTabs
        .filter(
          (t) =>
            typeof t.id === "number" &&
            /^https?:\/\//i.test(t.url || "") &&
            !isProtectedHostTab({ id: t.id, url: t.url }),
        )
        .map((t) => ({
          id: t.id!,
          title: t.title || t.url || "",
          url: t.url || "",
          active: Boolean(t.active),
          authorized: config.authorizedTabIds.includes(t.id!),
          agent_owned: agentOwnedTabIds.has(t.id!),
        }));
      return { tabs };
    }

    if (action === "get_page_info") {
      try {
        const tab = await resolveTargetTab(params, { allowActiveFallback: true, forbidHost: true });
        return { tab };
      } catch {
        return { tab: null };
      }
    }

    // `navigate` always opens a new tab unless an explicit non-host tab_id is given,
    // so it can never overwrite the user's current page or Siada-Pro host tab.
    if (action === "navigate") {
      const targetUrl = String(params.url ?? "").trim();
      if (!/^https?:\/\//i.test(targetUrl)) {
        throw new Error("Only http:// and https:// URLs are allowed");
      }
      const explicitId = typeof params.tab_id === "number"
        ? params.tab_id
        : typeof params.tabId === "number"
          ? params.tabId
          : null;

      if (explicitId != null) {
        const existing = await api.tabs.get(explicitId);
        if (existing?.id != null && !isProtectedHostTab({ id: existing.id, url: existing.url })) {
          await api.tabs.update(existing.id, { url: targetUrl });
          const updatedTabs = await refreshAuthorizedTabs();
          sendJson({ type: "tab_updated", tab: updatedTabs[0] ?? null, tabs: updatedTabs });
          return { navigated: true, created_new_tab: false, tab_id: existing.id, url: targetUrl };
        }
      }

      const created = await api.tabs.create({ url: targetUrl, active: false });
      if (created.id != null) {
        agentOwnedTabIds.add(created.id);
      }
      return {
        navigated: true,
        created_new_tab: true,
        tab_id: created.id ?? null,
        url: targetUrl,
      };
    }

    const isMutating = _MUTATING_ACTIONS.has(action);
    const tab = await resolveTargetTab(params, {
      allowActiveFallback: !isMutating,
      forbidHost: isMutating,
    });
    const tabId = tab.id;

    // 0. Background screenshot via CDP `Page.captureScreenshot` so it never steals
    //    focus away from the user's Siada-Pro tab (unlike `captureVisibleTab`).
    if (action === "screenshot") {
      const shot = (await cdpSend(tabId, "Page.captureScreenshot", {
        format: "jpeg",
        quality: 80,
        fromSurface: true,
      })) as { data?: string } | undefined;
      if (!shot?.data) {
        throw new Error("CDP Page.captureScreenshot returned empty image data");
      }
      return {
        tabId,
        url: tab.url,
        title: tab.title,
        mimeType: "image/jpeg",
        data: shot.data,
      };
    }

    // 1. Reuse chrome-acp's shared executeBrowserTool whenever applicable
    const sharedParams = mapToSharedBrowserTool(action, params, tabId);
    if (sharedParams) {
      return executeBrowserTool(sharedParams);
    }

    // 2. Lightweight interactive primitives scoped strictly to `tabId`

    if (action === "scroll") {
      const deltaY = Number(params.delta_y ?? params.deltaY ?? 600);
      const [{ result }] = await api.scripting.executeScript({
        target: { tabId },
        func: (dy: number) => {
          window.scrollBy({ top: dy, behavior: "instant" });
          return { scrollY: window.scrollY, scrollHeight: document.documentElement.scrollHeight };
        },
        args: [deltaY],
      });
      return result;
    }

    if (action === "snapshot") {
      const maxElements = Math.min(200, Math.max(10, Number(params.max_elements ?? 80)));
      const [{ result }] = await api.scripting.executeScript({
        target: { tabId },
        func: (limit: number) => {
          const selectors = "a,button,input,textarea,select,[role='button'],[role='link'],[contenteditable='true']";
          const nodes = Array.from(document.querySelectorAll(selectors)).slice(0, limit);
          const elements = nodes.map((el, idx) => {
            const rect = el.getBoundingClientRect();
            const htmlEl = el as HTMLElement;
            return {
              index: idx,
              tag: el.tagName.toLowerCase(),
              text: (htmlEl.innerText || el.getAttribute("aria-label") || el.getAttribute("placeholder") || "")
                .trim()
                .slice(0, 120),
              x: Math.round(rect.left + rect.width / 2),
              y: Math.round(rect.top + rect.height / 2),
              visible: rect.width > 0 && rect.height > 0,
            };
          });
          return { url: location.href, title: document.title, elements };
        },
        args: [maxElements],
      });
      return result;
    }

    if (action === "click") {
      const x = Math.round(Number(params.x));
      const y = Math.round(Number(params.y));
      if (Number.isNaN(x) || Number.isNaN(y)) {
        throw new Error("click requires numeric x and y coordinates");
      }
      await cdpSend(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y });
      await cdpSend(tabId, "Input.dispatchMouseEvent", {
        type: "mousePressed",
        x,
        y,
        button: "left",
        clickCount: 1,
      });
      await cdpSend(tabId, "Input.dispatchMouseEvent", {
        type: "mouseReleased",
        x,
        y,
        button: "left",
        clickCount: 1,
      });
      return { clicked: true, x, y };
    }

    if (action === "type") {
      const text = String(params.text ?? "");
      if (typeof params.x === "number" && typeof params.y === "number") {
        await executeSingleTabAction("click", { x: params.x, y: params.y, tab_id: tabId });
      }
      await cdpSend(tabId, "Input.insertText", { text });
      return { typed: true, length: text.length };
    }

    if (action === "press_key") {
      const key = String(params.key ?? "Enter");
      await cdpSend(tabId, "Input.dispatchKeyEvent", { type: "keyDown", key });
      await cdpSend(tabId, "Input.dispatchKeyEvent", { type: "keyUp", key });
      return { pressed: key };
    }

    throw new Error(`Unsupported Remote Bridge action: ${action}`);
  }

  // ── WebSocket lifecycle ──────────────────────────────────────────────────

  function clearReconnect(): void {
    if (reconnectTimer != null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  }

  function disconnect(clearStored = false): void {
    clearReconnect();
    connected = false;
    void detachDebugger();
    if (ws) {
      try {
        ws.close(1000, "Client disconnected");
      } catch {
        // Ignore close errors
      }
      ws = null;
    }
    if (clearStored) {
      config = { serverUrl: "", token: "", authorizedTabIds: [] };
      authorizedTabs = [];
      lastError = null;
      void saveConfig();
    }
  }

  async function connect(): Promise<RemoteBridgeStatus> {
    clearReconnect();
    if (!config.serverUrl || !config.token) {
      lastError = "Missing serverUrl or token";
      return getStatus();
    }

    let wsUrl: string;
    try {
      wsUrl = buildRemoteBridgeWsUrl(config.serverUrl, config.token);
    } catch (err) {
      lastError = err instanceof Error ? err.message : String(err);
      return getStatus();
    }

    if (ws) {
      try {
        ws.close(1000, "Reconnecting");
      } catch {
        // Ignore
      }
      ws = null;
    }

    const socket = new WebSocket(wsUrl);
    ws = socket;
    lastError = null;

    socket.onopen = () => {
      void (async () => {
        if (ws !== socket) return;
        connected = true;
        lastError = null;
        const tabs = await refreshAuthorizedTabs();
        sendJson({ type: "hello", tab: tabs[0] ?? null, tabs });
      })();
    };

    socket.onmessage = (event: MessageEvent) => {
      void (async () => {
        let msg: Partial<IncomingCommandMessage> & { type?: string };
        try {
          msg = JSON.parse(String(event.data));
        } catch {
          return;
        }
        if (msg.type === "ping") {
          sendJson({ type: "pong" });
          return;
        }
        if (msg.type !== "command" || !msg.request_id || !msg.action) return;

        try {
          const data = await executeSingleTabAction(msg.action, msg.params ?? {});
          sendJson({ type: "response", request_id: msg.request_id, ok: true, data });
        } catch (err) {
          sendJson({
            type: "response",
            request_id: msg.request_id,
            ok: false,
            error: err instanceof Error ? err.message : String(err),
          });
        }
      })();
    };

    socket.onerror = () => {
      if (ws !== socket) return;
      lastError = "Remote Bridge WebSocket error";
    };

    socket.onclose = (ev) => {
      if (ws !== socket) return;
      connected = false;
      ws = null;
      if (ev.code === 4401) {
        lastError = "Invalid or rotated bridge token";
        return;
      }
      if (config.serverUrl && config.token) {
        reconnectTimer = setTimeout(() => void connect(), 5000);
      }
    };

    return getStatus();
  }

  async function authorizeActiveTab(explicitTabId?: number): Promise<AuthorizedTabInfo | null> {
    let targetId: number | null = null;
    if (typeof explicitTabId === "number") {
      targetId = explicitTabId;
    } else {
      const [active] = await api.tabs.query({ active: true, currentWindow: true });
      targetId = active?.id ?? null;
    }
    if (targetId != null && !config.authorizedTabIds.includes(targetId)) {
      config.authorizedTabIds.push(targetId);
    }
    const tabs = await refreshAuthorizedTabs();
    await saveConfig();
    const target = tabs.find((t) => t.id === targetId) ?? tabs[0] ?? null;
    sendJson({ type: "tab_updated", tab: tabs[0] ?? null, tabs });
    return target;
  }

  async function toggleAuthorizedTab(
    tabId: number,
  ): Promise<{ authorized: boolean; tab: AuthorizedTabInfo | null; tabs: AuthorizedTabInfo[] }> {
    const idx = config.authorizedTabIds.indexOf(tabId);
    let authorized: boolean;
    if (idx >= 0) {
      config.authorizedTabIds.splice(idx, 1);
      authorized = false;
      if (attachedDebuggerTabId === tabId) {
        void detachDebugger();
      }
    } else {
      config.authorizedTabIds.push(tabId);
      authorized = true;
    }
    const tabs = await refreshAuthorizedTabs();
    await saveConfig();
    sendJson({ type: "tab_updated", tab: tabs[0] ?? null, tabs });
    return { authorized, tab: tabs[0] ?? null, tabs };
  }

  // Keep authorized tab metadata synced and auto-revoke closed tabs
  api.tabs.onRemoved.addListener((tabId) => {
    protectedHostTabIds.delete(tabId);
    agentOwnedTabIds.delete(tabId);
    if (!config.authorizedTabIds.includes(tabId)) return;
    config.authorizedTabIds = config.authorizedTabIds.filter((id) => id !== tabId);
    authorizedTabs = authorizedTabs.filter((t) => t.id !== tabId);
    if (attachedDebuggerTabId === tabId) {
      void detachDebugger();
    }
    void saveConfig();
    sendJson({ type: "tab_updated", tab: authorizedTabs[0] ?? null, tabs: authorizedTabs });
  });

  api.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
    if (!config.authorizedTabIds.includes(tabId)) return;
    if (changeInfo.url || changeInfo.title) {
      const updatedInfo: AuthorizedTabInfo = {
        id: tabId,
        url: tab.url || "",
        title: tab.title || "",
      };
      const existingIdx = authorizedTabs.findIndex((t) => t.id === tabId);
      if (existingIdx >= 0) {
        authorizedTabs[existingIdx] = updatedInfo;
      } else {
        authorizedTabs.push(updatedInfo);
      }
      sendJson({ type: "tab_updated", tab: authorizedTabs[0] ?? null, tabs: authorizedTabs });
    }
  });

  // Periodic keepalive for MV3 service worker
  api.alarms.create(REMOTE_BRIDGE_ALARM, { periodInMinutes: 0.5 });
  api.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name !== REMOTE_BRIDGE_ALARM) return;
    if (ws && ws.readyState === WebSocket.OPEN) {
      sendJson({ type: "ping" });
    } else if (config.serverUrl && config.token && !ws) {
      void connect();
    }
  });

  // ── Origin-based user confirmation for web page RPCs (MetaMask model) ─────
  interface PendingApproval {
    id: string;
    origin: string;
    serverUrl: string;
    windowId?: number;
    timer: ReturnType<typeof setTimeout>;
    resolve: (approved: boolean) => void;
  }
  const pendingApprovals = new Map<string, PendingApproval>();
  const APPROVAL_TIMEOUT_MS = 60_000;

  function isExtensionPageSender(sender: chrome.runtime.MessageSender): boolean {
    const extPrefix = `chrome-extension://${api.runtime.id}/`;
    const senderUrl = sender.url || sender.tab?.url || "";
    return senderUrl.startsWith(extPrefix);
  }

  function isWebPageSender(sender: chrome.runtime.MessageSender): boolean {
    return Boolean(sender.tab) && !isExtensionPageSender(sender);
  }

  function getSenderOrigin(sender: chrome.runtime.MessageSender): string | null {
    return extractOrigin(sender.origin || sender.tab?.url || sender.url);
  }

  function isOriginTrusted(origin: string | null): boolean {
    return Boolean(origin && (config.trustedOrigins ?? []).includes(origin));
  }

  function settleApproval(approvalId: string, approved: boolean): boolean {
    const pending = pendingApprovals.get(approvalId);
    if (!pending) return false;
    pendingApprovals.delete(approvalId);
    clearTimeout(pending.timer);
    pending.resolve(approved);
    return true;
  }

  if (api.windows?.onRemoved) {
    api.windows.onRemoved.addListener((closedWindowId) => {
      for (const [id, pending] of pendingApprovals.entries()) {
        if (pending.windowId === closedWindowId) {
          settleApproval(id, false);
        }
      }
    });
  }

  async function requestUserOriginApproval(origin: string, serverUrl: string): Promise<boolean> {
    const approvalId = `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
    return new Promise<boolean>((resolve) => {
      const timer = setTimeout(() => {
        const p = pendingApprovals.get(approvalId);
        if (p?.windowId != null) {
          void api.windows?.remove(p.windowId).catch(() => {});
        }
        settleApproval(approvalId, false);
      }, APPROVAL_TIMEOUT_MS);

      const pending: PendingApproval = { id: approvalId, origin, serverUrl, timer, resolve };
      pendingApprovals.set(approvalId, pending);

      const confirmUrl = api.runtime.getURL(
        `dist/remote-bridge-confirm.html?id=${encodeURIComponent(approvalId)}`,
      );
      void api.windows
        .create({
          url: confirmUrl,
          type: "popup",
          width: 440,
          height: 410,
          focused: true,
        })
        .then((win) => {
          if (win?.id != null) {
            pending.windowId = win.id;
          }
        })
        .catch(() => {
          settleApproval(approvalId, false);
        });
    });
  }

  // Shared message handler for extension UI and content-script forwarded web RPCs
  function handleBridgeMessage(
    message: Record<string, unknown>,
    sender: chrome.runtime.MessageSender,
    sendResponse: (resp: unknown) => void,
  ): boolean {
    const type = message?.type;

    // Approval popup internal RPCs — strictly restricted to extension pages
    if (type === "remote_bridge_approval_get") {
      if (!isExtensionPageSender(sender)) {
        sendResponse({ ok: false, error: "Forbidden" });
        return false;
      }
      const approvalId = String(message.approvalId ?? "");
      const pending = pendingApprovals.get(approvalId);
      if (!pending) {
        sendResponse({ ok: false, error: "授权请求已过期或不存在" });
        return false;
      }
      sendResponse({ ok: true, origin: pending.origin, serverUrl: pending.serverUrl });
      return false;
    }

    if (type === "remote_bridge_approval_decision") {
      if (!isExtensionPageSender(sender)) {
        sendResponse({ ok: false, error: "Forbidden" });
        return false;
      }
      const approvalId = String(message.approvalId ?? "");
      const approved = Boolean(message.approved);
      const settled = settleApproval(approvalId, approved);
      sendResponse({ ok: settled });
      return false;
    }

    const fromWeb = isWebPageSender(sender);
    const webOrigin = fromWeb ? getSenderOrigin(sender) : null;

    if (fromWeb && !isSecureWebOrigin(webOrigin)) {
      sendResponse({ ok: false, error: "仅允许 HTTPS 或本机 localhost 站点发起远程桥接请求" });
      return false;
    }

    if (type === "remote_bridge_ping") {
      sendResponse({
        ok: true,
        version: api.runtime.getManifest().version,
        trusted: !fromWeb || isOriginTrusted(webOrigin),
        status: !fromWeb || isOriginTrusted(webOrigin) ? getStatus() : { connected: false },
      });
      return false;
    }

    if (fromWeb && !isOriginTrusted(webOrigin) && type !== "remote_bridge_connect") {
      sendResponse({
        ok: false,
        requiresApproval: true,
        error: "当前站点尚未授权，请点击「一键连接」并在弹出的 Siada 扩展窗口中确认授权",
      });
      return false;
    }

    if (type === "remote_bridge_status") {
      sendResponse({ ok: true, status: getStatus() });
      return false;
    }
    if (type === "remote_bridge_connect") {
      void (async () => {
        try {
          const serverUrl = String(message.serverUrl ?? "");
          const token = String(message.token ?? "");
          // Validate URL/token before prompting or mutating state
          buildRemoteBridgeWsUrl(serverUrl, token);

          if (fromWeb && webOrigin && !isOriginTrusted(webOrigin)) {
            const approved = await requestUserOriginApproval(webOrigin, serverUrl.trim());
            if (!approved) {
              sendResponse({ ok: false, error: "用户已拒绝本次连接授权" });
              return;
            }
            const trusted = config.trustedOrigins ?? [];
            if (!trusted.includes(webOrigin)) {
              config.trustedOrigins = [...trusted, webOrigin];
            }
          }

          if (fromWeb) {
            recordProtectedHost(sender);
          }

          config.serverUrl = serverUrl.trim();
          config.token = token.trim();
          // Never auto-authorize the Siada-Pro host tab itself
          if (typeof message.tabId === "number" && !protectedHostTabIds.has(message.tabId)) {
            await authorizeActiveTab(message.tabId);
          } else {
            // Prune any previously auto-authorized host tabs
            const tabs = await refreshAuthorizedTabs();
            const nonHostIds = tabs.filter((t) => !isProtectedHostTab(t)).map((t) => t.id);
            config.authorizedTabIds = nonHostIds;
            await refreshAuthorizedTabs();
            await saveConfig();
          }
          const status = await connect();
          sendResponse({ ok: true, status });
        } catch (err) {
          sendResponse({ ok: false, error: err instanceof Error ? err.message : String(err) });
        }
      })();
      return true;
    }
    if (type === "remote_bridge_authorize_current_tab") {
      void (async () => {
        const tab = await authorizeActiveTab(
          typeof message.tabId === "number" ? message.tabId : undefined,
        );
        sendResponse({ ok: true, tab, tabs: [...authorizedTabs], status: getStatus() });
      })();
      return true;
    }
    if (type === "remote_bridge_toggle_tab") {
      void (async () => {
        if (typeof message.tabId !== "number") {
          sendResponse({ ok: false, error: "tabId is required" });
          return;
        }
        const result = await toggleAuthorizedTab(message.tabId);
        sendResponse({ ok: true, ...result, status: getStatus() });
      })();
      return true;
    }
    if (type === "remote_bridge_list_tabs") {
      void (async () => {
        await refreshAuthorizedTabs();
        const allTabs = await api.tabs.query({});
        const senderWindowId = sender.tab?.windowId;
        const tabs = allTabs
          .filter((t) => typeof t.id === "number" && /^https?:\/\//i.test(t.url || ""))
          .sort((a, b) => Number(b.windowId === senderWindowId) - Number(a.windowId === senderWindowId))
          .map((t) => ({
            id: t.id!,
            title: t.title || t.url || "",
            url: t.url || "",
            active: Boolean(t.active),
            authorized: config.authorizedTabIds.includes(t.id!),
          }));
        sendResponse({ ok: true, tabs, status: getStatus() });
      })();
      return true;
    }
    if (type === "remote_bridge_disconnect") {
      disconnect(Boolean(message.clearConfig));
      sendResponse({ ok: true, status: getStatus() });
      return false;
    }
    return false;
  }

  api.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (!message || typeof message !== "object") return false;
    return handleBridgeMessage(message as Record<string, unknown>, sender, sendResponse);
  });

  if (api.runtime.onMessageExternal) {
    api.runtime.onMessageExternal.addListener((message, sender, sendResponse) => {
      if (!message || typeof message !== "object") return false;
      recordProtectedHost(sender);
      return handleBridgeMessage(message as Record<string, unknown>, sender, sendResponse);
    });
  }

  // Restore persisted Remote Bridge session on service worker startup
  void loadConfig().then(() => {
    if (config.serverUrl && config.token) {
      void connect();
    }
  });
}
