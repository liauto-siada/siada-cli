import './helpers/chineseLocale.js';
import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { describe, expect, it, vi } from 'vitest';
import { MainLayout } from '../src/components/layouts/MainLayout.js';
import { NoAltScreenContext } from '../src/contexts/TerminalModeContext.js';
import { AppProvider } from '../src/store/context.js';
import { TerminalScreen } from './helpers/terminalScreen.js';
import { setActiveTheme } from '../src/themes/index.js';
import type { Message } from '../src/types/index.js';
import type { Key } from '../src/hooks/useKeypress.js';

const handlers = vi.hoisted(() => new Set<(key: Key) => void>());
vi.mock('../src/contexts/KeypressContext.js', async importOriginal => ({
  ...await importOriginal<typeof import('../src/contexts/KeypressContext.js')>(),
  useKeypressContext: () => ({
    subscribe: (handler: (key: Key) => void) => handlers.add(handler),
    unsubscribe: (handler: (key: Key) => void) => handlers.delete(handler),
  }),
}));
const pause = () => new Promise(resolve => setTimeout(resolve, 80));
function key(name: string, extra: Partial<Key> = {}) {
  const event: Key = { name, sequence: '', insertable: false,
    ctrl: false, alt: false, cmd: false, shift: false, ...extra };
  [...handlers].forEach(handler => handler(event));
}
const msg = (id: string, content: string, type: Message['type'] = 'agent',
  subtype = 'answer'): Message => ({
  id, content, type, author: 'Synthetic', timestamp: '2026-01-01T00:00:00Z',
  metadata: { subtype, streamEnd: true },
});
const history = [msg('u1', 'QUESTION_ONE', 'user'), msg('a1', 'ANSWER_ONE'),
  msg('u2', 'QUESTION_TWO', 'user'), msg('a2', 'ANSWER_TWO')];
function mount(messages: Message[] = history, native = true, rows = 24,
  overrides: Record<string, unknown> = {}) {
  const stdout = Object.assign(new PassThrough(), { rows, columns: 80, isTTY: true });
  const stdin = Object.assign(new PassThrough(), { isTTY: true, setRawMode() {}, ref() {}, unref() {} });
  const screen = new TerminalScreen(rows, 80);
  const writes: string[] = [];
  stdout.on('data', chunk => { writes.push(String(chunk)); screen.feed(String(chunk)); });
  let frame = '';
  const send = vi.fn();
  const stop = vi.fn();
  const view = (next = messages, changes: Record<string, unknown> = {}) =>
    <NoAltScreenContext.Provider value={native}><AppProvider>
      <MainLayout version="synthetic" workingDir="." agent="coder" provider="synthetic"
        model="synthetic" demoPresentation fullStatusBar bannerInHistory
        sessionId="first" messages={next} onSendMessage={send} onStopExecution={stop} isCollapsed
        {...overrides} {...changes} />
    </AppProvider></NoAltScreenContext.Provider>;
  const app = render(view(), { stdout, stdin, alternateBuffer: !native,
    incrementalRendering: !native, maxFps: native ? 30 : 60, patchConsole: false, exitOnCtrlC: false,
    onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
  });
  return { app, stdout, screen, writes, send, stop, frame: () => frame,
    update: (next = messages, changes: Record<string, unknown> = {}) => app.rerender(view(next, changes)),
    close: () => { app.unmount(); app.cleanup(); } };
}

describe('native terminal history preserves keyboard and composer behavior', () => {
  it.each([20, 24, 40, 60])('shows a multiline draft without a height feedback loop at %i rows', async rows => {
    const test = mount([], true, rows);
    try {
      await pause();
      key('paste', { sequence: 'DRAFT_FIRST\nDRAFT_SECOND\nDRAFT_THIRD', insertable: true });
      await pause();
      for (const marker of ['DRAFT_FIRST', 'DRAFT_SECOND', 'DRAFT_THIRD']) {
        expect(test.screen.display()).toContain(marker);
      }
      expect(test.frame()).not.toContain('╭');
      expect(test.frame().split('\n').length).toBeLessThan(rows);
      key('return'); await pause();
      expect(test.send).toHaveBeenCalledWith('DRAFT_FIRST\nDRAFT_SECOND\nDRAFT_THIRD', undefined);
      expect(test.writes.join('')).not.toMatch(/\x1b\[(?:2|3)J|\x1bc/);
    } finally { test.close(); }
  });
  it.each([false, true])('keeps Ctrl+Up out of the draft in native=%s', async native => {
    const test = mount([], native);
    try {
      await pause();
      key('paste', { sequence: 'alpha\nomega', insertable: true }); await pause();
      key('up', { ctrl: true }); await pause();
      key('paste', { sequence: 'X', insertable: true }); await pause();
      key('return'); await pause();
      expect(test.send).toHaveBeenCalledWith('alpha\nomegaX', undefined);
    } finally { test.close(); }
  });
  it('opens a complete directory and jumps to a selected turn without losing the draft', async () => {
    const test = mount();
    try {
      await pause();
      key('paste', { sequence: 'PRESERVED_DRAFT', insertable: true }); await pause();
      key('g', { ctrl: true }); await pause();
      expect(test.frame()).toContain('QUESTION_ONE');
      expect(test.frame()).toContain('QUESTION_TWO');
      key('up'); await pause();
      key('return'); await pause();
      expect(test.frame()).toContain('ANSWER_ONE');
      expect(test.frame()).toContain('PRESERVED_DRAFT');
      key('end', { ctrl: true }); await pause();
      key('return'); await pause();
      expect(test.send).toHaveBeenCalledWith('PRESERVED_DRAFT', undefined);
      expect(test.writes.join('')).not.toMatch(/\x1b\[\?(?:1000|1002|1003|1006|1049)h/);
    } finally { test.close(); }
  });
  it('reaches the Banner and old messages with keyboard paging', async () => {
    const messages = [msg('q', 'LONG_QUESTION', 'user'),
      ...Array.from({ length: 50 }, (_, i) => msg(`a${i}`, `OLD_ANSWER_${i}`))];
    const test = mount(messages);
    try {
      await pause(); key('home', { ctrl: true }); await pause();
      expect(test.frame()).toContain('Siada CLI vsynthetic');
      key('pagedown'); await pause();
      expect(test.frame()).toContain('OLD_ANSWER_');
      expect(test.frame()).not.toContain('Siada CLI vsynthetic');
      key('home', { ctrl: true }); await pause();
      expect(test.frame()).toContain('Siada CLI vsynthetic');
      key('escape'); await pause();
      expect(test.frame()).not.toContain('Siada CLI vsynthetic');
    } finally { test.close(); }
  });
  it('jumps between archived turns with Alt arrows', async () => {
    const messages = [msg('q1', 'FIRST_TURN', 'user'),
      msg('a1', Array.from({ length: 40 }, (_, i) => `FIRST_BODY_${i}`).join('\n')),
      msg('q2', 'SECOND_TURN', 'user'),
      msg('a2', Array.from({ length: 40 }, (_, i) => `SECOND_BODY_${i}`).join('\n'))];
    const test = mount(messages);
    try {
      await pause(); key('up', { alt: true }); await pause();
      expect(test.frame()).toContain('FIRST_BODY_');
      expect(test.frame()).not.toContain('SECOND_BODY_39');
      key('down', { alt: true }); await pause();
      expect(test.frame()).toContain('SECOND_BODY_');
      key('end', { ctrl: true }); await pause();
      expect(test.frame()).not.toContain('FIRST_BODY_');
    } finally { test.close(); }
  });
  it('expands previously archived reasoning in a reading region', async () => {
    const thought = [msg('think', 'THINKING: SUMMARY\nHIDDEN_DETAIL', 'agent', 'thinking')];
    const test = mount(thought);
    try {
      await pause();
      expect(test.screen.transcript()).not.toContain('HIDDEN_DETAIL');
      test.update(thought, { isCollapsed: false }); await pause();
      expect(test.frame()).toContain('HIDDEN_DETAIL');
      expect(test.frame()).toContain('Ctrl+End');
      key('escape'); await pause();
      expect(test.frame()).not.toContain('HIDDEN_DETAIL');
    } finally { test.close(); }
  });
  it('pins the current question while the reply is progressively archived', async () => {
    const answer = { ...msg('stream', Array.from({ length: 100 }, (_, i) => `LINE_${i}`).join('\n')),
      metadata: { subtype: 'answer', streamEnd: false, isStreaming: true } };
    const test = mount([msg('u', 'PINNED_QUESTION', 'user'), answer], true, 24, { loading: true });
    try {
      await pause();
      expect(test.frame()).toContain('PINNED_QUESTION');
      expect(test.frame()).toContain('LINE_99');
      expect(test.screen.history()).toContain('LINE_0');
    } finally { test.close(); }
  });
  it('holds native writes during reading and commits the completed tail once after returning', async () => {
    const answer = (content: string, complete = false) => ({
      ...msg('stream', content), metadata: { subtype: 'answer', streamEnd: complete, isStreaming: !complete },
    });
    const initial = Array.from({ length: 50 }, (_, i) => `STREAM_${i}\n`).join('');
    const test = mount([answer(initial)], true, 24, { loading: true });
    try {
      await pause(); key('pageup'); await pause();
      const frozen = test.screen.history();
      test.update([answer(initial + 'COMPLETE_TAIL', true)], { loading: false }); await pause();
      expect(test.screen.history()).toBe(frozen);
      key('escape'); await pause();
      expect(test.stop).not.toHaveBeenCalled();
      expect(test.screen.transcript()).toContain('COMPLETE_TAIL');
      const writes = test.writes.length;
      test.update([answer(initial + 'COMPLETE_TAIL', true)], { loading: false }); await pause();
      expect(test.writes.slice(writes).join('')).not.toContain('COMPLETE_TAIL');
    } finally { test.close(); }
  });
  it('exits reading with Esc without interrupting an active reply', async () => {
    const test = mount(history, true, 24, { loading: true });
    try {
      await pause(); key('pageup'); await pause();
      key('escape'); await pause();
      expect(test.stop).not.toHaveBeenCalled();
    } finally { test.close(); }
  });
  it('restores session A after A to B to A and labels later native output', async () => {
    const test = mount([msg('a', 'SESSION_A')]);
    try {
      await pause();
      test.update([msg('b', 'SESSION_B')], { sessionId: 'second' }); await pause();
      expect(test.frame()).toContain('SESSION_B');
      key('end', { ctrl: true }); await pause();
      expect(test.screen.transcript()).toContain('会话：second');
      test.update([msg('a', 'SESSION_A')]); await pause();
      expect(test.frame()).toContain('SESSION_A');
      key('end', { ctrl: true }); await pause();
      expect(test.screen.transcript()).toContain('会话：first');
    } finally { test.close(); }
  });
  it('repaints current history after a theme change and reflows the reader on resize', async () => {
    const messages = [msg('theme', 'THEME_MARKER 中文 '.repeat(8))];
    const test = mount(messages);
    try {
      await pause();
      setActiveTheme('light'); await pause();
      expect(test.frame()).toContain('THEME_MARKER');
      const before = test.frame();
      test.stdout.columns = 48; test.stdout.emit('resize'); await pause();
      expect(test.frame()).toContain('THEME_MARKER');
      expect(test.frame()).not.toBe(before);
      expect(test.writes.join('')).not.toMatch(/\x1b\[(?:2|3)J|\x1bc/);
    } finally { test.close(); setActiveTheme('dark'); }
  });
  it('opens archived diagrams for keyboard horizontal navigation without moving the draft', async () => {
    const diagram = msg('diagram', '```mermaid\nflowchart LR\n A["START"] --> B["MIDDLE"] --> C["LAST RESULT"]\n```');
    const test = mount([diagram]);
    try {
      await pause();
      test.stdout.columns = 32; test.stdout.emit('resize'); await pause();
      key('paste', { sequence: 'DRAFT', insertable: true }); await pause();
      key('right', { ctrl: true, alt: true }); await pause();
      await vi.waitFor(() => {
        const range = test.frame().split('\n').find(line => line.includes(' / '));
        expect(range).toBeDefined();
        expect(range).not.toContain('1–');
      });
      expect(test.frame()).toContain('DRAFT');
      key('end', { ctrl: true }); await pause();
      key('return'); await pause();
      expect(test.send).toHaveBeenCalledWith('DRAFT', undefined);
    } finally { test.close(); }
  });
  it('retains a tool tree in immutable terminal output', async () => {
    const test = mount([msg('one', 'Read file: a.ts', 'agent', 'tool_use'),
      msg('two', 'Read file: b.ts', 'agent', 'tool_use')]);
    try {
      await pause();
      expect(test.screen.transcript()).toContain('├─');
      expect(test.screen.transcript()).toContain('└─');
      expect(test.screen.transcript()).toContain('a.ts');
      expect(test.screen.transcript()).toContain('b.ts');
    } finally { test.close(); }
  });
});