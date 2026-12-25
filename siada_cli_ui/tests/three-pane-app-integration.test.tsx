import './helpers/chineseLocale.js';
import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../src/components/App.js';
import { SiadaACPAdapter } from '../src/acp/adapter.js';
import { SiadaACPClient } from '../src/acp/client.js';
import { promptQueueStore } from '../src/store/promptQueueStore.js';
import { inputRestoreStore } from '../src/store/inputRestoreStore.js';
import { slashCommandService } from '../src/services/slashCommandService.js';
import { NoAltScreenContext } from '../src/contexts/TerminalModeContext.js';
import type { ClientConfig, Message } from '../src/types/index.js';
import type { Key } from '../src/hooks/useKeypress.js';
import { TerminalScreen } from './helpers/terminalScreen.js';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { configManager } from '../src/utils/config.js';
import { setUiLanguage } from '../src/i18n/index.js';
import { exportConversation } from '../src/utils/conversationExport.js';
import type { ManagedAgentView } from '../src/hooks/useManagedAgents.js';
import type { DiffFileSummary } from '../src/hooks/useAcp/types.js';
import * as workspaceWatcher from '../src/utils/workspaceWatcher.js';
import { DIFF_PANE_DEFAULT_WIDTH, DIFF_RAIL_WIDTH, clampDiffPaneWidth } from '../src/components/diff/DiffRail.js';
import { sliceByWidth } from '../src/utils/gitDiff.js';
import stringWidth from '../src/utils/terminalWidth.js';
vi.mock('../src/services/sessionLoader.js', () => ({
  loadSessions: vi.fn(() => []), renameSession: vi.fn(),
}));
vi.mock('../src/utils/conversationExport.js', () => ({
  exportConversation: vi.fn(() => ({ success: true, message: 'Synthetic export completed' })),
}));

const handlers = new Set<(key: Key) => void>();
const clipboard = vi.hoisted(() => ({
  copy: vi.fn().mockResolvedValue('native'),
  image: vi.fn().mockResolvedValue(null),
  text: vi.fn().mockResolvedValue(null),
}));
vi.mock('../src/utils/clipboard.js', async importOriginal => ({
  ...await importOriginal<typeof import('../src/utils/clipboard.js')>(),
  copySelectionToClipboard: clipboard.copy,
  getImageFromClipboard: clipboard.image,
  getTextFromClipboard: clipboard.text,
  readClipboardContent: async (includeImages: boolean) => {
    try {
      const image = includeImages ? await clipboard.image() : null;
      if (image) return { kind: 'image', image };
      const text = await clipboard.text();
      if (text) return { kind: 'text', text };
      throw new Error('empty clipboard');
    } catch {
      throw new Error('无法读取剪贴板，请使用终端粘贴。');
    }
  },
}));
let observedMessages: Message[] = [];
vi.mock('../src/hooks/useMemoryMonitor.js', () => ({
  useMemoryMonitor: (messages: Message[]) => { observedMessages = messages; },
}));
vi.mock('../src/hooks/useKeypress.js', async () => {
  const React = await import('react');
  return { useKeypress: (handler: (key: Key) => void, options: { isActive?: boolean } = {}) => {
    React.useEffect(() => {
      if (options.isActive === false) return;
      handlers.add(handler);
      return () => { handlers.delete(handler); };
    }, [handler, options.isActive]);
  }};
});

const key = (name: string, extra: Partial<Key> = {}) => {
  const event: Key = { name, ctrl: false, cmd: false, alt: false, shift: false,
    insertable: false, sequence: '', ...extra };
  [...handlers].forEach(handler => handler(event));
};
const pause = (ms = 100) => new Promise(resolve => setTimeout(resolve, ms));

afterEach(() => {
  promptQueueStore.clear();
  inputRestoreStore.consume();
  slashCommandService.clear();
  vi.restoreAllMocks();
  clipboard.image.mockReset().mockResolvedValue(null);
  clipboard.text.mockReset().mockResolvedValue(null);
});

async function harness(rows = 24, columns = 80, noAltScreen = false, initialAgents?: ManagedAgentView[]) {
  let adapter: SiadaACPAdapter;
  const notifications: Array<{ method: string; params?: Record<string, unknown> }> = [];
  const sent = vi.spyOn(SiadaACPAdapter.prototype, 'sendMessage').mockResolvedValue(undefined);
  const interrupt = vi.spyOn(SiadaACPAdapter.prototype, 'interrupt').mockResolvedValue(undefined);
  vi.spyOn(SiadaACPAdapter.prototype, 'sendNotification').mockImplementation((method, params) => {
    notifications.push({ method, params });
  });
  vi.spyOn(SiadaACPAdapter.prototype, 'isAdapterReady').mockImplementation(function () {
    return (this as unknown as { isReady: boolean }).isReady;
  });
  vi.spyOn(SiadaACPAdapter.prototype, 'start').mockImplementation(function () {
    adapter = this;
    return new Promise<void>(resolve => {
      // Preserve the real startup boundary: banner_info resolves readiness,
      // then start() emits ready before connect() publishes the client.
      (this as unknown as { readyResolver: () => void }).readyResolver = () => {
        this.emit('ready');
        resolve();
      };
    });
  });
  if (initialAgents) {
    vi.spyOn(SiadaACPAdapter.prototype, 'sendAgentRequest').mockImplementation(async function (params) {
      queueMicrotask(() => this.emit('context/agentResponse', {
        requestId: params.requestId, rootId: params.rootId, result: { agents: initialAgents },
      }));
    });
  }
  const stdout = Object.assign(new PassThrough(), { rows, columns });
  const screen = new TerminalScreen(rows, columns);
  const onExit = vi.fn();
  let frame = '';
  stdout.on('data', chunk => screen.feed(chunk.toString()));
  const app = render(<NoAltScreenContext.Provider value={noAltScreen}>
    <App config={{ workingDir: '.', model: 'synthetic' } as ClientConfig} onExit={onExit} />
  </NoAltScreenContext.Provider>, {
    stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
    onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
  });
  await vi.waitFor(() => expect(adapter).toBeDefined());
  await pause();
  const update = (params: Record<string, unknown>) =>
    (adapter as unknown as { handleACPSessionUpdate: (data: unknown) => void }).handleACPSessionUpdate({ params });
  const lifecycle = (params: Record<string, unknown>) => update({ reason: 'lifecycle_event', ...params });
  update({ reason: 'banner_info', content: JSON.stringify({
    version: 'synthetic', working_dir: '.', agent: 'coder', provider: 'synthetic',
    model: 'synthetic', session_id: 'synthetic-three-pane-acp',
  }) });
  await vi.waitFor(() => expect(frame).toContain('输入消息'));
  const keyboard = (name: string, extra: Partial<Key> = {}) => {
    if (!app.getSelection().isCollapsed) {
      if ((extra.ctrl || extra.cmd) && name === 'c') name = 'selectioncopy';
      if (name === 'escape') name = 'selectionclear';
    }
    key(name, extra);
  };
  const selectText = async (text: string, cells: number) => {
    const lines = frame.split('\n');
    const row = lines.findLastIndex(line => line.includes(text));
    expect(row, frame).toBeGreaterThanOrEqual(0);
    const x = lines[row].indexOf(text) + 1;
    keyboard('mouseclick', { sequence: `\x1b[<0;${x};${row + 1}M` });
    keyboard('mousemove', { sequence: `\x1b[<32;${x + cells};${row + 1}M` });
    await pause();
    expect(app.getSelection().isCollapsed).toBe(false);
    keyboard('mouserelease', { sequence: `\x1b[<0;${x + cells};${row + 1}m` });
    await pause();
  };
  return { adapter, app, sent, interrupt, notifications, onExit, update, lifecycle, screen, keyboard, selectText,
    get frame() { return frame; },
    get messages() { return observedMessages; },
    close() { app.unmount(); app.cleanup(); } };
}

function managedWire(test: Awaited<ReturnType<typeof harness>>, deferResume = false, deferHistory = false) {
  const rootId = 'synthetic-three-pane-acp';
  const pendingResumes: Array<() => void> = [];
  const pendingHistory: Array<() => void> = [];
  const historyPages = new Map<number, Pick<ManagedAgentView, 'rootId' | 'agent_id' | 'entries' | 'historyBefore'>>();
  const views = new Map<string, ManagedAgentView>([
    ['root', { agent_id: rootId, rootId, parentId: null, title: 'Main agent',
      status: 'idle', turn_id: 0, model: 'synthetic', nextModel: 'synthetic',
      controlMode: 'parent', sequence: 1, entries: [] }],
    ['sa_a', { agent_id: 'sa_a', rootId, parentId: rootId, title: 'Agent A',
      status: 'running', turn_id: 4, model: 'gpt-5', nextModel: 'gpt-5',
      controlMode: 'parent', sequence: 1, entries: [{ kind: 'message', text: 'Agent A history' }] }],
    ['sa_b', { agent_id: 'sa_b', rootId, parentId: rootId, title: 'Agent B',
      status: 'running', turn_id: 2, model: 'gpt-5', nextModel: 'gpt-5',
      controlMode: 'parent', sequence: 1, entries: [{ kind: 'message', text: 'Agent B history' }] }],
  ]);
  const requests = vi.spyOn(SiadaACPAdapter.prototype, 'sendAgentRequest').mockImplementation(async params => {
    const target = views.get(params.agentId === rootId ? 'root' : String(params.agentId));
    let result: unknown = target;
    if (params.action === 'list') result = { agents: [...views.values()] };
    if (params.action === 'history') result = historyPages.get(Number(params.before));
    if (params.action === 'input') result = { accepted: true };
    if (params.action === 'interrupt' && target) {
      target.status = 'cancelled';
      target.sequence++;
      test.adapter.emit('context/agentSnapshot', { ...target });
    }
    const reply = () => test.adapter.emit('context/agentResponse', {
      requestId: params.requestId, rootId, result: JSON.parse(JSON.stringify(result)),
    });
    if (deferResume && params.action === 'resume') pendingResumes.push(reply);
    else if (deferHistory && params.action === 'history') pendingHistory.push(reply);
    else queueMicrotask(reply);
  });
  for (const view of views.values()) test.adapter.emit('context/agentSnapshot', view);
  const click = async (label: string, first = false) => {
    const lines = test.frame.split('\n');
    const row = first ? lines.findIndex(line => line.includes(label)) : lines.findLastIndex(line => line.includes(label));
    expect(row, test.frame).toBeGreaterThanOrEqual(0);
    const column = lines[row].indexOf(label) + 1;
    test.keyboard('mouseclick', { sequence: `\x1b[<0;${column};${row + 1}M` });
    test.keyboard('mouserelease', { sequence: `\x1b[<0;${column};${row + 1}m` });
    await pause();
  };
  return { views, requests, click, historyPages, pendingHistory, confirmResume: () => {
    const reply = pendingResumes.shift();
    expect(reply).toBeDefined();
    reply!();
  } };
}

describe('managed agent real UI routing', () => {
  it('prefetches near the top and preserves the full-screen reading position across prepends', async () => {
    const test = await harness(30, 120);
    setUiLanguage('en');
    const wire = managedWire(test, false, true);
    try {
      const agent = wire.views.get('sa_a')!;
      Object.assign(agent, {
        sequence: 2, status: 'completed', historyBefore: 2,
        entries: Array.from({ length: 40 }, (_, i) => ({
          historyIndex: i + 2, kind: 'message', text: `Agent answer row ${String(i).padStart(2, '0')}`,
        })),
      });
      wire.historyPages.set(2, {
        rootId: agent.rootId, agent_id: agent.agent_id, historyBefore: 1,
        entries: [{ historyIndex: 1, kind: 'user', text: 'Earlier user prompt' }],
      });
      wire.historyPages.set(1, {
        rootId: agent.rootId, agent_id: agent.agent_id, historyBefore: null,
        entries: [{ historyIndex: 0, kind: 'message', text: 'Earlier agent message' }],
      });
      await vi.waitFor(() => expect(test.frame).toContain('Agent A'));
      await wire.click('Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Agent answer row 39'));
      expect(wire.pendingHistory).toHaveLength(0);
      for (let i = 0; i < 40 && !wire.pendingHistory.length; i++) {
        test.keyboard('up', { ctrl: true });
        await pause();
      }
      expect(wire.pendingHistory).toHaveLength(1);
      // Stay within the prefetch range after the first prepend, independent of banner height.
      test.keyboard('up', { ctrl: true });
      await pause();
      expect(test.frame).not.toContain('Agent answer row 00');
      const answerRows = () => test.frame.split('\n')
        .flatMap((line, row) => line.includes('Agent answer row') ? [[row, line.trim()]] : []);
      const beforePrepend = answerRows().slice(1, 4);
      expect(beforePrepend).toHaveLength(3);
      wire.pendingHistory.shift()!();
      await vi.waitFor(() => expect(wire.pendingHistory).toHaveLength(1));
      wire.pendingHistory.shift()!();
      await vi.waitFor(() => expect(test.messages.some(message => message.content === 'Earlier agent message')).toBe(true));
      for (const row of beforePrepend) expect(answerRows()).toContainEqual(row);
      test.keyboard('home', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).toContain('Earlier agent message'));
      expect(test.frame).not.toContain('Older history');
    } finally { test.close(); setUiLanguage('zh-CN'); }
  }, 15000);

  it('replays recent child history in native scrollback and pages deeper through the reader', async () => {
    const test = await harness(30, 120, true);
    setUiLanguage('en');
    const wire = managedWire(test);
    try {
      const agent = wire.views.get('sa_a')!;
      Object.assign(agent, {
        sequence: 2, status: 'completed', historyBefore: 2,
        entries: [{ historyIndex: 2, kind: 'message',
          text: `Recent agent message\n\n\`\`\`text\n${'recent output line\n'.repeat(960)}\`\`\`` }],
      });
      wire.historyPages.set(2, {
        rootId: agent.rootId, agent_id: agent.agent_id, historyBefore: 1,
        entries: [{ historyIndex: 1, kind: 'message',
          text: `Replayed earlier message\n\n\`\`\`text\n${'earlier output line\n'.repeat(72)}\`\`\`` }],
      });
      wire.historyPages.set(1, {
        rootId: agent.rootId, agent_id: agent.agent_id, historyBefore: null,
        entries: [{ historyIndex: 0, kind: 'message', text: 'Reader-only oldest message' }],
      });
      await vi.waitFor(() => expect(test.frame).toContain('Agent A'));
      test.keyboard('paste', { sequence: '/agents', insertable: true });
      await vi.waitFor(() => expect(test.frame).toMatch(/^\s*›\s+agents\b/m));
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Browse hierarchy'));
      test.keyboard('down');
      await vi.waitFor(() => expect(test.frame).toContain('Switch to Agent A'));
      test.keyboard('return');
      await vi.waitFor(() => expect(test.screen.history()).toContain('Recent agent message'));
      const scrollback = test.screen.history();
      expect(scrollback.indexOf('Replayed earlier message')).toBeGreaterThanOrEqual(0);
      expect(scrollback.indexOf('Replayed earlier message')).toBeLessThan(scrollback.indexOf('Recent agent message'));
      expect(wire.requests).not.toHaveBeenCalledWith(expect.objectContaining({ action: 'history', before: 1 }));
      await vi.waitFor(() => expect(test.frame).toContain('Ctrl+T for earlier history'));
      test.keyboard('t', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).toContain('Ctrl+End to live output'));
      test.keyboard('home', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).toContain('Reader-only oldest message'));
      expect(wire.requests).toHaveBeenCalledWith(expect.objectContaining({
        agentId: 'sa_a', action: 'history', before: 1,
      }));
      test.keyboard('end', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).not.toContain('Ctrl+End to live output'));
      expect(test.screen.history()).not.toContain('Reader-only oldest message');
    } finally { test.close(); setUiLanguage('zh-CN'); }
  }, 15000);

  it('renders restored and live session cache usage for the focused agent only', async () => {
    const previousItems = configManager.get('statusbarItems');
    configManager.set('statusbarItems', ['model', 'hit_rate']);
    try {
      const test = await harness(30, 120);
      setUiLanguage('en');
      const wire = managedWire(test);
      const saved = (key: string, cached: number, total: number) => {
        const agent = wire.views.get(key)!;
        agent.cacheUsage = { cache_read: cached, prompt_total: total };
        test.adapter.emit('context/agentSnapshot', { ...agent });
      };
      try {
        saved('root', 37, 100);
        saved('sa_a', 83, 100);
        await vi.waitFor(() => expect(test.frame).toContain('hit:37.00%'));
        expect(test.frame).not.toContain('hit:83.00%');
        await wire.click('Agent A');
        await vi.waitFor(() => expect(test.frame).toContain('hit:83.00%'));
        expect(test.frame).not.toContain('hit:37.00%');
        test.adapter.emit('context/cacheUsage', {
          session_id: 'synthetic-three-pane-acp', agent_id: 'sa_a', cache_read: 83, prompt_total: 200,
        });
        saved('sa_a', 83, 100);
        await vi.waitFor(() => expect(test.frame).toContain('hit:41.50%'));
        await wire.click('Main agent');
        await vi.waitFor(() => expect(test.frame).toContain('hit:37.00%'));
      } finally { test.close(); setUiLanguage('zh-CN'); }
    } finally { configManager.set('statusbarItems', previousItems); }
  });

  it.each([false, true])('keeps /diff host-owned while a child is focused (native=%s)', async noAltScreen => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(30, 100, noAltScreen);
    setUiLanguage('en');
    const wire = managedWire(test);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      await vi.waitFor(() => expect(test.frame).toContain('Main agent'));
      await wire.click('Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Agent A history'));
      test.keyboard('paste', { sequence: '/diff', insertable: true });
      await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();
      expect(test.sent).toHaveBeenLastCalledWith(expect.objectContaining({
        method: 'agent/execute', params: { prompt: '/diff' },
      }));
      expect(wire.requests.mock.calls.some(([params]) =>
        params.action === 'input' && params.text === '/diff')).toBe(false);
      expect(wire.requests.mock.calls.filter(([params]) => params.action === 'resume')).toHaveLength(1);
      expect(test.messages.some(message => message.content === '/diff')).toBe(false);
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
    } finally { test.close(); setUiLanguage('zh-CN'); }
  });

  it('routes resume from a child through the root and reloads restored children when history is replaced', async () => {
    const test = await harness(30, 100);
    setUiLanguage('en');
    const wire = managedWire(test);
    try {
      await vi.waitFor(() => expect(test.frame).toContain('Main agent'));
      await wire.click('Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Agent A history'));
      test.keyboard('paste', { sequence: '/resume latest', insertable: true });
      await pause();
      test.keyboard('escape');
      await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.sent).toHaveBeenCalledWith(expect.objectContaining({
        method: 'agent/execute', params: { prompt: '/resume latest' },
      })));
      expect(wire.requests.mock.calls.some(([params]) =>
        params.action === 'input' && params.text === '/resume latest')).toBe(false);
      expect(test.frame).toContain('Main agent⌄ › Agent A');
      const listCount = wire.requests.mock.calls.filter(([params]) => params.action === 'list').length;
      const restored: ManagedAgentView = { ...wire.views.get('sa_b')!, agent_id: 'sa_restored',
        title: 'Restored child', status: 'completed', sequence: 1,
        entries: [{ kind: 'message', text: 'Restored child history' }] };
      wire.views.set('sa_restored', restored);
      test.adapter.emit('ui:loadHistory', { messages: [] });
      await vi.waitFor(() => expect(wire.requests.mock.calls.filter(([params]) =>
        params.action === 'list').length).toBeGreaterThan(listCount));
      await wire.click('Browse');
      await vi.waitFor(() => expect(test.frame).toContain('Restored child'));
      await wire.click('Restored child', true);
      await wire.click('Switch to Restored child');
      await vi.waitFor(() => expect(test.frame).toContain('Restored child history'));
    } finally { test.close(); setUiLanguage('zh-CN'); }
  });

  it('hides root-only management and appears when the first child is registered', async () => {
    const test = await harness(24, 100, false, []);
    setUiLanguage('en');
    try {
      await pause();
      expect(test.frame).not.toContain('Main agent');
      expect(test.frame).not.toContain('Browse');
      managedWire(test);
      await vi.waitFor(() => expect(test.frame).toContain('Main agent'));
      expect(test.frame).toContain('Browse');
      expect(test.frame).not.toContain('Topology');
      expect(test.frame.split('\n').length).toBeLessThanOrEqual(23);
    } finally { test.close(); setUiLanguage('zh-CN'); }
  });

  it('loads restored children automatically without opening the browser or starting a turn', async () => {
    const rootId = 'synthetic-three-pane-acp';
    const child: ManagedAgentView = {
      agent_id: 'sa_restored', rootId, parentId: rootId, title: '1 Alpha', displayName: '1 Alpha',
      number: '1', ordinal: 1, status: 'cancelled', controlMode: 'parent',
      sequence: 1, turn_id: 3, entries: [],
    };
    const test = await harness(24, 100, false, [child]);
    setUiLanguage('en');
    try {
      await vi.waitFor(() => expect(test.frame).toContain('1 Alpha'));
      expect(test.frame).not.toContain('1 1 Alpha');
      expect(test.frame).not.toContain('Browse hierarchy');
      expect(test.sent).not.toHaveBeenCalled();
      const requests = vi.mocked(SiadaACPAdapter.prototype.sendAgentRequest).mock.calls.map(([params]) => params);
      expect(requests.some(params => params.action === 'list' && params.rootId === rootId)).toBe(true);
      expect(requests.some(params => params.action === 'resume' || params.action === 'input')).toBe(false);
    } finally { test.close(); setUiLanguage('zh-CN'); }
  });

  it('switches history and input, stops only the selected agent, and retains root events', async () => {
    const test = await harness(30, 100);
    setUiLanguage('en');
    const wire = managedWire(test);
    try {
      await vi.waitFor(() => expect(test.frame).toContain('Main agent'));
      await wire.click('Browse');
      await vi.waitFor(() => expect(test.frame).toContain('Browse hierarchy'));
      expect(test.frame).not.toContain('Columns');
      await wire.click('Agent A', true);
      expect(wire.requests.mock.calls.some(([params]) => params.action === 'resume')).toBe(false);
      await wire.click('Switch to Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Main agent⌄ › Agent A'));
      expect(test.frame).toContain('Agent A history');
      expect(test.frame).not.toContain('Agent B history');
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'root-background' });
      test.lifecycle({ type: 'content_delta', delta: 'Root background result', is_final: true,
        stream_start_id: 'root-background', stream_end: true });
      await pause();
      expect(test.frame).not.toContain('Root background result');
      test.keyboard('paste', { sequence: 'Direct child input', insertable: true });
      await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(wire.requests.mock.calls.some(([params]) =>
        params.action === 'input' && params.agentId === 'sa_a' && params.text === 'Direct child input')).toBe(true));
      await vi.waitFor(() => expect(test.frame).not.toContain('Direct child input'));
      expect(test.frame).not.toContain('Stop turn');
      expect(test.frame).not.toContain('⋯');
      test.keyboard('c', { ctrl: true, sequence: '\x03' });
      await vi.waitFor(() => expect(wire.requests.mock.calls.some(([params]) =>
        params.action === 'interrupt' && params.agentId === 'sa_a' && params.turnId === 4)).toBe(true));
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
      expect(wire.views.get('sa_b')!.status).toBe('running');
      expect(wire.requests.mock.calls.some(([params]) =>
        ['takeover', 'release', 'close'].includes(String(params.action)))).toBe(false);
      await wire.click('Main agent');
      await vi.waitFor(() => expect(test.frame).not.toContain('Main agent⌄ › Agent A'));
      expect(test.frame).toContain('Root background result');
    } finally {
      test.close();
      setUiLanguage('zh-CN');
    }
  });

  it('keeps independent drafts and shows pending model changes without switching another agent', async () => {
    const test = await harness(30, 100);
    setUiLanguage('en');
    const wire = managedWire(test);
    try {
      await vi.waitFor(() => expect(test.frame).toContain('Main agent'));
      test.keyboard('paste', { sequence: 'Root draft text', insertable: true });
      await pause();
      expect(test.frame).toContain('Root draft text');
      await wire.click('Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Main agent⌄ › Agent A'));
      expect(test.frame).not.toContain('Root draft text');
      test.keyboard('paste', { sequence: 'Child draft text', insertable: true });
      await pause();
      expect(test.frame).toContain('Child draft text');
      await wire.click('Main agent');
      await vi.waitFor(() => expect(test.frame).toContain('Root draft text'));
      expect(test.frame).not.toContain('Child draft text');
      await wire.click('Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Child draft text'));
      const view = wire.views.get('sa_a')!;
      test.adapter.emit('context/agentSnapshot', { ...view, nextModel: 'gpt-4o', sequence: 2 });
      await vi.waitFor(() => expect(test.frame).toContain('gpt-5 → gpt-4o'));
      expect(wire.views.get('sa_b')!.model).toBe('gpt-5');
      expect(test.frame.split('\n').length).toBeLessThanOrEqual(29);
    } finally {
      test.close();
      setUiLanguage('zh-CN');
    }
  });

  it('keeps the child editor and draft visible while waiting for confirmation and blocks input until connected', async () => {
    const test = await harness(30, 100);
    setUiLanguage('en');
    const wire = managedWire(test, true);
    try {
      await vi.waitFor(() => expect(test.frame).toContain('Main agent'));
      await wire.click('Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Connecting;'));
      expect(test.frame).toContain('Type a message');
      test.keyboard('paste', { sequence: 'Blocked input', insertable: true });
      test.keyboard('return');
      await pause();
      expect(test.frame).not.toContain('Blocked input');
      expect(wire.requests.mock.calls.some(([params]) => params.action === 'input')).toBe(false);
      wire.confirmResume();
      await vi.waitFor(() => expect(test.frame).not.toContain('Connecting;'));
      test.keyboard('paste', { sequence: 'Child draft text', insertable: true });
      await vi.waitFor(() => expect(test.frame).toContain('Child draft text'));
      const draftRow = test.frame.split('\n').findIndex(line => line.includes('Child draft text'));
      await wire.click('Main agent');
      await vi.waitFor(() => expect(test.frame).not.toContain('Child draft text'));
      await wire.click('Agent A');
      await vi.waitFor(() => expect(test.frame).toContain('Connecting;'));
      expect(test.frame).toContain('Child draft text');
      expect(test.frame.split('\n').findIndex(line => line.includes('Child draft text'))).toBe(draftRow);
      test.keyboard('return');
      await pause();
      expect(wire.requests.mock.calls.some(([params]) => params.action === 'input')).toBe(false);
      wire.confirmResume();
      await vi.waitFor(() => expect(test.frame).not.toContain('Connecting;'));
      expect(test.frame).toContain('Child draft text');
      test.keyboard('return');
      await vi.waitFor(() => expect(wire.requests.mock.calls.some(([params]) =>
        params.action === 'input' && params.agentId === 'sa_a' && params.text === 'Child draft text')).toBe(true));
      expect(test.sent).not.toHaveBeenCalled();
      expect(test.frame.split('\n').length).toBeLessThanOrEqual(29);
    } finally { test.close(); setUiLanguage('zh-CN'); }
  });

  it.each([[20, 40], [24, 80], [43, 110]])(
    'keeps management below input and browsing separate at %i rows by %i columns',
    async (rows, columns) => {
      const test = await harness(rows, columns);
      setUiLanguage('en');
      const wire = managedWire(test);
      try {
        await pause();
        test.keyboard('paste', { sequence: 'Retained root draft', insertable: true });
        await pause();
        const lines = test.frame.split('\n');
        const inputRow = lines.findIndex(line => line.includes('Retained root draft'));
        const pathRow = lines.findLastIndex(line => line.includes('Main agent'));
        expect(inputRow).toBeGreaterThanOrEqual(0);
        expect(pathRow).toBeGreaterThan(inputRow);
        if (columns < 50) {
          // /agents is also available when the compact Browse control is a chevron.
          await wire.click('⌄');
        } else await wire.click('Browse');
        await vi.waitFor(() => expect(test.frame).toContain('Browse hierarchy'));
        expect(test.frame).toContain('Retained root draft');
        await wire.click('Agent A', true);
        expect(wire.requests.mock.calls.some(([params]) => params.action === 'resume')).toBe(false);
        expect(test.frame).not.toContain('Agent A history');
        expect(test.frame.split('\n').findIndex(line => line.includes('Retained root draft'))).toBe(inputRow);
        test.keyboard('escape');
        await vi.waitFor(() => expect(test.frame).not.toContain('Browse hierarchy'));
        expect(test.frame).toContain('Retained root draft');
        expect(test.interrupt).not.toHaveBeenCalled();
        expect(test.frame.split('\n').length).toBeLessThanOrEqual(rows - 1);
      } finally {
        test.close(); setUiLanguage('zh-CN');
      }
    },
  );

  it('browses the single tree, closes the browser with Ctrl+C, and stops only the selected descendant', async () => {
    const test = await harness(30, 100);
    setUiLanguage('en');
    const wire = managedWire(test);
    const child: ManagedAgentView = { ...wire.views.get('sa_a')!, agent_id: 'sa_c',
      parentId: 'sa_a', title: 'Agent C', entries: [{ kind: 'message', text: 'Agent C history' }] };
    wire.views.set('sa_c', child);
    test.adapter.emit('context/agentSnapshot', child);
    try {
      await pause();
      await wire.click('Browse');
      await vi.waitFor(() => expect(test.frame).toContain('Browse hierarchy'));
      expect(test.frame).toContain('├─ ● Agent A');
      expect(test.frame).toContain('│  └─ ● Agent C');
      expect(test.frame).toContain('└─ ● Agent B');
      expect(test.frame).not.toContain('Columns');
      test.keyboard('c', { ctrl: true, sequence: '\x03' });
      await vi.waitFor(() => expect(test.frame).not.toContain('Browse hierarchy'));
      expect(wire.requests.mock.calls.some(([params]) => params.action === 'interrupt')).toBe(false);
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
      await wire.click('Browse');
      await wire.click('Agent A', true);
      await wire.click('Agent C', true);
      expect(wire.requests.mock.calls.some(([params]) => params.action === 'resume')).toBe(false);
      await wire.click('Switch to Agent C');
      await vi.waitFor(() => expect(test.frame).toContain('Agent C history'));
      expect(test.frame).toContain('Main agent⌄ › Agent A⌄ › Agent C');
      for (const label of ['Stop turn', '⋯', 'Take over', 'Hand back', 'Close subtree']) {
        expect(test.frame).not.toContain(label);
      }
      test.keyboard('c', { ctrl: true, sequence: '\x03' });
      await vi.waitFor(() => expect(wire.requests.mock.calls.some(([params]) =>
        params.action === 'interrupt' && params.agentId === 'sa_c' && params.turnId === 4)).toBe(true));
      expect(wire.requests.mock.calls.some(([params]) =>
        ['takeover', 'release', 'close'].includes(String(params.action)))).toBe(false);
      expect(wire.views.get('sa_a')!.status).toBe('running');
      expect(wire.views.get('sa_b')!.status).toBe('running');
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
    } finally { test.close(); setUiLanguage('zh-CN'); }
  });
});

describe('three-pane real App and ACP state', () => {
  it('opens and resizes the docked /diff pane from the pointer handle', async () => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(30, 200);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      await vi.waitFor(() => expect(test.frame).toContain('输入消息'));
      // The transparent strip on the window's right edge reveals the pane.
      const paneWidth = clampDiffPaneWidth(DIFF_PANE_DEFAULT_WIDTH, 200);
      const edge = 200 - paneWidth;
      test.keyboard('mouseclick', { sequence: '\x1b[<0;200;3M' });
      test.keyboard('mouserelease', { sequence: '\x1b[<0;200;3m' });
      await vi.waitFor(() => expect(send.mock.calls.some(([content]) => content === '/diff')).toBe(true));
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      expect(test.messages.some(message => message.content === '/diff')).toBe(false);

      // Dragging the border widens the pane up to half of the terminal: the
      // handle follows the pointer and stays highlighted while it is held.
      const middleIndex = Math.floor(29 / 2);
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${edge};3M` });
      test.keyboard('mousemove', { sequence: `\x1b[<32;${edge - 20};3M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${edge - 20};3m` });
      await vi.waitFor(() => expect(test.frame.split('\n').slice(0, 29).every((line, index) =>
        sliceByWidth(line, 100 - DIFF_RAIL_WIDTH, 1) === (index === middleIndex ? '»' : '┃'))).toBe(true));

      // Only the chevron in the middle of the border collapses the pane.
      const middleRow = middleIndex + 1;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${100};3M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${100};3m` });
      expect(test.frame).toContain('Reading Git diff…');
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${100};${middleRow}M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${100};${middleRow}m` });
      await vi.waitFor(() => expect(test.frame).not.toContain('Reading Git diff…'));
      expect(send.mock.calls.filter(([content]) => content === '/diff')).toHaveLength(1);
      expect(test.messages.some(message => message.content === '/diff')).toBe(false);
    } finally { test.close(); }
  });

  it.each([false, true])('renders an empty /diff result once while keeping history (native=%s)', async noAltScreen => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(30, 120, noAltScreen);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.keyboard('paste', { sequence: '/diff', insertable: true });
      await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();
      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: 'ui/commandResult', params: {
          commandId: 'empty-diff-command', requestId, command: 'diff', content: '', files: [],
          commits: [{
            hash: 'aaa1111', shortHash: 'aaa1111', parents: [], author: 'Ada',
            authorTime: 1_700_000_000, subject: 'Synthetic commit', refs: 'HEAD -> main',
          }],
        },
      }));
      await vi.waitFor(() => expect(test.frame.match(/No changes detected\./g)).toHaveLength(1));
      expect(test.frame).toContain('0 files');
      expect(test.frame).toContain('▸ History');
      expect(test.frame).toContain('Working tree');
      expect(test.frame).not.toContain('Synthetic commit');
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${noAltScreen ? 6 : 80};1M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${noAltScreen ? 6 : 80};1m` });
      await pause();
      test.keyboard('h');
      await vi.waitFor(() => expect(test.frame).toContain('Synthetic commit'));
      expect(test.messages.some(message => message.content.includes('No changes detected.'))).toBe(false);
      expect(test.interrupt).not.toHaveBeenCalled();
    } finally { test.close(); }
  });

  it.each([
    ['escape', false], ['escape', true], ['q', false], ['ctrl-c', false],
  ] as const)('keeps /diff independent of a live model, draft, and queue when closing with %s (native=%s)', async (closeKey, noAltScreen) => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(24, 50, noAltScreen); // below the 56-column docking threshold
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.lifecycle({ type: 'processing_started', animation_control: 'start' });
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'diff-live-answer' });
      test.lifecycle({ type: 'content_delta', delta: 'Unfinished diff task', is_final: false,
        stream_start_id: 'diff-live-answer' });
      await pause();
      const answer = test.messages.find(message => message.content.includes('Unfinished diff task'));
      expect(answer).toBeDefined();
      const queued = promptQueueStore.enqueue('Keep the queued task');
      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      expect(test.interrupt).not.toHaveBeenCalled();
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();
      expect(test.sent).toHaveBeenLastCalledWith(expect.objectContaining({
        method: 'agent/execute', params: { prompt: '/diff' },
      }));
      inputRestoreStore.request('Preserved diff draft');
      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: 'ui/commandResult', params: {
          commandId: 'diff-command', requestId, command: 'diff',
          content: 'diff --git a/example.txt b/example.txt\n--- a/example.txt\n+++ b/example.txt\n@@ -1 +1 @@\n-old\n+new',
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('+new'));
      expect(test.messages.find(message => message.content.includes('Unfinished diff task'))).toBe(answer);
      expect(test.messages.some(message => message.content === '/diff' || message.content.includes('diff --git'))).toBe(false);
      expect(promptQueueStore.getSnapshot()).toContainEqual(queued);
      test.lifecycle({ type: 'content_delta', delta: ' continues', is_final: false,
        stream_start_id: 'diff-live-answer' });
      await vi.waitFor(() => expect(test.messages.some(message => message.content.includes('Unfinished diff task continues'))).toBe(true));
      test.lifecycle({ type: 'content_delta',
        delta: Array.from({ length: 100 }, (_, i) => `\nContinued model row ${i}`).join(''),
        is_final: false, stream_start_id: 'diff-live-answer' });
      await vi.waitFor(() => expect(test.messages.some(message => message.content.includes('Continued model row 99'))).toBe(true));
      expect(test.frame).toContain('+new');
      test.keyboard(closeKey === 'ctrl-c' ? 'c' : closeKey, { ctrl: closeKey === 'ctrl-c' });
      await vi.waitFor(() => expect(test.frame).not.toContain('Diff ·'));
      expect(test.frame).toContain('Preserved diff draft');
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
      expect(promptQueueStore.getSnapshot()).toContainEqual(queued);
    } finally { test.close(); }
  });

  it('ignores late /diff replies after closing, repeating, and changing sessions', async () => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(24, 50); // below the 56-column docking threshold
    const advertise = (sessionId = 'synthetic-three-pane-acp') => test.update({
      reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic', session_id: sessionId,
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }),
    });
    const reply = (requestId: string, content: string) =>
      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: '_ui/commandResult',
        params: { commandId: requestId, requestId, command: 'diff', content },
      }));
    const submit = async () => {
      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('escape'); await pause(40);
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      return send.mock.calls.filter(([content]) => content === '/diff').at(-1)![2]!.requestId!;
    };
    try {
      advertise();
      const oldId = await submit();
      test.keyboard('escape');
      await vi.waitFor(() => expect(test.frame).not.toContain('Diff ·'));
      reply(oldId, '+closed reply');
      await pause();
      expect(test.frame).not.toContain('+closed reply');
      const currentId = await submit();
      expect(currentId).not.toBe(oldId);
      reply(oldId, '+older reply');
      await pause();
      expect(test.frame).toContain('Reading Git diff…');
      reply(currentId, '');
      await vi.waitFor(() => expect(test.frame).toContain('No changes detected.'));
      reply(currentId, '+duplicate reply');
      await pause();
      expect(test.frame).toContain('No changes detected.');
      test.keyboard('escape');
      await vi.waitFor(() => expect(test.frame).not.toContain('Diff ·'));
      const sessionId = await submit();
      advertise('different-session');
      await vi.waitFor(() => expect(test.frame).not.toContain('Diff ·'));
      reply(sessionId, '+previous session reply');
      await pause();
      expect(test.frame).not.toContain('+previous session reply');
      expect(test.messages.some(message => message.content.includes('reply'))).toBe(false);
    } finally { test.close(); }
  });

  it('docks the /diff file list on the right and loads a file patch on demand', async () => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(24, 120);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      expect(test.frame).toContain('输入消息');
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: '_ui/commandResult',
        params: {
          commandId: 'diff-command', requestId, command: 'diff', content: '',
          files: [{ path: 'src/a.ts', status: 'M', additions: 2, deletions: 1, binary: false }],
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('src/a.ts'));
      expect(test.frame).toContain('1 file');
      expect(test.frame).toContain('+2');

      // Click the file row inside the docked pane: focus + expand in one gesture.
      const lines = test.frame.split('\n');
      const row = lines.findIndex(line => line.includes('src/a.ts'));
      expect(row, test.frame).toBeGreaterThanOrEqual(0);
      const x = lines[row].indexOf('src/a.ts') + 2;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${x};${row + 1}M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${x};${row + 1}m` });
      await vi.waitFor(() => expect(test.notifications.some(
        item => item.method === 'ui/requestDiffFile',
      )).toBe(true));
      const request = test.notifications.find(item => item.method === 'ui/requestDiffFile')!;
      expect(request.params).toEqual({ requestId, path: 'src/a.ts' });

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: 'ui/diffFileResult',
        params: { requestId, path: 'src/a.ts', content: '@@ -1 +1 @@\n-old line\n+new line' },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('+new line'));
      expect(test.frame).toContain('-old line');
      expect(test.messages.some(message => message.content === '/diff' ||
        message.content.includes('diff --git'))).toBe(false);
      expect(test.interrupt).not.toHaveBeenCalled();

      // Clicking the conversation side hands focus back; typing reaches the
      // main composer again while the docked pane stays visible.
      test.keyboard('mouseclick', { sequence: '\x1b[<0;5;12M' });
      test.keyboard('mouserelease', { sequence: '\x1b[<0;5;12m' });
      await pause();
      for (const character of 'hello') {
        test.keyboard(character, { sequence: character, insertable: true });
      }
      await vi.waitFor(() => expect(test.frame).toContain('hello'));
      expect(test.frame).toContain('src/a.ts');

      // Focus the pane again from its header, then close it with q.
      const lines2 = test.frame.split('\n');
      const fileRow = lines2.findIndex(line => line.includes('src/a.ts'));
      const paneX = lines2[fileRow].indexOf('src/a.ts') + 2;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${paneX};1M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${paneX};1m` });
      await pause();
      test.keyboard('q');
      await vi.waitFor(() => expect(test.frame).not.toContain('Diff ·'));
      expect(test.onExit).not.toHaveBeenCalled();
    } finally { test.close(); }
  });

  it.each([
    [120, false], [48, false], [120, true],
  ])('keeps /diff bulk actions current after working-tree additions (columns=%s, native=%s)', async (columns, noAltScreen) => {
    clipboard.copy.mockResolvedValue('native');
    let refresh: (() => void) | undefined;
    const dispose = vi.fn();
    vi.spyOn(workspaceWatcher, 'createWorkspaceWatcher').mockImplementation(options => {
      refresh = options.onChange;
      return dispose;
    });
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(24, columns, noAltScreen);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();
      const notify = (method: string, params: Record<string, unknown>) =>
        (test.adapter as any).tryParseACPJson(JSON.stringify({
          jsonrpc: '2.0', method, params: { requestId, ...params },
        }));
      const clickAction = (label: string) => {
        const lines = test.frame.split('\n');
        const row = lines.findIndex(line => line.includes(label));
        expect(row, test.frame).toBeGreaterThanOrEqual(0);
        const x = stringWidth(lines[row].slice(0, lines[row].indexOf(label))) + 2;
        test.keyboard('mouseclick', { sequence: `\x1b[<0;${x};${row + 1}M` });
        test.keyboard('mouserelease', { sequence: `\x1b[<0;${x};${row + 1}m` });
      };
      const fileRequests = () => test.notifications.filter(item => item.method === 'ui/requestDiffFile');
      const first: DiffFileSummary = {
        path: 'src/a.ts', status: 'M', additions: 1, deletions: 1, binary: false,
      };
      const added: DiffFileSummary = {
        path: 'src/live.ts', status: 'A', additions: 1, deletions: 0, binary: false,
      };
      const binary: DiffFileSummary = {
        path: 'assets/new.png', status: 'A', additions: 0, deletions: 0, binary: true,
      };
      notify('_ui/commandResult', { commandId: 'diff-live-bulk', command: 'diff', content: '', files: [first] });
      await vi.waitFor(() => expect(test.frame).toContain('Expand all (a)'));
      await vi.waitFor(() => expect(refresh).toBeDefined());
      clickAction('Expand all (a)');
      await vi.waitFor(() => expect(fileRequests().map(item => item.params)).toEqual([
        { requestId, path: first.path },
      ]));
      notify('ui/diffFileResult', { path: first.path, content: '@@ -1 +1 @@\n-old\n+initial line' });
      await vi.waitFor(() => expect(test.frame).toContain('+initial line'));
      expect(test.frame).toContain('Collapse all (z)');

      refresh!();
      expect(test.notifications.filter(item => item.method === 'ui/requestDiffRefresh').at(-1)?.params)
        .toEqual({ requestId, paths: [first.path] });
      notify('ui/diffRefreshResult', {
        files: [first, added, binary],
        patches: [{ path: first.path, content: '@@ -1 +1 @@\n-old\n+updated line' }],
      });
      await vi.waitFor(() => expect(test.frame).toContain(added.path));
      expect(test.frame).toContain('Expand all (a)');
      expect(test.frame).toContain('+updated line');
      expect(test.frame).not.toContain('+initial line');
      expect(fileRequests()).toHaveLength(1);

      clickAction('Expand all (a)');
      await vi.waitFor(() => expect(fileRequests().map(item => item.params)).toEqual([
        { requestId, path: first.path }, { requestId, path: added.path },
      ]));
      notify('ui/diffFileResult', { path: added.path, content: '@@ -0,0 +1 @@\n+added line' });
      await vi.waitFor(() => expect(test.frame).toContain('+added line'));
      expect(test.frame).toContain('Collapse all (z)');
      expect(test.frame).toContain('Binary file');
      refresh!();
      expect(test.notifications.filter(item => item.method === 'ui/requestDiffRefresh').at(-1)?.params)
        .toEqual({ requestId, paths: [first.path, added.path, binary.path] });

      clickAction('Collapse all (z)');
      await vi.waitFor(() => expect(test.frame).not.toContain('+added line'));
      const later = { ...first, path: 'src/later.ts' };
      refresh!();
      expect(test.notifications.filter(item => item.method === 'ui/requestDiffRefresh').at(-1)?.params)
        .toEqual({ requestId, paths: [] });
      notify('ui/diffRefreshResult', { files: [first, added, binary, later], patches: [] });
      await vi.waitFor(() => expect(test.frame).toContain(later.path));
      expect(test.frame).toContain('Expand all (a)');
      expect(test.frame).not.toContain('+updated line');
      expect(fileRequests()).toHaveLength(2);
      clickAction('Expand all (a)');
      await vi.waitFor(() => expect(fileRequests().slice(2).map(item => item.params)).toEqual([
        { requestId, path: first.path }, { requestId, path: added.path }, { requestId, path: later.path },
      ]));
      notify('ui/diffFileResult', { path: first.path, content: '@@ -1 +1 @@\n-old\n+latest line' });
      await vi.waitFor(() => expect(test.frame).toContain('+latest line'));
      expect(test.frame).not.toContain('+updated line');
      expect(test.frame).toContain('Collapse all (z)');
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.messages.some(message => message.content.includes('latest line'))).toBe(false);
    } finally { test.close(); }
    expect(dispose).toHaveBeenCalledOnce();
  });

  it('selects a commit in the docked /diff history and returns to the working tree', async () => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(28, 120);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: '_ui/commandResult',
        params: {
          commandId: 'diff-command', requestId, command: 'diff', content: '',
          files: [{ path: 'src/a.ts', status: 'M', additions: 2, deletions: 1, binary: false }],
          commits: [
            { hash: 'aaa1111', shortHash: 'aaa1111', parents: [], author: 'Ada',
              authorTime: 1700000000, subject: 'Add parser', refs: 'HEAD -> main' },
            { hash: 'bbb2222', shortHash: 'bbb2222', parents: ['aaa1111'], author: 'Lin',
              authorTime: 1690000000, subject: 'Initial import', refs: '' },
          ],
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
      expect(test.frame).toContain('Working tree');
      expect(test.frame).not.toContain('Add parser');
      expect(test.frame).toContain('src/a.ts');

      // Expand a working-tree patch, then apply a watcher snapshot that adds a
      // live file and refreshes the open patch in place.
      const fileLines = test.frame.split('\n');
      const fileRow = fileLines.findIndex(line => line.includes('src/a.ts'));
      const fileX = fileLines[fileRow].indexOf('src/a.ts') + 2;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${fileX};${fileRow + 1}M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${fileX};${fileRow + 1}m` });
      await vi.waitFor(() => expect(test.notifications.some(
        item => item.method === 'ui/requestDiffFile',
      )).toBe(true));
      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: 'ui/diffFileResult',
        params: {
          requestId, path: 'src/a.ts',
          content: '@@ -1 +1 @@\n-old line\n+old line',
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('+old line'));

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: 'ui/diffRefreshResult',
        params: {
          requestId, error: false, message: '',
          files: [
            { path: 'src/a.ts', status: 'M', additions: 3, deletions: 1, binary: false },
            { path: 'src/live.ts', status: 'A', additions: 1, deletions: 0, binary: false },
          ],
          patches: [{
            path: 'src/a.ts',
            content: '@@ -1 +1 @@\n-old line\n+live line',
            error: false,
          }],
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('src/live.ts'));
      expect(test.frame).toContain('+live line');
      expect(test.frame).not.toContain('+old line');

      test.keyboard('h');
      await vi.waitFor(() => expect(test.frame).toContain('Initial import'));
      expect(test.frame).toContain('Add parser');

      const lines = test.frame.split('\n');
      const row = lines.findIndex(line => line.includes('Initial import'));
      expect(row, test.frame).toBeGreaterThanOrEqual(0);
      const x = lines[row].indexOf('bbb2222') + 2;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${x};${row + 1}M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${x};${row + 1}m` });
      await vi.waitFor(() => expect(test.notifications.some(
        item => item.method === 'ui/requestCommitFiles',
      )).toBe(true));
      const request = test.notifications.find(item => item.method === 'ui/requestCommitFiles')!;
      expect(request.params).toEqual({ requestId, commit: 'bbb2222' });
      await vi.waitFor(() => expect(test.frame).toContain('Loading commit…'));

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: 'ui/commitFilesResult',
        params: {
          requestId, commit: 'bbb2222', error: false, message: '',
          files: [{ path: 'src/new.ts', status: 'A', additions: 3, deletions: 0, binary: false }],
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('src/new.ts'));
      expect(test.frame).not.toContain('src/a.ts');
      expect(test.frame).toContain('Initial import');

      // The pinned Working tree row switches back without a backend request.
      const workingLines = test.frame.split('\n');
      const workingRow = workingLines.findIndex(line => line.includes('Working tree'));
      expect(workingRow, test.frame).toBeGreaterThanOrEqual(0);
      const workingX = workingLines[workingRow].indexOf('Working tree') + 2;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${workingX};${workingRow + 1}M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${workingX};${workingRow + 1}m` });
      await vi.waitFor(() => expect(test.frame).toContain('src/a.ts'));
      expect(test.frame).not.toContain('src/new.ts');

      // Reopening the cached commit and pressing w still returns to the tree.
      const commitLines = test.frame.split('\n');
      const commitRow = commitLines.findIndex(line => line.includes('Initial import'));
      const commitX = commitLines[commitRow].indexOf('bbb2222') + 2;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${commitX};${commitRow + 1}M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${commitX};${commitRow + 1}m` });
      await vi.waitFor(() => expect(test.frame).toContain('src/new.ts'));
      test.keyboard('w');
      await vi.waitFor(() => expect(test.frame).toContain('src/a.ts'));
      expect(test.frame).not.toContain('src/new.ts');
      expect(test.notifications.filter(item => item.method === 'ui/requestCommitFiles')).toHaveLength(1);

      test.keyboard('h');
      await vi.waitFor(() => expect(test.frame).toContain('▸ History'));
      expect(test.frame).not.toContain('Initial import');
      test.keyboard('h');
      await vi.waitFor(() => expect(test.frame).toContain('▾ History'));
      expect(test.frame).toContain('Initial import');
    } finally { test.close(); }
  });

  it('keeps the /diff pane docked at 80 columns instead of taking over the conversation', async () => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(24, 80);
    setUiLanguage('en'); await pause();
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: '_ui/commandResult',
        params: {
          commandId: 'diff-command', requestId, command: 'diff',
          content: 'diff --git a/example.txt b/example.txt\n--- a/example.txt\n+++ b/example.txt\n@@ -1 +1 @@\n-old\n+new',
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('+new'));
      // The conversation and composer remain visible beside the docked pane.
      expect(test.frame).toContain('Type a message');

      const lines = test.frame.split('\n');
      const row = lines.findIndex(line => line.includes('+new'));
      expect(row, test.frame).toBeGreaterThanOrEqual(0);
      test.keyboard('mouseclick', { sequence: `\x1b[<0;70;${row + 1}M` });
      await pause();
      test.keyboard('q');
      await vi.waitFor(() => expect(test.frame).not.toContain('Diff ·'));
      expect(test.frame).toContain('Type a message');
    } finally { test.close(); }
  });

  it('keeps the history header and working tree row visible in native full-screen mode', async () => {
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(43, 140, true);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();

      const commits = Array.from({ length: 100 }, (_, index) => ({
        hash: `c${String(index).padStart(7, '0')}`,
        shortHash: `c${String(index).padStart(7, '0')}`,
        parents: [],
        author: 'Ada',
        authorTime: 1_700_000_000,
        subject: `Commit ${index} ${'x'.repeat(80)}`,
        refs: index === 0 ? 'HEAD -> main' : '',
      }));
      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: '_ui/commandResult',
        params: {
          commandId: 'diff-command', requestId, command: 'diff', content: '',
          files: [{ path: 'src/a.ts', status: 'M', additions: 2, deletions: 1, binary: false }],
          commits,
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('History'));
      expect(test.frame).toContain('History · 100 commits');
      expect(test.frame).toContain('Working tree');
      expect(test.frame).toContain('Tab history');
    } finally { test.close(); }
  });

  it('ignores conversation wheel scrolling while the docked /diff pane owns focus and supports diff selection copy', async () => {
    clipboard.copy.mockReset().mockResolvedValue('native');
    const send = vi.spyOn(SiadaACPClient.prototype, 'sendMessage');
    const test = await harness(24, 120);
    try {
      test.update({ reason: 'banner_info', content: JSON.stringify({
        version: 'synthetic', working_dir: '.', model: 'synthetic',
        session_id: 'synthetic-three-pane-acp',
        slash_commands: [{ name: 'diff', description: 'Show git diff', execution_mode: 'immediate' }],
      }) });
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'scroll-msg' });
      test.lifecycle({
        type: 'content_delta',
        delta: Array.from({ length: 60 }, (_, i) => `CONV_LINE_${i}`).join('\n'),
        is_final: true,
        stream_start_id: 'scroll-msg',
      });
      await vi.waitFor(() => expect(test.frame).toContain('CONV_LINE_59'));

      test.keyboard('paste', { sequence: '/diff', insertable: true }); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.frame).toContain('Reading Git diff…'));
      const requestId = send.mock.calls.find(([content]) => content === '/diff')?.[2]?.requestId;
      expect(requestId).toBeTruthy();

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: '_ui/commandResult',
        params: {
          commandId: 'diff-command', requestId, command: 'diff', content: '',
          files: [{ path: 'src/a.ts', status: 'M', additions: 1, deletions: 1, binary: false }],
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('src/a.ts'));

      // Click the file row to focus the docked diff pane and expand its patch.
      const lines1 = test.frame.split('\n');
      const fileRow = lines1.findIndex(line => line.includes('src/a.ts'));
      const fileX = stringWidth(lines1[fileRow].slice(0, lines1[fileRow].indexOf('src/a.ts'))) + 2;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${fileX};${fileRow + 1}M` });
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${fileX};${fileRow + 1}m` });
      await vi.waitFor(() => expect(test.notifications.some(item => item.method === 'ui/requestDiffFile')).toBe(true));

      (test.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method: 'ui/diffFileResult',
        params: {
          requestId, path: 'src/a.ts',
          content: '@@ -1 +1 @@\n-oldLineValue\n+newLineValue',
        },
      }));
      await vi.waitFor(() => expect(test.frame).toContain('+newLineValue'));

      // Drag to select & copy inside the docked diff pane.
      const lines2 = test.frame.split('\n');
      const patchRow = lines2.findIndex(line => line.includes('newLineValue'));
      expect(patchRow, test.frame).toBeGreaterThanOrEqual(0);
      const patchX = stringWidth(lines2[patchRow].slice(0, lines2[patchRow].indexOf('newLineValue'))) + 1;
      test.keyboard('mouseclick', { sequence: `\x1b[<0;${patchX};${patchRow + 1}M` });
      test.keyboard('mousemove', { sequence: `\x1b[<32;${patchX + 12};${patchRow + 1}M` });
      await pause(40);
      test.keyboard('mouserelease', { sequence: `\x1b[<0;${patchX + 12};${patchRow + 1}m` });
      await pause(40);
      expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('newLineValue');

      // Focus is still on the diff pane: scrolling with the wheel over the
      // conversation area must NOT scroll the conversation.
      const convVisibleBefore = test.frame.split('\n').map(line => sliceByWidth(line, 0, 50)).join('\n');
      expect(convVisibleBefore).toContain('CONV_LINE_59');
      test.keyboard('wheelup', { sequence: '\x1b[<64;10;5M' });
      await pause(40);
      const convVisibleAfter = test.frame.split('\n').map(line => sliceByWidth(line, 0, 50)).join('\n');
      expect(convVisibleAfter).toBe(convVisibleBefore);

      // Clicking the conversation side returns focus; now wheelup scrolls the conversation.
      test.keyboard('mouseclick', { sequence: '\x1b[<0;10;5M' });
      test.keyboard('mouserelease', { sequence: '\x1b[<0;10;5m' });
      await pause(40);
      test.keyboard('wheelup', { sequence: '\x1b[<64;10;5M' });
      await pause(40);
      expect(test.frame).not.toContain('CONV_LINE_59');
    } finally { test.close(); }
  });

  it('exports through the real input and writes the rendered conversation without a backend request', async () => {
    const actual = await vi.importActual<typeof import('../src/utils/conversationExport.js')>(
      '../src/utils/conversationExport.js');
    vi.mocked(exportConversation).mockImplementationOnce(actual.exportConversation);
    const directory = mkdtempSync(join(tmpdir(), 'siada-export-app-'));
    const target = join(directory, 'conversation.txt');
    const test = await harness(43, 100);
    try {
      test.lifecycle({ type: 'tool_use',
        delta: 'Run the following command:\n```bash\nnpm test\n```\ntimeout:60s',
        is_final: true, chunk_index: 0 });
      await pause();
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'export-answer' });
      test.lifecycle({ type: 'content_delta', delta: '**Export regression passed.**',
        is_final: false, stream_start_id: 'export-answer' });
      await pause();
      test.lifecycle({ type: 'content_delta', delta: '',
        is_final: true, stream_end: true, stream_start_id: 'export-answer' });
      await pause();
      expect(test.messages.some(message => message.content.includes('Export regression passed.'))).toBe(true);
      const sentBefore = test.sent.mock.calls.length;
      test.keyboard('paste', { sequence: `/export ${target}`, insertable: true });
      await pause();
      test.keyboard('escape'); await pause();
      test.keyboard('return');
      await vi.waitFor(() => expect(test.messages.some(message =>
        message.content.includes(`Conversation exported to: ${target}`))).toBe(true));
      const text = readFileSync(target, 'utf8');
      expect(text).toContain('npm test');
      expect(text).toContain('Export regression passed.');
      expect(text).not.toContain('**Export regression passed.**');
      expect(text).not.toContain('Siada CLI Conversation Export');
      expect(test.sent.mock.calls).toHaveLength(sentBefore);
    } finally {
      test.close();
      rmSync(directory, { recursive: true, force: true });
    }
  });

  it('switches interface language locally, persists it, and closes the picker without interrupting', async () => {
    const persist = vi.spyOn(configManager, 'setLanguage').mockImplementation(() => {});
    const test = await harness(24, 100);
    try {
      setUiLanguage('en'); await pause();
      expect(test.frame).toContain('Type a message');
      const sentBefore = test.sent.mock.calls.length;
      test.keyboard('paste', { sequence: '/language', insertable: true }); await pause();
      test.keyboard('escape'); await pause();
      test.keyboard('return'); await pause();
      expect(test.frame).toContain('Interface language');
      test.keyboard('down'); await pause();
      test.keyboard('return'); await pause();
      expect(persist).toHaveBeenLastCalledWith('zh-CN');
      expect(test.frame).toContain('输入消息');
      expect(test.sent.mock.calls).toHaveLength(sentBefore);
      test.keyboard('paste', { sequence: '/language en', insertable: true }); await pause();
      test.keyboard('escape'); await pause();
      test.keyboard('return'); await pause();
      expect(test.frame).toContain('Type a message');
      expect(persist).toHaveBeenLastCalledWith('en');
      test.keyboard('paste', { sequence: '/language', insertable: true }); await pause();
      test.keyboard('escape'); await pause();
      test.keyboard('return'); await pause();
      test.keyboard('c', { ctrl: true }); await pause();
      expect(test.frame).toContain('Type a message');
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
      expect(test.sent.mock.calls).toHaveLength(sentBefore);
    } finally { test.close(); }
  });

  it('replays positioned Goal events once and keeps legacy verdicts in Goal detail', async () => {
    const test = await harness(24, 100);
    const goal = { id: 'current-goal', objective: 'Verify restored evidence', status: 'active', createdAt: '2026-01-01T00:00:00Z', turns: 1 };
    const result = { id: 'stable-check', achieved: false, outcome: 'not_achieved', continuing: true,
      objective: goal.objective, turns: 1, elapsedSeconds: 3, tokensUsed: 0,
      reason: 'Missing Windows evidence', nextAction: 'Run Windows checks' };
    const records = () => test.messages.filter(message => message.metadata?.subtype === 'goal_result');
    try {
      test.adapter.emit('context:goalState', { goal, verifying: false, result });
      await pause();
      expect(records()).toHaveLength(1);
      test.adapter.emit('context:goalState', { goal, verifying: true });
      await pause();
      test.keyboard('tab'); await pause(); test.keyboard('return'); await pause();
      expect(test.frame).toContain('Status: Verifying');
      expect(test.frame).toContain('Missing Windows evidence');
      expect(test.frame).toContain('Next action: Run Windows checks');
      test.keyboard('escape'); await pause();

      test.adapter.emit('ui:loadHistory', { messages: [{ role: 'user', content: 'Restored session' }] });
      await pause();
      expect(records()).toHaveLength(0);
      const snapshot = { goal, verifying: false, latestResult: result, results: [result] };
      test.adapter.emit('context:goalState', snapshot);
      await pause();
      test.adapter.emit('context:goalState', snapshot);
      await pause();
      expect(records()).toHaveLength(0);
      test.keyboard('tab'); await pause(); test.keyboard('return'); await pause();
      expect(test.frame).toContain('Missing Windows evidence');
      test.keyboard('escape'); await pause();

      const sessionId = 'synthetic-three-pane-acp';
      const replayed = { ...result, sessionId, goalId: goal.id, afterEventId: 'answer' };
      const history = { sessionId, snapshotId: 'first', messages: [
        { role: 'user', content: 'Restored session', eventId: 'question' },
        { role: 'assistant', content: 'First answer', eventId: 'answer' },
        { role: 'system', content: '', subtype: 'goal_result', goalResult: replayed },
        { role: 'user', content: 'Next turn', eventId: 'next' },
      ], goalResults: [replayed] };
      test.adapter.emit('ui:loadHistory', history);
      test.adapter.emit('context:goalState', { goal, verifying: false, result: replayed });
      await pause();
      expect(test.messages.map(message => message.content)).toEqual(['Restored session', 'First answer', '', 'Next turn']);
      expect(records()[0].id).toBe(`goal_result_${sessionId}_stable-check`);
      const later = { ...replayed, id: 'later-check', turns: 2, afterEventId: 'next' };
      test.adapter.emit('context:goalState', { goal, verifying: true, sessionId, verificationId: later.id });
      test.adapter.emit('context:goalState', { goal, verifying: false, result: later });
      await pause();
      expect(records()).toHaveLength(2);
      const pulled = { ...history, snapshotId: 'second', goalResults: [replayed, later], messages: [
        ...history.messages, { role: 'system', content: '', subtype: 'goal_result', goalResult: later },
      ] };
      test.adapter.emit('session:pullHistoryDone', pulled);
      test.adapter.emit('session:pullHistoryDone', pulled);
      test.adapter.emit('session:pullHistoryDone', { ...pulled, sessionId: 'other-session', messages: [] });
      await pause();
      expect(records().map(message => message.id)).toEqual([
        `goal_result_${sessionId}_stable-check`, `goal_result_${sessionId}_later-check`,
      ]);
      test.adapter.emit('context:goalState', { goal: null, verifying: false, notice: 'Goal cleared.' });
      await pause();
      expect(records()).toHaveLength(2);
      expect(test.frame).not.toContain('› Goal');

      test.adapter.emit('ui:loadHistory', { messages: [{ role: 'user', content: 'Another session' }] });
      await pause();
      test.adapter.emit('context:goalState', { goal: null, verifying: false });
      await pause();
      expect(records()).toHaveLength(0);
      expect(test.frame).not.toContain('Verify restored evidence');
    } finally { test.close(); }
  });
  it('suggests line and full-input deletion after repeated backspace, then clears the hint', async () => {
    const test = await harness(24, 100);
    try {
      test.keyboard('paste', { sequence: 'A fairly long draft to delete', insertable: true });
      await pause();
      for (let index = 0; index < 5; index++) {
        test.keyboard('backspace');
        await pause(20);
      }
      await vi.waitFor(() => expect(test.frame).toContain('Ctrl+U 删除至行首 · Ctrl+D 清空输入'));
      test.keyboard('d', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).toContain('输入消息'));
      expect(test.frame).toContain('Ctrl+U 删除至行首');
    } finally { test.close(); }
  });

  it('acknowledges a slow image paste before reading finishes and reports completion', async () => {
    let finishImage!: (image: { filePath: string; mediaType: string }) => void;
    clipboard.image.mockImplementationOnce(() => new Promise(resolve => { finishImage = resolve; }));
    const test = await harness(24, 100);
    try {
      test.keyboard('v', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).toContain('正在读取剪贴板…'));
      expect(clipboard.image).toHaveBeenCalledOnce();
      finishImage({ filePath: '/tmp/synthetic-tip-image.png', mediaType: 'image/png' });
      await vi.waitFor(() => expect(test.frame).toContain('[Image #1]'));
      expect(test.frame).toContain('已添加图片');
      expect(clipboard.text).not.toHaveBeenCalled();
    } finally { test.close(); }
  });

  it('sends only the original image on ACP after undoing an image replacement', async () => {
    const originalPath = '/synthetic/first.png';
    clipboard.image
      .mockResolvedValueOnce({ filePath: originalPath, mediaType: 'image/png' })
      .mockResolvedValueOnce({ filePath: '/synthetic/second.png', mediaType: 'image/png' });
    const test = await harness(24, 100);
    try {
      test.keyboard('paste', { sequence: '🖼️ compare ', insertable: true });
      await vi.waitFor(() => expect(test.frame).toContain('compare'));
      test.keyboard('v', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).toContain('[Image #1]'));
      test.keyboard('backspace');
      await vi.waitFor(() => expect(test.frame).not.toContain('[Image #'));
      test.keyboard('paste', { sequence: '' });
      await vi.waitFor(() => expect(test.frame).toContain('[Image #2]'));
      // One undo removes the replacement; the next restores the deleted original.
      test.keyboard('z', { ctrl: true });
      test.keyboard('z', { ctrl: true });
      await vi.waitFor(() => expect(test.frame).toContain('[Image #1]'));
      expect(test.frame).not.toContain('[Image #2]');
      await pause(); // Let the harness commit the new keyboard handler before Enter.
      test.keyboard('return');
      await vi.waitFor(() => expect(test.sent).toHaveBeenCalledWith(expect.objectContaining({
        method: 'agent/execute',
        params: { prompt: '🖼️ compare [Image #1]', image_paths: [originalPath] },
      })));
    } finally { test.close(); }
  });

  it('keeps the paste notice through image fallback and reports clipboard errors', async () => {
    let finishText!: (text: string) => void;
    clipboard.text.mockImplementationOnce(() => new Promise(resolve => { finishText = resolve; }));
    const test = await harness(24, 100);
    try {
      test.keyboard('v', { ctrl: true });
      await vi.waitFor(() => expect(clipboard.text).toHaveBeenCalledOnce());
      expect(test.frame).toContain('正在读取剪贴板…');
      finishText('synthetic pasted text');
      await vi.waitFor(() => expect(test.frame).toContain('已粘贴文字'));
      expect(test.frame).toContain('synthetic pasted text');

      clipboard.image.mockRejectedValueOnce(new Error('synthetic failure'));
      test.keyboard('paste', { sequence: '' });
      await vi.waitFor(() => expect(test.frame).toContain('无法读取剪贴板'));
    } finally { test.close(); }
  });

  it('forwards every registered backend slash command and a custom skill through the real input', async () => {
    const source = readFileSync(new URL('../../siada/support/slash_commands.py', import.meta.url), 'utf8');
    const commands = [...source.matchAll(/^    def cmd_(\w+)\(/gm)].map(match => '/' + match[1].replaceAll('_', '-'));
    expect(commands.length).toBeGreaterThan(40);
    const test = await harness(43, 100);
    try {
      for (const command of [...commands, '/synthetic-skill']) {
        test.keyboard('paste', { sequence: command, insertable: true }); await pause(40);
        // Completion may appear before Enter on a busy parallel test run.
        test.keyboard('escape');
        await pause(80);
        test.keyboard('return'); await pause(40);
        if (command === '/export') expect(exportConversation).toHaveBeenCalled();
        else if (command === '/btw') expect(test.frame).toContain('用法：/btw');
        else if (command === '/editor' || command === '/statusbar' || command === '/status') {
          expect(test.frame).toContain(command === '/editor' ? '选择编辑器' : command === '/statusbar' ? '状态栏显示项' : '当前会话状态');
          test.keyboard('escape'); await pause(40);
          test.keyboard('d', { ctrl: true }); await pause(40);
        }
        else await vi.waitFor(() => expect(test.sent, command).toHaveBeenLastCalledWith(expect.objectContaining({
          method: 'agent/execute', params: { prompt: command },
        })));
      }
    } finally { test.close(); }
  }, 20000);

  it.each([20, 24, 43])('keeps history and draft mounted for all backend pickers at %s rows', async rows => {
    const test = await harness(rows, 100);
    try {
      test.adapter.emit('ui:loadHistory', { messages: [
        { role: 'user', content: 'Persistent picker question' },
        { role: 'agent', content: 'Persistent picker answer', subtype: 'answer' },
      ] });
      await pause();
      test.keyboard('paste', { sequence: 'Persistent picker draft', insertable: true }); await pause();
      const cases = [
        ['ui:showModelSelector', { models: Array.from({ length: 20 }, (_, i) => `model-${i}`), currentModel: 'model-0' }, '切换模型', 'down', '/model model-1'],
        ['ui:showEffortSelector', { model: 'synthetic', efforts: ['low', 'medium', 'high'], current: 'medium' }, '推理强度', 'left', '/effort low'],
        ['ui:showThemeSelector', { themes: ['dark', 'light'], current: 'dark' }, '切换主题', 'down', '/theme light'],
        ['ui:showTaskSelector', { tasks: [{ id: 'task-1', title: 'Original task', description: 'Synthetic task body',
          category: 'test', priority: 'low', confidence: 0.9 }] }, '待处理任务', '', 'Synthetic task body'],
      ] as const;
      for (const [event, data, title, move, expected] of cases) {
        test.adapter.emit(event, data); await pause();
        expect(test.frame).toContain('Persistent picker question');
        expect(test.frame).toContain(title);
        expect(test.frame.split('\n').length).toBeLessThanOrEqual(rows - 1);
        if (move) { test.keyboard(move); await pause(); }
        test.keyboard('return'); await pause();
        expect(test.sent.mock.calls.at(-1)?.[0]).toMatchObject({ method: 'agent/execute' });
        expect(test.sent.mock.calls.at(-1)?.[0].params.prompt).toContain(expected);
        expect(test.frame).toContain('Persistent picker draft');
        expect(test.messages.filter(message => message.content === 'Persistent picker question')).toHaveLength(1);
      }
      expect(test.messages.findLast(message => message.type === 'user')?.content).toContain('**Original task**');
      // Task submission adds a turn; the visible history can retain either question.
      const questionHeaders = test.messages.filter(message => message.type === 'user')
        .map(message => message.content.split('\n')[0]);
      test.adapter.emit('ui:showPluginManager', { installed: [], discover: [], marketplaces: [], errors: [] });
      await pause(); expect(test.frame).toContain('发现');
      expect(questionHeaders.some(header => test.frame.includes(header))).toBe(true);
      test.keyboard('c', { ctrl: true }); await pause();
      expect(test.frame).toContain('Persistent picker draft');
      expect(test.interrupt).not.toHaveBeenCalled();
      test.adapter.emit('ui:showSessionBrowser'); await pause();
      expect(questionHeaders.some(header => test.frame.includes(header))).toBe(true);
      test.keyboard('escape'); await pause();
      expect(test.frame).toContain('Persistent picker draft');
      expect(test.frame).not.toContain('再按 Ctrl+C 退出');
    } finally { test.close(); }
  }, 12000);

  it('opens original editor and statusbar settings below history and preserves their actions', async () => {
    const preference = vi.spyOn(configManager, 'setPreferredEditor').mockImplementation(() => {});
    const toggle = vi.spyOn(configManager, 'setStatusbarItems').mockImplementation(() => {});
    const test = await harness(24, 100);
    try {
      test.adapter.emit('ui:loadHistory', { messages: [{ role: 'user', content: 'Settings stay below this question' }] });
      await pause();
      test.keyboard('paste', { sequence: '/editor', insertable: true }); await pause();
      test.keyboard('return'); await pause();
      expect(test.frame).toContain('选择编辑器');
      expect(test.frame).toContain('Settings stay below this question');
      test.keyboard('return'); await pause();
      expect(preference).toHaveBeenCalled();
      test.keyboard('escape'); await pause();
      test.keyboard('d', { ctrl: true }); await pause();
      test.keyboard('paste', { sequence: '/statusbar', insertable: true }); await pause();
      test.keyboard('return'); await pause();
      expect(test.frame).toContain('状态栏显示项');
      expect(test.frame).toContain('Settings stay below this question');
      for (let i = 0; i < 11; i++) { test.keyboard('down'); await pause(15); }
      await pause(); expect(test.frame).toContain('68,284');
      test.keyboard('space'); await pause(); expect(toggle).toHaveBeenCalled();
      test.keyboard('escape'); await pause();
      expect(test.frame).toContain('/statusbar');
      expect(test.frame).not.toMatch(/^\s*状态栏显示项\s*$/m);
      test.keyboard('d', { ctrl: true }); await pause();
      test.keyboard('paste', { sequence: '/status', insertable: true }); await pause(200);
      test.keyboard('down'); await pause();
      test.keyboard('return'); await pause();
      expect(test.frame).toContain('/statusbar');
      expect(test.frame).not.toMatch(/^\s*当前会话状态\s*$/m);
      test.keyboard('d', { ctrl: true }); await pause();
      test.keyboard('paste', { sequence: '/status', insertable: true }); await pause();
      test.keyboard('return'); await pause();
      expect(test.frame).toContain('当前会话状态');
      expect(test.frame).toContain('synthetic-three-pane-acp');
      expect(test.frame).toContain('Settings stay below this question');
      expect(test.messages.filter(m => m.content === '/status')).toHaveLength(0);
      test.keyboard('escape'); await pause();
      expect(test.frame).not.toMatch(/^\s*当前会话状态\s*$/m);
    } finally { test.close(); }
  });

  it('opens effort settings while busy and preserves the queue through selection and send failure', async () => {
    const test = await harness(24, 100);
    try {
      test.lifecycle({ type: 'processing_started', animation_control: 'start' });
      await pause();
      test.keyboard('paste', { sequence: 'Continue the queued task', insertable: true }); await pause();
      test.keyboard('return'); await pause();
      const queued = promptQueueStore.getSnapshot();
      expect(queued).toHaveLength(1);
      const notifications = vi.spyOn(SiadaACPAdapter.prototype, 'sendNotification');
      notifications.mockClear();
      const sentBefore = test.sent.mock.calls.length;
      test.sent.mockImplementation(async request => {
        if (request.params?.prompt === '/effort') {
          test.adapter.emit('ui:showEffortSelector', {
            model: 'synthetic', efforts: ['low', 'medium', 'high'], current: 'medium',
          });
        }
      });
      test.keyboard('paste', { sequence: '/effort', insertable: true }); await pause();
      test.keyboard('return'); await pause();
      expect(test.sent.mock.calls).toHaveLength(sentBefore + 1);
      expect(test.sent).toHaveBeenLastCalledWith(expect.objectContaining({
        method: 'agent/execute', params: { prompt: '/effort' },
      }));
      expect(test.frame).toContain('推理强度');
      expect(promptQueueStore.getSnapshot()).toEqual(queued);
      expect(test.messages.filter(message => message.content === '/effort')).toHaveLength(0);
      expect(notifications).not.toHaveBeenCalledWith('session/pullHistory', expect.anything());
      test.keyboard('left'); await pause();
      test.keyboard('return'); await pause();
      expect(test.sent).toHaveBeenLastCalledWith(expect.objectContaining({
        method: 'agent/execute', params: { prompt: '/effort low' },
      }));
      expect(promptQueueStore.getSnapshot()).toEqual(queued);
      expect(test.frame).toContain('可输入下一条消息');

      test.sent.mockRejectedValueOnce(new Error('synthetic effort failure'));
      test.keyboard('paste', { sequence: '/effort high', insertable: true }); await pause();
      test.keyboard('return'); await pause();
      expect(test.frame).toContain('Failed to send command: synthetic effort failure');
      expect(promptQueueStore.getSnapshot()).toEqual(queued);
      expect(test.frame).toContain('可输入下一条消息');
      expect(test.interrupt).not.toHaveBeenCalled();
    } finally { test.close(); }
  });

  it('removes completion state and its notice when the next chat clears the Goal', async () => {
    const test = await harness(24, 100);
    const result = { id: 'completed-before-next-chat', achieved: true, outcome: 'achieved',
      objective: 'Complete the synthetic Goal', reason: 'All checks passed.',
      turns: 2, elapsedSeconds: 62, tokensUsed: 0 };
    try {
      test.adapter.emit('context:goalState', {
        goal: { objective: result.objective, status: 'complete', turns: 2, elapsedSeconds: 62 },
        verifying: false, result, notice: 'Goal reached: Complete the synthetic Goal',
      });
      await pause();
      expect(test.frame).toContain('Achieved (complete · 1m 2s · 2 turns)');
      const sentBefore = test.sent.mock.calls.length;
      test.keyboard('paste', { sequence: 'Discuss another topic', insertable: true });
      await pause();
      test.keyboard('return');
      await pause();
      expect(test.sent.mock.calls.length).toBeGreaterThan(sentBefore);
      test.adapter.emit('context:goalState', { goal: null, verifying: false });
      await pause();
      expect(test.frame).not.toContain('› Goal');
      expect(test.frame).not.toContain('Goal reached:');
      expect(test.messages.filter(message => message.metadata?.subtype === 'goal_result')).toHaveLength(1);
      test.adapter.emit('context:goalState', { goal: null, verifying: false, notice: 'Goal cleared.' });
      await pause();
      expect(test.frame).toContain('Goal cleared.');
    } finally { test.close(); }
  });

  it('archives plan and goal completion and opens the correct same-name agent detail', async () => {
    const test = await harness(43, 100);
    try {
      test.adapter.emit('context:todoState', { todos: [{ content: 'Production task', status: 'in_progress' }] });
      test.adapter.emit('context:goalState', { goal: { objective: 'Production goal', status: 'active', createdAt: '', turns: 0 }, verifying: false });
      test.adapter.emit('context:subAgentState', { items: [
        { id: 'first', title: 'Same name', status: 'failed' },
        { id: 'second', title: 'Same name', status: 'cancelled' },
      ] });
      test.adapter.emit('context:subAgentMessage', { id: 'second', entry: { id: 'second-result', kind: 'message', text: 'Correct second agent detail' } });
      await pause(); expect(test.frame).toContain('Production task');
      test.lifecycle({ type: 'tool_use', delta: '◐  Production task\n○  Later task\n\n[0/2 completed]', is_final: true, chunk_index: 0 });
      await pause();
      expect(test.frame).not.toContain('Todo List');
      expect(test.frame).not.toContain('0/2 completed');
      test.lifecycle({ type: 'tool_use', delta: '✓  Production task\n\n[1/1 completed]', is_final: true, chunk_index: 0 });
      test.adapter.emit('context:todoState', { todos: [{ content: 'Production task', status: 'completed' }] });
      const completedGoal = { goal: { objective: 'Production goal', status: 'complete', turns: 1 }, verifying: false,
        result: { achieved: true, reason: 'Production goal done', turns: 1, objective: 'Production goal', elapsedSeconds: 3, tokensUsed: 0 } };
      test.adapter.emit('context:goalState', completedGoal);
      await pause();
      test.adapter.emit('context:goalState', JSON.parse(JSON.stringify(completedGoal)));
      await pause();
      expect(test.frame).toContain('Plan completed (1/1)');
      expect(test.frame).not.toContain('› Todo');
      expect(test.frame.split('\n').find(line => line.includes('› Goal')))
        .toContain('Achieved (complete · 3s · 1 turn)');
      expect(test.messages.filter(message => message.metadata?.subtype === 'goal_result')).toHaveLength(1);
      expect(test.frame).toContain('Goal Achieved');
      test.keyboard('tab'); await pause(); test.keyboard('return'); await pause();
      expect(test.frame).toContain('Goal · Objective and verification');
      expect(test.frame).toContain('Status: Achieved');
      test.keyboard('escape'); await pause();
      test.keyboard('tab'); await pause();
      test.keyboard('tab'); await pause(); test.keyboard('return'); await pause();
      expect(test.frame).toContain('Agents · 子智能体');
      test.keyboard('down'); await pause(); test.keyboard('return'); await pause();
      expect(test.frame).toContain('Correct second agent detail');
      test.keyboard('escape'); await pause(); test.keyboard('escape'); await pause();
      expect(test.frame).toContain('输入消息');
      test.adapter.emit('context:goalState', { goal: null, verifying: false, notice: 'Goal cleared.' });
      await pause();
      expect(test.frame).toContain('Goal cleared.');
      expect(test.frame).not.toContain('› Goal');
    } finally { test.close(); }
  });
  it('keeps the last plugin and marketplace visible in the embedded manager', async () => {
    const test = await harness(24, 100);
    try {
      test.adapter.emit('ui:showPluginManager', {
        installed: Array.from({ length: 12 }, (_, i) => ({ name: `skill-${i}`, description: 'Synthetic skill',
          scope: 'user', path: `synthetic/skill-${i}` })),
        discover: [], errors: [],
        marketplaces: Array.from({ length: 12 }, (_, i) => ({ name: `market-${i}`, repo: `synthetic/market-${i}`,
          available: 1, installed: 0 })),
      });
      await pause(); test.keyboard('right'); await pause();
      for (let i = 0; i < 11; i++) { test.keyboard('down'); await pause(20); }
      await pause(); expect(test.frame).toContain('skill-11');
      test.keyboard('right'); await pause();
      for (let i = 0; i < 12; i++) { test.keyboard('down'); await pause(20); }
      await pause(); expect(test.frame).toContain('market-11');
      expect(test.frame.split('\n').length).toBeLessThanOrEqual(23);
      test.keyboard('escape'); await pause(); expect(test.frame).toContain('输入消息');
    } finally { test.close(); }
  });
  it.each([false, true])('copies the real App draft and status without interrupting, interactive=%s', async interactive => {
    clipboard.copy.mockClear();
    clipboard.copy.mockResolvedValue('native');
    const test = await harness(43);
    try {
      if (interactive) {
        test.update({ reason: 'interactive_input_request', content: 'Synthetic confirmation',
          metadata: { inputType: 'confirmation', isPassword: false } });
        await pause();
        expect(test.frame).toContain('需要你输入');
      }
      test.keyboard('paste', { sequence: 'Draft 中文 input', insertable: true });
      await pause();
      await test.selectText('中文', 4);
      expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('中文');
      test.keyboard('c', { ctrl: true });
      await pause();
      expect(test.frame).toContain('Draft 中文 input');
      expect(test.app.getSelection().isCollapsed).toBe(true);

      // The model also appears in the non-selectable agent navigation below input.
      await test.selectText('synthetic  │', 9);
      expect(clipboard.copy.mock.calls.at(-1)?.[0]).toBe('synthetic');
      test.keyboard('c', { ctrl: true });
      await pause();
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
      expect(test.frame).not.toContain('再按 Ctrl+C 退出');
      if (interactive) expect(test.frame).toContain('需要你输入');
      test.keyboard('return');
      await pause();
      expect(test.sent).toHaveBeenCalledWith(expect.objectContaining({
        method: 'agent/execute', params: {
          prompt: 'Draft 中文 input', ...(interactive ? { historyObservation: false } : {}),
        },
      }));
    } finally { test.close(); }
  });

  it.each([20, 24, 43])('renders restored history and recovers from a runtime error at %i rows', async rows => {
    const test = await harness(rows);
    try {
      test.adapter.emit('ui:loadHistory', { messages: [
        { role: 'user', content: 'Restored question' },
        { role: 'agent', content: 'Reasoning body', subtype: 'thinking' },
        { role: 'agent', content: 'Read the file `src/first.ts`', subtype: 'tool_use' },
        { role: 'agent', content: 'Read the file `src/second.ts`', subtype: 'tool_use' },
        { role: 'agent', content: 'Restored answer', subtype: 'answer' },
      ] });
      await pause();
      key('end', { ctrl: true }); await pause();
      expect(test.screen.display()).toContain('Restored answer');
      expect(test.frame).toContain('Read 2 files');
      expect(test.frame).toContain('● Reasoning body');
      test.lifecycle({ type: 'task_start', category: 'slash_command', command: '/synthetic', task_id: 'error-command' });
      test.lifecycle({ type: 'task_error', command: '/synthetic', error: 'Recoverable command error',
        error_type: 'synthetic' });
      await pause();
      expect(test.frame).toContain('Recoverable command error');
      expect(test.frame).toContain('输入消息');
      expect(test.frame).not.toContain('启动失败');
      key('paste', { sequence: 'Continue after error', insertable: true }); await pause();
      key('return'); await pause();
      expect(test.sent).toHaveBeenCalledWith(expect.objectContaining({
        method: 'agent/execute', params: { prompt: 'Continue after error' },
      }));
      expect(test.frame.split('\n').length).toBeLessThanOrEqual(rows - 1);
    } finally { test.close(); }
  });

  it('updates a long answer and an unfinished code block before the stream finishes', async () => {
    const test = await harness(24);
    try {
      test.lifecycle({ type: 'processing_started', animation_control: 'start' });
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'long-answer' });
      test.lifecycle({ type: 'content_delta', delta: 'Intro\n', is_final: false, stream_start_id: 'long-answer' });
      const longContent = Array.from({ length: 70 }, (_, index) => `line ${index + 1}`).join('\n');
      test.lifecycle({ type: 'content_delta', delta: longContent, is_final: false, stream_start_id: 'long-answer' });
      await pause();
      key('end', { ctrl: true }); await pause();
      expect(test.frame).toContain('line 70');
      test.lifecycle({ type: 'content_delta', delta: '\n```ts\nconst streamingCode = true;\n',
        is_final: false, stream_start_id: 'long-answer' });
      await pause();
      expect(test.screen.display()).toContain('streamingCode');
      expect(test.frame).toContain('可输入下一条消息');
      expect(test.frame.split('\n').length).toBeLessThanOrEqual(23);
      test.lifecycle({ type: 'content_delta', delta: '', is_final: true, stream_end: true, stream_start_id: 'long-answer' });
      test.lifecycle({ type: 'message_end', message_id: 'long-answer', message_type: 'answer' });
      test.lifecycle({ type: 'input_ready', animation_control: 'stop' });
      await pause();
      expect(test.frame).toContain('streamingCode');
      expect(test.frame).toContain('输入消息');
    } finally { test.close(); }
  });

  it('finishes Thought on message_end and keeps two consecutive reasoning streams separate', async () => {
    const test = await harness(43);
    try {
      test.lifecycle({ type: 'processing_started', animation_control: 'start' });
      test.lifecycle({ type: 'message_start', message_type: 'thinking', message_id: 'reasoning-first' });
      test.lifecycle({ type: 'content_delta', delta: 'First reasoning', is_final: false,
        stream_start_id: 'reasoning-first' });
      test.lifecycle({ type: 'content_delta', delta: ' last token.', is_final: false,
        stream_start_id: 'reasoning-first' });
      // Python ends reasoning without a final content_delta before starting its answer.
      test.lifecycle({ type: 'message_end', message_type: 'thinking', message_id: 'reasoning-first' });
      await pause();
      expect(test.frame).toContain('● First reasoning');
      expect(test.messages.filter(message => message.metadata?.subtype === 'thinking'))
        .toMatchObject([{ content: 'First reasoning last token.', metadata: { streamEnd: true, isStreaming: false } }]);

      test.lifecycle({ type: 'message_start', message_type: 'thinking', message_id: 'reasoning-second' });
      test.lifecycle({ type: 'content_delta', delta: 'Second reasoning.', is_final: false,
        stream_start_id: 'reasoning-second' });
      test.lifecycle({ type: 'message_end', message_type: 'thinking', message_id: 'reasoning-second' });
      await pause();
      expect(test.messages.filter(message => message.metadata?.subtype === 'thinking').map(message => message.content))
        .toEqual(['First reasoning last token.', 'Second reasoning.']);
    } finally { test.close(); }
  });

  it.each([false, true])('retains the last answer delta exactly once with message_end=%s', async messageEnd => {
    const test = await harness();
    try {
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'final-answer' });
      test.lifecycle({ type: 'content_delta', delta: 'First part. ', is_final: false,
        stream_start_id: 'final-answer' });
      test.lifecycle({ type: 'content_delta', delta: 'Final token.', is_final: true, stream_end: true,
        stream_start_id: 'final-answer' });
      if (messageEnd) test.lifecycle({ type: 'message_end', message_type: 'answer', message_id: 'final-answer' });
      test.lifecycle({ type: 'input_ready', animation_control: 'stop' });
      await pause();
      const answers = test.messages.filter(message => message.metadata?.subtype === 'answer');
      expect(answers).toHaveLength(1);
      expect(answers[0]).toMatchObject({
        content: 'First part. Final token.', metadata: { streamEnd: true, isStreaming: false },
      });
    } finally { test.close(); }
  });

  it('accepts an empty final delta and a complete answer contained in its first delta', async () => {
    const test = await harness();
    try {
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'empty-final' });
      test.lifecycle({ type: 'content_delta', delta: 'Complete body.', is_final: false,
        stream_start_id: 'empty-final' });
      test.lifecycle({ type: 'content_delta', delta: '', is_final: true, stream_end: true,
        stream_start_id: 'empty-final' });
      await pause();
      expect(test.messages.filter(message => message.metadata?.subtype === 'answer'))
        .toMatchObject([{ content: 'Complete body.', metadata: { streamEnd: true, isStreaming: false } }]);
      test.lifecycle({ type: 'message_end', message_type: 'answer', message_id: 'empty-final' });
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'one-shot-answer' });
      test.lifecycle({ type: 'content_delta', delta: 'Second complete answer.', is_final: true, stream_end: true,
        stream_start_id: 'one-shot-answer' });
      test.lifecycle({ type: 'message_end', message_type: 'answer', message_id: 'one-shot-answer' });
      await pause();
      expect(test.messages.filter(message => message.metadata?.subtype === 'answer').map(message => message.content))
        .toEqual(['Complete body.', 'Second complete answer.']);
    } finally { test.close(); }
  });

  it('ignores a delayed end for an older answer while the next answer is streaming', async () => {
    const test = await harness();
    try {
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'older-answer' });
      test.lifecycle({ type: 'content_delta', delta: 'Older answer.', is_final: false,
        stream_start_id: 'older-answer' });
      test.lifecycle({ type: 'message_end', message_type: 'answer', message_id: 'older-answer' });
      test.lifecycle({ type: 'message_start', message_type: 'answer', message_id: 'new-answer' });
      test.lifecycle({ type: 'content_delta', delta: 'New', is_final: false, stream_start_id: 'new-answer' });
      test.adapter.emit('stream:end', {
        messageId: 'older-answer', messageType: 'answer', totalContent: 'Older answer.',
      });
      test.lifecycle({ type: 'content_delta', delta: ' answer.', is_final: false, stream_start_id: 'new-answer' });
      await pause();
      const answers = test.messages.filter(message => message.metadata?.subtype === 'answer');
      expect(answers).toHaveLength(2);
      expect(answers[0]).toMatchObject({ content: 'Older answer.', metadata: { streamEnd: true } });
      expect(answers[1]).toMatchObject({ content: 'New answer.', metadata: { streamEnd: false, isStreaming: true } });
      test.lifecycle({ type: 'message_end', message_type: 'answer', message_id: 'new-answer' });
      await pause();
      expect(test.messages.filter(message => message.metadata?.subtype === 'answer')[1].metadata)
        .toMatchObject({ streamEnd: true, isStreaming: false });
    } finally { test.close(); }
  });

  it('preserves a legacy final snapshot without appending the whole response twice', async () => {
    const test = await harness();
    try {
      test.update({ reason: 'message_chunk', content: 'Legacy complete response.',
        metadata: { chunkType: 'answer', isStreaming: true, streamEnd: false } });
      test.update({ reason: 'message_chunk', content: 'Legacy complete response.',
        metadata: { chunkType: 'answer', isStreaming: false, streamEnd: true } });
      await pause();
      expect(test.messages.filter(message => message.metadata?.subtype === 'answer'))
        .toMatchObject([{ content: 'Legacy complete response.', metadata: { streamEnd: true, isStreaming: false } }]);
    } finally { test.close(); }
  });

  it('appends each ACP history batch once through the real App', async () => {
    const test = await harness(43);
    try {
      test.adapter.emit('ui:appendHistory', { messages: [
        { role: 'user', content: 'Appended question' },
        { role: 'agent', content: 'Appended answer', subtype: 'answer' },
      ] });
      await pause();
      expect(test.messages.map(message => message.content)).toEqual(['Appended question', 'Appended answer']);
    } finally { test.close(); }
  });

  it('expires the exit shortcut without leaving an active shortcut hint in history', async () => {
    const test = await harness();
    try {
      test.lifecycle({ type: 'processing_started', animation_control: 'start' });
      await pause();
      key('c', { ctrl: true, sequence: '\x03' });
      await pause();
      expect(test.frame).toContain('已停止 · 再按 Ctrl+C 退出');
      expect(test.messages.filter(message => message.type === 'system').map(message => message.content))
        .toEqual(['Execution interrupted']);
      await pause(1100);
      expect(test.frame).not.toContain('再按 Ctrl+C 退出');
      expect(test.onExit).not.toHaveBeenCalled();
    } finally { test.close(); }
  });

  it('stops once and exits on the second press even when pending input is restored', async () => {
    const test = await harness();
    try {
      key('paste', { sequence: 'Unanswered prompt', insertable: true }); await pause();
      key('return'); await pause();
      test.lifecycle({ type: 'processing_started', animation_control: 'start' });
      await pause();
      key('c', { ctrl: true, sequence: '\x03' }); await pause();
      expect(test.interrupt).toHaveBeenCalledOnce();
      expect(test.onExit).not.toHaveBeenCalled();
      expect(test.frame).toContain('已停止 · 再按 Ctrl+C 退出');
      key('c', { ctrl: true, sequence: '\x03' }); await pause();
      expect(test.onExit).toHaveBeenCalledWith('synthetic-three-pane-acp');
      expect(test.interrupt).toHaveBeenCalledOnce();
    } finally { test.close(); }
  });

  it('lets an ACP model picker close without stopping or arming process exit', async () => {
    const test = await harness();
    try {
      test.adapter.emit('ui:showModelSelector', { models: ['synthetic'], currentModel: 'synthetic' });
      await pause();
      expect(test.frame).toContain('切换模型');
      key('c', { ctrl: true }); await pause();
      expect(test.frame).toContain('输入消息');
      expect(test.frame).not.toContain('再按 Ctrl+C 退出');
      expect(test.interrupt).not.toHaveBeenCalled();
      expect(test.onExit).not.toHaveBeenCalled();
    } finally { test.close(); }
  });
});