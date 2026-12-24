import './helpers/chineseLocale.js';
import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { describe, expect, it, vi } from 'vitest';
import { MainLayout } from '../src/components/layouts/MainLayout.js';
import { AppProvider } from '../src/store/context.js';
import { TerminalScreen } from './helpers/terminalScreen.js';
import { InputStatusBar, fitStatusSegments } from '../src/components/Input/InputStatusBar.js';
import { managedAgentMessages, type ManagedAgentView } from '../src/hooks/useManagedAgents.js';
import type { CacheStatusData } from '../src/hooks/useAcp/types.js';
import stringWidth from 'string-width';

const dimensions = { rows: 24, columns: 80 };
vi.mock('../src/hooks/useTerminalSize.js', () => ({ useTerminalSize: () => dimensions }));
vi.mock('../src/hooks/useKeypress.js', () => ({ useKeypress: () => {} }));
vi.mock('node:child_process', async original => ({
  ...await original<typeof import('node:child_process')>(),
  execSync: () => 'feature/synthetic-agent-control',
}));

const cost = {
  accumulated_input: 23000, accumulated_output: 450,
  accumulated_cache_read: 0, accumulated_cache_write: 0,
  accumulated_input_cost: .29, accumulated_output_cost: .01,
  accumulated_cache_write_cost: 0, accumulated_cache_read_cost: 0,
  accumulated_total_cost: .3, accumulated_hit_rate: 0, cost_time_seconds: 7.3,
} as CacheStatusData;
const root: ManagedAgentView = {
  agent_id: 'root', rootId: 'root', parentId: null, title: 'Main',
  controlMode: 'parent', status: 'idle', entries: [], sequence: 1, turn_id: 0,
};
const child = { ...root, agent_id: 'sa_a', parentId: 'root', number: '1', displayName: 'Backend',
  title: 'Long instruction text for backend analysis', model: 'sample-model', status: 'running' };

describe('agent management and full status layout', () => {
  it.each([[20, 40], [24, 80], [43, 110]])(
    'keeps the input and status bar in place through every connection frame at %i×%i',
    async (rows, columns) => {
      Object.assign(dimensions, { rows, columns });
      const frames: string[] = [];
      const props = {
        demoPresentation: true, fullStatusBar: true, isReady: true,
        sessionId: 'root', model: 'sample-model', quotaUsage: '82.00%',
        managedAgents: [root, child], messages: [], onSendMessage: vi.fn(),
      };
      const view = (status?: 'connecting' | 'unconfirmed' | 'connected') =>
        <AppProvider><MainLayout {...props} focusedAgentId={status ? child.agent_id : null}
          agentConnection={status ? { agentId: child.agent_id, status } : null} /></AppProvider>;
      const app = render(view(), {
        stdout: Object.assign(new PassThrough(), dimensions), stdin: new PassThrough(),
        patchConsole: false, exitOnCtrlC: false, maxFps: 0,
        onRender: ({ output }) => { frames.push(output.replace(/\x1b\[[0-9;]*m/g, '')); },
      });
      try {
        await vi.waitFor(() => expect(frames.at(-1)).toContain('Balance: 82.00%'));
        const baseline = frames.at(-1)!.split('\n');
        const statusRow = baseline.findIndex(line => line.includes('Balance: 82.00%'));
        const borderRows = baseline.flatMap((line, index) => line.includes('─'.repeat(10)) ? [index] : []);
        frames.length = 0;
        for (const status of ['connecting', 'unconfirmed', 'connected', undefined] as const) {
          app.rerender(view(status));
          await new Promise(resolve => setTimeout(resolve, 80));
        }
        expect(frames.length).toBeGreaterThan(0);
        for (const frame of frames) {
          const lines = frame.split('\n');
          expect(lines.findIndex(line => line.includes('Balance: 82.00%')), frame).toBe(statusRow);
          expect(lines.flatMap((line, index) => line.includes('─'.repeat(10)) ? [index] : []), frame).toEqual(borderRows);
          expect(frame).toContain('输入消息');
          expect(lines.length).toBeLessThanOrEqual(rows - 1);
        }
      } finally { app.unmount(); app.cleanup(); }
    },
  );

  it('renders the child tool call without an additional raw-result box', async () => {
    Object.assign(dimensions, { rows: 24, columns: 80 });
    let frame = '';
    const snapshot: ManagedAgentView = { ...child, entries: [
      { kind: 'tool_call', text: '`ls -la` executed successfully!' },
      { kind: 'tool_output', text: "(0, 'DUPLICATE_RAW_RESULT\\nfile.txt')" },
      { kind: 'message', text: 'Finished inspecting files' },
    ] };
    const app = render(<AppProvider><MainLayout
      workingDir="/synthetic/project" sessionId="root" isReady
      managedAgents={[root, snapshot]} focusedAgentId={snapshot.agent_id}
      messages={managedAgentMessages(snapshot)} onSendMessage={vi.fn()}
    /></AppProvider>, {
      stdout: Object.assign(new PassThrough(), dimensions), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('Finished inspecting files'));
      expect(frame).toContain('ls -la');
      expect(frame).not.toContain('DUPLICATE_RAW_RESULT');
    } finally { app.unmount(); app.cleanup(); }
  });

  it.each(['connecting', 'unconfirmed'] as const)(
    'keeps received history visible and hides controls while %s', async status => {
      Object.assign(dimensions, { rows: 24, columns: 80 });
      let frame = '';
      const app = render(<AppProvider><MainLayout
        workingDir="/synthetic/project" sessionId="root" isReady
        managedAgents={[root, child]} focusedAgentId={child.agent_id}
        agentConnection={{ agentId: child.agent_id, status }}
        messages={[{ id: 'progress', type: 'agent', author: 'Backend',
          timestamp: '2026-01-01T00:00:00Z', content: 'Received child progress' }]}
        onSendMessage={vi.fn()} onSelectManagedAgent={async () => {}}
      /></AppProvider>, {
        stdout: Object.assign(new PassThrough(), dimensions), stdin: new PassThrough(),
        patchConsole: false, exitOnCtrlC: false, maxFps: 0,
        onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
      });
      try {
        await vi.waitFor(() => expect(frame).toContain('Received child progress'));
        expect(frame).not.toContain('停止本轮');
        expect(frame).toContain(status === 'connecting' ? '正在连接' : '连接未确认');
        if (status === 'unconfirmed') expect(frame).toContain('重试连接');
        expect(frame.split('\n').length).toBeLessThanOrEqual(dimensions.rows - 1);
      } finally { app.unmount(); app.cleanup(); }
    },
  );

  it.each([
    [20, 40, 'connecting'], [24, 80, 'connecting'], [43, 110, 'connecting'],
    [20, 40, 'unconfirmed'], [24, 80, 'unconfirmed'], [43, 110, 'unconfirmed'],
  ] as const)(
    'shows the %s×%s %s connection tip once above the input, aligned right',
    async (rows, columns, status) => {
      Object.assign(dimensions, { rows, columns });
      const stdout = Object.assign(new PassThrough(), dimensions);
      const screen = new TerminalScreen(rows, columns);
      stdout.on('data', chunk => screen.feed(chunk.toString()));
      let frame = '';
      const props = {
        demoPresentation: true, sessionId: 'root', isReady: true,
        managedAgents: [root, child], focusedAgentId: child.agent_id,
        messages: [{ id: 'progress', type: 'agent' as const, author: 'Backend',
          timestamp: '', content: 'Received child progress' }],
        onSendMessage: vi.fn(),
      };
      const view = (connectionStatus: 'connecting' | 'unconfirmed' | 'connected') =>
        <AppProvider><MainLayout {...props}
          agentConnection={{ agentId: child.agent_id, status: connectionStatus }} /></AppProvider>;
      const app = render(view(status), {
        stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
        onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
      });
      const prefix = status === 'connecting' ? '正在连接，' : '连接未确认，';
      try {
        await vi.waitFor(() => expect(frame).toContain(prefix));
        const lines = frame.split('\n');
        const tipRow = lines.findIndex(line => line.includes(prefix));
        expect(frame.split(prefix)).toHaveLength(2);
        expect(lines[tipRow + 1]).toContain('─');
        const tipLine = lines[tipRow];
        expect(stringWidth(tipLine)).toBeLessThanOrEqual(columns);
        if (columns >= 80) {
          expect(stringWidth(tipLine.slice(0, tipLine.indexOf(prefix)))).toBeGreaterThan(0);
          expect(stringWidth(tipLine.trimEnd())).toBe(columns - 1);
        }
        expect(tipRow).toBeLessThan(lines.findLastIndex(line => line.includes('1 Backend')));
        expect(screen.display()).toContain(prefix);
        expect(lines.length).toBeLessThanOrEqual(rows - 1);
        app.rerender(view('connected'));
        await vi.waitFor(() => expect(frame).not.toContain(prefix));
        expect(frame).toContain('Received child progress');
        expect(frame.split('\n').length).toBeLessThanOrEqual(rows - 1);
      } finally { app.unmount(); app.cleanup(); }
    },
  );

  it('shows operation errors in the shared tip row without moving the input or navigation', async () => {
    Object.assign(dimensions, { rows: 24, columns: 80 });
    let frame = '';
    const props = {
      demoPresentation: true, fullStatusBar: true, sessionId: 'root', isReady: true,
      managedAgents: [root, child], focusedAgentId: child.agent_id,
      messages: [], onSendMessage: vi.fn(),
    };
    const view = (notice?: string) => <AppProvider><MainLayout {...props} agentNotice={notice} /></AppProvider>;
    const app = render(view(), {
      stdout: Object.assign(new PassThrough(), dimensions), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('1 Backend'));
      const navigationRow = frame.split('\n').findLastIndex(line => line.includes('1 Backend'));
      app.rerender(view('Synthetic agent operation failed'));
      await vi.waitFor(() => expect(frame).toContain('Synthetic agent operation failed'));
      const lines = frame.split('\n');
      const tipRow = lines.findIndex(line => line.includes('Synthetic agent operation failed'));
      expect(frame.split('Synthetic agent operation failed')).toHaveLength(2);
      expect(lines[tipRow + 1]).toContain('─');
      expect(lines.findLastIndex(line => line.includes('1 Backend'))).toBe(navigationRow);
      expect(stringWidth(lines[tipRow].trimEnd())).toBe(79);
      app.rerender(view());
      await vi.waitFor(() => expect(frame).not.toContain('Synthetic agent operation failed'));
      app.rerender(view('Agent request failed\n' + '连接错误'.repeat(40)));
      await vi.waitFor(() => expect(frame).toContain('Agent request failed'));
      expect(frame.split('\n').findLastIndex(line => line.includes('1 Backend'))).toBe(navigationRow);
      expect(frame.split('\n').length).toBeLessThanOrEqual(dimensions.rows - 1);
      expect(frame.split('\n').find(line => line.includes('Agent request failed'))).toContain('连接错误');
    } finally { app.unmount(); app.cleanup(); }
  });

  it('preserves balance while shortening a wide model and accounts for separators', () => {
    const text = fitStatusSegments([
      { key: 'model', text: '中文模型名称'.repeat(12), group: 1 },
      { key: 'balance', text: 'Balance: 82.00%', group: 1 },
    ], 38);
    expect(text).toContain('Balance: 82.00%');
    expect(stringWidth(text)).toBeLessThanOrEqual(38);
  });

  it.each([[20, 40], [24, 80], [30, 140], [43, 110]])(
    'keeps full status on one row and removes duplicate managed records at %i×%i', async (rows, columns) => {
      Object.assign(dimensions, { rows, columns });
      const stdout = Object.assign(new PassThrough(), dimensions);
      const screen = new TerminalScreen(rows, columns);
      let frame = '', largest = 0;
      stdout.on('data', chunk => screen.feed(chunk.toString()));
      const props = {
        demoPresentation: true, fullStatusBar: true, workingDir: '/synthetic/project/' + 'nested/'.repeat(8),
        sessionId: 'root', model: 'sample-model-with-long-name', reasoningEffort: 'medium',
        quotaUsage: '82.00%', cacheStatus: cost, managedAgents: [root, child],
        subAgentItems: [{ id: 'sa_a', title: 'DUPLICATE_LEGACY_RECORD', status: 'running' as const }],
        messages: [], onSendMessage: () => {}, onSelectManagedAgent: async () => {},
      };
      const view = (loading: boolean) => <AppProvider><MainLayout {...props} loading={loading} /></AppProvider>;
      const app = render(view(false), {
        stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
        onRender: ({ output }) => {
          frame = output.replace(/\x1b\[[0-9;]*m/g, '');
          largest = Math.max(largest, frame.split('\n').length);
        },
      });
      try {
        for (const loading of [false, true, false]) {
          app.rerender(view(loading));
          await new Promise(resolve => setTimeout(resolve, 80));
          expect(frame).not.toContain('DUPLICATE_LEGACY_RECORD');
          expect(frame).toContain('1 Backend');
          expect(largest).toBeLessThanOrEqual(rows - 1);
          const lines = frame.split('\n');
          const status = lines.findIndex(line => line.includes('Balance: 82.00%'));
          const path = lines.findLastIndex(line => line.trim().startsWith('Main'));
          expect(status).toBeGreaterThanOrEqual(0);
          expect(path).toBe(status + 1);
          expect(screen.display()).not.toContain('DUPLICATE_LEGACY_RECORD');
          expect(screen.display()).toContain('1 Backend');
        }
      } finally { app.unmount(); app.cleanup(); }
    },
  );

  it('bounds left and right status text without adding rows', async () => {
    let frame = '';
    const app = render(<InputStatusBar width={40} right={'上下文'.repeat(20)}
      segments={[{ key: 'model', text: 'model'.repeat(12), group: 1 },
        { key: 'balance', text: 'Balance: 82.00%', group: 1 }]} />, {
      stdout: Object.assign(new PassThrough(), { columns: 40, rows: 24 }), stdin: new PassThrough(),
      patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('Balance: 82.00%'));
      expect(frame.split('\n')).toHaveLength(1);
      expect(stringWidth(frame)).toBeLessThanOrEqual(40);
    } finally { app.unmount(); app.cleanup(); }
  });
});