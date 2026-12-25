/**
 * SiadaACPAdapter session/update routing tests.
 */

import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { describe, it, expect, vi } from 'vitest';
import { SiadaACPAdapter } from '../adapter.js';
import { SiadaACPClient } from '../client.js';
import { logger } from '../../utils/logger.js';

describe('command output during a live model stream', () => {
  it.each(['status', 'diff'])('keeps %s output independent of the active animation and stream', command => {
    const adapter = new SiadaACPAdapter();
    const result = vi.fn(), stop = vi.fn(), message = vi.fn();
    adapter.on('ui:commandResult', result);
    adapter.on('animation:stop', stop);
    adapter.on('message', message);
    const stream = { isActive: true, content: ['unfinished model output'] };
    (adapter as any).streamingBuffer = stream;
    const params = { commandId: 'q', requestId: 'r', command, content: 'synthetic query output' };
    (adapter as any).tryParseACPJson(JSON.stringify({
      jsonrpc: '2.0', method: 'ui/commandResult', params,
    }));
    expect(result).toHaveBeenCalledWith(params);
    expect((adapter as any).streamingBuffer).toBe(stream);
    expect((adapter as any).slashCommandBuffer).toBeNull();
    expect(stop).not.toHaveBeenCalled();
    expect(message).not.toHaveBeenCalled();
  });

  it('routes the SDK underscore-prefixed extension notification to the same event', () => {
    const adapter = new SiadaACPAdapter();
    const result = vi.fn();
    adapter.on('ui:commandResult', result);
    const params = { commandId: 'q', requestId: 'r', command: 'diff', content: 'synthetic query output' };
    expect((adapter as any).tryParseACPJson(JSON.stringify({
      jsonrpc: '2.0', method: '_ui/commandResult', params,
    }))).toBe(true);
    expect(result).toHaveBeenCalledWith(params);
  });

  it('routes lazily loaded diff file patches to the diff pane event', () => {
    const adapter = new SiadaACPAdapter();
    const result = vi.fn();
    adapter.on('ui:diffFileResult', result);
    const params = { requestId: 'r', path: 'src/a.ts', content: '+one', error: false };
    for (const method of ['ui/diffFileResult', '_ui/diffFileResult']) {
      expect((adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method, params,
      }))).toBe(true);
    }
    expect(result).toHaveBeenCalledWith(params);
  });
});

describe('model switch notifications', () => {
  it.each([undefined, 1_000_000])('routes ui/modelChanged with context limit %s', contextMax => {
    const adapter = new SiadaACPAdapter();
    const changed = vi.fn();
    adapter.on('ui:modelChanged', changed);
    const params = { model: 'synthetic-model', ...(contextMax === undefined ? {} : { contextMax }) };
    for (const method of ['ui/modelChanged', '_ui/modelChanged']) {
      expect((adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method, params,
      }))).toBe(true);
    }
    expect(changed).toHaveBeenCalledWith(params);
    expect(changed).toHaveBeenCalledTimes(2);
  });
});

describe('ACP log correlation', () => {
  it('binds observation metadata to the current session and leaves interactive replies out', async () => {
    const client = new SiadaACPClient({} as any);
    const write = vi.fn(() => true);
    (client as any).connected = true;
    (client.adapter as any).process = { stdin: { write, writable: true } };
    (client.adapter as any).isReady = true;
    const bind = (params: Record<string, unknown>) => (client.adapter as any).tryParseACPJson(JSON.stringify({
      jsonrpc: '2.0', method: 'ui/historyOperationBinding', params,
    }));
    const frame = (index: number) => JSON.parse(write.mock.calls[index][0].split('\n')[1]);
    await client.sendMessage('ordinary input', undefined, { requestId: 'old-client-request' });
    expect(frame(0)._meta.historyOperation).toBeUndefined();

    bind({ sessionId: 'session-one', binding: 'connection-one' });
    await client.sendMessage('queued content', ['synthetic.png'], { requestId: 'steer-request', queueId: 'queue-one' });
    expect(frame(1)._meta.historyOperation).toMatchObject({
      sessionId: 'session-one', binding: 'connection-one', requestId: 'steer-request',
      type: 'ui.steering_submitted', payload: { input_kind: 'multimodal', queue_id: 'queue-one' },
    });
    expect(JSON.stringify(frame(1)._meta.historyOperation)).not.toContain('queued content');
    expect(JSON.stringify(frame(1)._meta.historyOperation)).not.toContain('synthetic.png');
    await client.sendMessage('interactive reply', undefined, { historyObservation: false });
    expect(frame(2)._meta.historyOperation).toBeUndefined();

    bind({ sessionId: 'session-two', binding: 'connection-two' });
    await client.sendMessage('/undo checkpoint-one', undefined, { requestId: 'undo-request' });
    expect(frame(3)._meta.historyOperation).toMatchObject({
      sessionId: 'session-two', binding: 'connection-two', requestId: 'undo-request',
      type: 'ui.command_invoked', payload: { command: 'undo', checkpoint_id: 'checkpoint-one' },
    });
    client.cancelPendingQueue();
    expect(frame(4).method).toBe('queue/cancelPending');
    expect(frame(5)).toMatchObject({
      method: 'ui/historyOperation', params: { type: 'ui.cancel_requested', payload: { target_kind: 'queue' } },
    });
  });

  it('transmits the diff caller request ID through the real client and adapter', async () => {
    const client = new SiadaACPClient({} as any);
    const write = vi.fn(() => true);
    (client as any).connected = true;
    (client.adapter as any).process = { stdin: { write, writable: true } };
    (client.adapter as any).isReady = true;
    await client.sendMessage('/diff', undefined, { requestId: 'diff-request' });
    const envelope = JSON.parse(write.mock.calls[0][0].split('\n')[1]);
    expect(envelope.prompt).toBe('/diff');
    expect(envelope._meta.siadaLog.requestId).toBe('diff-request');
    expect(envelope.queue_id).toBeUndefined();
  });

  it('transmits a unique request identifier without altering prompt or image fields', async () => {
    const adapter = new SiadaACPAdapter();
    const write = vi.fn(() => true);
    (adapter as any).process = { stdin: { write, writable: true } };
    (adapter as any).isReady = true;
    const params = { prompt: '/status\n<<<SIADA_MSG_END>>>', image_paths: ['synthetic.png'], queue_id: 'q' };
    await adapter.sendMessage({ jsonrpc: '2.0', id: '1', method: 'agent/execute', params });
    await adapter.sendMessage({ jsonrpc: '2.0', id: '2', method: 'agent/execute', params });
    const envelopes = write.mock.calls.map(([frame]) => JSON.parse(frame.split('\n')[1]));
    expect(envelopes[0].prompt).toBe(params.prompt);
    expect(envelopes[0].image_paths).toEqual(params.image_paths);
    expect(envelopes[0].queue_id).toBe('q');
    expect(envelopes[0]._meta.siadaLog.requestId).toBeTruthy();
    expect(envelopes[0]._meta.siadaLog.requestId).not.toBe(envelopes[1]._meta.siadaLog.requestId);
    await adapter.sendMessage({ jsonrpc: '2.0', id: '3', method: 'agent/stop', params: {} });
    expect(write.mock.calls[2][0]).toContain('\x03');
  });

  it('preserves stream metadata alongside log metadata', () => {
    const adapter = new SiadaACPAdapter();
    const events: any[] = [];
    adapter.on('message', event => events.push(event));
    const spy = vi.spyOn(logger, 'debug');
    (adapter as any).tryParseACPJson(JSON.stringify({
      jsonrpc: '2.0', method: 'session/update',
      params: {
        reason: 'message_chunk', content: 'synthetic',
        metadata: { chunkType: 'answer', streamStartId: 'stream' },
        _meta: { siadaLog: { sessionId: 's', requestId: 'r', agent: 'CodeAgent' } },
      },
    }));
    expect(events[0].data.streamStartId).toBe('stream');
    expect(events[0].data.subtype).toBe('answer');
    spy.mockRestore();
  });
});

describe('SiadaACPAdapter handleACPSessionUpdate', () => {
  it.each([
    { label: 'first byte of a Chinese character', text: '本', offset: 1 },
    { label: 'second byte of a Chinese character', text: '本', offset: 2 },
    { label: 'third byte of an emoji', text: '🌏', offset: 3 },
    { label: 'spaces inside the notice', text: '  ', offset: 2 },
    { label: 'a read larger than 64 KiB', text: '本', offset: 1, largeRead: true },
  ])('preserves hook text at $label', ({ text, offset, largeRead }) => {
    const client = new SiadaACPClient({} as any);
    const stdout = new PassThrough();
    const child = Object.assign(new EventEmitter(), { stdout });
    (client.adapter as any).process = child;
    (client.adapter as any).setupEventHandlers();
    const message = vi.fn();
    client.on('agentMessage', message);

    const content = '**本轮提醒**\n  保留中文和表情 🌏';
    const frame = Buffer.from('\x1e' + JSON.stringify({
      jsonrpc: '2.0', method: 'session/update',
      params: { reason: 'lifecycle_event', type: 'hook', content,
        hook_event: 'UserPromptSubmit', hook_status: 'notification', timestamp: 123 },
    }) + '\n');

    const boundary = frame.indexOf(text) + offset;
    if (largeRead) {
      // Put the 64 KiB boundary inside 本, followed by the rest of the notice.
      const prefix = ' '.repeat(65536 - 1 - boundary) + '\n';
      stdout.end(Buffer.concat([Buffer.from(prefix), frame]));
    } else {
      stdout.write(frame.subarray(0, boundary));
      expect(message).not.toHaveBeenCalled();
      stdout.end(frame.subarray(boundary));
    }

    expect(message).toHaveBeenCalledOnce();
    expect(message).toHaveBeenCalledWith(expect.objectContaining({
      content,
      metadata: expect.objectContaining({ hookEvent: 'UserPromptSubmit' }),
    }));
  });

  it.each(['notification', 'blocked', 'stopped'])('routes %s hook feedback independently of errors and tools', status => {
    const client = new SiadaACPClient({} as any);
    const adapter = client.adapter;
    const received: any[] = [];
    const messages: any[] = [];
    client.on('agentMessage', message => messages.push(message));
    adapter.on('message', event => received.push(event));
    (adapter as any).tryParseACPJson(JSON.stringify({
      jsonrpc: '2.0', method: 'session/update',
      params: { reason: 'lifecycle_event', type: 'hook', content: 'Synthetic hook notice',
        hook_event: 'PreToolUse', hook_status: status, timestamp: 123 },
    }));
    expect(received).toHaveLength(1);
    expect(received[0].data).toMatchObject({
      content: 'Synthetic hook notice', subtype: 'hook', isStreaming: false, streamEnd: true,
      metadata: { eventType: 'hook', hookEvent: 'PreToolUse', hookStatus: status },
    });
    expect(messages).toHaveLength(1);
    expect(messages[0].metadata).toMatchObject({
      subtype: 'hook', eventType: 'hook', hookEvent: 'PreToolUse', hookStatus: status,
    });
  });

  it('preserves lifecycle errors as errors instead of tool output', () => {
    const adapter = new SiadaACPAdapter();
    const received: any[] = [];
    adapter.on('message', event => received.push(event));
    (adapter as any).tryParseACPJson(JSON.stringify({
      jsonrpc: '2.0', method: 'session/update',
      params: { reason: 'lifecycle_event', type: 'error',
        content: 'The system is currently experiencing high demand.',
        timestamp: '2026-01-01T00:00:00Z' },
    }));
    expect(received).toHaveLength(1);
    expect(received[0].data).toMatchObject({
      content: 'The system is currently experiencing high demand.',
      subtype: 'error', isStreaming: false, streamEnd: true,
      metadata: { eventType: 'error' },
    });
  });

  it.each(['ui/loginDismiss', 'ui/loginCancelled', 'ui/loginError'])(
    'closes the login selector on %s',
    method => {
      const adapter = new SiadaACPAdapter();
      const dismissed = vi.fn();
      adapter.on('ui:loginDismiss', dismissed);
      (adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method, params: { reason: 'synthetic cancellation' },
      }));
      expect(dismissed).toHaveBeenCalledOnce();
      expect(dismissed).toHaveBeenCalledWith({ reason: 'synthetic cancellation' });
    },
  );

  it("routes reason 'restore_input' to an 'input:restore' event carrying the content", () => {
    const adapter = new SiadaACPAdapter();
    const received: Array<{ content: string }> = [];
    adapter.on('input:restore', (data: { content: string }) => { received.push(data); });

    (adapter as any).handleACPSessionUpdate({
      params: { reason: 'restore_input', content: 'fix the bug' },
    });

    expect(received).toEqual([{ content: 'fix the bug' }]);
  });

  it.each(['request_user_input', 'user_input_closed'])(
    'ignores retired question notification %s without changing input readiness',
    (reason) => {
      const adapter = new SiadaACPAdapter();
      const emit = vi.spyOn(adapter, 'emit');

      (adapter as any).handleACPSessionUpdate({
        params: {
          reason,
          metadata: { request_id: 'retired-request', status: 'waiting' },
        },
      });

      expect(emit).not.toHaveBeenCalled();

      (adapter as any).handleACPSessionUpdate({
        params: { reason: 'input_ready', metadata: { animation_control: 'stop' } },
      });
      expect(emit.mock.calls).toEqual([['turn:end'], ['animation:stop']]);
    },
  );

  it('continues to route password input independently of retired question tools', () => {
    const adapter = new SiadaACPAdapter();
    const received: unknown[] = [];
    adapter.on('interactive:input', (data) => received.push(data));

    (adapter as any).handleACPSessionUpdate({
      params: {
        reason: 'interactive_input_request',
        content: 'Password:',
        metadata: { inputType: 'password', isPassword: true },
      },
    });

    expect(received).toEqual([{
      prompt: 'Password:', inputType: 'password', isPassword: true,
    }]);
  });
});

describe('SiadaACPAdapter readiness (banner_info)', () => {
  const banner = {
    params: { reason: 'banner_info', content: '{}', metadata: { type: 'banner' } },
  };

  it('marks ready even after waitForReady already timed out', () => {
    // First login (e.g. configuring a Custom Provider) can exceed the 30s
    // waitForReady timeout, whose handler clears readyResolver but leaves
    // isReady false. The banner then arrives late and must still mark ready,
    // otherwise isConnected() stays false and every send reports "Not connected".
    const adapter = new SiadaACPAdapter();
    (adapter as any).readyResolver = null;
    (adapter as any).isReady = false;

    (adapter as any).handleACPSessionUpdate(banner);

    expect((adapter as any).isReady).toBe(true);
  });

  it('is adapter-ready once the late banner arrives', () => {
    const adapter = new SiadaACPAdapter();
    (adapter as any).readyResolver = null;
    (adapter as any).isReady = false;
    (adapter as any).process = { exitCode: null };

    (adapter as any).handleACPSessionUpdate(banner);

    expect(adapter.isAdapterReady()).toBe(true);
  });

  it('resolves and clears a pending waitForReady resolver', () => {
    const adapter = new SiadaACPAdapter();
    const resolve = vi.fn();
    (adapter as any).isReady = false;
    (adapter as any).readyResolver = resolve;

    (adapter as any).handleACPSessionUpdate(banner);

    expect(resolve).toHaveBeenCalledOnce();
    expect((adapter as any).readyResolver).toBeNull();
    expect((adapter as any).isReady).toBe(true);
  });
});

describe('session_refs transport', () => {
  it('transmits session_refs alongside prompt and image_paths without altering existing fields', async () => {
    const client = new SiadaACPClient({} as any);
    const write = vi.fn(() => true);
    (client as any).connected = true;
    (client.adapter as any).process = { stdin: { write, writable: true } };
    (client.adapter as any).isReady = true;

    const sessionRefs = [
      {
        session_id: 'sess_ref_42',
        project_root: '/synthetic/repo',
        project_hash: 'b'.repeat(64),
        title: 'Referenced session',
      },
    ];
    await client.sendMessage('check #[session-sess_ref_42]', ['synthetic.png'], {
      queueId: 'q-42',
      sessionRefs,
    });

    const envelope = JSON.parse(write.mock.calls[0][0].split('\n')[1]);
    expect(envelope.prompt).toBe('check #[session-sess_ref_42]');
    expect(envelope.image_paths).toEqual(['synthetic.png']);
    expect(envelope.queue_id).toBe('q-42');
    expect(envelope.session_refs).toEqual(sessionRefs);
  });

  it('omits session_refs when empty or undefined and preserves Unicode titles', async () => {
    const client = new SiadaACPClient({} as any);
    const write = vi.fn(() => true);
    (client as any).connected = true;
    (client.adapter as any).process = { stdin: { write, writable: true } };
    (client.adapter as any).isReady = true;

    await client.sendMessage('plain message', undefined, { sessionRefs: [] });
    const plainEnvelope = JSON.parse(write.mock.calls[0][0].split('\n')[1]);
    expect(plainEnvelope.prompt).toBe('plain message');
    expect('session_refs' in plainEnvelope).toBe(false);
    expect('image_paths' in plainEnvelope).toBe(false);

    const unicodeRefs = [
      {
        session_id: '1795879912345678',
        project_hash: 'e'.repeat(64),
        title: '分析当前仓库：JSONL 迁移',
      },
    ];
    await client.sendMessage('参考 #[session-1795879912345678]', undefined, {
      sessionRefs: unicodeRefs,
    });
    const unicodeEnvelope = JSON.parse(write.mock.calls[1][0].split('\n')[1]);
    expect(unicodeEnvelope.session_refs).toEqual(unicodeRefs);
  });
});

describe('transcript recovery history operations', () => {
  it('propagates silent flag only when interrupting silently and reports command echoes without logging payloads', async () => {
    const client = new SiadaACPClient({} as any);
    const write = vi.fn(() => true);
    const kill = vi.fn();
    (client as any).connected = true;
    (client.adapter as any).process = { pid: 12345, kill, stdin: { write, writable: true, destroyed: false } };
    (client.adapter as any).isReady = true;
    (client.adapter as any).tryParseACPJson(JSON.stringify({
      jsonrpc: '2.0',
      method: 'ui/historyOperationBinding',
      params: { sessionId: 'sess-rec', binding: 'bind-rec' },
    }));

    const frame = (index: number) => JSON.parse(write.mock.calls[index][0].split('\n')[1]);
    const infoSpy = vi.spyOn(logger, 'info');

    // Excluded read-only/sensitive commands and absolute file paths must not be reported.
    client.reportCommandEcho('/diff');
    client.reportCommandEcho('/btw quick check');
    client.reportCommandEcho('__LOGIN_CHOICE__:1');
    client.reportCommandEcho('/tmp/example.py fix this');
    client.reportCommandEcho('// comment line');
    expect(write).toHaveBeenCalledTimes(0);
    expect('reportShellExecuted' in client).toBe(false);

    // Regular slash command echo is reported without leaking payload values into INFO logs.
    client.reportCommandEcho('/model');
    expect(frame(0)).toMatchObject({
      method: 'ui/historyOperation',
      params: { type: 'ui.command_echo', payload: { text: '/model' } },
    });
    const serializedLogs = JSON.stringify(infoSpy.mock.calls);
    expect(serializedLogs).not.toContain('/model');
    infoSpy.mockRestore();

    // Normal interrupt omits silent; silent interrupt includes silent: true.
    // The cancel operation is emitted before \x03 so the backend records it prior to SIGINT.
    await client.interrupt();
    expect(frame(1)).toMatchObject({
      method: 'ui/historyOperation',
      params: { type: 'ui.cancel_requested', payload: { target_kind: 'turn' } },
    });
    expect(frame(1).params.payload).not.toHaveProperty('silent');
    expect(write.mock.calls[2][0]).toContain('\x03');

    await client.interrupt({ silent: true });
    expect(frame(3)).toMatchObject({
      method: 'ui/historyOperation',
      params: { type: 'ui.cancel_requested', payload: { target_kind: 'turn', silent: true } },
    });
    expect(write.mock.calls[4][0]).toContain('\x03');
  });
});
