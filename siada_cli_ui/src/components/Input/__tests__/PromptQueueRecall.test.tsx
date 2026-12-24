import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Key } from '../../../contexts/KeypressContext.js';

const fake = vi.hoisted(() => ({
  key: null as ((key: Key) => void) | null,
  suggestionsVisible: false,
  navigateUp: vi.fn(),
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
vi.mock('../../../hooks/useShellHistory.js', () => ({
  useShellHistory: () => ({ resetIndex: vi.fn() }),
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
const cancelPending = vi.fn();
const stop = vi.fn();
function mount() {
  const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24 });
  stdout.on('data', data => { output += String(data); });
  app = render(
    <AppProvider>
      <InputPromptWithWrapUseKPC
        onSubmit={submit} width={80} loading
        onCancelPendingQueue={cancelPending} onStopExecution={stop}
      />
    </AppProvider>,
    { stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0 },
  );
}
function send(name: string, sequence = '', ctrl = false) {
  fake.key!({ name, sequence, ctrl, insertable: !!sequence } as Key);
}
async function paste(text: string) {
  send('paste', text);
  await vi.waitFor(() => expect(output).toContain(text.split('\n').at(-1)!));
}
beforeEach(() => {
  vi.resetAllMocks();
  fake.suggestionsVisible = false;
  promptQueueStore.clear();
  output = '';
});
afterEach(() => {
  app?.unmount();
  app?.cleanup();
  promptQueueStore.clear();
});

describe('queued prompt recall with Up', () => {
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