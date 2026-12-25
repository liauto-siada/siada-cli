import test from 'node:test';
import assert from 'node:assert/strict';
import { createConversationClient } from '../public/conversation.js';
import { JOURNAL_CONTEXT } from '../public/conversation-context.js';

function harness({ steering = false, workspace = '/workspace', savedWorkspace = '',
  route = ['talk'], snapshotDelay = false, hostAvailable = true, holdInitialize = false,
  saved = new Map(), listedSessions = [], histories = {}, loadErrors = {},
  journalRoute, voiceInput, canTranscribe, clientName } = {}) {
  globalThis.location ||= { href: 'http://localhost/', hash: '#talk' };
  const views = [];
  if (savedWorkspace) saved.set('siada:acp-client', JSON.stringify({ workspace: savedWorkspace }));
  const server = { frames: [], sent: [], instanceId: 'instance-1', socket: null, count: 0 };
  function frame(direction, message) {
    const value = { sequence: server.frames.length + 1, direction, message };
    if (direction === 'client' && ['session/new', 'session/prompt'].includes(message.method)) {
      value.recordedAt = Date.UTC(2026, 0, 2) + value.sequence;
    }
    server.frames.push(value);
    server.socket?.emit('message', { data: JSON.stringify({ type: 'host/frame', frame: value }) });
    return value;
  }
  function result(request, value) { frame('agent', { jsonrpc: '2.0', id: request.id, result: value }); }
  class Socket {
    constructor() {
      this.listeners = new Map(); this.readyState = 1; server.socket = this;
      const snapshot = () => this.emit('message', { data: JSON.stringify({
        type: 'host/snapshot', instanceId: server.instanceId, frames: server.frames,
      }) });
      if (snapshotDelay) setImmediate(snapshot);
      else queueMicrotask(snapshot);
    }
    addEventListener(name, callback) {
      if (!this.listeners.has(name)) this.listeners.set(name, []);
      this.listeners.get(name).push(callback);
    }
    emit(name, event) { for (const callback of this.listeners.get(name) || []) callback(event); }
    send(raw) {
      const request = JSON.parse(raw); server.sent.push(request);
      frame('client', request);
      if (request.method === 'initialize' && !holdInitialize) result(request, {
        protocolVersion: 1, agentCapabilities: { loadSession: true, sessionCapabilities: { list: {} },
          _meta: { siada: { steering } } },
      });
      if (request.method === 'session/list') result(request, { sessions: listedSessions });
      if (request.method === 'session/load') {
        if (loadErrors[request.params.sessionId]) {
          frame('agent', { jsonrpc: '2.0', id: request.id,
            error: { code: -32603, message: 'Internal error',
              data: { details: loadErrors[request.params.sessionId] } } });
          return;
        }
        for (const content of histories[request.params.sessionId] || []) frame('agent', {
          jsonrpc: '2.0', method: 'session/update', params: {
            sessionId: request.params.sessionId,
            update: { sessionUpdate: 'user_message_chunk', content: { type: 'text', text: content } },
          },
        });
        result(request, { configOptions: [] });
      }
      if (request.method === 'session/new') result(request, {
        sessionId: `session-${++server.count}`, configOptions: [{
          type: 'select', id: 'model', name: 'Model', category: 'model', currentValue: 'a',
          options: [{ value: 'a', name: 'Model A' }, { value: 'b', name: 'Model B' }],
        }],
      });
    }
    close() { this.readyState = 3; this.emit('close', {}); }
  }
  const client = createConversationClient({
    fetchImpl: async () => ({ ok: hostAvailable, json: async () => ({ workspace }) }),
    WebSocketImpl: Socket, route: () => route, journalRoute, voiceInput, canTranscribe, clientName,
    storage: { getItem: (key) => saved.get(key), setItem: (key, value) => saved.set(key, value) },
    changed: () => views.push(client.view()),
  });
  const tick = () => new Promise((resolve) => setImmediate(resolve));
  async function ready() {
    await client.connect();
    for (let i = 0; i < 10 && !client.sessions.get(client.activeId)?.loaded; i++) await tick();
    assert.equal(client.sessions.get(client.activeId)?.loaded, true);
  }
  const update = (update) => frame('agent', {
    jsonrpc: '2.0', method: 'session/update', params: { sessionId: client.activeId, update },
  });
  return { client, server, frame, result, ready, tick, update, saved, views };
}

test('composer microphone follows transcription availability', async () => {
  let available = false;
  const h = harness({ voiceInput: () => assert.fail('unexpected recording'), canTranscribe: () => available });
  await h.ready();
  const mic = () => h.client.view().match(/<button[^>]*data-action="ac-voice"[^>]*>/)[0];
  assert.match(mic(), /disabled/);
  available = true;
  assert.doesNotMatch(mic(), /disabled/);
  h.client.close();
});

test('initialization, capabilities and working directory use standard ACP', async () => {
  const h = harness();
  await h.ready();
  assert.deepEqual(h.server.sent[0].params.clientCapabilities, {
    fs: { readTextFile: false, writeTextFile: false }, terminal: false,
  });
  assert.equal(h.server.sent.find((m) => m.method === 'session/new').params.cwd, '/workspace');
  assert.match(h.client.view(), /Model A/);
  assert.doesNotMatch(h.client.view(), /演示|故事伙伴|摘记/);
  await assert.rejects(h.client.newSession('relative/path'), /绝对工作目录/);
  h.client.close();
});

test('desktop recency and turn status survive history refresh and ACP replay', async () => {
  const h = harness({
    clientName: 'siada-desktop',
    listedSessions: [
      { sessionId: 'history', cwd: '/workspace', title: 'Older session', updatedAt: '2026-01-01T12:00:00Z' },
      { sessionId: 'session-1', cwd: '/workspace', updatedAt: '2026-01-01T00:00:00Z' },
    ],
  });
  const rows = () => h.client.view().match(/<nav id="conversation-history-list"[^>]*>(.*?)<\/nav>/s)[1];
  await h.ready();
  const id = h.client.activeId;
  assert.equal(id, 'session-1');
  assert.match(rows(), /新会话.*Older session/s);
  const turn = h.client.prompt('New prompt');
  const promptFrame = h.server.frames.find((frame) => frame.message.method === 'session/prompt');
  assert.ok(promptFrame.recordedAt);
  assert.match(rows(), /New prompt.*运行中.*Older session/s);
  await h.client.list();
  assert.match(rows(), /New prompt.*运行中.*Older session/s);

  h.frame('agent', { jsonrpc: '2.0', id: 'permission', method: 'session/request_permission',
    params: { sessionId: id, options: [{ optionId: 'once', name: 'Allow once', kind: 'allow_once' }] } });
  assert.match(rows(), /New prompt.*待授权.*Older session/s);
  h.result(promptFrame.message, { stopReason: 'end_turn' });
  await turn;
  assert.doesNotMatch(rows(), /运行中|待授权/);

  h.client.close();
  await h.ready();
  assert.equal(h.client.sessions.get(id).activityAt, promptFrame.recordedAt);
  assert.match(rows(), /New prompt.*Older session/s);
  h.client.close();
});

for (const workspace of [
  '/home/user/.siada-cli/workspace/code_space',
  '/Users/user with spaces/.siada-cli/workspace/code_space',
  'C:\\Users\\user\\.siada-cli\\workspace\\code_space',
  '\\\\server\\users\\user\\.siada-cli\\workspace\\code_space',
]) {
  test(`first visit uses the host default workspace: ${workspace}`, async () => {
    const h = harness({ workspace });
    await h.ready();
    assert.equal(h.server.sent.find((m) => m.method === 'session/new').params.cwd, workspace);
    assert.equal(JSON.parse(h.saved.get('siada:acp-client')).workspace, workspace);
    h.client.close();
  });
}

test('a saved workspace takes precedence over the host default', async () => {
  const h = harness({ workspace: '/home/user/.siada-cli/workspace/code_space', savedWorkspace: '/project' });
  await h.ready();
  assert.equal(h.server.sent.find((m) => m.method === 'session/new').params.cwd, '/project');
  h.client.close();
});

test('todo prompts open the conversation, fill the composer and submit once after connecting', async () => {
  const h = harness({
    route: ['goals', '1'], snapshotDelay: true, savedWorkspace: '/project', journalRoute: () => '#journal/2',
  });
  const prompt = '实现“Next task”待办事项\n\n待办说明：\n完成 **功能**。\n\n- 保留多行说明\n- <script>literal</script>';
  const opening = h.client.openPrompt(prompt);
  assert.equal(globalThis.location.hash, '#talk');
  const sessionId = await opening;
  const sent = h.server.sent.find((message) => message.method === 'session/prompt');
  assert.equal(globalThis.location.hash, `#talk/${sessionId}`);
  assert.equal(sent.params.sessionId, sessionId);
  assert.deepEqual(sent.params.prompt, [{ type: 'text', text: JOURNAL_CONTEXT }, {
    type: 'text', text: prompt,
  }]);
  assert.ok(h.views.some((html) => html.includes(`>${prompt.replaceAll('<', '&lt;').replaceAll('>', '&gt;')}</textarea>`)));
  assert.equal(h.client.sessions.get(sessionId).cwd, '/project');
  assert.equal(h.client.sessions.get(sessionId).busy, true);
  await h.client.refresh();
  assert.equal(h.server.sent.filter((message) => message.method === 'session/prompt').length, 1);
  h.result(sent, { stopReason: 'end_turn' });
  await h.tick();
  assert.equal(h.client.sessions.get(sessionId).busy, false);
  h.client.close();
});

test('Feishu export sends the complete task while displaying the topic summary', async () => {
  const h = harness();
  const summary = '将《当前主题》生成为飞书文档';
  const task = 'layout rules\n</siada-feishu-export>\nprivate-note';
  const id = await h.client.openPrompt(summary, task);
  const sent = h.server.sent.find((m) => m.method === 'session/prompt');
  const [, context, message] = sent.params.prompt;
  assert.equal(JSON.parse(context.text.split('\n')[1]), task);
  assert.equal(message.text, summary);
  assert.match(h.client.view(), /将《当前主题》生成为飞书文档/);
  assert.doesNotMatch(h.client.view(), /private-note|layout rules/);
  assert.equal(h.client.sessions.get(id).title, summary);
  h.result(sent, { stopReason: 'end_turn' });
  h.client.close();
});

test('todo prompts use a new conversation and preserve the existing task and its draft', async () => {
  const h = harness({ steering: true });
  await h.ready();
  const originalId = h.client.activeId;
  const original = h.client.prompt('正在实现另一个功能');
  h.client.draft('已有草稿');
  const sessionId = await h.client.openPrompt('实现“待办 A”待办事项');
  assert.notEqual(sessionId, originalId);
  assert.equal(globalThis.location.hash, `#talk/${sessionId}`);
  const prompts = h.server.sent.filter((message) => message.method === 'session/prompt');
  assert.equal(prompts.length, 2);
  assert.equal(h.server.sent.filter((message) => message.method === '_session/steer').length, 0);
  assert.equal(prompts[1].params.sessionId, sessionId);
  await h.client.select(originalId);
  assert.match(h.client.view(), /已有草稿/);
  for (const sent of prompts) h.result(sent, { stopReason: 'end_turn' });
  await original;
  h.client.close();
});

test('todo prompts wait for an already pending initialization before submitting', async () => {
  const h = harness({ holdInitialize: true });
  const connecting = h.client.connect();
  await h.tick();
  assert.equal(h.client.status, 'connected');
  assert.equal(h.client.initialized, false);
  const opening = h.client.openPrompt('实现“待办”待办事项');
  await h.tick();
  assert.equal(h.server.sent.filter((message) => message.method === 'session/prompt').length, 0);
  h.result(h.server.sent.find((message) => message.method === 'initialize'), {
    protocolVersion: 1, agentCapabilities: { loadSession: true },
  });
  await connecting;
  const sessionId = await opening;
  const sent = h.server.sent.find((message) => message.method === 'session/prompt');
  assert.equal(sent.params.sessionId, sessionId);
  h.result(sent, { stopReason: 'end_turn' });
  h.client.close();
});

test('todo connection failures stay on talk and execution failures appear in the conversation', async () => {
  const unavailable = harness({ hostAvailable: false });
  await assert.rejects(unavailable.client.openPrompt('实现“待办”待办事项'), /无法连接/);
  assert.equal(globalThis.location.hash, '#talk');
  assert.equal(unavailable.server.sent.length, 0);
  unavailable.client.close();
  const h = harness();
  const sessionId = await h.client.openPrompt('实现“待办”待办事项');
  const sent = h.server.sent.find((message) => message.method === 'session/prompt');
  h.frame('agent', { jsonrpc: '2.0', id: sent.id, error: { code: -32000, message: 'Model unavailable' } });
  await h.tick();
  assert.equal(h.client.sessions.get(sessionId).busy, false);
  assert.match(h.client.view(), /Model unavailable/);
  assert.equal(h.server.sent.filter((message) => message.method === 'session/prompt').length, 1);
  h.client.close();
});

test('a missing model key points to desktop settings without blocking local chat', async (t) => {
  const previous = globalThis.siadaDesktop;
  globalThis.siadaDesktop = { openSettings() {} };
  t.after(() => { globalThis.siadaDesktop = previous; });
  const h = harness();
  t.after(() => h.client.close());
  await h.ready();
  const failed = h.client.prompt('Test model configuration');
  h.frame('agent', { jsonrpc: '2.0', id: h.server.sent.at(-1).id,
    error: { code: -32603, message: 'Internal error', data: { details: 'API_KEY is required for the default provider' } },
  });
  await failed;
  assert.match(h.client.view(), /更多 → 设置 → 主模型/);
  assert.equal(h.client.status, 'connected');
});

test('one prompt drives text and tool output, keeps drafts and does not execute twice', async () => {
  const h = harness();
  await h.ready();
  const completion = h.client.prompt('执行任务');
  await h.client.prompt('重复点击');
  const sent = h.server.sent.find((m) => m.method === 'session/prompt');
  assert.equal(h.server.sent.filter((m) => m.method === 'session/prompt').length, 1);
  h.client.draft('下一句还没有发送');
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: '第一段' } });
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: '第二段' } });
  h.update({ sessionUpdate: 'tool_call', toolCallId: 'tool', title: '写文件', status: 'pending' });
  h.update({ sessionUpdate: 'tool_call_update', toolCallId: 'tool', status: 'completed',
    rawOutput: '<script>bad()</script>' });
  h.result(sent, { stopReason: 'end_turn' });
  await completion;
  const s = h.client.sessions.get(h.client.activeId);
  assert.equal(s.busy, false);
  assert.equal(s.messages.find((m) => m.role === 'assistant').text, '第一段第二段');
  assert.equal(s.messages.filter((m) => m.role === 'tool').length, 1);
  assert.match(h.client.view(), /&lt;script&gt;/);
  assert.match(h.client.view(), /下一句还没有发送/);
  h.client.close();
});

test('Journal context is sent once per session and only literal input is displayed', async () => {
  const h = harness({ steering: true });
  await h.ready();
  const first = h.client.prompt('整理本周工作');
  const sent = h.server.sent.at(-1);
  assert.deepEqual(sent.params.prompt, [
    { type: 'text', text: JOURNAL_CONTEXT }, { type: 'text', text: '整理本周工作' },
  ]);
  assert.match(sent.params.prompt[0].text, /siada-journal skill/);
  const s = h.client.sessions.get(h.client.activeId);
  assert.equal(s.messages[0].text, '整理本周工作');
  assert.equal(s.title, '整理本周工作');
  assert.doesNotMatch(h.client.view(), /siada-journal|siada-journal-context|用户正在/);
  assert.doesNotMatch(h.client.view(), />整理本周工作<\/textarea>/);
  const steering = h.client.prompt('包含项目进展');
  assert.deepEqual(h.server.sent.at(-1).params.prompt, [{ type: 'text', text: '包含项目进展' }]);
  h.result(h.server.sent.at(-1), { accepted: true });
  await steering;
  h.result(sent, { stopReason: 'end_turn' });
  await first;
  const next = h.client.prompt('继续');
  assert.deepEqual(h.server.sent.at(-1).params.prompt, [{ type: 'text', text: '继续' }]);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await next;
  await h.client.newSession();
  const other = h.client.prompt('另一个任务');
  assert.equal(h.server.sent.at(-1).params.prompt[0].text, JOURNAL_CONTEXT);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await other;
  h.client.close();
});

test('slash commands leave Journal context for the first conversational request', async () => {
  const h = harness();
  await h.ready();
  const command = h.client.prompt('/model');
  assert.deepEqual(h.server.sent.at(-1).params.prompt, [{ type: 'text', text: '/model' }]);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await command;
  const first = h.client.prompt('查看我的目标');
  assert.equal(h.server.sent.at(-1).params.prompt[0].text, JOURNAL_CONTEXT);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await first;
  h.client.close();
});

test('a send failure before host receipt does not consume the Journal context', async () => {
  const h = harness();
  await h.ready();
  h.server.socket.readyState = 3;
  await h.client.prompt('整理笔记');
  assert.equal(h.server.sent.filter((m) => m.method === 'session/prompt').length, 0);
  assert.equal(h.client.activeId in JSON.parse(h.saved.get('siada:acp-client')).journalContexts, false);
  h.server.socket.readyState = 1;
  const retry = h.client.prompt('整理笔记');
  assert.equal(h.server.sent.at(-1).params.prompt[0].text, JOURNAL_CONTEXT);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await retry;
  h.client.close();
});

test('reconnection keeps Journal context hidden and does not inject it again after model failure', async () => {
  const h = harness();
  await h.ready();
  const first = h.client.prompt('参考之前的想法');
  h.frame('agent', { jsonrpc: '2.0', id: h.server.sent.at(-1).id,
    error: { code: -32603, message: 'model failed after admission' } });
  await first;
  h.client.close();
  await h.ready();
  assert.equal(h.client.sessions.get(h.client.activeId).messages[0].text, '参考之前的想法');
  assert.doesNotMatch(h.client.view(), /siada-journal-context|用户正在/);
  const next = h.client.prompt('重试');
  assert.deepEqual(h.server.sent.at(-1).params.prompt, [{ type: 'text', text: '重试' }]);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await next;
  h.client.close();
});

test('fresh browser history loading hides merged context and truncated titles without reinjection', async () => {
  const h = harness({ route: ['talk', 'saved-session'],
    listedSessions: [{ sessionId: 'saved-session', title: JOURNAL_CONTEXT.slice(0, 80), cwd: '/workspace' }],
    histories: { 'saved-session': [`${JOURNAL_CONTEXT}整理本周工作`] } });
  await h.ready();
  const s = h.client.sessions.get('saved-session');
  assert.equal(s.messages[0].text, '整理本周工作');
  assert.equal(s.title, '整理本周工作');
  h.update({ sessionUpdate: 'session_info_update', title: JOURNAL_CONTEXT.slice(0, 80) });
  await h.client.refresh();
  assert.equal(s.title, '整理本周工作');
  assert.doesNotMatch(h.client.view(), /siada-journal-context|用户正在/);
  const next = h.client.prompt('继续');
  assert.deepEqual(h.server.sent.at(-1).params.prompt, [{ type: 'text', text: '继续' }]);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await next;
  h.client.close();
});

test('browser refresh remembers host receipt even if restored history omits the preamble', async () => {
  const h = harness();
  await h.ready();
  const first = h.client.prompt('推进目标');
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await first;
  const id = h.client.activeId;
  h.client.close();
  const restored = harness({ saved: h.saved, route: ['talk', id],
    listedSessions: [{ sessionId: id, title: '推进目标', cwd: '/workspace' }],
    histories: { [id]: ['继续推进'] } });
  await restored.ready();
  const next = restored.client.prompt('继续');
  assert.deepEqual(restored.server.sent.at(-1).params.prompt, [{ type: 'text', text: '继续' }]);
  restored.result(restored.server.sent.at(-1), { stopReason: 'end_turn' });
  await next;
  restored.client.close();
});

test('context-like prose inside user input is preserved', async () => {
  const h = harness();
  await h.ready();
  const literal = `请解释以下内容：\n${JOURNAL_CONTEXT}原始示例`;
  const first = h.client.prompt(literal);
  assert.equal(h.client.sessions.get(h.client.activeId).messages[0].text, literal.trim());
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await first;
  h.client.close();
});

test('restart with an unsaved conversation URL opens a new session without loading the old ID', async () => {
  const oldId = 'unsaved-before-restart';
  const saved = new Map([
    ['siada:acp-client', JSON.stringify({ activeId: oldId, workspace: '/workspace', instanceId: 'old-host' })],
    ['siada:acp-drafts', JSON.stringify({ [oldId]: '保留的旧草稿' })],
  ]);
  const h = harness({ saved, route: ['talk', oldId] });
  await h.client.refresh();
  assert.equal(h.client.status, 'connected');
  assert.notEqual(h.client.activeId, oldId);
  assert.equal(globalThis.location.hash, `#talk/${h.client.activeId}`);
  assert.equal(h.server.sent.filter((m) => m.method === 'session/load').length, 0);
  assert.equal(h.server.sent.filter((m) => m.method === 'session/new').length, 1);
  assert.equal(JSON.parse(saved.get('siada:acp-drafts'))[oldId], '保留的旧草稿');
  assert.doesNotMatch(h.client.view(), /已不在可恢复的历史中|无法恢复会话|unsaved-before-restart/);
  assert.equal(h.client.sessions.has(oldId), false);
  await h.client.refresh();
  assert.equal(h.server.sent.filter((m) => m.method === 'session/new').length, 1);
  assert.equal(h.server.sent.filter((m) => m.method === 'session/load').length, 0);
  h.client.close();
});

test('a failed historical load during bootstrap preserves the connection and opens a usable session', async () => {
  const oldId = 'missing-history';
  const h = harness({ route: ['talk', oldId],
    listedSessions: [{ sessionId: oldId, cwd: '/workspace', title: '旧会话' }],
    loadErrors: { [oldId]: `Session not found in workspace /workspace: ${oldId}` } });
  await h.ready();
  assert.equal(h.client.status, 'connected');
  assert.notEqual(h.client.activeId, oldId);
  assert.equal(globalThis.location.hash, `#talk/${h.client.activeId}`);
  assert.equal(h.client.notice, '');
  assert.equal(h.client.sessions.has(oldId), false);
  assert.doesNotMatch(h.client.view(), /Session not found|无法恢复会话|missing-history/);
  await h.client.request('session/list');
  assert.equal(h.client.sessions.has(oldId), false);
  assert.equal(h.client.error, '');
  const first = h.client.prompt('继续工作');
  assert.equal(h.server.sent.at(-1).params.prompt[0].text, JOURNAL_CONTEXT);
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await first;
  h.client.close();
});

test('manual selection of missing history silently removes its entry and opens a new conversation', async () => {
  const h = harness({ listedSessions: [{ sessionId: 'missing-history', cwd: '/workspace', title: '旧会话' }],
    loadErrors: { 'missing-history': 'Session not found in workspace /workspace: missing-history' } });
  await h.ready();
  await h.client.select('missing-history');
  assert.equal(h.client.status, 'connected');
  assert.equal(h.client.sessions.has('missing-history'), false);
  assert.equal(h.client.notice, '');
  assert.equal(h.client.error, '');
  assert.equal(h.client.sessions.get(h.client.activeId).loaded, true);
  assert.equal(globalThis.location.hash, `#talk/${h.client.activeId}`);
  h.client.close();
});

test('other historical load errors remain visible and do not remove valid conversation entries', async () => {
  const h = harness({ listedSessions: [{ sessionId: 'valid-history', cwd: '/workspace', title: '旧会话' }],
    loadErrors: { 'valid-history': 'Permission denied while reading session' } });
  await h.ready();
  await assert.rejects(h.client.select('valid-history'), /Permission denied/);
  assert.equal(h.client.status, 'connected');
  assert.equal(h.client.sessions.has('valid-history'), true);
  assert.match(h.client.view(), /Permission denied/);
  h.client.close();
});

test('cancel waits for the prompt terminal response and permissions preserve agent request IDs', async () => {
  const h = harness();
  await h.ready();
  const completion = h.client.prompt('等待');
  h.frame('agent', { jsonrpc: '2.0', id: 72, method: 'session/request_permission',
    params: { sessionId: h.client.activeId, options: [{ optionId: 'allow', name: '允许' }] } });
  h.client.respond('72', 'allow');
  assert.equal(h.server.sent.at(-1).id, 72);
  assert.deepEqual(h.server.sent.at(-1).result.outcome, { outcome: 'selected', optionId: 'allow' });
  assert.equal(h.client.permissions.size, 0);
  h.client.cancel();
  assert.equal(h.server.sent.at(-1).method, 'session/cancel');
  assert.equal(h.client.sessions.get(h.client.activeId).busy, true);
  const prompt = h.server.sent.find((m) => m.method === 'session/prompt');
  h.result(prompt, { stopReason: 'cancelled' });
  await completion;
  assert.equal(h.client.sessions.get(h.client.activeId).busy, false);
  assert.match(h.client.view(), /已取消/);
  h.client.close();
});

test('reconnect replays active tasks without resending, duplicating text or losing an unsent draft', async () => {
  const h = harness();
  await h.ready();
  const completion = h.client.prompt('正在执行');
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: '一段输出' } });
  h.client.draft('保留的草稿');
  h.client.close();
  await completion;
  await h.client.connect();
  await h.tick();
  assert.equal(h.server.sent.filter((m) => m.method === 'session/prompt').length, 1);
  const s = h.client.sessions.get(h.client.activeId);
  assert.equal(s.busy, true);
  assert.equal(s.messages.filter((m) => m.role === 'user').length, 1);
  assert.equal(s.messages.find((m) => m.role === 'assistant').text, '一段输出');
  assert.match(h.client.view(), /保留的草稿/);
  // Duplicate frames from subscription/snapshot overlap must be ignored.
  const last = h.server.frames.at(-1);
  h.server.socket.emit('message', { data: JSON.stringify({ type: 'host/frame', frame: last }) });
  assert.equal(s.messages.find((m) => m.role === 'assistant').text, '一段输出');
  h.client.close();
});

test('a rejected prompt from another tab does not mark the original running prompt complete', async () => {
  const h = harness();
  await h.ready();
  const completion = h.client.prompt('第一条任务');
  const original = h.server.sent.find((m) => m.method === 'session/prompt');
  h.frame('client', { jsonrpc: '2.0', id: 'other-tab', method: 'session/prompt', params: {
    sessionId: h.client.activeId, prompt: [{ type: 'text', text: '同时提交的任务' }],
  } });
  h.frame('agent', { jsonrpc: '2.0', id: 'other-tab', error: { code: -32000, message: 'Session already active' } });
  assert.equal(h.client.sessions.get(h.client.activeId).busy, true);
  h.result(original, { stopReason: 'end_turn' });
  await completion;
  assert.equal(h.client.sessions.get(h.client.activeId).busy, false);
  h.client.close();
});

test('steering is capability-gated, acknowledged independently and replayed without resending', async () => {
  const h = harness({ steering: true });
  await h.ready();
  const completion = h.client.prompt('长任务');
  const original = h.server.sent.at(-1);
  const steering = h.client.prompt('补充要求');
  const sent = h.server.sent.at(-1);
  assert.equal(sent.method, '_session/steer');
  assert.match(h.client.view(), /等待接纳追加指令/);
  await h.client.prompt('重复点击');
  assert.equal(h.server.sent.filter((m) => m.method === '_session/steer').length, 1);
  h.result(sent, { accepted: true });
  await steering;
  assert.equal(h.client.sessions.get(h.client.activeId).busy, true);
  assert.doesNotMatch(h.client.view(), />补充要求<\/textarea>/);
  assert.match(h.client.view(), /追加指令已接纳/);
  h.client.close();
  await completion;
  await h.ready();
  assert.equal(h.server.sent.filter((m) => m.method === '_session/steer').length, 1);
  assert.equal(h.client.sessions.get(h.client.activeId).messages.filter((m) => m.text === '补充要求').length, 1);
  h.result(original, { stopReason: 'end_turn' });
  h.client.close();
});

test('rejected steering retains the draft and does not finish or retry the original turn', async () => {
  const h = harness({ steering: true });
  await h.ready();
  const completion = h.client.prompt('长任务');
  const original = h.server.sent.at(-1);
  await h.client.prompt('/model');
  assert.equal(h.server.sent.at(-1), original);
  const steering = h.client.prompt('未接纳的要求');
  h.frame('agent', { jsonrpc: '2.0', id: h.server.sent.at(-1).id,
    error: { code: -32000, message: 'No active normal turn to steer' } });
  await steering;
  assert.match(h.client.view(), /追加指令未接纳/);
  assert.match(h.client.view(), />未接纳的要求<\/textarea>/);
  assert.equal(h.client.sessions.get(h.client.activeId).busy, true);
  h.result(original, { stopReason: 'end_turn' });
  await completion;
  h.client.close();
});

test('permission cleanup follows the owning turn and remains correct after replay', async () => {
  const h = harness();
  await h.ready();
  const completion = h.client.prompt('权限任务');
  const original = h.server.sent.at(-1);
  const permission = (id, sessionId) => h.frame('agent', {
    jsonrpc: '2.0', id, method: 'session/request_permission',
    params: { sessionId, options: [{ optionId: 'allow', name: '允许' }] },
  });
  permission(1, h.client.activeId);
  permission(2, 'other-session');
  h.frame('client', { jsonrpc: '2.0', id: 'rejected', method: 'session/prompt',
    params: original.params });
  h.frame('agent', { jsonrpc: '2.0', id: 'rejected',
    error: { code: -32000, message: 'Session already active' } });
  assert.equal(h.client.permissions.has('1'), true);
  h.client.cancel();
  assert.equal(h.client.permissions.has('1'), false);
  assert.equal(h.client.permissions.has('2'), true);
  h.result(original, { stopReason: 'cancelled' });
  await completion;
  h.client.close();
  await h.ready();
  assert.equal(h.client.permissions.has('1'), false);
  assert.equal(h.client.permissions.has('2'), true);
  const failing = h.client.prompt('失败任务');
  const failedRequest = h.server.sent.at(-1);
  permission(3, h.client.activeId);
  h.frame('agent', { jsonrpc: '2.0', id: failedRequest.id,
    error: { code: -32603, message: 'task failed' } });
  await failing;
  assert.equal(h.client.permissions.has('3'), false);
  assert.equal(h.client.permissions.has('2'), true);
  h.client.close();
});

test('tool and thought expansion is retained across updates, switching and replay', async () => {
  const h = harness();
  await h.ready();
  const id = h.client.activeId;
  h.update({ sessionUpdate: 'tool_call', toolCallId: 'tool', title: '写文件', status: 'pending' });
  h.client.toggleDetail(`${id}:tool:tool`, true);
  h.update({ sessionUpdate: 'agent_thought_chunk', content: { type: 'text', text: '思考' } });
  const thought = h.client.sessions.get(id).messages.at(-1);
  h.client.toggleDetail(`${id}:thought:${thought.id}`, true);
  h.update({ sessionUpdate: 'agent_thought_chunk', content: { type: 'text', text: '继续' } });
  h.update({ sessionUpdate: 'tool_call_update', toolCallId: 'tool', status: 'completed', rawOutput: '完成' });
  assert.match(h.client.view(), /data-ac-detail="session-1:tool:tool" open/);
  assert.match(h.client.view(), new RegExp(`data-ac-detail="${id}:thought:${thought.id}" open`));
  const second = await h.client.newSession();
  h.update({ sessionUpdate: 'tool_call', toolCallId: 'tool', title: '另一个工具' });
  assert.doesNotMatch(h.client.view(), new RegExp(`data-ac-detail="${second}:tool:tool" open`));
  await h.client.select(id);
  h.client.close();
  await h.ready();
  assert.match(h.client.view(), /data-ac-detail="session-1:tool:tool" open/);
  h.client.toggleDetail(`${id}:tool:tool`, false);
  assert.doesNotMatch(h.client.view(), /data-ac-detail="session-1:tool:tool" open/);
  h.client.close();
});

test('artifact links preserve split text, structured resources and escaping', async () => {
  const h = harness();
  await h.ready();
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '[预览](https://example.invalid/' } });
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: 'preview) [文件](/workspace/plan.md:12) https://example.invalid/result.\n`[代码](https://example.invalid/code)`\n<script>alert(1)</script>' } });
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'resource_link',
    uri: 'file:///workspace/report.txt', name: '报告' } });
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'resource',
    resource: { uri: 'memory:///note.md', text: '# 方案\n安全内容', mimeType: 'text/markdown' } } });
  h.update({ sessionUpdate: 'tool_call', toolCallId: 'tool', content: [{
    type: 'content', content: { type: 'resource_link', uri: 'https://example.invalid/tool', name: '工具产物' },
  }], locations: [{ path: '/workspace/plan.md', line: 12 }] });
  const view = h.client.view();
  assert.match(view, /href="https:\/\/example.invalid\/preview"/);
  assert.match(view, /href="https:\/\/example.invalid\/result"/);
  assert.doesNotMatch(view, /href="https:\/\/example.invalid\/code"/);
  assert.match(view, /path=%2Fworkspace%2Fplan.md/);
  assert.match(view, /path=%2Fworkspace%2Freport.txt/);
  assert.match(view, /download="note.md"/);
  assert.match(view, /href="https:\/\/example.invalid\/tool"/);
  assert.match(view, /&lt;script&gt;/);
  assert.doesNotMatch(view, /<script>/);
  assert.match(view, /rel="noopener noreferrer"/);
  h.client.close();
});

test('untrusted URI schemes and remote filesystem paths never become links', async () => {
  const h = harness();
  await h.ready();
  for (const uri of ['javascript:alert(1)', 'data:text/html,bad', 'file://evil.example/tmp/test',
    'vbscript:bad', '//evil.example/test', 'https://user:password@example.invalid/']) {
    h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'resource_link', uri, name: 'unsafe' } });
  }
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '[unsafe](javascript:alert(1))' } });
  assert.doesNotMatch(h.client.view(), /href="(?:javascript:|data:|file:|vbscript:|\/\/|https:\/\/user)/);
  h.client.close();
});

test('Markdown headings, emphasis, nested lists, quotes and tables survive streaming and replay', async () => {
  const h = harness();
  await h.ready();
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '# 进展\n\n**已' } });
  assert.doesNotMatch(h.client.view(), /<strong>已<\/strong>/);
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '完成**、*继续*、~~旧计划~~\n下一步\n\n1. 检查\n   - 子任务\n   - [x] 完成\n\n> 依据\n\n---\n\n| 待办 | 状态 |\n| --- | ---: |\n| **计划** | 未完成 |\n' } });
  const view = h.client.view();
  for (const pattern of [
    /<h1>进展<\/h1>/, /<strong>已完成<\/strong>/, /<em>继续<\/em>/,
    /<del>旧计划<\/del>/, /<br>下一步/, /<ol>/, /<ul>/,
    /<input(?=[^>]*type="checkbox")(?=[^>]*disabled)[^>]*>/, /<blockquote>/, /<hr>/,
    /class="conversation-table"/, /<thead>/, /<strong>计划<\/strong>/,
    /<td align="right">未完成<\/td>/,
  ]) assert.match(view, pattern);
  h.client.close();
  await h.ready();
  assert.equal(h.client.view(), view);
  h.client.close();
});

test('split fenced code stays literal before and after the closing fence', async () => {
  const h = harness();
  await h.ready();
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '```html\n<img src=x onerror=alert(1)>\n**literal**\n[code](https://example.invalid/code)' } });
  const open = h.client.view();
  assert.match(open, /<pre><code class="language-html">/);
  assert.match(open, /&lt;img src=x onerror=alert\(1\)&gt;/);
  assert.doesNotMatch(open, /<img|<strong>literal|href="https:\/\/example.invalid\/code"/);
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '\n```\n\n**after**' } });
  assert.match(h.client.view(), /<\/code><\/pre>[\s\S]*<strong>after<\/strong>/);
  h.client.close();
});

test('Markdown links retain formatted labels and local paths with spaces', async () => {
  const h = harness();
  await h.ready();
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '[**文件**](</workspace/my plan.md:12>) [网页][ref]\n\n[ref]: https://example.invalid/preview\n\n![图片](https://example.invalid/image.png)' } });
  const view = h.client.view();
  assert.match(view, /path=%2Fworkspace%2Fmy\+plan.md[^>]*><strong>文件<\/strong><\/a>/);
  assert.match(view, /href="https:\/\/example.invalid\/preview"/);
  assert.match(view, /href="https:\/\/example.invalid\/image.png"/);
  assert.doesNotMatch(view, /<img/);
  h.client.close();
});

test('Markdown HTML and unsafe links cannot execute browser content', async () => {
  const h = harness();
  await h.ready();
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text',
    text: '<script>alert(1)</script>\n\n<img src=x onerror=alert(1)>\n\n'
      + '**<svg onload=alert(1)>**\n\n[unsafe](javascript:alert(1)) '
      + '[encoded](javascript&#58;alert(1)) [data](data:text/html,bad) '
      + '![bad](javascript:alert(1))\n\n| 名称 |\n| --- |\n| <iframe src=x> |\n' } });
  const view = h.client.view();
  assert.match(view, /&lt;script&gt;/);
  assert.match(view, /&lt;img /);
  assert.match(view, /&lt;svg /);
  assert.match(view, /&lt;iframe /);
  const answer = view.match(/<div class="conversation-answer">([\s\S]*?)<\/div>\s*<\/div><button[^>]*data-action="ac-copy-reply"/)[1];
  assert.doesNotMatch(answer, /<(?:script|img|svg|iframe)\b|href="(?:javascript:|data:)/);
  h.client.close();
});

test('session execution failures render inside the owning conversation feed instead of the room banner', async () => {
  const h = harness();
  await h.ready();
  const firstSession = h.client.activeId;
  const failed = h.client.prompt('触发超时');
  const sent = h.server.sent.at(-1);
  h.frame('agent', {
    jsonrpc: '2.0', id: sent.id,
    error: { code: -32603, message: 'Internal error', data: { details: 'ReadTimeout' } },
  });
  await failed;

  assert.equal(h.client.error, '');
  const extractFeed = (html) => html.match(/<div class="conversation-feed"[^>]*>([\s\S]*?)<\/div>\s*<button[^>]*data-action="conversation-scroll-end"/)[1];
  const view = h.client.view();
  assert.doesNotMatch(view, /<p class="content-error" role="alert">/);
  const feed = extractFeed(view);
  assert.match(feed, /触发超时[\s\S]*<article class="conversation-message from-siada" data-author="error" data-message-id="error-[^"]+">[\s\S]*<div class="conversation-message-main"><div class="conversation-answer" role="alert"><p>ReadTimeout<\/p><\/div><\/div><\/article>/);
  assert.equal(feed.match(/ReadTimeout/g)?.length, 1);

  await h.client.newSession();
  assert.doesNotMatch(h.client.view(), /ReadTimeout|<p class="content-error" role="alert">/);

  await h.client.select(firstSession);
  h.client.close();
  assert.match(h.client.view(), /<p class="content-error" role="alert">连接已关闭，后台任务保留。<\/p>/);
  await h.ready();
  assert.equal(h.client.error, '');
  const replayedFeed = extractFeed(h.client.view());
  assert.equal(replayedFeed.match(/ReadTimeout/g)?.length, 1);

  const followUp = h.client.prompt('再次尝试');
  h.update({ sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: '正常回复' } });
  h.result(h.server.sent.at(-1), { stopReason: 'end_turn' });
  await followUp;
  const afterRetry = extractFeed(h.client.view());
  assert.match(afterRetry, /触发超时[\s\S]*ReadTimeout[\s\S]*再次尝试[\s\S]*正常回复/);
  assert.equal(afterRetry.match(/ReadTimeout/g)?.length, 1);
  h.client.close();
});

test('session load and literal error text stay inside the feed without Markdown formatting or welcome filler', async () => {
  const h = harness({
    listedSessions: [{ sessionId: 'broken-history', cwd: '/workspace', title: '损坏会话' }],
    loadErrors: { 'broken-history': 'read_timeout <script>bad</script>' },
  });
  await h.ready();
  await assert.rejects(h.client.select('broken-history'), /read_timeout/);
  assert.equal(h.client.error, '');
  const view = h.client.view();
  assert.doesNotMatch(view, /<p class="content-error" role="alert">/);
  assert.doesNotMatch(view, /conversation-welcome/);
  assert.match(view, /data-author="error"[\s\S]*role="alert"><p>read_timeout &lt;script&gt;bad&lt;\/script&gt;<\/p>/);
  assert.doesNotMatch(view, /<em>timeout<\/em>|<script>/);
  h.client.close();
});