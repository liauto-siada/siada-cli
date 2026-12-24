import './helpers/chineseLocale.js';
import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { describe, expect, it, vi } from 'vitest';
import { ManagedAgentBrowser } from '../src/components/SubAgent/ManagedAgentBrowser.js';
import { agentCaption, agentLabel, agentTreeRows } from '../src/utils/agentHierarchy.js';
import type { ManagedAgentView } from '../src/hooks/useManagedAgents.js';
import type { Key } from '../src/hooks/useKeypress.js';
import { TerminalScreen } from './helpers/terminalScreen.js';
import { setUiLanguage } from '../src/i18n/index.js';

const handlers = new Set<(key: Key) => void>();
vi.mock('../src/hooks/useKeypress.js', async () => {
  const React = await import('react');
  return { useKeypress: (handler: (key: Key) => void) => {
    React.useEffect(() => {
      handlers.add(handler); return () => { handlers.delete(handler); };
    }, [handler]);
  }};
});
function node(id: string, parentId: string | null, number: string, name: string): ManagedAgentView {
  return { agent_id: id, rootId: 'root', parentId, number, title: name, displayName: name,
    status: id === 'synthesize' ? 'idle' : 'running', model: 'synthetic',
    controlMode: 'parent', sequence: 1, turn_id: 1, entries: [] };
}
const agents = [node('root', null, '', 'Main'),
  ...['Alpha', 'Beta', 'Gamma'].flatMap((name, index) => [
    node(name, 'root', String(index + 1), name),
    node(name + '-probe', name, `${index + 1}.1`, 'Probe'),
    node(name + '-extend', name, `${index + 1}.2`, 'Extend'),
  ]), node('synthesize', 'root', '4', 'Synthesize')];

describe('full agent topology', () => {
  it('retains every parent-child branch in numeric order', () => {
    expect(agentTreeRows(agents, 'root').map(row => row.agent.number)).toEqual([
      '1', '1.1', '1.2', '2', '2.1', '2.2', '3', '3.1', '3.2', '4',
    ]);
  });

  it.each([80, 110])('shows all root branches and grandchildren at %i columns without changing input focus', async columns => {
    setUiLanguage('en');
    const stdout = Object.assign(new PassThrough(), { rows: 24, columns });
    const screen = new TerminalScreen(24, columns);
    let frame = '';
    stdout.on('data', chunk => screen.feed(chunk.toString()));
    const select = vi.fn();
    const app = render(<ManagedAgentBrowser agents={agents} initialId="root" currentId="Alpha-probe"
      width={columns} height={15} onSelect={select} onClose={vi.fn()} />, {
      stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    const click = async (text: string) => {
      const lines = frame.split('\n'), row = lines.findIndex(line => line.includes(text));
      expect(row, frame).toBeGreaterThanOrEqual(0);
      const column = lines[row].indexOf(text) + 1;
      for (const [name, suffix] of [['mouseclick', 'M'], ['mouserelease', 'm']]) {
        const key: Key = { name, sequence: `\x1b[<0;${column};${row + 1}${suffix}`,
          ctrl: false, cmd: false, alt: false, shift: false, insertable: false };
        [...handlers].forEach(handler => handler(key));
      }
      await new Promise(resolve => setTimeout(resolve, 50));
    };
    try {
      await vi.waitFor(() => expect(frame).toContain('4 Synthesize'));
      expect(frame).not.toContain('Columns');
      expect(frame).not.toContain('User control');
      for (const name of ['1 Alpha', '1.1 Probe', '1.2 Extend', '2 Beta', '2.1 Probe', '2.2 Extend',
        '3 Gamma', '3.1 Probe', '3.2 Extend', '4 Synthesize']) expect(frame).toContain(name);
      expect(frame.split('\n')).toHaveLength(15);
      const treeLines = frame.split('\n').filter(line => /[├└]─/.test(line));
      expect(treeLines).toHaveLength(10);
      expect(treeLines.every(line => (line.match(/[├└]─/g) ?? []).length === 1)).toBe(true);
      expect(treeLines[9]).toContain('└─ ○ 4 Synthesize');
      await click('1.2 Extend');
      expect(select).not.toHaveBeenCalled();
      expect(frame).toContain('Input target: 1.1 Probe');
      await click('Switch to 1.2 Extend');
      expect(select).toHaveBeenCalledWith('Alpha-extend');
      expect(screen.display()).toContain('4 Synthesize');
    } finally { app.unmount(); app.cleanup(); setUiLanguage('zh-CN'); }
  });

  it('does not invent an unregistered future synthesis node', () => {
    expect(agentTreeRows(agents.filter(agent => agent.agent_id !== 'synthesize'), 'root')
      .some(row => row.agent.agent_id === 'synthesize')).toBe(false);
  });

  it.each([20, 24, 30, 43, 50, 60])('keeps the root, selected descendant and footer visible at %i terminal rows', async terminalRows => {
    setUiLanguage('en');
    const columns = 80;
    const height = terminalRows - 1;
    const roster = [node('root', null, '', 'Main'),
      ...Array.from({ length: 70 }, (_, index) =>
        node(`child-${index}`, 'root', String(index + 1), `代理${index}\n${'长标题'.repeat(30)}`))];
    const screen = new TerminalScreen(terminalRows, columns);
    const stdout = Object.assign(new PassThrough(), { rows: terminalRows, columns });
    stdout.on('data', chunk => screen.feed(chunk.toString()));
    let frame = '';
    const app = render(<ManagedAgentBrowser agents={roster} initialId="child-69" currentId="root"
      width={columns} height={height} onSelect={vi.fn()} onClose={vi.fn()} />, {
      stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    const key = (name: string) => [...handlers].forEach(handler => handler({
      name, sequence: '', ctrl: false, cmd: false, alt: false, shift: false, insertable: false,
    }));
    try {
      await vi.waitFor(() => expect(frame).toContain('└─ ● 70 代理69'));
      expect(frame.split('\n')).toHaveLength(height);
      expect(screen.display()).toContain('Browse hierarchy');
      expect(screen.display()).toContain('└─ ● 70 代理69');
      expect(screen.display()).toContain('Switch to');
      key('down');
      await vi.waitFor(() => expect(frame).toContain('Switch to Main'));
      expect(frame).toContain('├─ ● 1 代理0');
      expect(frame).not.toContain('└─ ● 70 代理69');
      expect(frame.split('\n')).toHaveLength(height);
    } finally { app.unmount(); app.cleanup(); setUiLanguage('zh-CN'); }
  });

  it('scrolls by wheel and page keys without changing the input target or confirming a selection', async () => {
    setUiLanguage('en');
    let frame = '';
    const select = vi.fn();
    const app = render(<ManagedAgentBrowser agents={agents} initialId="root" currentId="root"
      width={80} height={8} onSelect={select} onClose={vi.fn()} />, {
      stdout: Object.assign(new PassThrough(), { rows: 20, columns: 80 }),
      stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    const key = (name: string, sequence = '') => [...handlers].forEach(handler => handler({
      name, sequence, ctrl: false, cmd: false, alt: false, shift: false, insertable: false,
    }));
    try {
      await vi.waitFor(() => expect(frame).toContain('1 Alpha'));
      key('wheeldown', '\x1b[<65;5;1M');
      expect(frame).toContain('1 Alpha');
      key('wheeldown', '\x1b[<65;5;5M');
      await vi.waitFor(() => expect(frame).toContain('2 Beta'));
      expect(frame).not.toContain('1 Alpha');
      key('pagedown');
      await vi.waitFor(() => expect(frame).toContain('3 Gamma'));
      key('pagedown');
      await vi.waitFor(() => expect(frame).toContain('4 Synthesize'));
      expect(frame).toContain('Input target: Main');
      expect(frame).toContain('Switch to Main');
      expect(select).not.toHaveBeenCalled();
      key('pageup');
      key('pageup');
      key('wheelup', '\x1b[<64;5;5M');
      await vi.waitFor(() => expect(frame).toContain('1 Alpha'));
      expect(frame.split('\n')).toHaveLength(8);
    } finally { app.unmount(); app.cleanup(); setUiLanguage('zh-CN'); }
  });

  it('scrolls the whole tree vertically in a narrow terminal and keeps browsing separate from input', async () => {
    setUiLanguage('en');
    let frame = '';
    const select = vi.fn();
    const app = render(<ManagedAgentBrowser agents={agents} initialId="root" currentId="root"
      width={40} height={8} onSelect={select} onClose={vi.fn()} />, {
      stdout: Object.assign(new PassThrough(), { rows: 20, columns: 40 }),
      stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
      onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
    });
    const key = (name: string) => [...handlers].forEach(handler => handler({
      name, sequence: '', ctrl: false, cmd: false, alt: false, shift: false, insertable: false,
    }));
    try {
      await vi.waitFor(() => expect(frame).toContain('1 Alpha'));
      for (const { agent } of agentTreeRows(agents, 'root')) {
        key('down');
        await vi.waitFor(() => expect(frame).toContain(`Switch to ${agentLabel(agentCaption(agent), 9)}`));
      }
      expect(frame).toContain('4 Synthesize');
      expect(frame).toContain('Input: Main');
      expect(select).not.toHaveBeenCalled();
      expect(frame.split('\n')).toHaveLength(8);
      key('return');
      expect(select).toHaveBeenCalledWith('synthesize');
    } finally { app.unmount(); app.cleanup(); setUiLanguage('zh-CN'); }
  });
});