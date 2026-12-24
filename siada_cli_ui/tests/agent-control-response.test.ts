import { afterEach, describe, expect, it, vi } from 'vitest';
import { SiadaACPClient } from '../src/acp/client.js';
import type { ClientConfig } from '../src/types/index.js';

vi.mock('../src/utils/logger.js', () => ({
  logger: {
    info: vi.fn(), warn: vi.fn(), error: vi.fn(), debug: vi.fn(),
    logStateChange: vi.fn(), logWithTiming: vi.fn(),
  },
  LogLevel: { INFO: 'info' },
}));

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

function setup() {
  const client = new SiadaACPClient({ workingDir: '.' } as ClientConfig);
  const send = vi.spyOn(client.adapter, 'sendAgentRequest').mockResolvedValue(undefined);
  const reply = (rootId = 'root', result: unknown = { agent_id: 'a', rootId: 'root' }, error?: string) =>
    client.adapter.emit('context/agentResponse', {
      requestId: send.mock.calls[0][0].requestId, rootId, result, error,
    });
  return { client, send, reply };
}

describe('agent control response correlation', () => {
  it('keeps a late reply after the UI deadline and applies it once', async () => {
    vi.useFakeTimers();
    const { client, reply } = setup();
    const late = vi.fn();
    const request = client.controlAgent({ rootId: 'root', agentId: 'a', action: 'resume' }, {
      onLateResponse: late,
    });
    const rejected = expect(request).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(15000);
    await rejected;
    reply('wrong-root');
    expect(late).not.toHaveBeenCalled();
    // The observed incident took almost six minutes to dispatch.
    await vi.advanceTimersByTimeAsync(6 * 60 * 1000);
    reply();
    reply();
    expect(late).toHaveBeenCalledTimes(1);
    expect(late).toHaveBeenCalledWith({ agent_id: 'a', rootId: 'root' }, undefined);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('does not retain ordinary controls after timeout and expires late correlation', async () => {
    vi.useFakeTimers();
    const first = setup();
    const rejected = expect(first.client.controlAgent({ rootId: 'root', action: 'interrupt' })).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(15000);
    await rejected;
    expect(vi.getTimerCount()).toBe(0);

    const second = setup();
    const late = vi.fn();
    const expired = expect(second.client.controlAgent({ rootId: 'root', action: 'resume' }, {
      onLateResponse: late,
    })).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(15000);
    await expired;
    await vi.advanceTimersByTimeAsync(10 * 60 * 1000);
    second.reply();
    expect(late).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('clears pending and late requests on process exit', async () => {
    vi.useFakeTimers();
    const { client, reply } = setup();
    const late = vi.fn();
    const expired = expect(client.controlAgent({ rootId: 'root', action: 'resume' }, {
      onLateResponse: late,
    })).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(15000);
    await expired;
    const active = expect(client.controlAgent({ rootId: 'root', action: 'get' })).rejects.toThrow('connection closed');
    client.adapter.emit('exit', 0);
    await active;
    reply();
    expect(late).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('reports late backend errors without resolving the expired promise', async () => {
    vi.useFakeTimers();
    const { client, reply } = setup();
    const late = vi.fn();
    const rejected = expect(client.controlAgent({ rootId: 'root', action: 'resume' }, {
      onLateResponse: late,
    })).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(15000);
    await rejected;
    reply('root', undefined, 'Unknown agent');
    expect(late).toHaveBeenCalledTimes(1);
    expect(late).toHaveBeenCalledWith({ agent_id: 'a', rootId: 'root' }, 'Unknown agent');
    expect(vi.getTimerCount()).toBe(0);
  });

  it('releases abandoned late correlations while preserving timely cache replies', async () => {
    vi.useFakeTimers();
    const first = setup();
    const selection = new AbortController();
    const late = vi.fn();
    const timedOut = expect(first.client.controlAgent({ rootId: 'root', action: 'resume' }, {
      onLateResponse: late, lateResponseSignal: selection.signal,
    })).rejects.toThrow('timed out');
    await vi.advanceTimersByTimeAsync(15000);
    await timedOut;
    selection.abort();
    first.reply();
    expect(late).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);

    const second = setup();
    const changed = new AbortController();
    const timely = second.client.controlAgent({ rootId: 'root', action: 'resume' }, {
      onLateResponse: late, lateResponseSignal: changed.signal,
    });
    changed.abort();
    second.reply();
    await expect(timely).resolves.toMatchObject({ agent_id: 'a' });
    expect(vi.getTimerCount()).toBe(0);
  });
});