import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../terminalDetector.js', () => ({ isSynchronizedOutputSupported: () => false }));
vi.mock('../terminalWidth.js', () => ({ terminalLayoutColumns: (value: number) => value }));

afterEach(() => { vi.restoreAllMocks(); vi.resetModules(); });

describe('status writes share the Ink stdout path', () => {
  it('preserves frame/control ordering and bypasses patched stdout', async () => {
    const bytes: string[] = [];
    vi.spyOn(process.stdout, 'write').mockImplementation(((chunk: unknown) => {
      bytes.push(String(chunk));
      return true;
    }) as typeof process.stdout.write);
    const stdio = await import('../stdio.js');
    const { TerminalStatusReporter } = await import('../programStatus.js');
    const suppressed: string[] = [];
    const restore = stdio.patchStdio(text => suppressed.push(text));
    try {
      const ink = stdio.createWorkingStdio();
      const reporter = new TerminalStatusReporter(stdio.writeToStdout, { SIADA_PROGRAM_STATUS: '1' }, () => true);
      ink.stdout.write('frame-before');
      reporter.startProbe();
      reporter.beginTurn();
      ink.stdout.write('frame-after');
      expect(bytes.filter(text => text === 'frame-before' || text === 'frame-after' || text.includes('7501')))
        .toEqual([
          'frame-before',
          '\x1b]0;siada-cli | Ready\x07\x1b]7501;state=idle:app=siada\x07',
          '\x1b]0;siada-cli | Working\x07\x1b]7501;state=working:app=siada\x07',
          'frame-after',
        ]);
      expect(suppressed).toEqual([]);
      reporter.close();
    } finally { restore(); }
  });
});