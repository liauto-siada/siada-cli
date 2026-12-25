import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  encodeProgramStatusReport, PROGRAM_STATUS_QUERY, TerminalStatusReporter,
} from '../programStatus.js';

afterEach(() => vi.useRealTimers());

function harness(mode?: string, tty = true, env: NodeJS.ProcessEnv = {}) {
  const writes: string[] = [];
  const reporter = new TerminalStatusReporter(
    sequence => writes.push(sequence), { ...env, SIADA_PROGRAM_STATUS: mode }, () => tty,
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
  it('honors partial capabilities and clears unsupported transitions without switching protocols', () => {
    const { reporter, output } = harness(undefined, true, { TERM_PROGRAM: 'Orca' });
    reporter.startProbe();
    reporter.acceptResponse('7501;?:states=working,blocked:kinds=permission');
    reporter.acceptDA1();
    reporter.beginTurn();
    reporter.report({ state: 'blocked', kind: 'question' });
    reporter.report({ state: 'blocked', kind: 'permission' });
    reporter.resumeInput();
    reporter.finishTurn();
    reporter.close();
    expect(reports(output())).toEqual([
      '?', 'state=working:app=siada', 'state=blocked:app=siada',
      'state=blocked:kind=permission:app=siada', 'state=working:app=siada', 'state=clear',
    ]);
    expect(output()).not.toContain('9999;');
  });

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
  it('keeps progress through activity and input changes and drops it at turn boundaries', () => {
    const { reporter, output } = harness('1');
    reporter.startProbe();
    reporter.beginTurn();
    reporter.setTodoProgress(1, 3);
    reporter.setActivity('Thinking');
    const thinking = output();
    expect(reports(thinking).at(-1)).toBe('state=working:progress=33:app=siada:msg=VGhpbmtpbmc=');
    reporter.setActivity('Thinking');
    expect(output()).toBe(thinking);
    reporter.report({ state: 'blocked', kind: 'permission' });
    reporter.setActivity('Writing response');
    reporter.finishTurn();
    expect(reports(output()).at(-1)).toBe('state=blocked:kind=permission:progress=33:app=siada');
    reporter.resumeInput();
    expect(reports(output()).at(-1)).toBe('state=working:progress=33:app=siada');
    reporter.setTodoProgress(0, 0);
    expect(reports(output()).at(-1)).toBe('state=working:app=siada');
    reporter.setTodoProgress(1, 2);
    reporter.finishTurn();
    reporter.setTodoProgress(2, 3);
    reporter.beginTurn();
    expect(reports(output()).slice(-2)).toEqual(['state=done:app=siada', 'state=working:app=siada']);
    reporter.close();
  });

  it('prioritizes live children, clears cancelled ones and ignores updates after interruption', () => {
    const { reporter, output } = harness('1');
    reporter.startProbe();
    reporter.beginTurn();
    const live = { id: 'sa_12345678', status: 'running', title: 'Private task' } as const;
    reporter.setSubAgents([
      ...Array.from({ length: 40 }, (_, i) => ({ id: `old${i}`, title: 'old', status: 'completed' as const })),
      live,
    ]);
    const children = reports(output()).filter(row => row.includes('id=agents/'));
    expect(children).toHaveLength(32);
    expect(children).toContain('state=working:id=agents/sa_12345678:app=siada');
    reporter.setSubAgents([{ ...live, status: 'cancelled' }]);
    expect(reports(output())).toContain('state=clear:id=agents/sa_12345678');
    reporter.interruptTurn();
    const interrupted = output();
    reporter.setSubAgents([live]);
    expect(output()).toBe(interrupted);
    reporter.close();
  });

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
    reporter.beginTurn();
    reporter.setSubAgents([{ id: 'old', title: 'Old', status: 'running' }]);
    reporter.finishTurn();
    reporter.resetSession();
    expect(reports(output()).slice(-2)).toEqual(['state=clear', 'state=idle:app=siada']);
    reporter.close();
  });

  it('retries a failed session clear before publishing new work without replaying old data', () => {
    const writes: string[] = [];
    let broken = false;
    const reporter = new TerminalStatusReporter(sequence => {
      if (broken) throw Error('EPIPE');
      writes.push(sequence);
    }, { SIADA_PROGRAM_STATUS: '1' }, () => true);
    reporter.startProbe();
    reporter.beginTurn();
    reporter.setTodoProgress(1, 2);
    reporter.setActivity('Thinking');
    reporter.setSubAgents([{ id: 'old', title: 'Old', status: 'running' }]);
    broken = true;
    reporter.resetSession();
    broken = false;
    reporter.beginTurn();
    expect(reports(writes.at(-1)!)).toEqual(['state=clear', 'state=working:app=siada']);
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

describe('direct Orca fallback', () => {
  const orca = { TERM_PROGRAM: 'Orca' };
  function frames(output: string) {
    return [...output.matchAll(/\x1b\]9999;([^\x07]*)\x07/g)].map(match => JSON.parse(match[1]));
  }

  it.each(['DA1', 'timeout'])('uses one protocol after %s and preserves child timing and outcomes', reason => {
    vi.useFakeTimers();
    const { reporter, output } = harness(undefined, true, orca);
    reporter.startProbe();
    reporter.beginTurn();
    if (reason === 'DA1') reporter.acceptDA1();
    else vi.advanceTimersByTime(1501);
    reporter.acceptResponse('7501;?');
    reporter.setActivity('Running tools');
    reporter.setTodoProgress(1, 4);
    const child = { id: 'sa_12345678', title: 'private task', status: 'running' } as const;
    reporter.setSubAgents([child]);
    const first = frames(output()).at(-1);
    expect(first).toMatchObject({
      state: 'working', agentType: 'siada', prompt: '', toolInput: 'Running tools 25%',
      subagents: [{ id: 'agents/sa_12345678', startedAt: Date.now() }],
    });
    vi.advanceTimersByTime(10);
    reporter.setSubAgents([child]);
    expect(frames(output()).at(-1)).toEqual(first);
    reporter.report({ state: 'blocked', kind: 'question', msg: 'private question' });
    expect(frames(output()).at(-1).state).toBe('waiting');
    reporter.resumeInput();
    reporter.finishTurn();
    expect(frames(output()).at(-1)).toMatchObject({ state: 'working', mainAgent: { state: 'done', outcome: 'success' } });
    reporter.setSubAgents([]);
    expect(frames(output()).at(-1).state).toBe('done');
    reporter.beginTurn();
    reporter.report({ state: 'blocked', kind: 'auth', msg: 'private credentials' });
    expect(frames(output()).at(-1).state).toBe('blocked');
    reporter.interruptTurn();
    expect(frames(output()).at(-1)).toMatchObject({ state: 'done', interrupted: true, mainAgent: { outcome: 'cancellation' } });
    reporter.beginTurn();
    reporter.report({ state: 'error', msg: 'private failure' });
    reporter.finishTurn();
    expect(frames(output()).at(-1).mainAgent.outcome).toBe('failure');
    reporter.resetSession();
    expect(frames(output()).at(-1).sessionBoundary).toBe(true);
    reporter.beginTurn();
    reporter.close();
    expect(frames(output()).at(-1).sessionBoundary).toBe(true);
    expect(reports(output())).toEqual(['?']);
    expect(output()).not.toContain('private');
    expect(vi.getTimerCount()).toBe(0);
  });

  it.each([
    [undefined, true, { ...orca, TMUX: 'tmux' }], [undefined, true, { ...orca, STY: 'screen' }],
    [undefined, true, { ...orca, TERM: 'dumb' }], [undefined, false, orca],
    ['0', true, orca], ['1', true, orca], [undefined, true, { TERM_PROGRAM: 'Other' }],
  ] as const)('skips fallback for mode %s, tty %s, env %j', (mode, tty, env) => {
    const { reporter, output } = harness(mode, tty, env);
    reporter.startProbe();
    reporter.acceptDA1();
    reporter.beginTurn();
    reporter.close();
    expect(frames(output())).toEqual([]);
    expect(output().includes('state=working')).toBe(mode === '1');
  });
});