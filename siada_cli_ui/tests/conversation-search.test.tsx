import './helpers/chineseLocale.js';
import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { describe, expect, it, vi } from 'vitest';
import { AppProvider } from '../src/store/context.js';
import { MainLayout } from '../src/components/layouts/MainLayout.js';
import { KeypressProvider } from '../src/contexts/KeypressContext.js';
import { NoAltScreenContext } from '../src/contexts/TerminalModeContext.js';
import type { Message } from '../src/types/index.js';
import { findConversationHits, indexConversation, searchContextRows } from '../src/utils/conversationSearch.js';

const streams = vi.hoisted(() => ({ input: undefined as unknown }));
vi.mock('../src/services/windowsConsole.js', async importOriginal => ({
  ...await importOriginal<typeof import('../src/services/windowsConsole.js')>(),
  getTerminalInput: () => streams.input,
}));

function message(id: string, content: string, type: Message['type'] = 'agent'): Message {
  return { id, content, type, timestamp: '', author: id, metadata: { streamEnd: true } };
}

describe('conversation search data', () => {
  it('finds literal case-insensitive occurrences in chronological reverse order and keeps highlight offsets', () => {
    const entries = indexConversation([
      message('old', '界İ \x1b[31mA.B\x1b[0m then a.b', 'user'),
      message('new', 'A0B A.B'),
    ]);
    const hits = findConversationHits(entries, ' a.b ');
    expect(hits.map(({ entry, start, end }) => [entry.message.id, start, entry.text.slice(start, end)]))
      .toEqual([['new', 4, 'A.B'], ['old', 12, 'a.b'], ['old', 3, 'A.B']]);
    expect(findConversationHits(entries, '  ')).toEqual([]);
    expect(findConversationHits(entries, '.*')).toEqual([]);
  });

  it('uses the shell text available to the UI and wraps context by terminal cells', () => {
    const shell = { ...message('shell', 'Command'),
      metadata: { subtype: 'shell' as const, shellExecution: {
        command: 'whoami', executing: false, stdout: 'some界界X\r\nsecond', stderr: '',
      } },
    };
    const entries = indexConversation([shell]);
    expect(findConversationHits(entries, '界界')).toHaveLength(1);
    const text = entries[0].text;
    expect(searchContextRows(text, 4).map(row => text.slice(row.start, row.end)))
      .toEqual(['Comm', 'and', 'whoa', 'mi', 'some', '界界', 'X', 'seco', 'nd']);
  });
});

const older = message('Old agent', [
  ...Array.from({ length: 36 }, (_, i) => `older-context-${i}`),
  'BEFORE_OLD',
  'LiTeRaL[甲]',
  'AFTER_OLD',
  ...Array.from({ length: 36 }, (_, i) => `later-context-${i}`),
].join('\n'));
const history = [older, ...Array.from({ length: 35 }, (_, i) => message(`m${i}`, `filler-${i}`)),
  message('New user', 'NEW_CONTEXT literal[甲]', 'user')];

const pause = () => new Promise(resolve => setTimeout(resolve, 85));
const paste = (value: string) => `\x1b[200~${value}\x1b[201~`;

function mount(native = false, overrides = {}) {
  const dimensions = { rows: 22, columns: 54, isTTY: true };
  const stdout = Object.assign(new PassThrough(), dimensions);
  const stdin = Object.assign(new PassThrough(), { isTTY: true, setRawMode() {}, ref() {}, unref() {} });
  streams.input = stdin;
  stdout.resume();
  let frame = '';
  const submit = vi.fn();
  const stop = vi.fn();
  const interrupt = vi.fn();
  const view = (messages = history, changes = {}) => (
    <NoAltScreenContext.Provider value={native}>
      <KeypressProvider><AppProvider>
        <MainLayout workingDir="." sessionId="first" messages={messages} demoPresentation
          isCollapsed loading onSendMessage={submit} onStopExecution={stop} onCtrlC={interrupt}
          {...overrides} {...changes} />
      </AppProvider></KeypressProvider>
    </NoAltScreenContext.Provider>
  );
  const app = render(view(), {
    stdout, stdin, alternateBuffer: !native, incrementalRendering: !native,
    patchConsole: false, exitOnCtrlC: false, maxFps: 0,
    onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
  });
  return {
    submit, stop, interrupt, frame: () => frame,
    key: async (data: string) => { stdin.write(data); await pause(); },
    update: async (messages: Message[], changes = {}) => { app.rerender(view(messages, changes)); await pause(); },
    close: () => { app.unmount(); app.cleanup(); stdin.end(); },
  };
}

describe('Ctrl+F in the Ink conversation', () => {
  it.each([false, true])('reads old results and preserves the draft and cursor (native=%s)', async native => {
    const test = mount(native);
    try {
      await pause();
      await test.key(paste('draft'));
      await test.key('\x1b[D'); // Cursor before the last character.
      await test.key('\x06');
      expect(test.frame()).toContain('搜索当前会话');
      expect(test.frame()).not.toContain('draft');
      await test.key(paste('missing'));
      expect(test.frame()).toContain('没有匹配结果');
      await test.key('\x15'); // Ctrl+U edits the query, not the draft.
      await test.key(paste('literal[甲]'));
      expect(test.frame()).toContain('1/2 · New user');
      expect(test.frame()).toContain('NEW_CONTEXT');
      await test.key('\r');
      expect(test.submit).not.toHaveBeenCalled();
      expect(test.frame()).toContain('2/2 · Old agent');
      expect(test.frame()).toContain('BEFORE_OLD');
      expect(test.frame()).toContain('LiTeRaL[甲]');
      expect(test.frame()).toContain('AFTER_OLD');
      await test.key('\x1b[6~');
      expect(test.frame()).toContain('later-context-');
      expect(test.frame()).not.toContain('BEFORE_OLD');
      await test.key('\x1b[B');
      expect(test.frame()).toContain('1/2 · New user');
      await test.key('\x1b[A');
      await test.update([...history, message('Stream update', 'literal[甲] in newest chunk')]);
      expect(test.frame()).toContain('3/3 · Old agent');
      await test.key('\x03');
      expect(test.frame()).not.toContain('搜索当前会话');
      expect(test.stop).not.toHaveBeenCalled();
      expect(test.interrupt).not.toHaveBeenCalled();
      await test.key('X');
      await test.key('\r');
      expect(test.submit).toHaveBeenCalledWith('drafXt', undefined);
    } finally { test.close(); }
  });

  it('does not steal a modal, closes on session changes, and keeps the turn directory shortcut', async () => {
    const test = mount(false, { demoOverlay: <></> });
    try {
      await pause();
      await test.key('\x06');
      expect(test.frame()).not.toContain('搜索当前会话');
      await test.update(history, { demoOverlay: null });
      await test.key('\x06');
      expect(test.frame()).toContain('搜索当前会话');
      await test.key('\x06');
      expect(test.frame()).not.toContain('搜索当前会话');
      await test.key('\x07');
      expect(test.frame()).toContain('对话目录');
      await test.key('\x1b');
      await test.key('\x06');
      await test.key(paste('literal[甲]'));
      expect(test.frame()).toContain('1/2');
      await test.update([message('new', 'another session')], { sessionId: 'second', demoOverlay: null });
      expect(test.frame()).not.toContain('搜索当前会话');
      await test.key('\x06');
      await test.key(paste('literal[甲]'));
      expect(test.frame()).toContain('没有匹配结果');
      await test.key('\x1b');
      expect(test.frame()).not.toContain('搜索当前会话');
    } finally { test.close(); }
  });
});