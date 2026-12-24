import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import stringWidth from 'string-width';
import { describe, expect, it, vi } from 'vitest';
import { ManagedAgentBar } from '../src/components/SubAgent/ManagedAgentBar.js';
import { agentCaption, agentLabel, agentPath, compareAgentOrder } from '../src/utils/agentHierarchy.js';
import type { ManagedAgentView } from '../src/hooks/useManagedAgents.js';
import type { Key } from '../src/hooks/useKeypress.js';
import { setUiLanguage } from '../src/i18n/index.js';

const handlers = new Set<(key: Key) => void>();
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
function view(id: string, parentId: string | null, title: string): ManagedAgentView {
  return { agent_id: id, rootId: 'root', parentId, title, status: 'running', model: 'gpt-5',
    controlMode: 'parent', entries: [], sequence: 1, turn_id: 1 };
}

describe('agent hierarchy boundaries', () => {
  it('clips wide and combining characters by terminal cells and strips control characters', () => {
    expect(stringWidth(agentLabel('父代理 / 负责数据库存储', 9))).toBeLessThanOrEqual(9);
    expect(agentLabel('e\u0301'.repeat(10), 4)).toBe('e\u0301'.repeat(3) + '…');
    expect(agentLabel('A\nB\x1bC', 20)).toBe('A B C');
    expect(agentLabel('Agent', 0)).toBe('');
  });

  it('keeps identities separate for duplicate titles and bounds malformed cycles', () => {
    const agents = [view('root', null, 'Same'), view('a', 'root', 'Same'), view('b', 'a', 'Same')];
    expect(agentPath(agents, 'b').map(agent => agent.agent_id)).toEqual(['root', 'a', 'b']);
    expect(agentPath([view('a', 'b', 'A'), view('b', 'a', 'B')], 'a')).toHaveLength(2);
  });

  it('orders hierarchy numbers numerically and shows names separately from task text', () => {
    const nodes = ['10', '2', '1.2', '1.1', '1'].map((number, index) => ({
      ...view(`random-${index}`, 'root', 'A long instruction that belongs in conversation history'),
      number, displayName: 'Backend',
    }));
    expect(nodes.sort(compareAgentOrder).map(node => node.number)).toEqual(['1', '1.1', '1.2', '2', '10']);
    expect(agentCaption(nodes[0])).toBe('1 Backend');
    expect(agentCaption({ ...nodes[0], number: '1', displayName: '1 1 Alpha' })).toBe('1 Alpha');
    expect(agentCaption({ ...nodes[0], number: '1.1', displayName: '1.1 Probe' })).toBe('1.1 Probe');
  });

  it.each([40, 80, 110])('bounds long paths and wide peer names to two rows at %i columns', async width => {
    setUiLanguage('en');
    const agents = [view('root', null, 'Main agent'), view('parent', 'root', 'Parent with a long title'),
      ...Array.from({ length: 64 }, (_, index) =>
        ({ ...view(`child-${index}`, 'parent', `代理 ${index}`),
          displayName: `代理 ${index} ${'wide title '.repeat(8)}` }))];
    const current = agents[agents.length - 1];
    const stdout = Object.assign(new PassThrough(), { rows: 24, columns: width });
    let frame = '';
    const app = render(<ManagedAgentBar current={current} agents={agents} width={width}
      onSelect={vi.fn()} onRetry={vi.fn()} onBrowse={vi.fn()} />, {
      stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('代理 63'));
      expect(frame.split('\n')).toHaveLength(3);
      expect(frame.split('\n').every(line => stringWidth(line) <= width)).toBe(true);
      for (const label of ['Topology', 'Stop turn', '⋯', 'Take over', 'Hand back', 'Close subtree']) {
        expect(frame).not.toContain(label);
      }
      expect(frame).toContain(width < 50 ? '⌄' : 'Browse');
    } finally { app.unmount(); app.cleanup(); setUiLanguage('zh-CN'); }
  });

  it('does not select a replacement peer when the roster changes during a mouse press', async () => {
    const root = view('root', null, 'Main');
    const a = view('a', 'root', 'Agent A');
    const b = view('b', 'root', 'Agent B');
    // An earlier legacy identity can arrive in a later roster snapshot.
    const replacement = view('0', 'root', 'Agent C');
    const select = vi.fn();
    let frame = '';
    const props = { current: root, width: 80, onSelect: select, onRetry: vi.fn(), onBrowse: vi.fn() };
    const app = render(<ManagedAgentBar {...props} agents={[root, a, b]} />, {
      stdout: Object.assign(new PassThrough(), { rows: 24, columns: 80 }),
      stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    try {
      await vi.waitFor(() => expect(frame).toContain('Agent A'));
      const lines = frame.split('\n');
      const row = lines.findIndex(line => line.includes('Agent A'));
      const column = lines[row].indexOf('Agent A') + 1;
      const event = (name: string, suffix: string) => {
        const key: Key = { name, sequence: `\x1b[<0;${column};${row + 1}${suffix}`,
          ctrl: false, cmd: false, alt: false, shift: false, insertable: false };
        [...handlers].forEach(handler => handler(key));
      };
      event('mouseclick', 'M');
      app.rerender(<ManagedAgentBar {...props} agents={[root, replacement, a, b]} />);
      await vi.waitFor(() => expect(frame).toContain('Agent C'));
      event('mouserelease', 'm');
      expect(select).not.toHaveBeenCalled();
    } finally { app.unmount(); app.cleanup(); }
  });
});