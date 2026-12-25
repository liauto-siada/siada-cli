import { escapeText } from './text.js';
import { renderMarkdown } from './markdown.js';
import { icon } from './icons.js';
import { JOURNAL_CONTEXT, journalUserText, hasJournalContext } from './conversation-context.js';
import { attachmentAccept, conversationFileBlocks, validateConversationFiles } from './conversation-attachments.js';
import { journalMentionAt, journalMentionContext, linkifyJournalReferences, searchJournalMentions } from './conversation-journal.js';

const META_KEY = 'siada:acp-client';
const DRAFT_KEY = 'siada:acp-drafts';
const text = (value) => typeof value === 'string' ? value : JSON.stringify(value ?? '', null, 2);
const esc = (value) => escapeText(text(value));
function errorText(error) {
  const message = error?.data?.details || error?.message || '请求未完成。';
  if (globalThis.siadaDesktop?.openSettings && /api[_ ]?key.*(?:required|missing|must be set|not configured)|expected one of api_key, auth_token/i.test(message)) {
    return '请在「更多 → 设置 → 主模型」中配置模型服务和 API Key。';
  }
  return message;
}
const missingSession = (error) => errorText(error).startsWith('Session not found in workspace ');
const configValues = (option) => (option.options || []).flatMap((item) => item.options || [item]);
const workspaceName = (cwd) => cwd.replace(/[\\/]+$/, '').split(/[\\/]/).at(-1) || cwd || '未知工作区';
const sessionActivityTime = (item) => {
  const recorded = Math.max(item.activityAt ?? -Infinity, item.lastPromptAt ?? -Infinity);
  return Number.isFinite(recorded) ? recorded : Date.parse(item.updatedAt);
};
const compactTokens = new Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 1 });
const cliTurnLabels = { running: '运行中', completed: '已完成', failed: '执行失败', cancelled: '已取消' };

/** Shared ACP session state and operations. The host owns processes and replay. */
export function createAcpSessionClient({
  fetchImpl = globalThis.fetch, WebSocketImpl = globalThis.WebSocket,
  openSocket = (url) => new WebSocketImpl(url.href),
  storage = globalThis.localStorage, changed = () => {},
  getOrigin = () => globalThis.location?.href || 'http://localhost',
  clientId, workspace, mcpServers = [], clientName = 'siada-web',
  targetSession = () => '', navigate = () => {}, onFrame = () => {},
  promptTimeouts,
} = {}) {
  function read(key, fallback) {
    try { return JSON.parse(storage.getItem(key)) || fallback; } catch { return fallback; }
  }
  const meta = read(META_KEY, {});
  meta.clientId = clientId || meta.clientId || crypto.randomUUID();
  meta.journalContexts ||= {};
  const drafts = read(DRAFT_KEY, {});
  const sessions = new Map();
  const unavailableSessions = new Set();
  const requests = new Map();
  const waiting = new Map();
  const preservedDraftPrompts = new Set();
  const permissions = new Map();
  const client = {
    sessions, permissions, activeId: meta.activeId || '', workspace: meta.workspace || workspace || '',
    status: 'disconnected', error: '', capabilities: {}, initialized: false,
    sequence: 0, instanceId: '', socket: null,
  };
  let connecting = null;
  let replaying = false;
  let renderTimer;
  let restoreHint;
  function changedSoon() {
    clearTimeout(renderTimer);
    renderTimer = setTimeout(changed, 25);
  }
  function save() {
    meta.activeId = client.activeId;
    meta.workspace = client.workspace;
    try {
      storage.setItem(META_KEY, JSON.stringify(meta));
      storage.setItem(DRAFT_KEY, JSON.stringify(drafts));
    } catch { client.error = '浏览器无法保存草稿，请保持页面打开。'; }
  }
  function session(id) {
    if (!sessions.has(id)) sessions.set(id, {
      id, title: '新的对话', cwd: client.workspace, messages: [], loaded: false,
      busy: false, pendingPrompts: new Set(), pendingSteers: new Set(),
      activeTools: new Set(), configOptions: [], commands: [], error: '',
    });
    return sessions.get(id);
  }
  function mergeSessions(infos) {
    let updated = false;
    for (const info of infos) {
      if (unavailableSessions.has(info.sessionId)) continue;
      const s = session(info.sessionId);
      const siada = info._meta?.siada;
      const lastPromptAt = Date.parse(siada?.lastPromptAt);
      const fields = {
        title: info.title ? sessionTitle(s, info.title) : s.title,
        cwd: info.cwd, updatedAt: info.updatedAt, source: siada?.sessionSource ?? s.source,
        empty: siada?.empty ?? !info.title,
        lastPromptAt: Number.isFinite(lastPromptAt) ? lastPromptAt : undefined,
        cliTurnStatus: siada?.cliTurnStatus,
      };
      if (Object.entries(fields).some(([key, value]) => s[key] !== value)) {
        Object.assign(s, fields);
        updated = true;
      }
    }
    return updated;
  }
  function clearPermissions(sessionId, promptId) {
    for (const [id, permission] of permissions) {
      if (permission.params?.sessionId === sessionId
          && (promptId === undefined || permission.promptId === promptId)) permissions.delete(id);
    }
  }
  function supportsSteering() { return client.capabilities._meta?.siada?.steering === true; }
  function resetPromptTimeout(id, delay, message = 'Siada ACP 等待超时') {
    const pending = waiting.get(id);
    if (!promptTimeouts || !pending) return;
    clearTimeout(pending.timer);
    if (!delay) return;
    pending.timer = setTimeout(async () => {
      waiting.delete(id);
      try {
        await releaseClient(meta.clientId);
        pending.reject(new Error(message));
      } catch (error) {
        pending.reject(error);
      }
    }, delay);
  }
  function refreshPromptTimeout(s) {
    if (!promptTimeouts || s?.cancelling) return;
    const id = s?.pendingPrompt;
    if (!id) return;
    const waitingForPermission = [...permissions.values()].some((permission) => permission.promptId === id);
    resetPromptTimeout(id, waitingForPermission ? 0 : s.activeTools.size ? promptTimeouts.tool : promptTimeouts.idle);
  }
  function userText(s, value) {
    const visible = journalUserText(value);
    if (hasJournalContext(value)) {
      // Receipt/replay, rather than clicking Send, confirms host acceptance.
      meta.journalContexts[s.id] ||= visible.slice(0, 30);
    }
    if (visible && s.title === '新的对话') s.title = visible.slice(0, 30);
    return visible;
  }
  function promptText(blocks) {
    return blocks.filter((block) => block?.type === 'text').map((block) => block.text).join('');
  }
  function sessionTitle(s, value) {
    if (hasJournalContext(value)) meta.journalContexts[s.id] ??= '';
    return journalUserText(value) || meta.journalContexts[s.id] || s.title;
  }
  function appendChunk(s, role, content, sequence, separate = false) {
    const value = content?.type === 'text' ? content.text : text(content);
    const previous = s.messages.at(-1);
    let message = previous;
    if (separate || previous?.role !== role) {
      message = { id: `message-${sequence}`, role, text: '', blocks: [] };
      s.messages.push(message);
    }
    message.text += value;
    const last = message.blocks.at(-1);
    if (last?.type === 'text' && content?.type === 'text') last.text += content.text;
    else message.blocks.push({ ...content });
  }
  function update(params, sequence) {
    const s = session(params.sessionId);
    const u = params.update;
    if (!u || typeof u.sessionUpdate !== 'string') throw new Error('ACP 会话事件格式无效。');
    if (s.cancelling && ['agent_message_chunk', 'agent_thought_chunk', 'tool_call', 'tool_call_update', 'plan'].includes(u.sessionUpdate)) return;
    switch (u.sessionUpdate) {
      case 'user_message_chunk':
        // Normal prompts are already represented by their outgoing frame.
        if (!s.busy) {
          const content = u.content?.type === 'text'
            ? { ...u.content, text: userText(s, u.content.text) } : u.content;
          if (content?.type !== 'text' || content.text) appendChunk(s, 'user', content, sequence, true);
        }
        break;
      case 'agent_message_chunk': appendChunk(s, 'assistant', u.content, sequence); break;
      case 'agent_thought_chunk': appendChunk(s, 'thought', u.content, sequence); break;
      case 'tool_call':
      case 'tool_call_update': {
        let tool = s.messages.find((m) => m.role === 'tool' && m.id === u.toolCallId);
        if (!tool) { tool = { id: u.toolCallId, role: 'tool' }; s.messages.push(tool); }
        const { content, ...details } = u;
        Object.assign(tool, details);
        if (content?.length || !tool.content) tool.content = content;
        if (u.status === 'in_progress') s.activeTools.add(u.toolCallId);
        if (u.status === 'completed' || u.status === 'failed') s.activeTools.delete(u.toolCallId);
        break;
      }
      case 'available_commands_update': s.commands = u.availableCommands || []; break;
      case 'config_option_update': s.configOptions = u.configOptions || []; break;
      case 'session_info_update':
        if (u.title) s.title = sessionTitle(s, u.title);
        break;
      case 'plan':
        s.plan = u.entries || [];
        break;
      default: break;
    }
    if (['agent_message_chunk', 'agent_thought_chunk', 'tool_call', 'tool_call_update'].includes(u.sessionUpdate)) {
      refreshPromptTimeout(s);
    }
  }
  function apply(frame) {
    if (!Number.isSafeInteger(frame.sequence) || frame.sequence <= client.sequence) return false;
    if (frame.sequence !== client.sequence + 1) throw new Error('对话输出不连续，请重新连接。');
    client.sequence = frame.sequence;
    const m = frame.message;
    if (!m || m.jsonrpc !== '2.0') throw new Error('ACP 消息格式无效。');
    if (frame.direction === 'client') {
      if (m.method && m.id !== undefined) {
        const recordedAt = Number.isFinite(frame.recordedAt) ? frame.recordedAt
          : replaying ? undefined : Date.now();
        requests.set(m.id, { message: m, recordedAt });
        if (m.method === 'session/prompt') {
          const s = session(m.params.sessionId);
          if (recordedAt !== undefined) s.activityAt = Math.max(s.activityAt ?? 0, recordedAt);
          if (!s.pendingPrompts.size) { s.plan = []; s.activeTools.clear(); }
          s.busy = true; s.error = '';
          s.pendingPrompts.add(m.id);
          s.pendingPrompt = [...s.pendingPrompts][0];
          const sent = userText(s, promptText(m.params.prompt));
          s.messages.push({ id: `prompt-${m.id}`, role: 'user',
            text: sent, attachments: m.params.prompt.filter((block) => block?.type !== 'text') });
          if (!replaying) {
            if (!preservedDraftPrompts.has(m.id) && drafts[s.id]?.trim() === sent.trim()) delete drafts[s.id];
            meta.pendingSession = s.id;
          }
        }
        if (m.method === 'session/load') {
          const s = session(m.params.sessionId);
          s.messages = []; s.error = ''; s.cwd = m.params.cwd;
        }
        if (m.method === '_session/steer') {
          const s = session(m.params.sessionId);
          s.pendingSteers.add(m.id); s.steering = true;
          s.messages.push({ id: `steer-${m.id}`, role: 'user', status: 'pending',
            text: journalUserText(m.params.prompt.map((block) => block.text).join('\n')) });
        }
      } else if (m.method === 'session/cancel') {
        const s = session(m.params.sessionId);
        s.cancelling = s.busy;
        clearPermissions(s.id);
      } else if (m.id !== undefined) permissions.delete(String(m.id));
    } else if (m.method === 'session/update') {
      update(m.params, frame.sequence);
    } else if (m.method && m.id !== undefined) {
      const s = m.params?.sessionId ? session(m.params.sessionId) : null;
      if (m.method === 'session/request_permission' && !m.params?.options?.length) {
        if (!replaying) send({ jsonrpc: '2.0', id: m.id, result: { outcome: { outcome: 'cancelled' } } });
        return true;
      }
      if (!s?.cancelling) {
        permissions.set(String(m.id), { ...m, promptId: s?.pendingPrompt });
        refreshPromptTimeout(s);
      }
    } else if (m.id !== undefined) {
      const pendingRequest = requests.get(m.id);
      let handledInFeed = false;
      if (pendingRequest) {
        const { message: request, recordedAt } = pendingRequest;
        const p = request.params || {};
        const result = m.result || {};
        if (request.method === 'initialize' && !m.error) {
          client.capabilities = result.agentCapabilities || {};
          client.initialized = true;
        } else if (request.method === 'session/new' && !m.error) {
          const s = session(result.sessionId);
          s.cwd = p.cwd; s.loaded = true; s.configOptions = result.configOptions || [];
          s.activityAt = recordedAt;
          if (clientName === 'siada-desktop') s.source = 'desktop';
          if (!client.activeId && drafts.new && !drafts[s.id]) {
            drafts[s.id] = drafts.new;
            delete drafts.new;
          }
          client.activeId = s.id;
        } else if (request.method === 'session/load') {
          const s = session(p.sessionId);
          const readOnly = Boolean(result._meta?.siada?.readOnlyReason);
          if (!m.error) s.readOnly = readOnly;
          s.loaded = !m.error && !readOnly;
          if (!m.error) s.configOptions = result.configOptions || [];
        } else if (request.method === 'session/list' && !m.error) {
          mergeSessions(result.sessions || []);
          client.nextCursor = result.nextCursor;
        } else if (request.method === 'session/set_config_option' && !m.error) {
          const s = session(p.sessionId);
          s.configOptions = result.configOptions || [];
          s.error = '';
        } else if (request.method === '_session/steer') {
          const s = session(p.sessionId);
          s.pendingSteers.delete(m.id); s.steering = s.pendingSteers.size > 0;
          const message = s.messages.find((item) => item.id === `steer-${m.id}`);
          if (message) message.status = !m.error && result.accepted === true ? 'accepted' : 'rejected';
          if (!m.error) s.error = '';
          if (!replaying && message?.status === 'accepted' && drafts[s.id]?.trim() === message.text.trim()) {
            delete drafts[s.id];
          }
        } else if (request.method === 'session/prompt') {
          const s = session(p.sessionId);
          if (s.pendingPrompts.delete(m.id)) {
            clearPermissions(s.id, m.id);
            s.busy = s.pendingPrompts.size > 0;
            s.pendingPrompt = [...s.pendingPrompts][0] || null;
            if (!s.busy) s.cancelling = false;
            s.stopReason = m.error ? 'error' : result.stopReason;
            if (!replaying && !s.busy && meta.pendingSession === s.id) delete meta.pendingSession;
          }
        }
        if (m.error && request.method !== '_session/status'
            && !(request.method === 'session/load' && missingSession(m.error))) {
          const message = errorText(m.error);
          if (p.sessionId) {
            const s = session(p.sessionId);
            if (request.method === 'session/prompt') {
              s.messages.push({ id: `error-${m.id}`, role: 'error', text: message });
              s.error = '';
              handledInFeed = true;
            } else {
              s.error = message;
            }
          } else {
            client.error = message;
          }
        }
        requests.delete(m.id);
      }
      const pending = waiting.get(m.id);
      if (pending) {
        clearTimeout(pending.timer);
        waiting.delete(m.id);
        if (m.error) {
          const error = new Error(errorText(m.error));
          if (handledInFeed) error.recordedInFeed = true;
          pending.reject(error);
        } else pending.resolve(m.result);
      }
    }
    return true;
  }
  function send(message) {
    if (client.status !== 'connected' || client.socket?.readyState !== 1) {
      throw new Error('连接已断开，请先重新连接。');
    }
    client.socket.send(JSON.stringify(message));
  }
  function request(method, params = {}, id = crypto.randomUUID(), timeout = 30000) {
    return new Promise((resolve, reject) => {
      const timer = method === 'session/prompt' ? null : setTimeout(() => {
        waiting.delete(id);
        reject(new Error('请求响应超时，请重新连接核实结果。'));
      }, timeout);
      waiting.set(id, { resolve, reject, timer });
      if (method === 'session/prompt') resetPromptTimeout(id, promptTimeouts?.idle);
      try { send({ jsonrpc: '2.0', id, method, params }); }
      catch (error) { clearTimeout(waiting.get(id)?.timer); waiting.delete(id); reject(error); }
    });
  }
  function disconnected(message) {
    client.status = 'disconnected';
    client.error = message;
    for (const pending of waiting.values()) {
      clearTimeout(pending.timer);
      pending.reject(new Error(message));
    }
    waiting.clear();
    changedSoon();
  }
  async function list(cursor) {
    if (client.capabilities.sessionCapabilities?.list === undefined) return;
    return request('session/list', cursor ? { cursor } : {});
  }
  async function syncSavedSessions() {
    const socket = client.socket;
    const response = await fetchImpl('/api/acp/sessions', {
      cache: 'no-store', signal: AbortSignal.timeout(10000),
    }, await getOrigin());
    if (!response.ok) return;
    const { sessions: infos } = await response.json();
    if (client.socket === socket && Array.isArray(infos) && mergeSessions(infos)) changedSoon();
  }
  async function select(id, cwd, { recoverMissing = true } = {}) {
    const s = session(id);
    if (cwd) s.cwd = cwd;
    client.activeId = id; save(); changedSoon();
    if (!s.loaded && !s.loading) {
      if (!client.capabilities.loadSession) throw new Error('当前 Agent 未提供会话加载能力。');
      s.loading = true;
      try {
        await request('session/load', { sessionId: id, cwd: s.cwd || client.workspace, mcpServers });
      } catch (error) {
        if (!recoverMissing || client.status !== 'connected' || !missingSession(error)) throw error;
        skipSession(id);
        await newSession();
        navigateActive();
      } finally {
        s.loading = false;
        changedSoon();
      }
    }
  }
  async function newSession(workspace = client.workspace) {
    if (!workspace?.trim() || !/^(\/|[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+)/.test(workspace.trim())) {
      throw new Error('请输入 Agent 主机上的绝对工作目录。');
    }
    const cwd = workspace.trim();
    const result = await request('session/new', { cwd, mcpServers });
    client.workspace = cwd;
    client.activeId = result.sessionId;
    save(); changedSoon();
    return result.sessionId;
  }
  function navigateActive() {
    navigate(client.activeId);
  }
  function skipSession(id) {
    unavailableSessions.add(id);
    sessions.delete(id);
    delete meta.journalContexts[id];
    client.error = ''; client.notice = '';
    // Keep unsent user text even when its historical entry no longer exists.
    save();
  }
  async function bootstrap() {
    if (!client.initialized) {
      const hello = await request('initialize', {
        protocolVersion: 1, clientInfo: { name: clientName, version: '1' },
        clientCapabilities: { fs: { readTextFile: false, writeTextFile: false }, terminal: false },
      });
      if (hello.protocolVersion !== 1) throw new Error('Siada ACP 协议版本不兼容。');
    }
    await list();
    const id = targetSession() || client.activeId;
    if (id && (sessions.has(id) || restoreHint?.id === id)) {
      const cwd = sessions.has(id) ? undefined : restoreHint.cwd;
      try { await select(id, cwd); }
      catch (error) {
        // A saved conversation can disappear or fail to load independently
        // of a healthy ACP connection. Preserve its draft and explain recovery.
        if (client.status !== 'connected') throw error;
        client.notice = `无法恢复会话 ${id}：${error.message}。已打开新对话，原会话草稿保留。`;
        await newSession();
        navigateActive();
      }
    } else {
      if (!client.activeId || !sessions.get(client.activeId)?.loaded) await newSession();
      if (id) {
        skipSession(id);
        navigateActive();
      }
    }
    client.error = '';
    changedSoon();
  }
  async function connect() {
    if (connecting) return connecting;
    if (client.status === 'connected') return;
    client.status = 'connecting'; client.error = ''; changedSoon();
    connecting = (async () => {
      const origin = await getOrigin();
      const response = await fetchImpl('/api/acp/host', { cache: 'no-store' }, origin);
      if (!response.ok) throw new Error('无法连接客户端宿主。');
      const info = await response.json();
      client.workspace ||= info.workspace;
      const url = new URL('/api/acp', origin);
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      url.searchParams.set('clientId', meta.clientId);
      const socket = openSocket(url);
      client.socket = socket;
      let resolveReady, rejectReady;
      const ready = new Promise((resolve, reject) => {
        resolveReady = resolve; rejectReady = reject;
      });
      const readyTimer = setTimeout(() => rejectReady(new Error('连接响应超时，请重新连接核实。')), 30000);
      socket.addEventListener('message', (event) => {
        if (client.socket !== socket) return;
        try {
          const value = JSON.parse(event.data);
          if (value.type === 'host/snapshot') {
            const previousInstance = meta.instanceId;
            const pendingSession = meta.pendingSession;
            const selectedId = client.activeId;
            client.instanceId = value.instanceId; meta.instanceId = value.instanceId;
            sessions.clear(); requests.clear(); permissions.clear();
            client.sequence = 0; client.initialized = false;
            client.status = 'connected';
            replaying = true;
            try { for (const frame of value.frames) apply(frame); }
            finally { replaying = false; }
            if (selectedId && (sessions.has(selectedId) || restoreHint?.id === selectedId)) client.activeId = selectedId;
            if (pendingSession && sessions.get(pendingSession)?.busy === false) delete meta.pendingSession;
            if (previousInstance && previousInstance !== value.instanceId && pendingSession) {
              client.notice = '执行进程已重启，上次任务结果需要核实；已保存会话可从历史对话加载。';
              delete meta.pendingSession;
            }
            save();
            void bootstrap().then(resolveReady, (error) => {
              client.error = error.message; changedSoon(); rejectReady(error);
            });
          } else if (value.type === 'host/frame') {
            if (apply(value.frame)) { save(); onFrame(value.frame); }
          } else if (value.type === 'host/error' || value.type === 'host/status') {
            disconnected(value.message);
            rejectReady(new Error(value.message));
          } else throw new Error('客户端宿主响应格式无效。');
          changedSoon();
        } catch (error) { rejectReady(error); disconnected(error.message); socket.close(); }
      });
      socket.addEventListener('close', () => {
        if (client.socket === socket) {
          disconnected(client.error || '连接已断开，任务可能仍在后台执行。请重新连接核实。');
          rejectReady(new Error(client.error));
        }
      });
      socket.addEventListener('error', () => {
        if (client.socket === socket) {
          disconnected('无法连接 Siada，请检查产品服务并重试。');
          rejectReady(new Error(client.error));
        }
      });
      try { await ready; }
      finally { clearTimeout(readyTimer); }
    })();
    try { await connecting; }
    catch (error) { disconnected(error.message); }
    finally { connecting = null; }
  }
  async function steer(value, sessionId = client.activeId, context = '') {
    const s = sessions.get(sessionId);
    if (!s?.loaded || !s.busy || !supportsSteering() || !s.pendingPrompt || s.cancelling || s.steering) return;
    if (!value?.trim() || value.trim().startsWith('/')) throw new Error('执行中只能追加文字指令，命令请在本轮结束后发送。');
    s.steering = true; drafts[s.id] = value; save(); changedSoon();
    try {
      return await request('_session/steer', {
        sessionId: s.id, requestId: crypto.randomUUID(),
        prompt: [{ type: 'text', text: context + value.trim() }],
      });
    } catch (error) {
      if (!s.pendingSteers.size) s.steering = false;
      if (client.status !== 'connected') client.error = error.message;
      else s.error = error.message;
      changedSoon();
      throw error;
    }
  }
  async function sendPrompt(blocks, {
    sessionId = client.activeId, id = crypto.randomUUID(), context = [], value = promptText(blocks),
    preserveDraft = false,
  } = {}) {
    const s = sessions.get(sessionId);
    if (!s?.loaded || s.busy) throw new Error('当前会话无法发送消息。');
    // Lock immediately; receipt is later confirmed by the host replay frame.
    s.busy = true; s.error = '';
    if (preserveDraft) preservedDraftPrompts.add(id);
    else drafts[s.id] = value;
    save(); changedSoon();
    try {
      // Commands can bypass the model entirely; keep context for the first
      // conversational request. Steering inherits that request's context.
      const prefix = value.trim().startsWith('/') ? [] : [...context];
      if (!(s.id in meta.journalContexts) && !value.trim().startsWith('/')) prefix.unshift({ type: 'text', text: JOURNAL_CONTEXT });
      return await request('session/prompt', {
        sessionId: s.id, prompt: [...prefix, ...blocks],
      }, id);
    } catch (error) {
      if (client.status === 'connected' && !s.pendingPrompt) s.busy = false;
      if (client.status !== 'connected') client.error = error.message;
      else if (!error?.recordedInFeed) s.error = error.message;
      changedSoon();
      throw error;
    } finally {
      preservedDraftPrompts.delete(id);
    }
  }
  function cancel(sessionId = client.activeId) {
    const s = sessions.get(sessionId);
    if (!s?.busy || s.cancelling) return;
    send({ jsonrpc: '2.0', method: 'session/cancel', params: { sessionId: s.id } });
    s.cancelling = true;
    clearPermissions(s.id);
    resetPromptTimeout(s.pendingPrompt, promptTimeouts?.cancel, '取消确认超时，已停止对话客户端。');
    changedSoon();
    return true;
  }
  function respond(id, optionId) {
    const permission = permissions.get(String(id));
    if (!permission || client.status !== 'connected'
        || sessions.get(permission.params?.sessionId)?.cancelling) return;
    let result;
    if (permission.method === 'session/request_permission') {
      if (optionId && !(permission.params.options || []).some((o) => o.optionId === optionId)) return;
      result = { outcome: optionId ? { outcome: 'selected', optionId } : { outcome: 'cancelled' } };
      send({ jsonrpc: '2.0', id: permission.id, result });
    } else send({ jsonrpc: '2.0', id: permission.id, error: { code: -32601, message: 'Client method not supported' } });
    permissions.delete(String(id));
    refreshPromptTimeout(sessions.get(permission.params?.sessionId));
    changedSoon();
    return true;
  }
  function draft(value) { drafts[client.activeId || 'new'] = value; save(); }
  function close() {
    const socket = client.socket;
    client.socket = null;
    socket?.close();
    disconnected('连接已关闭，后台任务保留。');
  }
  async function releaseClient(id) {
    if (client.releasing) return;
    client.releasing = id; changedSoon();
    try {
      const response = await fetchImpl(`/api/acp/clients/${encodeURIComponent(id)}`, {
        method: 'DELETE', headers: { 'Content-Type': 'application/json' }, body: '{}',
      }, await getOrigin());
      const result = await response.json();
      if (!response.ok) throw new Error(result.message || '无法停止客户端。');
      if (id === meta.clientId) {
        close();
        client.error = '客户端已停止，已保存会话可重新连接后加载。';
      }
    } finally { client.releasing = ''; changedSoon(); }
  }
  return Object.assign(client, {
    connect, request, list, newSession, select, sendPrompt, steer, cancel, respond, draft, close,
    meta, drafts, save, supportsSteering, skipSession, navigateActive, syncSavedSessions,
    restore(id, cwd) {
      const restored = session(id);
      restored.cwd = cwd;
      client.activeId = id;
      restoreHint = { id, cwd };
      save();
    },
    config: (id, value) => request('session/set_config_option', {
      sessionId: client.activeId, configId: id, value,
    }),
  });
}

export function createConversationClient({
  changed = () => {}, route = () => [], copyCode, chooseWorkspace, voiceInput, onVoiceEvent, notify,
  journalRoute = () => '', requestJournal,
  navigate = (hash, { replace = false } = {}) => {
    if (replace && globalThis.history?.replaceState) globalThis.history.replaceState(globalThis.history.state, '', hash);
    else globalThis.location.hash = hash;
  },
  canTranscribe = () => Boolean(voiceInput), ...options
} = {}) {
  const client = createAcpSessionClient({
    ...options, changed: () => { drainQueues(); changed(); },
    targetSession: () => route()[0] === 'talk' ? route()[1] : '',
    navigate: (id) => { if (route()[0] === 'talk') navigate(`#talk/${encodeURIComponent(id)}`); },
  });
  const {
    meta, drafts, sessions, permissions, save, supportsSteering, skipSession, navigateActive,
    connect, close, list, select, newSession, cancel, respond, draft, syncSavedSessions,
  } = client;
  const fileDrafts = new Map();
  const queues = new Map();
  let voice;
  let voiceNotice = '';
  const historySources = { all: ['全部来源'], desktop: ['Desktop 来源'], cli: ['CLI 来源'] };
  const historyGroupings = { workspace: ['按工作区', 'folder'], list: ['单列表', 'list'] };
  const historySorts = { desc: ['按时间（倒序）', 'clock'], asc: ['按时间（正序）', 'clock'] };
  let readingAttachments = false;
  let sessionMenu;
  let fullscreenHistoryVisible;
  const usesHistoryColumn = () => globalThis.matchMedia?.('(min-width: 821px)').matches ?? false;
  const historyVisible = () => fullscreenHistoryVisible ??
    (usesHistoryColumn() ? !meta.historyCollapsed : Boolean(sessionMenu));
  let historySearchOpen = false;
  let historySearch = '';
  const expandedWorkspaces = new Set(Array.isArray(meta.historyExpandedWorkspaces) ? meta.historyExpandedWorkspaces : []);
  const collapsedSearchWorkspaces = new Set();
  const historyRefreshDuration = 600;
  let historyRefreshStartedAt = -Infinity;
  let refreshingHistory = false;
  let historySyncTimer;
  let historySyncPending = false;
  let modelMenu = false;
  let modelSearch = '';
  let commandMenu;
  let dismissedCommandDraft;
  let journalMenu;
  let journalSearchTimer;
  let switchingWorkspace = false;

  async function syncHistory() {
    if (options.clientName !== 'siada-desktop' || historySyncTimer || historySyncPending
        || route()[0] !== 'talk' || client.status !== 'connected') return;
    historySyncPending = true;
    try {
      if (!globalThis.document?.hidden && historyVisible() && (!meta.historyRecentCollapsed || historySearchOpen)) {
        await syncSavedSessions();
      }
    } catch {
      // A background refresh is retried while the conversation page is open.
    } finally {
      historySyncPending = false;
      if (client.status === 'connected' && route()[0] === 'talk') {
        historySyncTimer = setTimeout(() => {
          historySyncTimer = undefined;
          void syncHistory();
        }, 3000);
      }
    }
  }

  function commandMatch(name, query) {
    name = name.toLowerCase();
    if (name === query) return 0;
    if (name.startsWith(query)) return 1;
    let index = 0;
    for (const character of query) {
      index = name.indexOf(character, index) + 1;
      if (!index) return Infinity;
    }
    return 2;
  }

  function highlightCommand(menu, index, reveal = false) {
    if (!commandMenu) return;
    menu.querySelector('[aria-selected="true"]')?.setAttribute('aria-selected', 'false');
    const option = menu.querySelectorAll('[role="option"]')[index];
    if (!option) return;
    commandMenu.index = index;
    if (commandMenu.mention) journalMenu.index = index;
    option.setAttribute('aria-selected', 'true');
    option.form.elements.content.setAttribute('aria-activedescendant', option.id);
    if (reveal) option.scrollIntoView({ block: 'nearest' });
  }

  function updateListOverflow(list) {
    list.parentElement.toggleAttribute('data-overflow-below',
      list.scrollTop + list.clientHeight < list.scrollHeight - 1);
  }

  function renderSuggestions(field, menu, { commands, index }, { label, heading, status } = {}) {
    menu.hidden = !commands.length && !status;
    if (menu.hidden) {
      field.removeAttribute('aria-activedescendant');
      return;
    }
    const composerTop = field.form.getBoundingClientRect().top;
    const roomTop = field.closest('.conversation-room').getBoundingClientRect().top;
    menu.style.setProperty('--command-space', `${Math.max(0, composerTop - Math.max(8, roomTop + 8) - 4)}px`);
    const list = menu.firstElementChild;
    const announcement = list.nextElementSibling;
    if (announcement.textContent !== (status || '')) announcement.textContent = status || '';
    list.setAttribute('aria-label', label);
    if (menu.renderedCommands !== commands) {
      menu.renderedCommands = commands;
      const rows = new Map();
      commands.forEach(({ title, name, description, group }, position) => {
        const row = `<button type="button" id="conversation-command-${position}" role="option" aria-selected="false" tabindex="-1"
            data-action="ac-command" data-index="${position}">
            <span class="conversation-command-name" title="${esc(title || `/${name}`)}">${esc(title || `/${name}`)}</span>
            <span class="conversation-command-description" title="${esc(description || '')}">${esc(description || '')}</span>
          </button>`;
        if (!rows.has(group)) rows.set(group, []);
        rows.get(group).push(row);
      });
      list.innerHTML = `${heading ? `<div class="conversation-command-heading" role="presentation">${heading}</div>` : ''}
        ${[...rows].map(([group, options]) => group
          ? `<div role="group" aria-label="${esc(group)}"><div class="conversation-command-heading" aria-hidden="true">${esc(group)}</div>${options.join('')}</div>`
          : options.join('')).join('')}`;
      list.scrollTop = 0;
      if (commands.length) highlightCommand(menu, index, index > 0);
      else field.removeAttribute('aria-activedescendant');
    }
    updateListOverflow(list);
  }

  function clearJournalMenu() {
    clearTimeout(journalSearchTimer);
    journalMenu = undefined;
  }

  async function loadJournalSuggestions(search) {
    if (search.offset === 0) {
      search.loadingFiles = true;
      const params = new URLSearchParams({ clientId: meta.clientId, sessionId: search.session.id, query: search.query });
      void requestJournal(`/api/acp/mentions?${params}`).then(({ items }) => {
        if (journalMenu !== search) return;
        search.files = items;
      }).catch(() => {}).finally(() => {
        if (journalMenu !== search) return;
        search.loadingFiles = false;
        refreshMentionSuggestions(search);
      });
    }
    const result = await searchJournalMentions(requestJournal, search.query, search.offset)
      .catch(() => ({ items: [], nextOffset: search.offset, more: false, failed: true }));
    if (journalMenu !== search) return;
    const index = search.items.length;
    const known = new Set(search.items.map(({ reference }) => reference));
    search.items.push(...result.items.filter(({ reference }) => !known.has(reference)));
    search.offset = result.nextOffset;
    search.more = result.more;
    search.loading = false;
    search.failed = result.failed;
    search.index = index ? (search.files?.length ?? 0) + index : search.index;
    refreshMentionSuggestions(search);
  }

  function refreshMentionSuggestions(search) {
    const active = search.commands[search.index]?.reference;
    const grouped = Map.groupBy(search.items, (item) => item.group);
    search.commands = [...(search.files ?? []), ...[...grouped.values()].flat()];
    if (search.more && !search.loading) search.commands.push({ title: '加载更多', more: true });
    const selected = active ? search.commands.findIndex((item) => item.reference === active) : -1;
    if (selected >= 0) search.index = selected;
    const field = document.getElementById('talk-input');
    if (field) updateCommandMenu(field);
  }

  function updateCommandMenu(field) {
    const menu = field.form.querySelector('#conversation-command-list');
    const session = sessions.get(client.activeId);
    const enabled = client.status === 'connected' && session?.loaded && !field.readOnly &&
      !switchingWorkspace && !readingAttachments && field.dataset.composing === undefined &&
      document.activeElement === field;
    const dismissed = dismissedCommandDraft?.session === session && dismissedCommandDraft?.value === field.value;
    const mention = enabled && !dismissed && requestJournal && journalMentionAt(field);
    if (mention) {
      if (journalMenu?.session !== session || journalMenu.query !== mention.query) {
        clearJournalMenu();
        const search = { session, query: mention.query, offset: 0, items: [], commands: [], index: 0, loading: true };
        journalMenu = search;
        journalSearchTimer = setTimeout(() => void loadJournalSuggestions(search), mention.query ? 160 : 0);
      }
      const { commands, index, loading, loadingFiles, failed } = journalMenu;
      commandMenu = { commands, index: Math.min(index, Math.max(0, commands.length - 1)), mention };
      renderSuggestions(field, menu, commandMenu, {
        label: '记事本引用候选',
        status: loading || loadingFiles ? '正在搜索…' : failed ? '部分记事本内容未能载入，可重新输入关键词。'
          : commands.length ? '' : '没有匹配的引用',
      });
      return;
    }
    clearJournalMenu();
    const query = /^\s*\/([^\s/]*)$/u.exec(field.value)?.[1].toLowerCase();
    const catalog = enabled && !session.busy && !dismissed && session.commands;
    if (query === undefined || !catalog?.length) {
      menu.hidden = true;
      commandMenu = undefined;
      field.removeAttribute('aria-activedescendant');
      return;
    }
    if (commandMenu?.catalog !== catalog || commandMenu.query !== query) {
      const commands = catalog.map((command) => ({ command, rank: commandMatch(command.name, query) }))
        .filter(({ rank }) => Number.isFinite(rank))
        .sort((a, b) => a.rank - b.rank)
        .map(({ command }) => command);
      commandMenu = { catalog, query, commands, index: 0 };
    }
    renderSuggestions(field, menu, commandMenu, { label: '指令候选', heading: query ? '' : '指令' });
  }

  function dismissCommands(menu) {
    if (!menu || menu.hidden) return;
    const field = menu.closest('form').elements.content;
    dismissedCommandDraft = { session: sessions.get(client.activeId), value: field.value };
    menu.hidden = true;
    field.removeAttribute('aria-activedescendant');
    commandMenu = undefined;
    clearJournalMenu();
  }

  function pickCommand(menu, index) {
    const command = !menu.hidden && commandMenu?.commands[index];
    if (!command) return;
    const field = menu.closest('form').elements.content;
    if (command.more) {
      const search = journalMenu;
      if (search.loading) return;
      search.loading = true;
      refreshMentionSuggestions(search);
      void loadJournalSuggestions(search);
      return;
    }
    const mention = commandMenu.mention;
    const start = mention?.start ?? field.value.indexOf('/');
    const end = mention?.end ?? field.value.length;
    const insertion = `${command.reference || `/${command.name}`} `;
    if (field.value.length - (end - start) + insertion.length > field.maxLength) {
      menu.querySelector('[role="status"]').textContent = '输入框空间不足。';
      return;
    }
    field.setRangeText(insertion, start, end, 'end');
    field.focus({ preventScroll: true });
    field.dispatchEvent(new Event('input', { bubbles: true }));
  }

  function commandKey(event) {
    const menu = event.target.form.querySelector('#conversation-command-list');
    if (menu.hidden || !commandMenu) return false;
    const { index, commands, mention } = commandMenu;
    if (mention && (event.metaKey || event.ctrlKey)) return false;
    if (event.key === 'Escape' || (event.key === 'Tab' && event.shiftKey)) {
      dismissCommands(menu);
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      const offset = event.key === 'ArrowDown' ? 1 : -1;
      if (commands.length) highlightCommand(menu, (index + offset + commands.length) % commands.length, true);
    } else if (event.key === 'Tab' || (event.key === 'Enter' && !event.shiftKey && !event.altKey)) {
      if (!commands.length && (event.key === 'Tab' || !(journalMenu?.loading || journalMenu?.loadingFiles))) return false;
      if (!event.repeat) pickCommand(menu, index);
    } else return false;
    event.preventDefault();
    return true;
  }

  function workspacePicker(current, enabled) {
    const name = (cwd) => cwd === options.workspace ? '默认工作区' : workspaceName(cwd);
    const label = current ? name(current) : '选择工作区';
    const recent = [...sessions.values()].sort((a, b) =>
      (sessionActivityTime(b) || 0) - (sessionActivityTime(a) || 0));
    const workspaces = new Set([current, options.workspace, ...recent.map((item) => item.cwd)].filter(Boolean));
    return `<div class="conversation-workspace-bar">
      <button type="button" class="conversation-workspace-trigger" popovertarget="conversation-workspace-picker"
        title="${esc(current || '选择工作区')}" aria-label="${esc(current ? `当前工作区：${label}` : label)}"
        ${enabled ? '' : 'disabled'}>
        ${icon('folder')}<span>${esc(label)}</span>${icon('down', 'tiny')}
      </button>
      <div id="conversation-workspace-picker" class="conversation-workspace-picker" popover="auto"
        role="group" aria-label="选择工作区">
        <div class="conversation-workspace-picker-header">
          <search>${icon('search')}<input type="search" data-input="ac-workspace-search" aria-label="搜索工作区"
            placeholder="搜索工作区" autofocus></search>
          ${chooseWorkspace ? `<button type="button" class="conversation-workspace-browse" data-action="ac-browse-workspace"
            aria-label="添加工作区" title="选择文件夹…">${icon('plus')}</button>` : ''}
        </div>
        <ul class="conversation-workspace-options">${[...workspaces].map((cwd) => `<li>
          <button type="button" data-action="ac-select-workspace" data-workspace="${esc(cwd)}"
            title="${esc(cwd)}" aria-pressed="${cwd === current}">
            ${icon('folder')}<span><strong>${esc(name(cwd))}</strong><small>${esc(cwd)}</small></span>
            ${cwd === current ? icon('check', 'tiny') : ''}
          </button></li>`).join('')}</ul>
        <p role="status" hidden>没有匹配的工作区</p>
      </div>
    </div>`;
  }

  function conversationStatus(s, showWorkspace) {
    const cwd = s?.cwd || client.workspace;
    const status = s?.conversationStatus || {};
    const amount = (value, format) => Number.isFinite(value) ? format(value) : '—';
    const threshold = status.contextCompactionThreshold;
    const hasThreshold = Number.isFinite(threshold) && threshold > 0;
    const tokens = amount(status.contextTokens, (value) => {
      const denominator = hasThreshold ? ` / ${compactTokens.format(threshold)}` : '';
      return `${compactTokens.format(value)}${denominator} tok`;
    });
    const balance = typeof status.balance === 'string' ? status.balance : '—';
    const speed = amount(status.tokensPerSecond, (value) => `${Math.round(value)} tok/s`);
    const ttft = amount(status.ttftP90Seconds, (value) =>
      value < 1 ? `${Math.round(value * 1000)}ms` : `${value.toFixed(1)}s`);
    const hit = amount(status.cacheHitPercent, (value) => `${Number(value.toFixed(1))}%`);
    const percent = Number.isFinite(status.contextTokens) && hasThreshold
      ? Math.round(Math.max(0, status.contextTokens / threshold * 100))
      : null;
    const reading = percent === null ? '—' : `${percent}%`;
    const progress = Math.min(100, percent ?? 0);
    const contextLabel = percent === null ? '上下文占用暂无数据' : `上下文已达自动压缩阈值的 ${reading}`;
    const summaryLabel = `查看会话用量详情，${contextLabel}，输出速度 ${speed}，账户额度 ${balance}，缓存命中率 ${hit}`;
    const metrics = [
      ['tok/s · 输出速度', speed, '最近一轮生成期间每秒输出的 Token，含思考。'],
      ['Bal · 账户剩余额度', balance, '当前账户剩余的可用额度。'],
      ['Hit · 缓存命中率', hit, '本会话命中缓存的输入 Token ÷ 本会话全部输入 Token。'],
      ['首 Token 延迟（P90）', ttft, '当前会话中，90% 的已记录模型请求在这个时间内收到首个 Token。'],
    ];
    return `<footer class="conversation-status-bar" aria-label="会话状态">
      ${showWorkspace ? `<div class="conversation-status-workspace" title="${esc(cwd)}">${icon('folder', 'tiny')}<span>${esc(cwd === options.workspace && cwd ? '默认工作区' : workspaceName(cwd))}</span></div>` : ''}
      <button type="button" class="conversation-status-trigger" popovertarget="conversation-status-details"
        aria-label="${esc(summaryLabel)}">
        <span class="conversation-status-context">
          <svg viewBox="0 0 14 14" width="14" height="14" aria-hidden="true">
            <circle class="conversation-context-track" cx="7" cy="7" r="5.5"/>
            ${progress > 0 ? `<circle cx="7" cy="7" r="5.5" pathLength="100" stroke-dasharray="${progress} 100"
              transform="rotate(-90 7 7)"/>` : ''}
          </svg>Ctx ${reading}
        </span>
        <span>${speed === '—' ? '— tok/s' : speed}</span>
        <span>Bal ${esc(balance)}</span>
        <span>Hit ${hit}</span>
      </button>
      <div id="conversation-status-details" class="conversation-status-details" popover="auto"
        data-session-id="${esc(s?.id || '')}" role="region" aria-labelledby="conversation-status-heading" tabindex="0" autofocus>
        <h2 id="conversation-status-heading"><span>Ctx · 上下文占用 <strong>${reading}</strong></span><strong>${tokens}</strong></h2>
        ${percent === null ? '' : `<div class="conversation-context-bar" aria-hidden="true"><span style="width:${progress}%"></span></div>`}
        <p>最近记录的输入 Token 用量 ÷ 自动压缩阈值。阈值随实际使用的上下文窗口变化。</p>
        <dl>${metrics.map(([label, value, description]) => `<div>
          <dt>${label}</dt><dd>${esc(value)}</dd><dd class="conversation-status-description">${description}</dd>
        </div>`).join('')}</dl>
      </div>
    </footer>`;
  }

  async function refreshStatus(id) {
    const s = sessions.get(id);
    if (!s?.loaded || client.status !== 'connected'
        || client.capabilities._meta?.siada?.conversationStatus !== true) return;
    try {
      const status = await client.request('_session/status', { sessionId: id });
      if (sessions.get(id) !== s) return;
      s.conversationStatus = status;
      if (client.activeId === id) changed();
    } catch {
      // Optional stats can be unavailable while the host reconnects.
    }
  }

  async function switchWorkspace(element) {
    if (switchingWorkspace) return;
    const session = sessions.get(client.activeId);
    const originalRoute = globalThis.location.hash;
    switchingWorkspace = true;
    element.closest('[popover]').hidePopover();
    changed();
    try {
      const cwd = element.dataset.action === 'ac-browse-workspace'
        ? await chooseWorkspace() : element.dataset.workspace;
      if (!cwd || cwd === (session?.cwd || client.workspace)
          || client.activeId !== session?.id || globalThis.location.hash !== originalRoute) return;
      const id = await newSession(cwd);
      if (session && !session.busy && !session.messages.length && (session.empty ?? session.title === '新的对话')) {
        if (drafts[session.id]) {
          drafts[id] = drafts[session.id];
          delete drafts[session.id];
          save();
        }
        if (fileDrafts.has(session.id)) {
          fileDrafts.set(id, fileDrafts.get(session.id));
          fileDrafts.delete(session.id);
        }
      }
      navigateToNewConversation(id);
    } finally {
      switchingWorkspace = false;
      changed();
      if (globalThis.location.hash === originalRoute) document.querySelector('.conversation-workspace-trigger')?.focus();
      else if (route()[0] === 'talk') document.querySelector('#talk-input')?.focus();
    }
  }

  function setHistoryView(setting, value) {
    if (setting === 'source' && Object.hasOwn(historySources, value)) meta.historySource = value;
    else if (setting === 'grouping' && Object.hasOwn(historyGroupings, value)) meta.historyGrouping = value;
    else if (setting === 'sort' && Object.hasOwn(historySorts, value)) meta.historySort = value;
    else return;
    save();
    changed();
  }

  function historyViewPicker(grouping, sort, source) {
    const label = `会话视图：${historySources[source][0]}`;
    const customView = source !== 'all' || grouping !== 'list' || sort !== 'desc';
    const invoker = 'commandForElement' in (globalThis.HTMLButtonElement?.prototype ?? {})
      ? 'commandfor="conversation-view-menu" command="toggle-popover"'
      : 'popovertarget="conversation-view-menu"';
    const nativeFocusGroup = 'focusGroup' in (globalThis.HTMLElement?.prototype ?? {});
    const group = (title, setting, choices, selected) => `<div role="group" aria-label="${title}">
      <p class="conversation-view-label" aria-hidden="true">${title}</p>
      ${Object.entries(choices).map(([id, [text, symbol]]) => `<button type="button"
        role="menuitemradio" ${nativeFocusGroup ? '' : 'tabindex="-1"'} aria-checked="${selected === id}"
        data-action="ac-history-view" data-setting="${setting}" data-value="${id}">${symbol ? icon(symbol) : ''}${text}</button>`).join('')}
      </div>`;
    return `<div class="conversation-view-picker">
      <button id="conversation-view-trigger" type="button" class="conversation-view-trigger" data-input="ac-history-view"
        aria-label="${label}" title="会话视图" aria-haspopup="menu" aria-expanded="false"
        aria-controls="conversation-view-menu" ${invoker} ${customView ? 'data-filtered' : ''}>${icon('filter')}</button>
      <div id="conversation-view-menu" class="conversation-view-menu" popover="auto">
        <div focusgroup="menu nomemory" ${nativeFocusGroup ? '' : 'role="menu"'} aria-labelledby="conversation-view-trigger">
          ${group('分组方式', 'grouping', historyGroupings, grouping)}
          <hr>
          ${group('排序方式', 'sort', historySorts, sort)}
          <hr>
          ${group('来源', 'source', historySources, source)}
        </div>
      </div>
    </div>`;
  }

  function navigateToNewConversation(id) {
    navigate(`#talk/${encodeURIComponent(id)}`);
  }

  function journalContext(includeLocation) {
    const location = includeLocation ? journalRoute() : '';
    return location ? [{ type: 'text', text: `<siada-journal-location>${location}</siada-journal-location>\n\n` }] : [];
  }

  function enqueue(value, sessionId, files = []) {
    if (!value.trim() && !files.length) return;
    const queue = queues.get(sessionId) ?? [];
    queue.push({ id: crypto.randomUUID(), value, files, context: journalContext(true) });
    queues.set(sessionId, queue);
    delete drafts[sessionId];
    fileDrafts.delete(sessionId);
    save();
    drainQueues();
    changed();
  }

  function drainQueues() {
    if (client.status !== 'connected' || !client.initialized) return;
    for (const [sessionId, queue] of queues) {
      const s = sessions.get(sessionId);
      if (!s?.loaded) continue;
      // The host echo is also present after a reconnect if the send was accepted.
      if (s.messages.some((message) => message.id === `prompt-${queue[0].id}`)) queue.shift();
      if (!queue.length) { queues.delete(sessionId); continue; }
      const entry = queue[0];
      if (!s.busy && !entry.sending && !entry.error) void sendQueued(sessionId, entry);
    }
  }

  async function sendQueued(sessionId, entry) {
    entry.sending = true;
    try {
      const blocks = entry.value.trim() ? [{ type: 'text', text: entry.value.trim() }] : [];
      if (entry.files.length) {
        blocks.push(...await conversationFileBlocks(entry.files, client.capabilities.promptCapabilities || {}));
      }
      const reference = journalMentionContext(requestJournal, entry.value);
      const context = reference ? [...entry.context, { type: 'text', text: await reference }] : entry.context;
      await client.sendPrompt(blocks, {
        sessionId, id: entry.id, context, value: entry.value, preserveDraft: true,
      });
    } catch (error) {
      entry.error = error.message;
    } finally {
      entry.sending = false;
      drainQueues();
      changed();
      if (!sessions.get(sessionId)?.busy) void refreshStatus(sessionId);
    }
  }

  function queueView(sessionId) {
    const queue = (queues.get(sessionId) ?? []).filter((entry) => !entry.sending);
    if (!queue.length) return '';
    return `<section class="conversation-queue" aria-label="排队消息">
      ${queue.length > 1 ? `<p class="conversation-queue-count" role="status">${icon('list', 'tiny')}${queue.length} 条排队消息</p>` : ''}
      <ol>${queue.map((entry) => {
        const preview = [entry.value.trim(), ...entry.files.map(({ name }) => name)].filter(Boolean).join(' · ');
        return `<li>
          ${queue.length === 1 ? icon('list', 'tiny') : ''}
          <span class="conversation-queue-text" title="${esc(preview)}">${esc(preview)}</span>
          ${entry.error ? `<button type="button" data-action="ac-retry-queued" data-id="${entry.id}" aria-label="重试排队消息" title="${esc(entry.error)}">${icon('reset', 'tiny')}</button>` : ''}
          <button type="button" data-action="ac-edit-queued" data-id="${entry.id}" aria-label="取回排队消息" title="取回到输入框">${icon('pencil', 'tiny')}</button>
          <button type="button" data-action="ac-remove-queued" data-id="${entry.id}" aria-label="移除排队消息" title="移除排队消息">${icon('close', 'tiny')}</button>
        </li>`;
      }).join('')}</ol>
    </section>`;
  }

  function editQueue(element) {
    const { action, id } = element.dataset;
    const sessionId = client.activeId;
    const queue = queues.get(sessionId);
    const entry = queue?.find((item) => item.id === id && !item.sending);
    if (!entry) return;
    if (action === 'ac-retry-queued') {
      delete entry.error;
    } else {
      if (action === 'ac-edit-queued') {
        const value = [entry.value, drafts[sessionId]].filter(Boolean).join('\n\n');
        const files = [...entry.files, ...(fileDrafts.get(sessionId) ?? [])];
        if (value.length > 32000) throw new Error('输入框空间不足，请先处理当前草稿。');
        validateConversationFiles(files);
        if (files.length) fileDrafts.set(sessionId, files);
        draft(value);
      }
      queue.splice(queue.indexOf(entry), 1);
      if (!queue.length) queues.delete(sessionId);
    }
    drainQueues();
    changed();
    if (action === 'ac-edit-queued') document.getElementById('talk-input')?.focus();
  }

  function updateComposerActions(field) {
    const send = field.form.querySelector('[data-draft-send]');
    if (!send) return;
    const hasDraft = Boolean(field.value.trim() || fileDrafts.get(client.activeId)?.length);
    send.hidden = !hasDraft;
    const stop = field.form.querySelector('[data-input="ac-stop"]');
    if (stop) stop.hidden = hasDraft;
  }

  function applyInlineVoiceText(recording, rawText) {
    const field = document.getElementById('talk-input');
    if (!field || typeof rawText !== 'string') return false;
    const text = rawText.replace(/\r\n?/g, '\n');
    const start = Math.max(0, Math.min(recording.insertStart, field.value.length));
    const end = Math.max(start, Math.min(recording.insertEnd, field.value.length));
    const maxRoom = Math.max(0, field.maxLength - (field.value.length - (end - start)));
    const chunk = text.slice(0, maxRoom).replace(/[\uD800-\uDBFF]$/, '');
    field.setRangeText(chunk, start, end, 'end');
    recording.insertStart = start;
    recording.insertEnd = start + chunk.length;
    field.focus({ preventScroll: true });
    field.dispatchEvent(new Event('input', { bubbles: true }));
    return Boolean(chunk);
  }

  onVoiceEvent?.((payload) => {
    if (!voice || !payload || typeof payload !== 'object') return;
    if (voice.hash !== globalThis.location.hash || voice.sessionId !== client.activeId) return;
    if (payload.type === 'levels' && Array.isArray(payload.levels)) {
      const bars = document.querySelectorAll('.conversation-mic-meter i');
      if (!bars.length) return;
      // Map the 10-bar waveform down to the 8-bar mini pill height (3px..15px).
      const src = payload.levels;
      const offset = src.length > bars.length ? Math.floor((src.length - bars.length) / 2) : 0;
      bars.forEach((bar, index) => {
        const raw = Number(src[index + offset] ?? src[index] ?? 4);
        const scaled = Math.max(3, Math.min(15, Math.round((raw / 22) * 15)));
        bar.style.setProperty('--level', `${scaled}px`);
      });
      return;
    }
    if (payload.type === 'partial' && typeof payload.text === 'string') {
      voice.streamed = true;
      applyInlineVoiceText(voice, payload.text);
      return;
    }
    if (payload.type === 'polishing') {
      voice.polishing = true;
      changed();
    }
  });

  async function toggleVoice() {
    if (voice) {
      if (voice.finishing) return;
      voice.finishing = true;
      changed();
      await voiceInput('finish');
      return;
    }
    if (!voiceInput || !canTranscribe()) return;
    const field = document.getElementById('talk-input');
    if (field) field.focus({ preventScroll: true });
    const insertStart = field && typeof field.selectionStart === 'number'
      ? field.selectionStart
      : (field?.value.length ?? 0);
    const insertEnd = field && typeof field.selectionEnd === 'number'
      ? field.selectionEnd
      : insertStart;
    const recording = {
      sessionId: client.activeId,
      hash: globalThis.location.hash,
      insertStart,
      insertEnd,
      streamed: false,
      finishing: false,
      polishing: false,
    };
    voiceNotice = '';
    voice = recording;
    changed();
    requestAnimationFrame(() => {
      document.getElementById('talk-input')?.focus({ preventScroll: true });
    });
    try {
      const result = await voiceInput('start');
      if (voice !== recording || recording.hash !== globalThis.location.hash ||
          recording.sessionId !== client.activeId || result === null || result === undefined) return;
      const text = typeof result === 'string' ? result : (typeof result?.text === 'string' ? result.text : '');
      const trimmed = text.trim();
      if (trimmed) {
        const applied = applyInlineVoiceText(recording, trimmed);
        if (!applied) voiceNotice = '输入框空间不足。';
      } else if (!recording.streamed) {
        voiceNotice = '没有识别到语音。';
      }
    } catch (error) {
      if (voice === recording) {
        voiceNotice = error.message.replace(/^Error invoking remote method 'siada-desktop:dictation': (?:Error: )?/, '');
      }
    } finally {
      if (voice === recording) {
        voice = undefined;
        changed();
      }
    }
  }

  async function prompt(value, sessionId = client.activeId, files = [], { includeJournalLocation = true, exportTask } = {}) {
    if (!sessions.get(sessionId)?.loaded || (!value?.trim() && !files.length) || readingAttachments || switchingWorkspace) return;
    try {
      if (sessions.get(sessionId).busy) {
        if (files.length) throw new Error('执行中只能追加文字指令。');
        const targetPrompt = sessions.get(sessionId).pendingPrompt;
        const pendingReference = journalMentionContext(requestJournal, value);
        const reference = pendingReference ? await pendingReference : '';
        if (reference) {
          if (drafts[sessionId] !== value) return;
          if (sessions.get(sessionId)?.pendingPrompt !== targetPrompt) return enqueue(value, sessionId);
        }
        return await client.steer(value, sessionId, reference);
      }
      let blocks = value.trim() ? [{ type: 'text', text: value.trim() }] : [];
      if (files.length) {
        readingAttachments = true;
        changed();
        try {
          blocks = [...blocks, ...await conversationFileBlocks(files, client.capabilities.promptCapabilities || {})];
        } finally {
          readingAttachments = false;
          changed();
        }
      }
      const context = journalContext(includeJournalLocation);
      if (exportTask) {
        const encoded = JSON.stringify(exportTask).replaceAll('<', '\\u003c');
        context.push({ type: 'text', text: `<siada-feishu-export>\n${encoded}\n</siada-feishu-export>\n\n` });
      }
      const reference = journalMentionContext(requestJournal, value);
      if (reference) context.push({ type: 'text', text: await reference });
      if (fileDrafts.get(sessionId) === files) fileDrafts.delete(sessionId);
      try { await client.sendPrompt(blocks, { sessionId, value, context }); }
      catch (error) {
        if (files.length && !fileDrafts.has(sessionId) && !sessions.get(sessionId)?.pendingPrompt) {
          fileDrafts.set(sessionId, files);
        }
        throw error;
      }
      changed();
    } catch (error) {
      const s = sessions.get(sessionId);
      if (client.status !== 'connected' || !s) client.error = error.message;
      else if (!error?.recordedInFeed) s.error = error.message;
      changed();
    } finally {
      if (!sessions.get(sessionId)?.busy) void refreshStatus(sessionId);
    }
  }
  let openingPrompt = false;
  const sessionOrigins = new Map();
  async function openPrompt(value, source = null, exportTask = typeof source === 'string' ? source : undefined) {
    if (!value?.trim()) throw new Error('待办内容不能为空。');
    if (openingPrompt) return;
    openingPrompt = true;
    const targetTalk = globalThis.location.hash !== '#talk';
    const pendingVisit = targetTalk ? navigate('#talk', { trigger: globalThis.document?.activeElement }) : undefined;
    try {
      await connect();
      if (client.status !== 'connected' || !client.initialized) {
        draft(value);
        changed();
        throw new Error(client.error || '无法连接 Siada，请重试。');
      }
      const sessionId = await newSession();
      if (source?.hash) sessionOrigins.set(sessionId, source);
      const nextHash = `#talk/${encodeURIComponent(sessionId)}`;
      if (globalThis.location.hash === '#talk') {
        navigate(nextHash, { replace: targetTalk, expectedVisit: pendingVisit });
      }
      draft(value);
      changed();
      void prompt(value, sessionId, [], { includeJournalLocation: false, exportTask });
      return sessionId;
    } finally {
      openingPrompt = false;
    }
  }
  function detailAttributes(key, initiallyOpen = false) {
    return `data-ac-detail="${esc(key)}"${(meta.details?.[key] ?? initiallyOpen) ? ' open' : ''}`;
  }
  function toggleDetail(key, open) {
    meta.details ||= {};
    meta.details[key] = open;
    save();
  }
  function referenceLink(uri, label, s, labelHtml = esc(label), files) {
    let href;
    try {
      if (typeof uri !== 'string' || /[\u0000-\u0020\u007f]/.test(uri.replaceAll(' ', ''))) return labelHtml;
      if (/^https?:\/\//i.test(uri)) {
        const url = new URL(uri);
        if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return labelHtml;
        href = url.href;
      } else {
        let path = uri;
        if (/^file:\/\//i.test(uri)) {
          const url = new URL(uri);
          if (url.hostname && url.hostname !== 'localhost') return labelHtml;
          path = decodeURIComponent(url.pathname);
        } else {
          path = uri.replace(/#L\d+(?:-L?\d+)?$/i, '');
          if (!/^\/(?!\/)|^\.\.?\//.test(path) && !/^[^:?#]+\.[a-z0-9]+(?::\d+(?::\d+)?)?$/i.test(path)) {
            return labelHtml;
          }
          try { path = decodeURIComponent(path); } catch { /* Keep literal percent signs in file names. */ }
        }
        path = path.replace(/:\d+(?::\d+)?$/, '');
        if (!path || /[\\\u0000-\u001f\u007f]/.test(path) || path.startsWith('//')) return labelHtml;
        href = `/api/acp/file-preview?${new URLSearchParams({ clientId: meta.clientId, sessionId: s.id, path })}`;
        files?.set(href, path.split('/').at(-1));
        return `<a href="${esc(href)}" data-ac-file-preview>${labelHtml}</a>`;
      }
    } catch { return labelHtml; }
    return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${labelHtml}</a>`;
  }
  function linkedText(value, s, files) {
    return linkifyJournalReferences(
      renderMarkdown(text(value), (uri, label, html) => referenceLink(uri, label, s, html, files), { copyCode: true }),
    );
  }
  function contentView(block, s, files) {
    if (block?.type === 'text') return linkedText(block.text, s, files);
    if (block?.type === 'resource_link') return referenceLink(block.uri, block.title || block.name || block.uri, s, undefined, files);
    if (block?.type === 'resource') {
      const resource = block.resource || {};
      const name = resource.uri?.split('/').at(-1) || 'result';
      const href = typeof resource.text === 'string'
        ? `data:application/octet-stream;charset=utf-8,${encodeURIComponent(resource.text)}`
        : typeof resource.blob === 'string' && /^[A-Za-z0-9+/]*={0,2}$/.test(resource.blob)
          ? `data:application/octet-stream;base64,${resource.blob}` : '';
      return `${resource.text !== undefined ? `<pre>${esc(resource.text)}</pre>` : ''}
        ${href ? `<a href="${esc(href)}" download="${esc(name)}">下载 ${esc(name)}</a>` : referenceLink(resource.uri, name, s)}`;
    }
    return esc(block);
  }
  function messageView(m, s) {
    const files = m.role === 'assistant' && globalThis.siadaDesktop?.fileAction ? new Map() : undefined;
    const content = m.blocks ? m.blocks.map((block) => contentView(block, s, files)).join('') : linkedText(m.text, s, files);
    const names = (m.attachments || []).flatMap((block) => {
      const uri = block.uri || block.resource?.uri;
      if (!uri?.startsWith('attachment:///')) return [];
      try { return [decodeURIComponent(uri.slice('attachment:///'.length))]; } catch { return []; }
    });
    const cards = files?.size ? `<div class="conversation-file-cards">${[...files].map(([ref, name]) => `
      <div class="conversation-file-card" data-file-reference="${esc(ref)}">
        <button type="button" class="conversation-file-card-name" data-file-action="preview" title="在 Siada 中预览">
          ${icon('file')}<span>${esc(name)}</span>
        </button>
        <div class="conversation-file-card-controls">
          <button type="button" data-file-action="open" aria-label="用默认应用打开 ${esc(name)}" title="用默认应用打开">${icon('upRight')}</button>
          <button type="button" data-file-action="menu" aria-haspopup="menu" aria-label="${esc(name)} 的更多打开方式" title="更多打开方式">${icon('chevron')}</button>
        </div>
      </div>`).join('')}</div>` : '';
    return content + cards + (names.length ? `<div class="conversation-attachments">${names.map((name) => `<span>${icon('file', 'tiny')} ${esc(name)}</span>`).join('')}</div>` : '');
  }
  function toolView(m, s) {
    const content = (m.content || []).map((b) => b.type === 'content'
      ? contentView(b.content, s) : `<pre>${esc(b)}</pre>`).join('\n');
    const title = m.title || '工具调用';
    const status = m.status || 'pending';
    const statusLabel = { pending: '等待中', in_progress: '执行中', failed: '失败' }[status];
    return `<details class="conversation-task" data-tool-id="${esc(m.id)}" ${detailAttributes(`${s.id}:tool:${m.id}`)}>
      <summary><span class="conversation-progress-label">${esc(title)}</span>${statusLabel ? `<small>${statusLabel}</small>` : ''}</summary>
      ${m.rawInput !== undefined ? `<pre>${esc(m.rawInput)}</pre>` : ''}
      ${content || (m.rawOutput !== undefined ? `<div class="conversation-answer">${linkedText(m.rawOutput, s)}</div>` : '')}
      ${(m.locations || []).map((l) => `<p>${referenceLink(l.path, l.path, s)}${l.line ? `:${esc(l.line)}` : ''}</p>`).join('')}</details>`;
  }

  function messageRow(m, s) {
    if (m.role === 'tool') return toolView(m, s);
    if (m.role === 'error') {
      return `<article class="conversation-message from-siada" data-author="error" data-message-id="${esc(m.id)}">
        <div class="conversation-message-main"><div class="conversation-answer" role="alert"><p>${esc(m.text)}</p></div></div></article>`;
    }
    const content = messageView(m, s);
    let answer = `<div class="conversation-answer">${content}</div>`;
    if (m.role === 'user') {
      const key = `${s.id}:user-message:${m.id}`;
      const answerId = `conversation-answer-${encodeURIComponent(key)}`;
      const expanded = meta.details?.[key] === true;
      answer = `<div id="${answerId}" class="conversation-answer"${expanded ? '' : ' data-collapsed'}>${content}</div>
        <button type="button" class="conversation-message-toggle" data-action="ac-toggle-user-message"
          data-id="${esc(key)}" aria-controls="${answerId}" aria-expanded="${expanded}" hidden>
          <span>${expanded ? '收起' : '展开全文'}</span>${icon('chevron', 'tiny')}</button>`;
    }
    const thought = m.role === 'thought' ? m.text?.trim() : '';
    const preview = thought
      ? `<span class="conversation-progress-label">${renderMarkdown(
        thought.slice(0, 800).replace(/\s+/g, ' '), (_uri, label, html = esc(label)) => html, { inline: true },
      )}</span>` : '思考过程';
    const copy = m.role === 'assistant' && m.text
      ? `<button type="button" class="conversation-copy" data-action="ac-copy-reply" aria-label="复制回复" title="复制回复">${icon('copy')}</button>` : '';
    return `<article class="conversation-message ${m.role === 'user' ? 'from-user' : 'from-siada'}" data-author="${esc(m.role)}" data-message-id="${esc(m.id)}">
      <div class="conversation-message-main">${m.role === 'thought'
        ? `<details ${detailAttributes(`${s.id}:thought:${m.id}`)}><summary>${preview}</summary>${answer}</details>` : answer}
        ${m.role === 'system' && m.id === 'session-read-only'
          ? `<button type="button" class="text-button" data-action="ac-reopen-session"
            ${s.loading || client.status !== 'connected' ? 'disabled' : ''}>重新打开会话</button>` : ''}
        ${m.status ? `<small role="status">${m.status === 'pending' ? '等待接纳追加指令' : m.status === 'accepted' ? '追加指令已接纳' : '追加指令未接纳'}</small>` : ''}
      </div>${copy}</article>`;
  }

  function toolGroup(tools, s) {
    if (tools.length === 1) return toolView(tools[0], s);
    const counts = new Map();
    for (const tool of tools) {
      const title = tool.title || '工具调用';
      counts.set(title, (counts.get(title) ?? 0) + 1);
    }
    const summary = [...counts].map(([title, count]) => count === 1 ? title : `${title} ×${count}`).join(' · ');
    const expanded = tools.some((tool) => meta.details?.[`${s.id}:tool:${tool.id}`]);
    return `<details class="conversation-task conversation-tool-group" ${detailAttributes(`${s.id}:tool-group:${tools[0].id}`, expanded)}>
      <summary><span class="conversation-progress-label">${esc(summary)}</span></summary>
      <div class="conversation-tool-group-items">${tools.map((tool) => toolView(tool, s)).join('')}</div></details>`;
  }

  function progressRow(messages, s) {
    const rows = [];
    let thoughts = 0;
    for (let index = 0; index < messages.length; index++) {
      const message = messages[index];
      if (message.role === 'thought') {
        rows.push(messageRow(message, s));
        thoughts++;
        continue;
      }
      let end = index + 1;
      while (messages[end]?.role === 'tool') end++;
      rows.push(toolGroup(messages.slice(index, end), s));
      index = end - 1;
    }
    const tools = messages.length - thoughts;
    const summary = [thoughts && `思考 ×${thoughts}`, tools && `工具 ×${tools}`].filter(Boolean).join(' · ');
    const first = messages[0];
    return `<details class="conversation-task conversation-progress" ${detailAttributes(`${s.id}:progress:${first.role}:${first.id}`)}>
      <summary><span class="conversation-progress-label">执行过程 · ${summary}</span></summary>
      <div class="conversation-progress-items">${rows.join('')}</div></details>`;
  }

  function messageRows(s) {
    const rows = [];
    const messages = s.messages;
    const isProgress = (message) => message?.role === 'tool' || message?.role === 'thought';
    for (let index = 0; index < messages.length; index++) {
      if (!isProgress(messages[index])) {
        rows.push(messageRow(messages[index], s));
        continue;
      }
      let end = index + 1;
      while (isProgress(messages[end])) end++;
      rows.push(progressRow(messages.slice(index, end), s));
      index = end - 1;
    }
    return rows.join('');
  }

  function waitingIndicator(s) {
    if (s.messages.at(-1)?.role === 'assistant') return '';
    // Keep the dots at the same phase when streaming replaces the feed.
    const phase = -1300 - (performance.now() % 1300);
    return `<p class="conversation-waiting" role="status">
      <span class="conversation-waiting-dots" aria-hidden="true" style="--waiting-phase: ${phase}ms"><span></span><span></span><span></span></span>
      <span class="sr-only">Siada 正在处理</span>
    </p>`;
  }

  function view() {
    const s = sessions.get(client.activeId);
    const attachments = fileDrafts.get(client.activeId) ?? [];
    const connected = client.status === 'connected' && client.initialized;
    const waitingInFeed = s?.busy && connected && !s.cancelling;
    const turnStatus = waitingInFeed ? '' : s?.busy
      ? s.cancelling ? '正在取消…' : connected ? '正在执行…' : '等待重新连接核实执行状态。'
      : s?.stopReason === 'cancelled' ? '已取消'
        : s?.stopReason === 'error' ? '执行失败' : '';
    const canSend = connected && s?.loaded && !s.busy && !switchingWorkspace;
    const canCompose = connected && s?.loaded && !switchingWorkspace && !readingAttachments;
    const draftValue = drafts[client.activeId || 'new'] || '';
    const hasDraft = Boolean(draftValue.trim() || attachments.length);
    const recording = voice?.sessionId === s?.id && voice;
    const voiceLabel = recording?.polishing ? '正在润色…' : recording?.finishing ? '正在转写…' : recording ? '结束录音'
      : voiceInput && !canTranscribe() ? '语音输入不可用' : '开始录音';
    const sendLabel = s?.busy || queues.has(s?.id) ? '排队发送' : '发送消息';
    const configOptions = s?.configOptions || [];
    const model = configOptions.find((option) => option.type === 'select' && option.category === 'model');
    const source = Object.hasOwn(historySources, meta.historySource) ? meta.historySource : 'all';
    const grouping = Object.hasOwn(historyGroupings, meta.historyGrouping) ? meta.historyGrouping : 'list';
    const sort = Object.hasOwn(historySorts, meta.historySort) ? meta.historySort : 'desc';
    const isEmpty = (item) => (item.empty ?? (item.title === '新的对话'))
      && !item.messages.some(({ role }) => role === 'user');
    const isDraftSession = s && isEmpty(s);
    const history = [...sessions.values()].filter((item) => {
      const itemSource = item.source ?? (item.cwd === options.workspace ? 'desktop' : 'cli');
      const sourceMatches = source === 'all'
        ? itemSource === 'desktop' || itemSource === 'cli'
        : itemSource === source;
      const cliActivity = ['running', 'failed', 'cancelled'].includes(item.cliTurnStatus);
      return sourceMatches && (item === s || cliActivity || !isEmpty(item));
    });
    const direction = sort === 'asc' ? 1 : -1;
    const timestamp = (item) => {
      const time = sessionActivityTime(item);
      return Number.isNaN(time) ? direction * Infinity : time;
    };
    history.sort((left, right) => direction * (timestamp(left) - timestamp(right)));
    const draftIndex = isDraftSession ? history.indexOf(s) : -1;
    if (draftIndex > 0) history.unshift(...history.splice(draftIndex, 1));
    const sessionTitle = (item) => item.title === '新的对话' ? '新会话' : item.title;
    const historyQuery = historySearch.trim().toLowerCase();
    const matches = history.filter((item) =>
      `${sessionTitle(item)}\n${item.cwd}`.toLowerCase().includes(historyQuery));
    const recentExpanded = historySearchOpen || !meta.historyRecentCollapsed;
    const search = `<input class="conversation-session-search" type="search" data-input="ac-history-search" value="${esc(historySearch)}" placeholder="搜索会话名称" aria-label="搜索会话">`;
    // Keep the rotation at the same phase when a list update replaces the button.
    const refreshElapsed = performance.now() - historyRefreshStartedAt;
    const refreshAnimation = refreshElapsed < historyRefreshDuration
      ? `data-spinning style="--refresh-duration: ${historyRefreshDuration}ms; --refresh-delay: ${-refreshElapsed}ms"`
      : '';
    const collapseButton = (visible) => `<button type="button" class="button button-secondary button-small" data-action="ac-sessions" aria-controls="conversation-sessions" aria-expanded="${visible}" aria-label="${visible ? '折叠会话栏' : '展开会话栏'}" title="${visible ? '折叠会话栏' : '展开会话栏'}">${icon(visible ? 'sidebarOpen' : 'sidebar')}</button>`;
    const voiceStatus = recording
      ? (recording.polishing ? '正在润色…' : '')
      : voiceNotice;
    const room = `<section class="conversation-room">
      <header class="conversation-room-header"><div class="conversation-room-title">
        <div class="conversation-navigation" role="group" aria-label="会话导航">
          ${historyVisible() ? '' : collapseButton(false)}
          ${historyVisible() ? '' : `<button type="button" class="button button-secondary button-small" data-action="ac-new-current" aria-label="新对话" title="新对话" ${connected ? '' : 'disabled'}>${icon('plus')}</button>`}
        </div>
        ${(() => {
          const origin = s && sessionOrigins.get(s.id);
          return origin ? `<a class="back-link conversation-origin-todo" href="${esc(origin.hash)}" data-detail-back>${icon('left')}<span data-detail-back-label>返回待办</span></a>` : '';
        })()}
        <h1 title="${esc(s ? sessionTitle(s) : '新对话')}">${esc(s ? sessionTitle(s) : '新对话')}</h1></div>
        <div class="conversation-room-actions"><span class="conversation-connection ${connected ? 'is-connected' : ''}" role="status">${client.status === 'connecting' ? '正在连接…' : connected ? '已连接' : '未连接'}</span>
          <button type="button" class="button button-secondary button-small conversation-fullscreen-toggle" data-action="conversation-fullscreen" aria-pressed="false" title="全屏对话">${icon('fullscreen')}<span>全屏</span></button></div></header>
      ${client.error ? `<p class="content-error" role="alert">${esc(client.error)}</p>` : ''}
      ${client.notice ? `<p class="content-error" role="status">${esc(client.notice)}</p>` : ''}
      ${!connected ? `<button class="button button-secondary" data-action="ac-connect">${icon('refresh-outline')}重新连接</button>` : ''}
      <div class="conversation-feed-region">
        <div class="conversation-feed" id="conversation-feed" role="log" aria-label="对话消息" aria-live="polite" tabindex="-1">
          ${s?.messages.length ? messageRows(s) :
            s?.readOnly || s?.error ? '' : `<div class="conversation-welcome"><img class="conversation-brand" src="./assets/siada-brand.png" alt="" /><h2>有什么想聊的？</h2><small>试着问我「这周有哪些待办值得优先处理？」</small></div>`}
          ${s?.readOnly ? messageRow({
            id: 'session-read-only', role: 'system',
            text: '**只读预览**\n\n此会话正在另一个 Siada 进程中使用。可以在这里查看已保存的消息，或回到原窗口继续对话。',
          }, s) : ''}
          ${s?.error ? messageRow({ id: 'session-error', role: 'error', text: s.error }, s) : ''}
          ${waitingInFeed ? waitingIndicator(s) : ''}
        </div>
        <button type="button" class="conversation-scroll-end" data-action="conversation-scroll-end" aria-label="跳到最新消息" title="跳到最新消息" hidden>${icon('arrowDown')}</button>
      </div>
      ${s?.plan?.length ? `<ol class="conversation-plan">${s.plan.map((p) => `<li>${esc(p.content)} · ${esc(p.status)}</li>`).join('')}</ol>` : ''}
      ${[...permissions.values()].filter((p) => !p.params?.sessionId || p.params.sessionId === s?.id).map((p) =>
        `<section class="card conversation-permission" role="status"><strong>${esc(p.params?.toolCall?.title || '需要你的响应')}</strong><pre>${esc(p.params?.toolCall?.rawInput || '')}</pre>
          ${p.method === 'session/request_permission' ? (p.params.options || []).map((o) =>
            `<button class="button button-secondary button-small" data-action="ac-permission" data-id="${esc(p.id)}" data-option="${esc(o.optionId)}" ${connected ? '' : 'disabled'}>${esc(o.name)}</button>`).join('') : ''}
          <button class="text-button" data-action="ac-permission" data-id="${esc(p.id)}" ${connected ? '' : 'disabled'}>${icon('close-outline')}取消</button></section>`).join('')}
      ${turnStatus ? `<p class="conversation-turn-status" role="status">${turnStatus}</p>` : ''}
      ${isDraftSession ? workspacePicker(s.cwd || client.workspace,
        connected && s.loaded && !s.busy && !switchingWorkspace && !readingAttachments) : ''}
      ${queueView(s?.id)}
      ${voiceStatus ? `<p class="conversation-voice-status" role="status">${esc(voiceStatus)}</p>` : ''}
      <form class="conversation-composer" data-form="ac-prompt"><label class="sr-only" for="talk-input">向 Siada 提问或下达任务</label>
        <div class="conversation-command-menu" id="conversation-command-list" hidden>
          <div class="conversation-command-list" id="conversation-command-options" role="listbox" aria-label="指令候选"></div>
          <div class="conversation-command-heading" role="status"></div>
        </div>
        ${attachments.length ? `<div class="conversation-attachments">${attachments.map((file, index) => `<span class="conversation-draft-attachment">
          <button type="button" data-action="ac-preview-file" data-index="${index}" aria-label="预览 ${esc(file.name)}" title="${esc(file.name)}">${icon('file', 'tiny')} <span>${esc(file.name)}</span></button>
          <button type="button" data-action="ac-remove-file" data-index="${index}" aria-label="移除 ${esc(file.name)}">${icon('close', 'tiny')}</button></span>`).join('')}</div>` : ''}
        <div class="conversation-composer-row"><input type="file" data-input="ac-files" accept="${attachmentAccept}" multiple hidden>
          <button type="button" class="conversation-add-file" data-action="ac-add-file" aria-label="添加附件" title="添加附件" ${canCompose ? '' : 'disabled'}>${icon('plus')}</button>
          <textarea id="talk-input" name="content" data-input="ac-draft" rows="1" maxlength="32000"
            aria-autocomplete="list" aria-controls="conversation-command-options" aria-haspopup="listbox"
            ${s?.readOnly ? 'readonly placeholder="当前会话为只读预览"' : requestJournal
              ? 'placeholder="发消息，或用 @ 引用文件和笔记"' : 'placeholder="发消息…"'}>${esc(draftValue)}</textarea>
          <div class="conversation-composer-actions">
            ${model ? `<div class="conversation-model">
              <button type="button" class="conversation-model-trigger" data-action="ac-models"
                aria-controls="conversation-model-list" aria-expanded="${modelMenu}" ${canSend ? '' : 'disabled'}>
                <span>${esc(configValues(model).find((choice) => choice.value === model.currentValue)?.name || '选择模型')}</span>${icon('down', 'tiny')}
              </button>
              <div class="conversation-model-list" id="conversation-model-list" role="group" aria-label="模型列表" ${modelMenu ? '' : 'hidden'}>
                <input type="search" data-input="ac-model-search" aria-label="搜索模型" placeholder="搜索模型…" value="${esc(modelSearch)}">
                ${configValues(model).filter((choice) => `${choice.name} ${choice.value}`.toLowerCase().includes(modelSearch.trim().toLowerCase()))
                  .map((choice) => `<button type="button" data-action="ac-select-model" data-config="${esc(model.id)}" data-value="${esc(choice.value)}"
                    aria-pressed="${choice.value === model.currentValue}" ${canSend ? '' : 'disabled'}>
                    <span>${esc(choice.name)}</span>${choice.value === model.currentValue ? icon('check', 'tiny') : ''}
                  </button>`).join('') || '<p role="status">没有匹配的模型</p>'}
              </div></div>` : ''}
              <button type="button" class="conversation-mic${recording ? (recording.polishing || recording.finishing ? ' is-polishing' : ' is-recording') : ''}" data-action="ac-voice" data-input="ac-voice" aria-label="${voiceLabel}" title="${voiceLabel}"
                ${voiceInput && (recording || (canCompose && canTranscribe())) && !recording?.finishing ? '' : 'disabled'}>${recording
                  ? (recording.polishing || recording.finishing
                    ? '<span class="conversation-mic-spinner" aria-hidden="true"></span>'
                    : '<span class="conversation-mic-meter" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></span>')
                  : icon('mic')}</button>
              <button class="conversation-send" type="submit" data-draft-send
                aria-label="${sendLabel}" title="${sendLabel}" ${canCompose && !recording ? '' : 'disabled'} ${hasDraft ? '' : 'hidden'}>${icon('up')}</button>
              ${s?.busy ? `<button type="button" class="conversation-send"
                data-action="ac-cancel" data-input="ac-stop" aria-label="停止生成" title="停止生成"
                ${connected && !s.cancelling ? '' : 'disabled'} ${hasDraft ? 'hidden' : ''}>${icon('stopSolid')}</button>` : ''}
          </div>
        </div>
      </form>
      ${conversationStatus(s, s && !isDraftSession)}
      </section>`;
    const blockedSessions = new Set([...permissions.values()].map((permission) => permission.params?.sessionId));
    const sessionRow = (item) => {
      const title = sessionTitle(item);
      let status = '';
      if (options.clientName === 'siada-desktop') {
        if (item.busy) {
          status = !connected ? '等待重连' : item.cancelling ? '正在取消'
            : blockedSessions.has(item.id) ? '待授权' : '运行中';
        } else if (item.cliTurnStatus && (item.lastPromptAt ?? Date.parse(item.updatedAt)) >= (item.activityAt ?? 0)) {
          status = cliTurnLabels[item.cliTurnStatus] || '';
        } else if (item.stopReason === 'error') status = '执行失败';
      }
      return `<a href="#talk/${encodeURIComponent(item.id)}" class="${item === s ? 'active' : ''}" ${item === s ? 'aria-current="page"' : ''}>
        <strong title="${esc(`${title}\n${item.cwd}`)}">${esc(title)}</strong>
        ${status ? `<span class="conversation-history-status">${status}</span>` : ''}
      </a>`;
    };
    const sessionRows = grouping === 'workspace'
      ? [...Map.groupBy(matches, (item) => item.cwd || '').entries()].map(([cwd, items]) => {
        const name = workspaceName(cwd);
        const expanded = historyQuery ? !collapsedSearchWorkspaces.has(cwd) : expandedWorkspaces.has(cwd);
        const groupId = `conversation-workspace-history-${encodeURIComponent(cwd)}`;
        return `<section class="conversation-history-group" aria-label="${esc(cwd || name)}">
          <h3><button type="button" class="conversation-history-toggle" data-action="ac-toggle-history-workspace"
            data-input="${groupId}" data-workspace="${esc(cwd)}" title="${esc(cwd || name)}"
            aria-expanded="${expanded}" aria-controls="${groupId}">
            ${icon('chevron', 'tiny')}${icon('folder')}<span>${esc(name)}</span>
          </button></h3>
          <div class="conversation-history-group-rows" id="${groupId}" ${expanded ? '' : 'hidden'}>
            ${items.map(sessionRow).join('')}
          </div>
        </section>`;
      }).join('')
      : matches.map(sessionRow).join('');
    const sessionList = `<nav id="conversation-history-list" aria-label="最近会话">${sessionRows ||
      '<p class="conversation-history-empty">暂无符合条件的会话</p>'}</nav>`;
    const moreSessions = client.nextCursor
      ? `<button class="text-button" data-action="ac-more">更多对话${icon('chevron-down-outline')}</button>` : '';
    const sidebar = `<aside class="conversation-history" id="conversation-sessions" ${historyVisible() ? '' : 'hidden'}>
        <div class="conversation-history-content">
          <div class="conversation-sidebar-top">${collapseButton(true)}</div>
          <button type="button" data-action="ac-new-current" class="conversation-new-session" ${connected ? '' : 'disabled'}>${icon('plus')}新会话</button>
          <header class="conversation-history-header">
            <h2><button type="button" class="conversation-history-toggle" data-action="ac-toggle-recent"
              data-input="ac-toggle-recent" aria-expanded="${recentExpanded}" aria-controls="conversation-recent">
              ${icon('chevron', 'tiny')}最近
            </button></h2>
            <div class="conversation-search-control">
              <button type="button" class="conversation-search-trigger" data-action="ac-toggle-history-search" data-input="ac-history-search-toggle"
                aria-label="搜索会话" title="搜索会话" aria-expanded="${historySearchOpen}" aria-controls="conversation-history-search">${icon('search')}</button>
              <div id="conversation-history-search" ${historySearchOpen ? '' : 'hidden'}>${search}</div>
            </div>
            <div class="conversation-history-actions">
              ${historyViewPicker(grouping, sort, source)}
              <button type="button" class="conversation-refresh-trigger" data-action="ac-list" data-input="ac-history-refresh"
                aria-label="刷新历史" title="刷新历史" ${refreshingHistory ? 'aria-busy="true" aria-disabled="true"' : ''}
                ${!connected || client.capabilities.sessionCapabilities?.list === undefined ? 'disabled' : ''} ${refreshAnimation}>${icon('refresh')}</button>
            </div>
          </header>
          <div class="conversation-recent" id="conversation-recent" ${recentExpanded ? '' : 'hidden'}>
            <div class="conversation-history-list-frame">${sessionList}</div>${moreSessions}
          </div>
        </div>
        <button type="button" class="workspace-resize" data-resize-column="conversation"
          aria-label="调整历史对话宽度"></button>
      </aside>`;
    return `<div class="conversation-layout">${sidebar}${room}</div>`;
  }
  async function refresh() {
    if (route()[0] !== 'talk') return;
    await connect();
    if (client.status !== 'connected' || !client.initialized) return;
    void syncHistory();
    const id = route()[1];
    if (id && id !== client.activeId) {
      if (sessions.has(id)) await select(id);
      else {
        skipSession(id);
        navigateActive();
        changed();
      }
    }
    if (route()[0] === 'talk' && route()[1] === id) {
      changed();
      void refreshStatus(client.activeId);
    }
  }
  async function click(element) {
    switch (element.dataset.action) {
      case 'ac-copy-code': {
        const code = element.nextElementSibling.querySelector('code').textContent;
        if (copyCode) await copyCode(code);
        else await navigator.clipboard.writeText(code);
        element.textContent = '已复制';
        return;
      }
      case 'ac-toggle-user-message': {
        const expanded = element.getAttribute('aria-expanded') !== 'true';
        element.previousElementSibling.toggleAttribute('data-collapsed', !expanded);
        element.setAttribute('aria-expanded', String(expanded));
        element.querySelector('span').textContent = expanded ? '收起' : '展开全文';
        toggleDetail(element.dataset.id, expanded);
        if (!expanded) element.scrollIntoView({ block: 'nearest' });
        return;
      }
      case 'ac-copy-reply': {
        const messageId = element.closest('[data-message-id]')?.dataset.messageId;
        const reply = sessions.get(client.activeId)?.messages.find((message) =>
          message.id === messageId && message.role === 'assistant');
        if (!reply?.text) return;
        if (copyCode) await copyCode(reply.text);
        else await navigator.clipboard.writeText(reply.text);
        element.innerHTML = icon('check');
        element.title = '已复制';
        return;
      }
      case 'ac-sessions':
        if (fullscreenHistoryVisible !== undefined) {
          fullscreenHistoryVisible = !fullscreenHistoryVisible;
        } else if (usesHistoryColumn()) {
          meta.historyCollapsed = historyVisible();
          save();
        } else sessionMenu = !historyVisible();
        if (!historyVisible()) {
          historySearchOpen = false;
          historySearch = '';
        }
        modelMenu = false;
        changed();
        document.querySelector(historyVisible()
          ? '[data-action="ac-toggle-history-search"]'
          : '[data-action="ac-sessions"]:not([hidden] *)')?.focus();
        return;
      case 'ac-toggle-history-search':
        historySearchOpen = !historySearchOpen;
        if (!historySearchOpen) historySearch = '';
        collapsedSearchWorkspaces.clear();
        changed();
        document.querySelector(historySearchOpen ? '[data-input="ac-history-search"]' : '[data-action="ac-toggle-history-search"]')
          ?.focus({ preventScroll: true });
        return;
      case 'ac-toggle-recent':
        meta.historyRecentCollapsed = !meta.historyRecentCollapsed;
        save();
        changed();
        return;
      case 'ac-toggle-history-workspace': {
        const cwd = element.dataset.workspace;
        const searching = Boolean(historySearch.trim());
        const workspaces = searching ? collapsedSearchWorkspaces : expandedWorkspaces;
        if (workspaces.has(cwd)) workspaces.delete(cwd);
        else workspaces.add(cwd);
        if (!searching) {
          meta.historyExpandedWorkspaces = [...expandedWorkspaces];
          save();
        }
        changed();
        return;
      }
      case 'ac-new-current': {
        if (switchingWorkspace) return;
        const id = await newSession(sessions.get(client.activeId)?.cwd || client.workspace);
        if (meta.historyGrouping === 'workspace') {
          expandedWorkspaces.add(sessions.get(id).cwd);
          meta.historyExpandedWorkspaces = [...expandedWorkspaces];
          save();
        }
        if (!usesHistoryColumn()) sessionMenu = false;
        navigateToNewConversation(id);
        changed();
        const history = document.getElementById('conversation-history-list');
        if (history?.querySelector('[aria-current="page"]')?.getClientRects().length) {
          history.scrollTop = 0;
          updateListOverflow(history);
        }
        return;
      }
      case 'ac-select-workspace':
      case 'ac-browse-workspace':
        return switchWorkspace(element);
      case 'ac-models':
        modelMenu = !modelMenu;
        if (!usesHistoryColumn()) sessionMenu = false;
        modelSearch = '';
        changed();
        document.querySelector(modelMenu ? '[data-input="ac-model-search"]' : '[data-action="ac-models"]')?.focus();
        return;
      case 'ac-select-model':
        await client.config(element.dataset.config, element.dataset.value);
        void refreshStatus(client.activeId);
        modelMenu = false;
        changed();
        document.querySelector('[data-action="ac-models"]')?.focus();
        return;
      case 'ac-remove-file':
        fileDrafts.set(client.activeId, (fileDrafts.get(client.activeId) ?? [])
          .filter((_, index) => index !== Number(element.dataset.index)));
        break;
      case 'ac-connect':
        close();
        await connect();
        void syncHistory();
        void refreshStatus(client.activeId);
        break;
      case 'ac-list':
        if (refreshingHistory) return;
        refreshingHistory = true;
        historyRefreshStartedAt = performance.now();
        changed();
        try {
          await list();
        } finally {
          refreshingHistory = false;
          changed();
        }
        return;
      case 'ac-more': await list(client.nextCursor); break;
      case 'ac-reopen-session': await select(client.activeId); break;
      case 'ac-cancel':
        cancel();
        document.getElementById('talk-input')?.focus({ preventScroll: true });
        break;
      case 'ac-voice': return toggleVoice();
      case 'ac-edit-queued':
      case 'ac-remove-queued':
      case 'ac-retry-queued':
        return editQueue(element);
      case 'ac-permission': respond(element.dataset.id, element.dataset.option); break;
      case 'ac-command':
        pickCommand(element.closest('#conversation-command-list'), Number(element.dataset.index));
        return;
      default: break;
    }
    changed();
  }
  async function submit(form, { steer = false } = {}) {
    const send = form.querySelector('[data-draft-send]');
    if (!send || send.hidden || send.disabled || voice) return;
    const content = new FormData(form).get('content');
    const sessionId = client.activeId;
    const files = fileDrafts.get(sessionId);
    const s = sessions.get(sessionId);
    if (steer && s?.busy && s.pendingPrompt && supportsSteering() && !s.cancelling && !s.steering &&
        !files?.length && content.trim() && !content.trimStart().startsWith('/')) {
      return prompt(content, sessionId);
    }
    enqueue(content, sessionId, files);
    document.getElementById('talk-input')?.focus({ preventScroll: true });
  }
  Object.assign(client, {
    refresh, prompt, openPrompt, view, click, submit, toggleDetail,
    updateComposerActions, updateCommandMenu, updateListOverflow, commandKey, dismissCommands,
    close() {
      clearTimeout(historySyncTimer);
      historySyncTimer = undefined;
      clearJournalMenu();
      close();
    },
    stopVoiceOnNavigation() {
      clearJournalMenu();
      voiceNotice = '';
      if (!voice) return;
      voice = undefined;
      void voiceInput('cancel').catch(() => {});
    },
    editCommandDraft(value) { dismissedCommandDraft = undefined; draft(value); },
    hoverCommand(option) {
      const index = Number(option.dataset.index);
      if (index !== commandMenu?.index) highlightCommand(option.closest('#conversation-command-list'), index);
    },
    setFullscreen(fullscreen) { fullscreenHistoryVisible = fullscreen ? false : undefined; },
    draftFile(index) { return fileDrafts.get(client.activeId)?.[index]; },
    addFiles(files) {
      const session = sessions.get(client.activeId);
      if (switchingWorkspace) throw new Error('工作区切换完成后可添加附件。');
      if (!session?.loaded || readingAttachments) throw new Error('当前无法添加附件。');
      const next = [...(fileDrafts.get(client.activeId) ?? []), ...files];
      validateConversationFiles(next);
      fileDrafts.set(client.activeId, next);
      changed();
    },
    searchHistory(value) {
      if (historySearch.trim() !== value.trim()) collapsedSearchWorkspaces.clear();
      historySearch = value;
      changed();
    },
    dismissHistorySearch(target, selectedSession = false) {
      if (!historySearchOpen || (historySearch && !selectedSession)) return;
      const field = document.getElementById('conversation-history-search');
      const trigger = document.querySelector('[data-action="ac-toggle-history-search"]');
      if (!field || !trigger || field.contains(target) || trigger.contains(target)) return;
      historySearchOpen = false;
      historySearch = '';
      if (selectedSession) {
        changed();
        return;
      }
      field.hidden = true;
      trigger.setAttribute('aria-expanded', 'false');
      document.getElementById('conversation-recent').hidden = Boolean(meta.historyRecentCollapsed);
    },
    setHistoryView,
    searchModels(value) { modelSearch = value; changed(); },
    dismissModels() {
      if (!modelMenu) return;
      modelMenu = false;
      document.querySelector('[data-action="ac-models"]')?.setAttribute('aria-expanded', 'false');
      document.getElementById('conversation-model-list')?.setAttribute('hidden', '');
    },
  });
  return client;
}