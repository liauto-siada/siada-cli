import React from 'react';
import { PassThrough } from 'node:stream';
import { render, Text } from '@jrichman/ink';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ClientConfig } from '../src/types/index.js';

const status = vi.hoisted(() => ({ value: 'idle', history: [] as string[] }));
vi.mock('../src/utils/programStatus.js', () => {
  const record = (value: string) => { status.value = value; status.history.push(value); };
  return {
    beginProgramStatusTurn: () => record('working'),
    finishProgramStatusTurn: () => {
      if (status.value === 'working') record('done');
    },
    interruptProgramStatusTurn: () => record('idle'),
    reportProgramStatus: vi.fn((report: { state: string }) => record(report.state)),
    resetProgramStatusSession: () => record('idle'),
    resumeProgramStatusInput: () => { if (status.value === 'blocked') record('working'); },
    setProgramStatusSubAgents: vi.fn(),
    setProgramStatusActivity: vi.fn(),
    setProgramStatusProgress: vi.fn(),
    setProgramStatusTitle: vi.fn(),
  };
});
vi.mock('../src/utils/logger.js', () => ({
  LogLevel: { DEBUG: 0, INFO: 1, WARN: 2, ERROR: 3 },
  logger: {
    debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn(),
    logACPMessage: vi.fn(), logStateChange: vi.fn(), logWithTiming: vi.fn(),
    setSessionId: vi.fn(),
    withContext: (_context: unknown, run: () => unknown) => run(),
  },
}));
import { SiadaACPAdapter } from '../src/acp/adapter.js';
import { SiadaACPClient } from '../src/acp/client.js';
import { useACP } from '../src/hooks/useAcp/index.js';
import { cacheHitForAgent } from '../src/utils/cacheUsage.js';
import { reportProgramStatus, setProgramStatusActivity, setProgramStatusProgress } from '../src/utils/programStatus.js';

beforeEach(() => {
  vi.clearAllMocks();
  status.value = 'idle';
  status.history = [];
  vi.spyOn(SiadaACPAdapter.prototype, 'start').mockResolvedValue(undefined);
  vi.spyOn(SiadaACPAdapter.prototype, 'isAdapterReady').mockReturnValue(true);
  vi.spyOn(SiadaACPClient.prototype, 'sendMessage').mockResolvedValue(undefined);
});
afterEach(() => vi.restoreAllMocks());

async function mountEvents() {
  let client: SiadaACPClient | null = null;
  let send: ReturnType<typeof useACP>['sendMessage'];
  let tokenSpeed: ReturnType<typeof useACP>['tokenSpeed'];
  let uiState: ReturnType<typeof useACP>;
  const stdout = Object.assign(new PassThrough(), { columns: 100, rows: 24 });
  const config = { workingDir: '.', model: 'test' } as ClientConfig;
  function Harness() {
    const state = useACP(config);
    uiState = state;
    client = state.client;
    send = state.sendMessage;
    tokenSpeed = state.tokenSpeed;
    return <Text>test</Text>;
  }
  const app = render(<Harness />, {
    stdout, stdin: new PassThrough(), patchConsole: false, exitOnCtrlC: false, maxFps: 0,
  });
  await vi.waitFor(() => expect(client).not.toBeNull());
  return {
    update(reason: string, metadata: object = {}, content = '') {
      (client!.adapter as any).handleACPSessionUpdate({ params: { reason, metadata, content } });
    },
    lifecycle(type: string, content = '', fields: object = {}) {
      (client!.adapter as any).handleACPSessionUpdate({
        params: { reason: 'lifecycle_event', type, content, animation_control: 'stop', ...fields },
      });
    },
    send(content: string, queueId?: string) { return send(content, undefined, { queueId }); },
    speed() { return tokenSpeed; },
    loading() { return uiState.loading; },
    activeStep() { return uiState.activeStep; },
    backendExit() { client!.adapter.emit('exit', 1); },
    interactiveInput() { return uiState.interactiveInput; },
    messages() { return uiState.messages; },
    usage() { return uiState.tokenUsage; },
    hit(agentId: string | null = null) { return cacheHitForAgent(uiState.cacheUsageByAgent, uiState.sessionId, agentId); },
    notify(method: string, params: object) {
      expect((client!.adapter as any).tryParseACPJson(JSON.stringify({
        jsonrpc: '2.0', method, params,
      }))).toBe(true);
    },
    usageUpdate(data: { context_size: number; context_max: number; message: string }) {
      (client!.adapter as any).handleACPSessionUpdate({
        params: { reason: 'lifecycle_event', type: 'token_usage', ...data },
      });
    },
    speedUpdate(data: object) {
      (client!.adapter as any).handleACPSessionUpdate({
        params: { reason: 'lifecycle_event', type: 'token_speed', ...data },
      });
    },
    close() { app.unmount(); app.cleanup(); },
  };
}

describe('agent status across real ACP event dispatch', () => {
  it('forwards activity labels and confirmed todo counts without task text', async () => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      for (const type of ['thinking', 'tool_call', 'answer']) {
        ui.lifecycle('message_start', 'private', { message_type: type, message_id: type });
      }
      expect(vi.mocked(setProgramStatusActivity).mock.calls).toEqual([
        ['Thinking'], ['Running tools'], ['Writing response'],
      ]);
      ui.notify('context/todoState', { todos: [
        { content: 'private', status: 'completed' }, { content: 'next', status: 'in_progress' },
      ] });
      ui.notify('context/todoState', { todos: [] });
      expect(vi.mocked(setProgramStatusProgress).mock.calls).toEqual([[1, 2], [0, 0]]);
      expect(status.value).toBe('working');
    } finally { ui.close(); }
  });

  it.each([
    [{ inputType: 'password' }, 'auth', 'Waiting for credentials'],
    [{ isPassword: true }, 'auth', 'Waiting for credentials'],
    [{ inputType: 'confirmation' }, 'permission', 'Approval required'],
    [{ inputType: 'text' }, 'question', 'Answer required'],
  ] as const)('keeps %j prompt text out of the status message', async (metadata, kind, msg) => {
    const ui = await mountEvents();
    try {
      ui.update('interactive_input_request', metadata, 'private prompt');
      expect(reportProgramStatus).toHaveBeenLastCalledWith({ state: 'blocked', kind, msg });
    } finally { ui.close(); }
  });

  it('restores the running activity indicator after an interactive prompt is cancelled', async () => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      await vi.waitFor(() => expect(ui.loading()).toBe(true));

      ui.update('interactive_input_request', { inputType: 'text' }, 'Continue?');
      await vi.waitFor(() => expect(ui.loading()).toBe(false));
      expect(ui.interactiveInput()).toMatchObject({ prompt: 'Continue?', inputType: 'text' });

      ui.update('interactive_input_cancel', { cancelReason: 'timeout' });
      await vi.waitFor(() => expect(ui.interactiveInput()).toBeNull());
      expect(ui.loading()).toBe(true);

      ui.lifecycle('message_start', '', { message_type: 'tool_call', message_id: 'after-cancel' });
      expect(ui.loading()).toBe(true);

      ui.update('input_ready', { animation_control: 'stop' });
      await vi.waitFor(() => expect(ui.loading()).toBe(false));
    } finally { ui.close(); }
  });

  it.each([false, true])('does not restart a finished turn after timeout (prompt was shown: %s)', async hadPrompt => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      await vi.waitFor(() => expect(ui.loading()).toBe(true));
      if (hadPrompt) ui.update('interactive_input_request', {}, 'Continue?');
      ui.update('input_ready', { animation_control: 'stop' });
      await vi.waitFor(() => expect(ui.loading()).toBe(false));
      if (hadPrompt) expect(ui.interactiveInput()).toMatchObject({ prompt: 'Continue?' });

      ui.update('interactive_input_cancel', { cancelReason: 'timeout' });
      await vi.waitFor(() => expect(ui.messages().some(message => message.content === 'Command timed out')).toBe(true));
      expect(ui.loading()).toBe(false);
      expect(ui.interactiveInput()).toBeNull();
    } finally { ui.close(); }
  });

  it('clears the activity indicator when the backend exits after an interactive timeout', async () => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      ui.update('interactive_input_request', {}, 'Continue?');
      await vi.waitFor(() => expect(ui.interactiveInput()).not.toBeNull());
      expect(ui.loading()).toBe(false);

      ui.update('interactive_input_cancel', { cancelReason: 'timeout' });
      ui.lifecycle('message_start', '', { message_type: 'tool_call', message_id: 'before-exit' });
      await vi.waitFor(() => expect(ui.loading()).toBe(true));
      expect(ui.activeStep()).toBe('tool_execution');

      ui.backendExit();
      await vi.waitFor(() => expect(ui.messages().some(message => message.content === 'Disconnected from siada-cli')).toBe(true));
      expect(ui.loading()).toBe(false);
      expect(ui.activeStep()).toBeNull();
    } finally { ui.close(); }
  });

  it('keeps the animation stopped when an interactive prompt is interrupted', async () => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      ui.update('interactive_input_request', {}, 'Continue?');
      await vi.waitFor(() => expect(ui.interactiveInput()).not.toBeNull());

      ui.update('interactive_input_cancel', { cancelReason: 'interrupted' });
      await vi.waitFor(() => expect(ui.interactiveInput()).toBeNull());
      expect(ui.loading()).toBe(false);
    } finally { ui.close(); }
  });

  it('refreshes the context window immediately on model switch, then accepts reported usage', async () => {
    const ui = await mountEvents();
    try {
      ui.notify('ui/modelChanged', { model: 'synthetic-600k', contextMax: 600_000 });
      await vi.waitFor(() => expect(ui.usage()?.message).toBe('0 / 600,000 tokens'));

      ui.usageUpdate({ context_size: 25_000, context_max: 600_000, message: '25,000 / 600,000 tokens' });
      await vi.waitFor(() => expect(ui.usage()?.message).toBe('25,000 / 600,000 tokens'));

      ui.notify('ui/modelChanged', { model: 'synthetic-1m', contextMax: 1_000_000 });
      await vi.waitFor(() => expect(ui.usage()?.message).toBe('25,000 / 1,000,000 tokens'));

      ui.usageUpdate({ context_size: 27_000, context_max: 1_000_000, message: '27,000 / 1,000,000 tokens' });
      await vi.waitFor(() => expect(ui.usage()?.message).toBe('27,000 / 1,000,000 tokens'));
    } finally { ui.close(); }
  });

  it('retains separate agent totals across runs and rejects stale and foreign-session snapshots', async () => {
    const ui = await mountEvents();
    const update = (agentId: string, cached: number, total: number, session = 'root') => {
      ui.notify('context/cacheUsage', { session_id: session, agent_id: agentId, cache_read: cached, prompt_total: total });
    };
    try {
      ui.update('banner_info', {}, JSON.stringify({ session_id: 'root' }));
      update('root', 60, 100);
      update('child', 0, 100);
      update('sibling', 25, 100);
      await vi.waitFor(() => expect([ui.hit(), ui.hit('child'), ui.hit('sibling')]).toEqual([60, 0, 25]));

      ui.update('processing_started', { animation_control: 'start' });
      expect(ui.hit()).toBe(60);
      update('root', 160, 200);
      update('child', 90, 200);
      update('root', 60, 100);
      update('child', 50, 100);
      await vi.waitFor(() => expect([ui.hit(), ui.hit('child'), ui.hit('sibling')]).toEqual([80, 45, 25]));

      ui.update('banner_info', {}, JSON.stringify({ session_id: 'new' }));
      update('new', 99, 100, 'root');
      await vi.waitFor(() => expect([ui.hit(), ui.hit('child')]).toEqual([null, null]));
      update('new', 42, 100, 'new');
      await vi.waitFor(() => expect(ui.hit()).toBe(42));
    } finally { ui.close(); }
  });

  it('updates and resets turn speed, handles resume before session:id, and rejects stale-session updates', async () => {
    const ui = await mountEvents();
    const sample = { session_id: 'old', scope: 'turn', samples: 1, output_tokens: 100, decode_seconds: 1, tokens_per_second: 100,
      ttft_samples: 2, ttft_p90_seconds: 1.2 };
    const empty = { scope: 'turn', samples: 0, output_tokens: 0, decode_seconds: 0, tokens_per_second: null,
      restored: true, ttft_samples: 0, ttft_p90_seconds: null };
    try {
      ui.update('banner_info', {}, JSON.stringify({ session_id: 'old' }));
      ui.speedUpdate(sample);
      await vi.waitFor(() => expect(ui.speed()?.tokens_per_second).toBe(100));
      ui.speedUpdate({ ...sample, samples: 2, output_tokens: 300, decode_seconds: 5, tokens_per_second: 60, ttft_samples: 3 });
      await vi.waitFor(() => expect(ui.speed()?.tokens_per_second).toBe(60));
      ui.update('input_ready', { animation_control: 'stop' });
      expect(ui.speed()?.tokens_per_second).toBe(60);
      expect(ui.speed()?.ttft_p90_seconds).toBe(1.2);
      ui.speedUpdate({ ...empty, session_id: 'old', restored: false, ttft_samples: 3, ttft_p90_seconds: 1.2 });
      await vi.waitFor(() => expect(ui.speed()?.tokens_per_second).toBeNull());
      expect(ui.speed()?.ttft_p90_seconds).toBe(1.2);
      ui.speedUpdate({ ...empty, session_id: 'restored' });
      expect(ui.speed()?.session_id).toBe('old');
      ui.update('banner_info', {}, JSON.stringify({ session_id: 'restored' }));
      await vi.waitFor(() => expect(ui.speed()?.session_id).toBe('restored'));
      expect(ui.speed()?.ttft_p90_seconds).toBeNull();
      expect(ui.speed()?.tokens_per_second).toBeNull();
      ui.speedUpdate({ ...sample, session_id: 'old' });
      ui.speedUpdate({ ...sample, session_id: 'restored', decode_seconds: 0 });
      expect(ui.speed()?.session_id).toBe('restored');
      expect(ui.speed()?.ttft_p90_seconds).toBeNull();
      ui.speedUpdate({ ...sample, session_id: 'restored', ttft_p90_seconds: 2.5 });
      await vi.waitFor(() => expect(ui.speed()?.ttft_p90_seconds).toBe(2.5));
      ui.speedUpdate({ ...empty, session_id: 'restored' });
      await vi.waitFor(() => expect(ui.speed()?.ttft_p90_seconds).toBeNull());
      ui.update('banner_info', {}, JSON.stringify({ session_id: 'new' }));
      await vi.waitFor(() => expect(ui.speed()).toBeNull());
    } finally { ui.close(); }
  });

  it('does not report completion when an interactive request stops the spinner', async () => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      ui.update('interactive_input_request', { inputType: 'confirmation' }, 'Allow?');
      ui.update('input_ready', { animation_control: 'stop' });
      expect(status.history).toEqual(['working', 'blocked']);
      ui.update('interactive_input_cancel');
      ui.update('input_ready', { animation_control: 'stop' });
      expect(status.history).toEqual(['working', 'blocked', 'working', 'done']);
    } finally { ui.close(); }
  });

  it.each(['failed', 'error'])('retains a %s event when the backend sends final input_ready', async type => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      ui.lifecycle(type, 'Synthetic failure');
      ui.update('input_ready', { animation_control: 'stop' });
      expect(status.history).toEqual(['working', 'error']);
    } finally { ui.close(); }
  });

  it('keeps cancellation idle on both lifecycle and input-ready paths', async () => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      ui.lifecycle('cancelled');
      ui.lifecycle('input_ready');
      expect(status.history).toEqual(['working', 'idle']);
    } finally { ui.close(); }
  });

  it('does not replace a blocked main turn when a prompt is queued or a side question is sent', async () => {
    const ui = await mountEvents();
    try {
      ui.update('processing_started', { animation_control: 'start' });
      ui.update('interactive_input_request', { inputType: 'confirmation' }, 'Allow?');
      await ui.send('Next prompt', 'queued-1');
      await ui.send('/btw side question');
      expect(status.history).toEqual(['working', 'blocked']);
    } finally { ui.close(); }
  });
});
