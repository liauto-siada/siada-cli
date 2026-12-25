import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  createKeypressProcessor, emitKeys, shouldEnableKittyKeyboard, type Key,
} from '../src/contexts/KeypressContext.js';
import {
  detectTerminal, isSynchronizedOutputSupported, TerminalType,
} from '../src/utils/terminalDetector.js';

describe('Orca terminal', () => {
  beforeEach(() => {
    vi.stubEnv('TERM_PROGRAM', 'Orca');
    vi.stubEnv('TERM_PROGRAM_VERSION', '1.4.214');
    vi.stubEnv('TERM', 'xterm-256color');
    for (const key of ['TMUX', 'STY', 'KITTY_WINDOW_ID', 'SIADA_SYNC_OUTPUT']) {
      vi.stubEnv(key, undefined);
    }
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it('uses the explicit terminal identity even when an editor started Orca', () => {
    vi.stubEnv('VSCODE_PID', '123');
    expect(detectTerminal()).toMatchObject({ type: TerminalType.ORCA, version: '1.4.214' });
    expect(shouldEnableKittyKeyboard()).toBe(true);
  });

  it('submits immediately after typing and keeps Shift+Enter and multiline paste distinct', () => {
    vi.spyOn(Date, 'now').mockReturnValue(123456);
    const keys: Key[] = [];
    const processKey = createKeypressProcessor(key => keys.push(key));
    const input = emitKeys(processKey);
    input.next();
    try {
      for (const ch of '你\r\x1b[13;2u\x1b[200~甲\n乙\x1b[201~\r\x1b[99;5u') input.next(ch);
      expect(keys).toMatchObject([
        { sequence: '你' },
        { name: 'return', shift: false, insertable: false },
        { name: 'return', shift: true },
        { name: 'paste', sequence: '甲\n乙' },
        { name: 'return', shift: false, insertable: false },
        { name: 'c', ctrl: true },
      ]);
    } finally {
      processKey.dispose();
    }
  });

  it('keeps synchronized output opt-out and multiplexer guards', () => {
    vi.spyOn(process, 'stdout', 'get').mockReturnValue(
      Object.create(process.stdout, { isTTY: { value: true } }),
    );
    expect(isSynchronizedOutputSupported()).toBe(true);
    vi.stubEnv('SIADA_SYNC_OUTPUT', '0');
    expect(isSynchronizedOutputSupported()).toBe(false);
    vi.stubEnv('SIADA_SYNC_OUTPUT', undefined);
    vi.stubEnv('TMUX', '/tmp/tmux-test');
    expect(isSynchronizedOutputSupported()).toBe(false);
    expect(shouldEnableKittyKeyboard()).toBe(false);
  });
});