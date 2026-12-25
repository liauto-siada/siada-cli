import { describe, expect, it, vi } from 'vitest';
import { mergePulledHistory, normalizeHistory } from '../history.js';
import { SiadaACPClient } from '../../../../acp/client.js';

describe('normalizeHistory', () => {
  it('marks plain assistant text as an answer so replays match live rendering', () => {
    const [answer, system] = normalizeHistory({
      sessionId: 'sess-1',
      messages: [
        { eventId: 'a-1', role: 'assistant', content: 'Long answer' },
        { eventId: 's-1', role: 'system', content: 'Notice' },
      ],
    });
    expect(answer).toMatchObject({
      type: 'agent',
      content: 'Long answer',
      metadata: { subtype: 'answer' },
    });
    expect(system.metadata).toBeUndefined();
  });

  it('restores command echoes, notices, hooks, errors, command results, and interrupts while skipping legacy shell items', () => {
    const messages = normalizeHistory({
      sessionId: 'sess-1',
      snapshotId: 'snap-1',
      messages: [
        {
          eventId: 'e-1',
          role: 'user',
          type: 'user',
          content: '/model',
          author: 'You',
          timestamp: '2026-01-01T00:00:01.000Z',
        },
        {
          eventId: 'e-2',
          role: 'assistant',
          type: 'agent',
          subtype: 'tool_use',
          content: 'Reasoning effort carried over: high',
          timestamp: '2026-01-01T00:00:02.000Z',
        },
        {
          eventId: 'e-3',
          role: 'assistant',
          type: 'tool',
          subtype: 'shell',
          author: 'system',
          content: 'Executed: ls',
          timestamp: '2026-01-01T00:00:03.000Z',
        },
        {
          eventId: 'e-4',
          role: 'assistant',
          type: 'agent',
          subtype: 'hook',
          content: 'Hook warning text',
          hookEvent: 'PreToolUse',
          hookStatus: 'blocked',
          timestamp: '2026-01-01T00:00:04.000Z',
        },
        {
          eventId: 'e-5',
          role: 'assistant',
          type: 'agent',
          subtype: 'error',
          content: 'Upstream failed',
          timestamp: '2026-01-01T00:00:05.000Z',
        },
        {
          eventId: 'e-6',
          role: 'assistant',
          type: 'agent',
          subtype: 'slash_command_result',
          content: 'Model: synthetic',
          command: 'status',
          commandId: 'cmd-1',
          timestamp: '2026-01-01T00:00:06.000Z',
        },
        {
          eventId: 'e-7',
          role: 'system',
          type: 'system',
          author: 'System',
          content: 'Execution interrupted',
          timestamp: '2026-01-01T00:00:07.000Z',
        },
      ],
    });

    expect(messages).toHaveLength(6);
    expect(messages[0]).toMatchObject({
      id: 'history_sess-1_e-1',
      type: 'user',
      content: '/model',
      author: 'You',
    });
    expect(messages[1]).toMatchObject({
      id: 'history_sess-1_e-2',
      type: 'agent',
      content: 'Reasoning effort carried over: high',
      metadata: { subtype: 'tool_use' },
    });
    expect(messages[2]).toMatchObject({
      id: 'history_sess-1_e-4',
      type: 'agent',
      content: 'Hook warning text',
      metadata: {
        subtype: 'hook',
        eventType: 'hook',
        hookEvent: 'PreToolUse',
        hookStatus: 'blocked',
      },
    });
    expect(messages[3]).toMatchObject({
      id: 'history_sess-1_e-5',
      type: 'agent',
      content: 'Upstream failed',
      metadata: { subtype: 'error', eventType: 'error' },
    });
    expect(messages[4]).toMatchObject({
      id: 'history_sess-1_e-6',
      type: 'agent',
      content: 'Model: synthetic',
      metadata: {
        subtype: 'slash_command_result',
        command: 'status',
        commandId: 'cmd-1',
        isStreaming: false,
        streamEnd: true,
      },
    });
    expect(messages[5]).toMatchObject({
      id: 'history_sess-1_e-7',
      type: 'system',
      author: 'System',
      content: 'Execution interrupted',
    });
  });
});

describe('mergePulledHistory', () => {
  it.each(['ordinary input', '/goal Check tools'])('keeps the committed position for %s', content => {
    const history = normalizeHistory({ sessionId: 'session', messages: [
      { eventId: 'older', role: 'user', content, submissionId: 'older-submission' },
      { eventId: 'current', role: 'user', content, submissionId: 'current-submission' },
      { eventId: 'reply', role: 'assistant', content: 'Reply', submissionId: 'current-submission' },
    ] });
    const local = { ...history[1], id: 'local', metadata: { localSubmissionId: 'current-submission' } };
    expect(mergePulledHistory([local], history, local.id, true)).toEqual(history);
    expect(mergePulledHistory([local], [history[0]], local.id, true)).toEqual([history[0], local]);
    const ambiguous = [...history, { ...history[1], id: 'another-event' }];
    expect(mergePulledHistory([local], ambiguous, local.id, true)).toEqual([...ambiguous, local]);
  });

  it.each([true, false])('keeps one row for the pending command (snapshot=%s)', snapshot => {
    const command = '/goal Check the tool modules';
    const history = normalizeHistory({
      sessionId: 'sess-1',
      messages: [
        { eventId: 'older', role: 'user', content: command, commandEchoRequestId: 'other-request' },
        { eventId: 'current', role: 'user', content: command, commandEchoRequestId: 'current-request' },
      ],
    });
    const pending = { ...history[1], id: 'pending', metadata: { ...history[1].metadata, sendPending: true } };

    expect(mergePulledHistory([pending], history, pending.id, snapshot)).toEqual([history[0], pending]);
    expect(mergePulledHistory([], history, null, snapshot)).toEqual(history);
  });

  it('replaces a previously replayed goal echo when the committed input arrives', () => {
    const [echo, committed] = normalizeHistory({ sessionId: 'session', messages: [
      { eventId: 'echo', role: 'user', content: '/goal Ship it', commandEchoRequestId: 'submission' },
      { eventId: 'committed', role: 'user', content: '/goal Ship it', submissionId: 'submission' },
    ] });
    expect(mergePulledHistory([echo], [committed], null, false)).toEqual([committed]);
    expect(mergePulledHistory([committed], [echo, committed], null, false)).toEqual([committed]);
  });
});

describe('SiadaACPClient transcript operation reporting', () => {
  it('filters read-only/sensitive commands and reports command echo only', () => {
    const reported: Array<{ type: string; payload: Record<string, unknown>; requestId: string }> = [];
    const client = Object.create(SiadaACPClient.prototype) as SiadaACPClient;
    (client as any).adapter = {
      createHistoryOperation: vi.fn((type: string, payload: Record<string, unknown>) => ({
        type, payload, requestId: 'echo-request',
      })),
      reportHistoryOperation: vi.fn((op: any) => {
        if (op) reported.push(op);
      }),
    };

    client.reportCommandEcho('/diff');
    client.reportCommandEcho('/btw question');
    client.reportCommandEcho('/clear');
    client.reportCommandEcho('/login');
    client.reportCommandEcho('/tmp/example.py explain');
    client.reportCommandEcho('// comment');
    client.reportCommandEcho('plain prompt');
    expect(client.reportCommandEcho('  /model  ')).toBe('echo-request');

    expect(reported).toEqual([
      { type: 'ui.command_echo', payload: { text: '/model' }, requestId: 'echo-request' },
    ]);
  });
});
