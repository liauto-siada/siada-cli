import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createKeypressProcessor, emitKeys, type Key } from '../../../contexts/KeypressContext.js';

const fake = vi.hoisted(() => ({
  key: null as ((key: Key) => void) | null,
  suggestionsVisible: false,
  navigateUp: vi.fn(),
  shellCommands: [] as string[],
  execute: vi.fn(),
}));
vi.mock('../../../hooks/useKeypress.js', () => ({
  useKeypress: (handler: (key: Key) => void) => { fake.key = handler; },
}));
vi.mock('../../../hooks/useCommandCompletion.js', () => ({
  useCommandCompletion: () => ({
    suggestions: [], showSuggestions: fake.suggestionsVisible,
    reset: vi.fn(), navigateUp: fake.navigateUp,
  }),
}));
vi.mock('os', async original => ({
  ...await original<typeof import('os')>(), homedir: () => '/synthetic/shell-home',
}));
vi.mock('fs', async original => ({
  ...await original<typeof import('fs')>(),
  existsSync: (path: string) => String(path).endsWith('shell_history'),
  readFileSync: (path: string) => String(path).endsWith('shell_history')
    ? fake.shellCommands.map(command => JSON.stringify({ command, timestamp: 1, cwd: '/synthetic' })).join('\n')
    : '',
  mkdirSync: vi.fn(),
  writeFileSync: vi.fn(),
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
import { InputPromptWithWrapUseKPC } from '../InputPromptWithWrapUseKPC.js';
import { AppProvider } from '../../../store/context.js';
import { promptQueueStore } from '../../../store/promptQueueStore.js';

let app: ReturnType<typeof render> | undefined;
let output = '';
const submit = vi.fn();
const addMessage = vi.fn();
const updateMessage = vi.fn();
const cancelPending = vi.fn();
const stop = vi.fn();
function mount({ withUpdates = true } = {}) {
  const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
  stdout.on('data', data => { output += String(data); });
  app = render(
    <AppProvider>
      <InputPromptWithWrapUseKPC
        onSubmit={submit} width={80} loading
        onAddMessage={addMessage} onUpdateMessage={withUpdates ? updateMessage : undefined}
        onCancelPendingQueue={cancelPending} onStopExecution={stop}
      />
    </AppProvider>,
    { stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0 },
  );
}
function send(name: string, sequence = '', ctrl = false) {
  fake.key!({ name, sequence, ctrl, insertable: !!sequence } as Key);
}
function sendBatch(keys: string) {
  const processKey = createKeypressProcessor(key => fake.key!(key));
  try {
    const input = emitKeys(processKey);
    input.next();
    for (const ch of keys) input.next(ch);
  } finally {
    processKey.dispose();
  }
}
async function paste(text: string) {
  send('paste', text);
  await vi.waitFor(() => expect(output).toContain(text.split('\n').at(-1)!));
}
async function mountWithShellHistory(...commands: string[]) {
  fake.shellCommands = commands;
  fake.execute.mockResolvedValue({ stdout: '', stderr: '', exitCode: 0 });
  mount();
  // Wait for the history loaded by the hook's mount effect to reach the input.
  const initialHandler = fake.key;
  await vi.waitFor(() => expect(fake.key).not.toBe(initialHandler));
}
beforeEach(() => {
  vi.resetAllMocks();
  // Batched input expects Enter to submit even immediately after a character.
  vi.stubEnv('TERM_PROGRAM', 'Orca');
  vi.stubEnv('TERM', 'xterm-256color');
  vi.stubEnv('TMUX', undefined);
  vi.stubEnv('STY', undefined);
  vi.stubEnv('KITTY_WINDOW_ID', undefined);
  fake.shellCommands = [];
  fake.suggestionsVisible = false;
  promptQueueStore.clear();
  output = '';
});
afterEach(() => {
  app?.unmount();
  app?.cleanup();
  vi.unstubAllEnvs();
  promptQueueStore.clear();
});

describe('batched Shell results', () => {
  it.each(['success', 'failure'])('updates only the matching message on late %s', async outcome => {
    mount();
    let finishFirst!: () => void;
    const first = new Promise<void>(resolve => { finishFirst = resolve; });
    fake.execute.mockImplementationOnce(async () => {
      await first;
      if (outcome === 'failure') throw new Error('synthetic failure');
      return { stdout: 'one', stderr: '', exitCode: 0 };
    }).mockResolvedValueOnce({ stdout: 'two', stderr: '', exitCode: 0 });

    const clock = vi.spyOn(Date, 'now').mockReturnValue(123456);
    try {
      sendBatch('!echo one\recho two\r');
    } finally {
      clock.mockRestore();
    }

    expect(fake.execute.mock.calls).toEqual([['echo one'], ['echo two']]);
    const [[one], [two]] = addMessage.mock.calls;
    expect(one.metadata.shellExecution).toMatchObject({ command: 'echo one', executing: true });
    expect(two.metadata.shellExecution).toMatchObject({ command: 'echo two', executing: true });
    await vi.waitFor(() => expect(updateMessage).toHaveBeenCalledOnce());
    finishFirst();
    await vi.waitFor(() => expect(updateMessage).toHaveBeenCalledTimes(2));
    expect(addMessage).toHaveBeenCalledTimes(2);
    expect(one.id).not.toBe(two.id);
    const [[secondId, secondResult], [firstId, firstResult]] = updateMessage.mock.calls;
    expect(secondId).toBe(two.id);
    expect(secondResult.metadata.shellExecution).toMatchObject({
      command: 'echo two', executing: false, stdout: 'two',
    });
    expect(firstId).toBe(one.id);
    expect(firstResult.metadata.shellExecution).toMatchObject({
      command: 'echo one', executing: false,
      ...(outcome === 'failure' ? { error: 'synthetic failure' } : { stdout: 'one' }),
    });
    expect(submit).not.toHaveBeenCalled();
  });

  it('still reports a failure when the caller can only append messages', async () => {
    mount({ withUpdates: false });
    fake.execute.mockRejectedValueOnce(new Error('synthetic failure'));
    sendBatch('!echo one\r');
    await vi.waitFor(() => expect(addMessage).toHaveBeenCalledTimes(2));
    const [[start], [failure]] = addMessage.mock.calls;
    expect(failure.id).not.toBe(start.id);
    expect(failure.metadata.shellExecution).toMatchObject({
      command: 'echo one', executing: false, error: 'synthetic failure',
    });
  });
});

describe.each(['Orca', 'iTerm.app'])('Shell history in %s', terminal => {
  beforeEach(() => {
    vi.stubEnv('TERM_PROGRAM', terminal);
  });

  it.each([
    ['Up twice', '\x1b[A\x1b[A', 'echo one'],
    ['Ctrl+P twice', '\x10\x10', 'echo one'],
    ['navigating past the oldest command', '\x1b[A\x10\x1b[A', 'echo one'],
    ['Up twice and Down', '\x1b[A\x1b[A\x1b[B', 'echo two'],
    ['Ctrl+P twice and Ctrl+N', '\x10\x10\x0e', 'echo two'],
  ])('executes only the selected command after %s in one PTY read', async (_name, keys, expected) => {
    await mountWithShellHistory('echo one', 'echo two');
    sendBatch(`!${keys}\r`);
    expect(fake.execute.mock.calls).toEqual([[expected]]);
    expect(submit).not.toHaveBeenCalled();
  });

  it('navigates commands recorded during this session without waiting between arrows', async () => {
    await mountWithShellHistory();
    const beforeCommands = fake.key;
    sendBatch('!echo one\recho two\r');
    await vi.waitFor(() => expect(fake.key).not.toBe(beforeCommands));
    sendBatch('\x1b[A\x1b[A\r');
    expect(fake.execute.mock.calls).toEqual([['echo one'], ['echo two'], ['echo one']]);
    expect(submit).not.toHaveBeenCalled();
  });

  it('resets the index immediately on submission and clears past the newest entry', async () => {
    await mountWithShellHistory('echo one', 'echo two');
    const recallNewestTwice = '\x1b[A\r\x10\r';
    const returnToEmpty = '\x1b[A\x10\x1b[B\x0e\r';
    sendBatch(`!${recallNewestTwice}${returnToEmpty}`);
    expect(fake.execute.mock.calls).toEqual([['echo two'], ['echo two']]);
    expect(submit).not.toHaveBeenCalled();
  });
});

describe('queued prompt recall with Up', () => {
  it.each([null, 'echo previous'])('leaves prompts queued when Shell history returns %s', async command => {
    await mountWithShellHistory(...(command ? [command] : []));
    const queued = promptQueueStore.enqueue('queued message');
    sendBatch('!\x1b[A\r');
    await Promise.resolve();
    expect(fake.execute.mock.calls).toEqual(command ? [[command]] : []);
    expect(promptQueueStore.getSnapshot()).toEqual([queued]);
    expect(cancelPending).not.toHaveBeenCalled();
    expect(submit).not.toHaveBeenCalled();
  });

  it('preserves a new draft when edits, Up and Enter arrive in one PTY read', () => {
    mount();
    promptQueueStore.enqueue('queued message');
    sendBatch('new draft\x1b[A\r');
    expect(submit.mock.calls).toEqual([['queued message\nnew draft', undefined]]);
    expect(promptQueueStore.getLength()).toBe(0);
    expect(cancelPending).toHaveBeenCalledOnce();
    expect(fake.execute).not.toHaveBeenCalled();
  });

  it.each([
    ['multiline', 'first line\nsecond line'],
    ['wrapped', '多列文本'.repeat(16)],
  ])('keeps the queue when a %s paste, Up and Enter arrive together', (_kind, text) => {
    mount();
    const queued = promptQueueStore.enqueue('queued message');
    sendBatch(`\x1b[200~${text}\x1b[201~\x1b[A\r`);
    expect(promptQueueStore.getSnapshot()).toEqual([queued]);
    expect(cancelPending).not.toHaveBeenCalled();
    expect(submit.mock.calls).toEqual([[text, undefined]]);
  });

  it('recalls the queue only after the cursor reaches the first row in the same batch', () => {
    mount();
    promptQueueStore.enqueue('queued message');
    sendBatch('\x1b[200~first\nsecond\x1b[201~\x1b[Ax\x1b[A\r');
    expect(submit.mock.calls).toEqual([['queued message\nfirstx\nsecond', undefined]]);
    expect(cancelPending).toHaveBeenCalledOnce();
  });

  it('moves back down within the pasted draft before the first render', () => {
    mount();
    const queued = promptQueueStore.enqueue('queued message');
    sendBatch('\x1b[200~first\nsecond\x1b[201~\x1b[A\x1b[Bx\r');
    expect(submit.mock.calls).toEqual([['first\nsecondx', undefined]]);
    expect(promptQueueStore.getSnapshot()).toEqual([queued]);
    expect(cancelPending).not.toHaveBeenCalled();
  });

  it('recalls all queued messages before a nonempty draft at the top', async () => {
    mount();
    await paste('previous history message');
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    await paste('current draft');
    promptQueueStore.enqueue('queued first');
    promptQueueStore.enqueue('queued second');
    send('up');
    await vi.waitFor(() => expect(output).toContain('queued first'));
    expect(promptQueueStore.getLength()).toBe(0);
    expect(cancelPending).toHaveBeenCalledTimes(1);
    expect(stop).not.toHaveBeenCalled();
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith(
      'queued first\nqueued second\ncurrent draft', undefined,
    ));
  });

  it('moves up through multiline input before recalling at the first row', async () => {
    mount();
    await paste('draft first\ndraft second');
    promptQueueStore.enqueue('queued message');
    send('up');
    expect(promptQueueStore.getLength()).toBe(1);
    expect(cancelPending).not.toHaveBeenCalled();
    // Observe cursor movement by inserting into the first row.
    send('x', 'x');
    await vi.waitFor(() => expect(output).toContain('draft firstx'));
    send('up');
    await vi.waitFor(() => expect(cancelPending).toHaveBeenCalledTimes(1));
    await vi.waitFor(() => expect(output).toContain('queued message'));
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith(
      'queued message\ndraft firstx\ndraft second', undefined,
    ));
  });

  it('still recalls queued messages into an empty input', async () => {
    mount();
    promptQueueStore.enqueue('queued message');
    send('up');
    await vi.waitFor(() => expect(output).toContain('queued message'));
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith('queued message', undefined));
    expect(cancelPending).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['Up/Down', '\x1b[A\x1b[B'],
    ['Ctrl+P/Ctrl+N', '\x10\x0e'],
    ['mixed history keys', '\x10\x1b[A\x0e\x1b[B'],
  ])('restores the current draft before Enter in a single batch of %s', (_name, keys) => {
    mount();
    sendBatch('older message\rprevious message\r');
    submit.mockClear();
    sendBatch(`current draft${keys}\r`);
    expect(submit.mock.calls).toEqual([['current draft', undefined]]);
    expect(fake.execute).not.toHaveBeenCalled();
  });

  it('does not resubmit history when returning to an empty draft in one batch', () => {
    mount();
    sendBatch('previous message\r\x1b[A\x1b[B\r');
    expect(submit.mock.calls).toEqual([['previous message', undefined]]);
  });

  it('preserves the paste payload across a history round trip', () => {
    mount();
    const text = 'Pasted original\n'.repeat(12).trim();
    sendBatch(`previous message\r\x1b[200~${text}\x1b[201~\x10\x0e\r`);
    expect(submit.mock.calls).toEqual([['previous message', undefined], [text, undefined]]);
  });

  it('keeps history navigation when the queue is empty and restores the draft with Down', async () => {
    mount();
    await paste('previous message');
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    await paste('current draft');
    output = '';
    send('up');
    await vi.waitFor(() => expect(output).toContain('previous message'));
    output = '';
    send('down');
    await vi.waitFor(() => expect(output).toContain('current draft'));
    send('return');
    await vi.waitFor(() => expect(submit).toHaveBeenLastCalledWith('current draft', undefined));
    expect(cancelPending).not.toHaveBeenCalled();
  });

  it('lets completion suggestions handle Up without draining the queue', () => {
    fake.suggestionsVisible = true;
    mount();
    promptQueueStore.enqueue('queued message');
    send('up');
    expect(fake.navigateUp).toHaveBeenCalledTimes(1);
    expect(promptQueueStore.getLength()).toBe(1);
    expect(cancelPending).not.toHaveBeenCalled();
  });
});