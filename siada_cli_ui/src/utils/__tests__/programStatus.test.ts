import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  encodeProgramStatusReport, PROGRAM_STATUS_QUERY, TerminalStatusReporter,
} from '../programStatus.js';

afterEach(() => vi.useRealTimers());

function harness(mode?: string, tty = true) {
  const writes: string[] = [];
  const reporter = new TerminalStatusReporter(
    sequence => writes.push(sequence), { SIADA_PROGRAM_STATUS: mode }, () => tty,
  );
  return { reporter, writes, output: () => writes.join('') };
}

function reports(output: string) {
  return [...output.matchAll(/\x1b\]7501;([^\x07]*)\x07/g)].map(match => match[1]);
}

describe('OSC 7501 encoding', () => {
  it('encodes bounded UTF-8 text and removes controls and invisible formatting', () => {
    const sequence = encodeProgramStatusReport({
      state: 'blocked', kind: 'permission', msg: 'Allow\n\u202e部署?\x07',
    })!;
    expect(sequence).toContain('state=blocked:kind=permission:app=siada');
    const msg = /msg=([^\x07]+)/.exec(sequence)![1];
    expect(Buffer.from(msg, 'base64').toString('utf8')).toBe('Allow 部署?');
    const long = encodeProgramStatusReport({ state: 'done', msg: '好'.repeat(1000) })!;
    const decoded = Buffer.from(/msg=([^\x07]+)/.exec(long)![1], 'base64');
    expect(decoded.byteLength).toBeLessThanOrEqual(2048);
    expect(decoded.toString('utf8')).not.toContain('\ufffd');
    expect(Buffer.byteLength(long)).toBeLessThanOrEqual(4096);
  });

  it('rejects invalid ids instead of accidentally replacing the root', () => {
    for (const id of ['build:bad', 'a/b/c/d/e/f/g/h/i', 'a'.repeat(129)]) {
      expect(encodeProgramStatusReport({ state: 'working', id })).toBeNull();
    }
    expect(encodeProgramStatusReport({ state: 'working', id: 'agents/worker-1' }))
      .toContain('id=agents/worker-1');
  });

  it('only emits kind and progress for their applicable states', () => {
    expect(encodeProgramStatusReport({ state: 'done', kind: 'auth', progress: 20 }))
      .toBe('\x1b]7501;state=done:app=siada\x07');
    expect(encodeProgramStatusReport({ state: 'working', progress: 140 }))
      .toContain('progress=100');
    // @ts-expect-error Deliberate invalid protocol input.
    expect(encodeProgramStatusReport({ state: 'busy' })).toBeNull();
  });
});

describe('terminal capability negotiation', () => {
  it('waits for a reply and publishes the latest state with its title in one write', () => {
    const { reporter, writes, output } = harness();
    reporter.setTitle('Review');
    reporter.startProbe();
    reporter.beginTurn();
    expect(writes).toContain(PROGRAM_STATUS_QUERY);
    expect(reports(output())).toEqual(['?']);
    reporter.acceptResponse('7501;? : states=idle,working,blocked,done,error : kinds=permission,auth');
    expect(writes.at(-1)).toBe('\x1b]7501;state=working:app=siada\x07');
    reporter.report({ state: 'blocked', kind: 'permission' });
    expect(writes.at(-1)).toBe('\x1b]0;siada-Review | Waiting\x07' +
      '\x1b]7501;state=blocked:kind=permission:app=siada\x07');
    reporter.close();
  });

  it('settles unsupported at DA1 and ignores late replies', () => {
    const { reporter, output } = harness();
    reporter.startProbe();
    reporter.acceptDA1();
    reporter.acceptResponse('7501;?');
    reporter.beginTurn();
    expect(reports(output())).toEqual(['?']);
    expect(output()).toContain('siada-cli | Working');
    reporter.close();
  });

  it('bounds a missing reply without leaving a timer after teardown', () => {
    vi.useFakeTimers();
    const { reporter, output } = harness();
    reporter.startProbe();
    vi.advanceTimersByTime(1501);
    reporter.acceptResponse('7501;?');
    expect(reports(output())).toEqual(['?']);
    reporter.close();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('disables 7501 independently of OSC 0 and keeps pipes silent', () => {
    const disabled = harness('0');
    disabled.reporter.startProbe();
    disabled.reporter.beginTurn();
    expect(reports(disabled.output())).toEqual([]);
    expect(disabled.output()).toContain('siada-cli | Working');
    disabled.reporter.close();
    const pipe = harness(undefined, false);
    pipe.reporter.startProbe();
    pipe.reporter.beginTurn();
    pipe.reporter.close();
    expect(pipe.output()).toBe('');
  });

  it('can force 7501 on a captured stream without probing', () => {
    const { reporter, output } = harness('1', false);
    reporter.startProbe();
    reporter.beginTurn();
    expect(reports(output())).toEqual(['state=idle:app=siada', 'state=working:app=siada']);
    reporter.close();
    expect(reports(output()).at(-1)).toBe('state=clear');
  });
});

describe('agent lifecycle and record ownership', () => {
  it('preserves error and interrupt outcomes at the final input_ready boundary', () => {
    const { reporter, output } = harness('1');
    reporter.startProbe();
    reporter.beginTurn();
    reporter.report({ state: 'error', msg: 'Failed' });
    reporter.finishTurn();
    expect(reports(output()).at(-1)).toContain('state=error');
    reporter.beginTurn();
    reporter.interruptTurn();
    reporter.finishTurn();
    expect(reports(output()).at(-1)).toBe('state=idle:app=siada');
    reporter.beginTurn();
    reporter.finishTurn();
    expect(reports(output()).at(-1)).toBe('state=done:app=siada');
    reporter.close();
  });

  it('does not rewind a completed turn when an input-send promise resolves late', () => {
    const { reporter, output } = harness('1');
    reporter.startProbe();
    reporter.beginTurn();
    reporter.report({ state: 'blocked', kind: 'question' });
    reporter.finishTurn();
    expect(reports(output()).at(-1)).toContain('state=blocked');
    reporter.resumeInput();
    reporter.finishTurn();
    const before = output();
    reporter.resumeInput();
    expect(output()).toBe(before);
    reporter.close();
  });

  it('updates child records without changing the root and removes missing children', () => {
    const { reporter, output } = harness('1');
    reporter.startProbe();
    reporter.beginTurn();
    reporter.setSubAgents([{ id: 'worker', title: 'Tests', status: 'running' }]);
    reporter.setSubAgents([{ id: 'worker', title: 'Tests', status: 'completed' }]);
    expect(reports(output()).at(-1)).toContain('state=done:id=agents/worker');
    expect(output()).not.toContain('| Done');
    reporter.setSubAgents([]);
    expect(reports(output()).at(-1)).toBe('state=clear:id=agents/worker');
    reporter.close();
  });

  it('deduplicates records, preserves state on rename and clears exactly once', () => {
    const { reporter, writes, output } = harness('1');
    reporter.startProbe();
    reporter.beginTurn();
    const count = writes.length;
    reporter.report({ state: 'working' });
    expect(writes).toHaveLength(count);
    reporter.setTitle('New title');
    expect(writes.at(-1)).toBe('\x1b]0;siada-New title | Working\x07');
    reporter.close();
    const closedOutput = output();
    expect(writes.at(-1)).toBe('\x1b]7501;state=clear\x07\x1b]0;\x07');
    reporter.close();
    reporter.beginTurn();
    expect(output()).toBe(closedOutput);
  });

  it('clears children and resets the outcome on session change', () => {
    const { reporter, output } = harness('1');
    reporter.startProbe();
    reporter.report({ state: 'error' });
    reporter.setSubAgents([{ id: 'old', title: 'Old', status: 'running' }]);
    reporter.resetSession();
    expect(reports(output()).slice(-2)).toEqual(['state=clear', 'state=idle:app=siada']);
    reporter.close();
  });

  it('retries a failed output instead of treating it as an emitted record', () => {
    const writes: string[] = [];
    let broken = true;
    const reporter = new TerminalStatusReporter(sequence => {
      if (broken) throw Error('EPIPE');
      writes.push(sequence);
    }, { SIADA_PROGRAM_STATUS: '1' }, () => true);
    reporter.startProbe();
    broken = false;
    reporter.report({ state: 'idle' });
    expect(writes[0]).toContain('state=idle');
    reporter.close();
  });
});