import React from 'react';
import { PassThrough } from 'node:stream';
import { render } from '@jrichman/ink';
import { afterEach, expect, it, vi } from 'vitest';
import { ConversationViewport } from '../src/components/Chat/ConversationViewport.js';
import { KeypressProvider } from '../src/contexts/KeypressContext.js';
import { copySelectionToClipboard } from '../src/utils/clipboard.js';

const io = vi.hoisted(() => ({ stdin: null as unknown as NodeJS.ReadStream }));
vi.mock('../src/services/windowsConsole.js', () => ({
  getTerminalInput: () => io.stdin,
  getNativeWindowsInput: () => null,
}));
vi.mock('../src/utils/clipboard.js', () => ({ copySelectionToClipboard: vi.fn().mockResolvedValue('native') }));
vi.mock('../src/utils/logger.js', () => ({
  logger: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));

afterEach(() => { vi.unstubAllEnvs(); vi.clearAllMocks(); });

it.each([
  ['vscode', 35],
  ['Apple_Terminal', 39],
  ['JetBrains-JediTerm', 3],
])('does not select on hover after a lost mouse-up in %s', async (program, hover) => {
  vi.stubEnv('TERM_PROGRAM', program);
  vi.stubEnv('TERMINAL_EMULATOR', '');
  const stdin = Object.assign(new PassThrough(), { isTTY: true, isRaw: true, setRawMode() {} });
  io.stdin = stdin as unknown as NodeJS.ReadStream;
  const stdout = Object.assign(new PassThrough(), { isTTY: true, rows: 24, columns: 80 });
  let frame = '';
  const marker = 'Selectable history text';
  const messages = [{ id: 'answer', type: 'agent' as const, content: marker,
    author: 'Synthetic', timestamp: '', metadata: { subtype: 'answer' } }];
  const app = render(<KeypressProvider>
    <ConversationViewport messages={messages} width={80} height={20} isCollapsed presentation />
  </KeypressProvider>, {
    stdin, stdout, patchConsole: false, exitOnCtrlC: false, maxFps: 0,
    onRender: ({ output }) => { frame = output.replace(/\x1b\[[0-9;]*m/g, ''); },
  });
  try {
    await vi.waitFor(() => expect(frame).toContain(marker));
    const lines = frame.split('\n');
    const row = lines.findIndex(line => line.includes(marker));
    const x = lines[row].indexOf(marker) + 1, y = row + 1;
    const send = (button: number, col: number, end = 'M') =>
      stdin.write(`\x1b[<${button};${col};${y}${end}`);

    send(hover, x);
    send(32, x + 5); // Motion without a preceding press must not start selection.
    // Release outside the reporting area is lost. Reentry is no-button motion.
    send(0, x);
    send(hover, x + 7);
    send(32, x + 10); // Further motion cannot resume the canceled drag.
    // Give any wrongly queued selection frame time to paint.
    await new Promise(resolve => setTimeout(resolve, 65));
    expect(app.getSelection().isCollapsed).toBe(true);
    expect(copySelectionToClipboard).not.toHaveBeenCalled();
    send(0, x + 10, 'm'); // Stale/unpaired release must not copy or click.
    expect(copySelectionToClipboard).not.toHaveBeenCalled();

    send(0, x);
    send(32, x + 10);
    await vi.waitFor(() => expect(app.getSelection().isCollapsed).toBe(false));
    send(0, x + 10, 'm');
    await vi.waitFor(() => expect(vi.mocked(copySelectionToClipboard).mock.calls.map(call => call[0]))
      .toEqual(['Selectable']));
  } finally {
    app.unmount();
    app.cleanup();
    expect(stdin.listenerCount('data')).toBe(0);
  }
});