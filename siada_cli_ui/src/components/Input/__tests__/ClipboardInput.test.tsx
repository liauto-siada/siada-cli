import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest';
import { createKeypressProcessor, emitKeys, type Key } from '../../../contexts/KeypressContext.js';

const fake = vi.hoisted(() => ({
  key: null as ((key: Key) => void) | null,
  read: vi.fn(),
  copy: vi.fn(),
  execute: vi.fn(),
}));
vi.mock('../../../hooks/useKeypress.js', () => ({
  useKeypress: (handler: (key: Key) => void) => { fake.key = handler; },
}));
vi.mock('../../../utils/clipboard.js', () => ({
  readClipboardContent: fake.read,
  copyClipboardText: fake.copy,
  discardClipboardContent: vi.fn(),
}));
vi.mock('../../../hooks/useCommandCompletion.js', () => ({
  useCommandCompletion: () => ({ suggestions: [], showSuggestions: false, reset: vi.fn() }),
}));
vi.mock('../../../hooks/useShellHistory.js', () => ({
  useShellHistory: () => ({ resetIndex: vi.fn(), addCommand: vi.fn() }),
}));
vi.mock('../../../hooks/useShellCommand.js', () => ({
  useShellCommand: () => ({ execute: fake.execute }),
}));
vi.mock('../../../components/EditorDialog/index.js', () => ({
  EditorDialog: () => null,
  useEditorDialog: () => ({ isOpen: false }),
}));
vi.mock('../../../components/StatusBarDialog/index.js', () => ({
  StatusBarDialog: () => null,
  StatusDialog: () => null,
  useStatusBarDialog: () => ({ isOpen: false, visibleItems: [] }),
  useStatusDialog: () => ({ isOpen: false }),
}));
vi.mock('../../../services/slashCommandService.js', () => ({
  slashCommandService: { getCommands: async () => [] },
}));
vi.mock('../../../utils/logger.js', () => ({
  logger: { info: vi.fn(), debug: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
import { ShortcutTextInput } from '../ShortcutTextInput.js';
import { InputPromptWithWrapUseKPC } from '../InputPromptWithWrapUseKPC.js';
import { AppProvider } from '../../../store/context.js';

let app: ReturnType<typeof render> | undefined;
let output = '';
let frame = '';
const submit = vi.fn();
const interrupt = vi.fn();
const composer = (draftKey = 'root', onTipChange?: (tip: string | null) => void) =>
  <AppProvider><InputPromptWithWrapUseKPC onSubmit={submit} onCtrlC={interrupt} width={80}
    draftKey={draftKey} onTipChange={onTipChange} /></AppProvider>;
function mount(main = false, onTipChange?: (tip: string | null) => void) {
  const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
  stdout.on('data', data => { output += String(data); });
  const content = main
    ? composer('root', onTipChange)
    : <ShortcutTextInput onSubmit={submit} />;
  app = render(content, {
    stdout, stdin: new PassThrough(), patchConsole: false,
    exitOnCtrlC: false, maxFps: 0,
    onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
  });
}
const send = (name: string, sequence = '', ctrl = false) => {
  fake.key!({ name, sequence, ctrl, insertable: !!sequence } as Key);
};
function undo() {
  const parser = emitKeys(fake.key!);
  parser.next();
  parser.next('\x1a');
}
beforeEach(() => {
  vi.resetAllMocks();
  output = '';
  frame = '';
  fake.copy.mockResolvedValue({ status: 'copied', message: '已复制到剪贴板。' });
});
describe('clipboard shortcuts in the main prompt', () => {
  it.each(['Orca', 'iTerm.app'])('routes a batched shell command locally in %s', async terminal => {
    vi.stubEnv('TERM_PROGRAM', terminal);
    vi.stubEnv('TERM', 'xterm-256color');
    vi.stubEnv('TMUX', undefined);
    vi.stubEnv('STY', undefined);
    fake.execute.mockResolvedValue({ stdout: 'hello', stderr: '', exitCode: 0 });
    const processKey = createKeypressProcessor(key => fake.key!(key));
    try {
      mount(true);
      const input = emitKeys(processKey);
      input.next();
      for (const ch of '!echo hello\r\r') input.next(ch);
      await Promise.resolve();
      expect(submit).not.toHaveBeenCalled();
      expect(fake.execute.mock.calls).toEqual([['echo hello']]);
      send('escape');
      for (const ch of 'next prompt\r') input.next(ch);
      expect(submit.mock.calls).toEqual([['next prompt', undefined]]);
      expect(fake.execute).toHaveBeenCalledTimes(1);
    } finally {
      processKey.dispose();
      vi.unstubAllEnvs();
    }
  });

  it.each(['Orca', 'iTerm.app'])('cancels a shell draft before Enter in the same PTY read in %s', async terminal => {
    vi.stubEnv('TERM_PROGRAM', terminal);
    vi.stubEnv('TERM', 'xterm-256color');
    vi.stubEnv('TMUX', undefined);
    vi.stubEnv('STY', undefined);
    fake.execute.mockResolvedValue({ stdout: 'hello', stderr: '', exitCode: 0 });
    const processKey = createKeypressProcessor(key => fake.key!(key));
    try {
      mount(true);
      const input = emitKeys(processKey);
      input.next();
      for (const ch of '!echo hello\x03\r') input.next(ch);
      await Promise.resolve();
      expect(fake.execute).not.toHaveBeenCalled();
      expect(submit).not.toHaveBeenCalled();
      expect(interrupt.mock.calls).toEqual([['draft']]);
      send('up');
      await vi.waitFor(() => expect(frame).toContain('echo hello'));
      expect(fake.execute).not.toHaveBeenCalled();
      send('return');
      expect(fake.execute.mock.calls).toEqual([['echo hello']]);
      expect(submit).not.toHaveBeenCalled();
    } finally {
      processKey.dispose();
      vi.unstubAllEnvs();
    }
  });

  it('recalls the full paste when Ctrl+C arrives before React renders its attachment', async () => {
    mount(true);
    const text = 'Large draft\n'.repeat(12).trim();
    send('paste', text);
    send('c', '\x03', true);
    send('return');
    expect(submit).not.toHaveBeenCalled();
    expect(interrupt.mock.calls).toEqual([['draft']]);
    send('up');
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #1'));
    send('return');
    expect(submit.mock.calls).toEqual([[text, undefined]]);
  });

  it('uses the latest single-line field value when paste and Enter arrive together', () => {
    mount();
    send('paste', 'provider');
    send('return');
    expect(submit).toHaveBeenCalledWith('provider');
  });

  it('submits the complete draft when Orca delivers edits and Enter in one PTY read', async () => {
    vi.stubEnv('TERM_PROGRAM', 'Orca');
    vi.stubEnv('TMUX', undefined);
    vi.stubEnv('STY', undefined);
    vi.stubEnv('TERM', 'xterm-256color');
    const processKey = createKeypressProcessor(key => fake.key!(key));
    try {
      mount(true);
      const input = emitKeys(processKey);
      input.next();
      const paste = '多行内容\n'.repeat(100).trim();
      for (const ch of `你好!\x1b[13;2u\x1b[200~${paste}\x1b[201~\r\r`) input.next(ch);
      await vi.waitFor(() => expect(submit).toHaveBeenCalledWith(`你好!\n${paste}`, undefined));
      expect(submit).toHaveBeenCalledTimes(1);
    } finally {
      processKey.dispose();
      vi.unstubAllEnvs();
    }
  });

  it('accepts terminal text paste over SSH without a recognized terminal', async () => {
    vi.stubEnv('SSH_CONNECTION', 'synthetic');
    vi.stubEnv('TERM', 'xterm-256color');
    vi.stubEnv('TERM_PROGRAM', undefined);
    try {
      mount(true);
      const text = 'terminal 中文\nsecond line';
      send('paste', text);
      await vi.waitFor(() => expect(output).toContain('second line'));
      expect(fake.read).not.toHaveBeenCalled();
      expect(submit).not.toHaveBeenCalled();
      send('return');
      await vi.waitFor(() => expect(submit).toHaveBeenCalledWith(text, undefined));
    } finally {
      vi.unstubAllEnvs();
    }
  });
  it.each(['text', 'image'] as const)('pastes %s with the middle mouse button without submitting or copying', async kind => {
    fake.read.mockResolvedValue(kind === 'text'
      ? { kind, text: 'middle 中文\nnext line' }
      : { kind, image: { filePath: '/synthetic/image.png', mediaType: 'image/png' } });
    mount(true);
    send('mousemiddle', '\x1b[<1;3;3M');
    await vi.waitFor(() => expect(output).toContain(kind === 'text' ? 'middle 中文' : '[Image #1]'));
    expect(fake.read).toHaveBeenCalledWith(true);
    expect(fake.copy).not.toHaveBeenCalled();
    expect(submit).not.toHaveBeenCalled();
  });
  it('ignores modified middle presses', () => {
    mount(true);
    send('mousemiddle', '\x1b[<17;3;3M', true);
    expect(fake.read).not.toHaveBeenCalled();
    expect(fake.copy).not.toHaveBeenCalled();
  });
  it('copies expanded large-paste text rather than its placeholder', async () => {
    mount(true);
    const text = '中文 paragraph\n'.repeat(100);
    send('paste', text);
    await vi.waitFor(() => expect(output).toContain('Pasted text #1'));
    send('b', '', true);
    await vi.waitFor(() => expect(fake.copy).toHaveBeenCalledWith(text));
    await vi.waitFor(() => expect(output).toContain('已复制到剪贴板'));
  });
  it('undoes typing and a short paste separately, restoring the cursor', async () => {
    mount(true);
    send('paste', 'first\nsecond');
    await vi.waitFor(() => expect(frame).toContain('second'));
    send('left');
    send('x', 'X');
    await vi.waitFor(() => expect(frame).toContain('seconXd'));
    undo();
    await vi.waitFor(() => expect(frame).toContain('second'));
    send('y', 'Y');
    await vi.waitFor(() => expect(frame).toContain('seconYd'));
    undo();
    undo();
    await vi.waitFor(() => expect(frame).not.toContain('first'));
    send('return');
    expect(submit).not.toHaveBeenCalled();
  });
  it('renders the restored middle line when undo leaves total draft length unchanged', async () => {
    mount(true);
    send('paste', 'start\nfirst\nending');
    await vi.waitFor(() => expect(frame).toContain('first'));
    send('up');
    await vi.waitFor(() => expect(frame).toContain('first'));
    send('u', '', true);
    send('y', 'other');
    await vi.waitFor(() => expect(frame).toContain('other'));
    undo();
    undo();
    await vi.waitFor(() => expect(frame).toContain('first'));
    expect(frame).not.toContain('other');
  });
  it.each(['clipboard', 'terminal'])('undoes a %s large-paste replacement and submits the original text', async first => {
    mount(true);
    const original = 'original 中文\n'.repeat(12);
    const replacement = 'replacement\n'.repeat(12);
    const paste = (source: string, text: string) => {
      if (source === 'clipboard') {
        fake.read.mockResolvedValueOnce({ kind: 'text', text });
        send('v', '', true);
      } else {
        send('paste', text);
      }
    };
    paste(first, original);
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #1 +13 lines]'));
    send('u', '', true);
    await vi.waitFor(() => expect(frame).not.toContain('[Pasted text #1'));
    paste(first === 'clipboard' ? 'terminal' : 'clipboard', replacement);
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #2'));
    undo();
    undo();
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #1'));
    send('return');
    await vi.waitFor(() => expect(submit.mock.calls).toEqual([[original, undefined]]));

    await vi.waitFor(() => expect(frame).not.toContain('[Pasted text'));
    undo();
    send('n', 'New draft');
    await vi.waitFor(() => expect(frame).toContain('New draft'));
    send('return');
    await vi.waitFor(() => expect(submit.mock.calls).toEqual([[original, undefined], ['New draft', undefined]]));
  });
  it('does not reattach deleted payloads when their placeholder text is typed again', async () => {
    mount(true);
    fake.read.mockResolvedValueOnce({ kind: 'image', image: { filePath: '/synthetic/deleted.png', mediaType: 'image/png' } });
    send('v', '', true);
    await vi.waitFor(() => expect(frame).toContain('[Image #1]'));
    send('paste', 'original\n'.repeat(12));
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #1 +13 lines]'));
    send('d', '', true);
    await vi.waitFor(() => expect(frame).not.toContain('[Image #1]'));
    const typed = 'Literal [Image #1] [Pasted text #1 +13 lines] end';
    for (const char of typed) send(char, char);
    await vi.waitFor(() => expect(frame).toContain(typed));
    send('return');
    await vi.waitFor(() => expect(submit.mock.calls).toEqual([[typed, undefined]]));
  });
  it('keeps undo history and payloads separate for each draft key', async () => {
    mount(true);
    const original = 'Root attachment\n'.repeat(12);
    send('paste', original);
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #1'));
    send('d', '', true);
    await vi.waitFor(() => expect(frame).not.toContain('[Pasted text'));

    app!.rerender(composer('other'));
    undo();
    send('return');
    expect(submit).not.toHaveBeenCalled();
    send('paste', 'Other attachment\n'.repeat(12));
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #1'));

    app!.rerender(composer());
    await vi.waitFor(() => expect(frame).not.toContain('[Pasted text'));
    undo();
    await vi.waitFor(() => expect(frame).toContain('[Pasted text #1'));
    send('return');
    await vi.waitFor(() => expect(submit.mock.calls).toEqual([[original, undefined]]));
  });
  it('shows read failures even when all normal status bar items are hidden', async () => {
    fake.read.mockRejectedValue(new Error('Linux 剪贴板不可用，请使用终端粘贴。'));
    mount(true);
    send('v', '', true);
    await vi.waitFor(() => expect(output).toContain('Linux 剪贴板不可用'));
    expect(submit).not.toHaveBeenCalled();
  });
  it('routes clipboard feedback through the existing three-pane tip footer', async () => {
    const onTipChange = vi.fn();
    fake.read.mockRejectedValue(new Error('SSH 会话请使用终端粘贴。'));
    mount(true, onTipChange);
    send('v', '', true);
    await vi.waitFor(() => expect(onTipChange).toHaveBeenCalledWith('SSH 会话请使用终端粘贴。'));
    expect(output).not.toContain('SSH 会话请使用终端粘贴');
  });
});
afterEach(() => {
  app?.unmount();
  app?.cleanup();
});
describe('clipboard shortcuts in standalone input', () => {
  it('pastes middle-button text into standalone fields as one line', async () => {
    fake.read.mockResolvedValue({ kind: 'text', text: 'first\nsecond' });
    mount();
    send('mousemiddle', '\x1b[<1;3;3M');
    await vi.waitFor(() => expect(output).toContain('firstsecond'));
    expect(fake.read).toHaveBeenCalledWith(false);
    expect(fake.copy).not.toHaveBeenCalled();
    expect(submit).not.toHaveBeenCalled();
  });
  it('shows failure feedback and still accepts terminal paste', async () => {
    fake.read.mockRejectedValue(new Error('请使用终端粘贴。'));
    mount();
    send('v', '', true);
    await vi.waitFor(() => expect(output).toContain('请使用终端粘贴'));
    send('paste', '中文\r\ntext');
    await vi.waitFor(() => expect(output).toContain('中文text'));
    send('return');
    expect(submit).toHaveBeenCalledWith('中文text');
  });
  it('copies the current input and renders confirmed feedback', async () => {
    mount();
    send('paste', '中文');
    await vi.waitFor(() => expect(output).toContain('中文'));
    send('b', '', true);
    await vi.waitFor(() => expect(fake.copy).toHaveBeenCalledWith('中文'));
    await vi.waitFor(() => expect(output).toContain('已复制到剪贴板'));
  });
  it('pastes clipboard text as a single line without submitting', async () => {
    fake.read.mockResolvedValue({ kind: 'text', text: 'first\nsecond' });
    mount();
    send('v', '', true);
    await vi.waitFor(() => expect(output).toContain('firstsecond'));
    expect(submit).not.toHaveBeenCalled();
    expect(fake.read).toHaveBeenCalledWith(false);
  });
});